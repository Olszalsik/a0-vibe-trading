'''
Vibe-Trading -- portfolio roll-up (Phase 9 / Tier 4).

Route: POST /api/plugins/vibe_trading/portfolio

READ-ONLY. Surfaces five views, all opt-in:

  summary   -> MCP `portfolio_summary` when the live server exposes it, else
               the upstream CLI (`vibe-trading --no-rich portfolio show`,
               upstream 0.1.15+). portfolio_summary is an upstream-internal
               agent tool and is NOT on the MCP surface (probe-verified
               through 0.1.15), so the CLI path is what actually serves the
               page. Aggregation semantics come from upstream: a source that
               fails to refresh is an error excluded from the totals
               (complete=false), never a carried-forward cache.
  refresh   -> CLI `vibe-trading portfolio refresh` (read-only broker reads),
               then the summary cache is invalidated. Explicit user action.
  sources   -> CLI `vibe-trading portfolio sources` (eligible connections).
  account   -> trading_account() via the shared connectors dispatch
               (same shape as the Connectors tab uses).
  positions -> trading_positions() via the shared connectors dispatch.

Caching follows the Theme B convention (helpers.cache, per-action TTL).

Single-quote string literals only.
'''

from __future__ import annotations

import asyncio
import importlib.util as _ilu
import json
import os
import subprocess
import sys
from typing import Any, Dict, List

from helpers.api import ApiHandler  # type: ignore


PLUGIN_NAME = 'vibe_trading'
# --- plugin-internal modules, resolved by ABSOLUTE PATH (AGENTS.md invariant 26)
# The plugin root is deliberately NOT added to sys.path: nothing another plugin
# installs can shadow these names, and no two call sites can end up with
# different instances of the same module. See vibe_trading_loader.py.
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_vt = sys.modules.get('vibe_trading_loader')
if _vt is None:
    _spec = _ilu.spec_from_file_location(
        'vibe_trading_loader', os.path.join(PLUGIN_ROOT, 'vibe_trading_loader.py'))
    _vt = _ilu.module_from_spec(_spec)
    sys.modules['vibe_trading_loader'] = _vt
    _spec.loader.exec_module(_vt)
# NOTE: NOT `from helpers import cache` -- inside the A0 server the framework
# helpers package shadows the plugin's, and its cache API is (area, key)-shaped
# with no TTL. This plugin-root module is shadow-proof. See vibe_trading_cache.py.
_cache = _vt.load('vibe_trading_cache')
# Two-venv trap: shared canonical binary resolver (plugin root, shadow-proof).
_bin = _vt.load('vibe_trading_bin')
# Shared warm MCP session pool (plugin root, shadow-proof).
_mcp = _vt.load('vibe_trading_mcp')

_SUMMARY_NS = 'portfolio.summary'
_SUMMARY_TTL_SECONDS = 120.0

# Upstream-CLI fallback: portfolio_summary is an upstream-internal agent tool
# and is NOT exposed over MCP (probe-verified through 0.1.15), so the page's
# aggregation view is served by `vibe-trading portfolio show` when present.
_CLI_SHOW_TIMEOUT_SECONDS = 90.0
_CLI_REFRESH_TIMEOUT_SECONDS = 240.0
_CLI_SOURCES_TIMEOUT_SECONDS = 30.0


def _vibe_cli_path() -> str:
    # Two-venv trap: resolve the CLI from the same venv that serves the MCP
    # tools, so `portfolio show` cannot read a different install's state
    # than the one the MCP tools write.
    cli = _bin.resolve_cli_command()
    return cli or ''


def _run_cli_sync(cli: str, args: List[str], timeout: float) -> Dict[str, Any]:
    '''Blocking body of `_run_cli`; always invoked through asyncio.to_thread.

    Kept as a plain function so the subprocess call stays trivially testable
    and the async wrapper remains a one-liner.
    '''
    try:
        proc = subprocess.run(
            [cli, '--no-rich', *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'upstream CLI timed out after ' + str(int(timeout)) + 's'}
    except Exception as e:
        return {'ok': False, 'error': 'upstream CLI failed: ' + str(e)[:200]}
    out = (proc.stdout or '').strip()
    parsed = None
    try:
        parsed = json.loads(out)
    except Exception:
        parsed = None
    stderr = (proc.stderr or '').strip()
    if proc.returncode != 0:
        # A non-zero exit was reported as ok=True whenever the CLI printed
        # anything at all, so a failed `portfolio refresh` rendered as a
        # success on the page. Report the real failure.
        detail = stderr[:300] or (out[:300] if out else 'no output')
        return {
            'ok': False,
            'error': 'upstream CLI exited ' + str(proc.returncode) + ': ' + detail,
            'exit_code': proc.returncode,
        }
    result: Dict[str, Any] = {'ok': True, 'raw': out[:12000], 'exit_code': proc.returncode}
    if parsed is not None:
        result['data'] = parsed
    if stderr:
        result['stderr'] = stderr[:300]
    return result


async def _run_cli(cli: str, args: List[str], timeout: float) -> Dict[str, Any]:
    # MUST stay off the event loop. `portfolio refresh` is bounded at 240s and
    # used to run inline, freezing the WHOLE Agent Zero server -- every open
    # chat, every websocket -- for up to four minutes on a single button click.
    return await asyncio.to_thread(_run_cli_sync, cli, args, timeout)


async def _call_tool(cmd: str, name: str, arguments: Dict[str, Any], outer: float, inner: float) -> Dict[str, Any]:
    # Shared warm session pool -- no per-call server boot.
    return await _mcp.call_tool(name, arguments, command=cmd, outer=outer,
                               inner=inner, raw_limit=6000)


def _connector_payload(input_data: Dict[str, Any]) -> Dict[str, Any]:
    keys = ('connection', 'host', 'port', 'client_id', 'account')
    return {k: input_data[k] for k in keys if input_data.get(k) not in (None, '')}


class Portfolio(ApiHandler):
    async def process(self, input_data: Dict[str, Any], request) -> Dict[str, Any]:
        action = (input_data.get('action') or '').strip().lower()
        if not action:
            return {'success': False, 'error': "missing 'action' (one of: summary, account, positions)"}

        if action in ('account', 'positions'):
            # Absolute-path import: the plugin root is not on sys.path, and
            # `from api import connectors` would resolve a *second* copy of that
            # module (see vibe_trading_loader.py).
            _conn = _vt.load('connectors', 'api')
            res = await _conn._dispatch(action, _connector_payload(input_data))
            return {'success': bool(res.get('ok')), 'action': action, **res}

        if action == 'summary':
            cache_k = _SUMMARY_NS
            if not bool(input_data.get('force')):
                hit = _cache.get(cache_k)
                if hit is not None:
                    return {'success': True, 'action': action, 'cached': True, **hit}

            cmd = _bin.resolve_mcp_command_async()
            if not cmd:
                return {'success': False, 'action': action, 'error': 'vibe-trading-mcp not found (check the pinned mcp_command and the installed package)'}

            # MCP first: only call portfolio_summary when the live server
            # actually exposes it (upstream may add it later; today it is
            # registry-only, probe-verified through 0.1.15).
            #
            # Absolute-path loads, NOT `from api.tools import ...` /
            # `from api.dashboard import ...`: the plugin root is deliberately
            # NOT on sys.path (see vibe_trading_loader.py), so those forms
            # either raised ModuleNotFoundError (HTTP 500 on the summary
            # action) or -- once an extension had put the root back on
            # sys.path -- imported a SECOND copy of the handler under a
            # different key, with its own cache. That double-instance bug is
            # exactly what vibe_trading_loader exists to prevent.
            names = []
            try:
                _api_tools = _vt.load('tools', 'api')
                tools_res = await _api_tools._get_tools(force=False)
                names = tools_res.get('tools') or []
            except Exception:
                names = []
            if names and 'portfolio_summary' in names:
                _api_dash = _vt.load('dashboard', 'api')  # bounded MCP round-trip
                res = await _api_dash._call_tool(cmd, 'portfolio_summary', {}, outer_timeout=30.0, inner_timeout=25.0)
                if res.get('ok'):
                    _cache.set(cache_k, {'data': res.get('data', res.get('raw')), 'source': 'mcp'}, ttl=_SUMMARY_TTL_SECONDS)
                    return {'success': True, 'action': action, 'source': 'mcp', **res}

            # Fallback: upstream CLI aggregation (0.1.15+). Read-only broker
            # reads; a source that fails to refresh is an error excluded from
            # the totals upstream-side (complete=false), never a smaller cache.
            cli = _vibe_cli_path()
            if not cli:
                return {
                    'success': False,
                    'action': action,
                    'error': 'portfolio aggregation needs the portfolio_summary MCP tool '
                             '(not exposed by the installed server) or the upstream '
                             'vibe-trading CLI (pip install -U vibe-trading-ai, 0.1.15+)',
                }
            cli_res = await _run_cli(cli, ['portfolio', 'show'], _CLI_SHOW_TIMEOUT_SECONDS)
            if not cli_res.get('ok'):
                return {'success': False, 'action': action, 'source': 'cli', 'error': cli_res.get('error')}
            _cache.set(cache_k, {'data': cli_res.get('data'), 'raw': cli_res.get('raw'), 'source': 'cli'}, ttl=_SUMMARY_TTL_SECONDS)
            return {'success': True, 'action': action, 'source': 'cli', **cli_res}

        if action == 'refresh':
            cli = _vibe_cli_path()
            if not cli:
                return {'success': False, 'action': action, 'error': 'upstream vibe-trading CLI not found; check cli_command and the plugin install'}
            cli_res = await _run_cli(cli, ['portfolio', 'refresh'], _CLI_REFRESH_TIMEOUT_SECONDS)
            _cache.invalidate(_SUMMARY_NS)
            return {'success': bool(cli_res.get('ok')), 'action': action, **cli_res}

        if action == 'sources':
            cli = _vibe_cli_path()
            if not cli:
                return {'success': False, 'action': action, 'error': 'upstream vibe-trading CLI not found; check cli_command and the plugin install'}
            cli_res = await _run_cli(cli, ['portfolio', 'sources'], _CLI_SOURCES_TIMEOUT_SECONDS)
            return {'success': bool(cli_res.get('ok')), 'action': action, **cli_res}

        return {'success': False, 'error': "unknown action: " + repr(action) + " (expected: summary, refresh, sources, account, positions)"}
