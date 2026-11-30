'''
Vibe-Trading -- Shadow Account 5-step orchestrator.

Route: POST /api/plugins/vibe_trading/shadow

Action 'run_loop' drives the full Shadow protocol:
  1. analyze_trade_journal(file_path=..., analysis_type='full')
  2. extract_shadow_strategy(journal_path=..., min_support, max_rules)
  3. run_shadow_backtest(shadow_id, window, markets)
  4. render_shadow_report(shadow_id, include_today_signals=True)
  5. scan_shadow_signals(shadow_id, date=today, per_market=3)

Action 'report_html' reads a previously rendered report artifact
(path returned by run_loop as report_path) and returns its text so the
WebUI can display it. Read-only, size-capped.

Each step is bounded by asyncio.wait_for(...). Failed steps are recorded
in steps[].error and do not abort the chain.

The run cache is keyed by the journal file's CONTENT hash (plus the window
args), mirroring upstream's journal-hash keying: re-running after a new
upload forces a fresh analysis instead of serving the previous diagnosis
from the TTL cache.

Single-quote string literals only.
'''

from __future__ import annotations

import hashlib
import importlib.util as _ilu
import os
import sys
import time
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
# Two-venv trap: shared canonical binary resolver (plugin root, shadow-proof).
_bin = _vt.load('vibe_trading_bin')
# Shared warm MCP session pool. The 5-step shadow loop used to spawn a
# stdio_client per step -- 5 cold boots per run.
_mcp = _vt.load('vibe_trading_mcp')


_CACHE: Dict[str, Any] = {'fetched_at': 0.0, 'key': None, 'report': None}
_CACHE_TTL_SECONDS = 300.0


async def _call_tool(cmd: str, name: str, arguments: Dict[str, Any], outer: float, inner: float) -> Dict[str, Any]:
    # Shared warm session pool -- one server for the whole 5-step loop.
    return await _mcp.call_tool(name, arguments, command=cmd, outer=outer,
                               inner=inner, raw_limit=12000)


async def _run_loop(payload: Dict[str, Any]) -> Dict[str, Any]:
    cmd = _bin.resolve_mcp_command_async()
    if not cmd:
        return {'ok': False, 'error': 'vibe-trading-mcp not found; check mcp_command and package installation', 'steps': []}

    journal_path = payload.get('journal_path') or ''
    if not journal_path:
        return {'ok': False, 'error': 'journal_path is required (absolute path to the user upload)', 'steps': []}
    if not os.path.isfile(journal_path):
        return {'ok': False, 'error': 'journal file not found: ' + journal_path, 'steps': []}

    # Coerced, never trusted: a non-numeric min_support/max_rules used to
    # raise here and surface as an HTTP 500 instead of a clean error message.
    try:
        min_support = int(payload.get('min_support') or 3)
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'min_support must be an integer', 'steps': []}
    try:
        max_rules = int(payload.get('max_rules') or 5)
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'max_rules must be an integer', 'steps': []}
    if min_support < 1:
        return {'ok': False, 'error': 'min_support must be >= 1', 'steps': []}
    if max_rules < 1:
        return {'ok': False, 'error': 'max_rules must be >= 1', 'steps': []}
    markets = payload.get('markets') or ['china_a', 'hk', 'us', 'crypto']
    if isinstance(markets, str):
        markets = [m.strip() for m in markets.split(',') if m.strip()]

    # Key the run cache by the journal file's content hash: the same path with
    # new contents must miss, identical contents re-uploaded under a new name may hit.
    # Hashing reads the WHOLE file, so it goes to a worker thread: this is
    # the 9p-backed mount, and a large journal read inline blocks the event
    # loop (invariant 23).
    def _hash_journal() -> str:
        try:
            with open(journal_path, 'rb') as _jf:
                return hashlib.sha256(_jf.read()).hexdigest()[:16]
        except OSError:
            return 'unreadable'

    journal_sha = await asyncio.to_thread(_hash_journal)

    cache_key = (journal_path, journal_sha, min_support, max_rules, ','.join(markets))
    now = time.time()
    if not bool(payload.get('force')) and _CACHE['key'] == cache_key \
            and (now - _CACHE['fetched_at']) < _CACHE_TTL_SECONDS:
        return {'ok': True, 'cached': True, **_CACHE['report']}

    today = time.strftime('%Y-%m-%d')
    one_year_ago = time.strftime('%Y-%m-%d', time.gmtime(time.time() - 365 * 86400))

    steps_out: List[Dict[str, Any]] = []
    shadow_id = ''

    journal_analysis = await _call_tool(
        cmd, 'analyze_trade_journal',
        {'file_path': journal_path, 'analysis_type': 'full'},
        30.0, 25.0,
    )
    jdata = journal_analysis.get('data')
    steps_out.append({
        'step': 1,
        'name': 'analyze_trade_journal',
        'ok': bool(journal_analysis.get('ok')),
        'error': journal_analysis.get('error'),
        'preview_keys': list(jdata.keys())[:8] if isinstance(jdata, dict) else None,
    })

    strategy = await _call_tool(
        cmd, 'extract_shadow_strategy',
        {'journal_path': journal_path, 'min_support': min_support, 'max_rules': max_rules},
        60.0, 55.0,
    )
    strategy_data = strategy.get('data') if strategy.get('ok') else None
    if isinstance(strategy_data, dict):
        shadow_id = str(strategy_data.get('shadow_id') or '')
    steps_out.append({
        'step': 2,
        'name': 'extract_shadow_strategy',
        'ok': bool(strategy.get('ok')),
        'error': strategy.get('error'),
        'shadow_id': shadow_id,
        'rules_preview': (strategy_data or {}).get('rules') if isinstance(strategy_data, dict) else None,
    })

    if not shadow_id:
        steps_out.append({'step': 3, 'name': 'run_shadow_backtest', 'ok': False, 'error': 'no shadow_id returned (skipping)'})
        steps_out.append({'step': 4, 'name': 'render_shadow_report', 'ok': False, 'error': 'no shadow_id (skipping)'})
        steps_out.append({'step': 5, 'name': 'scan_shadow_signals', 'ok': False, 'error': 'no shadow_id (skipping)'})
        report = {
            'steps': steps_out,
            'shadow_id': '',
            'warning': 'no shadow_id returned -- earlier steps may have failed',
        }
        _CACHE['key'] = cache_key
        # Stamp AFTER the loop returns; `now` was captured before it.
        _CACHE['fetched_at'] = time.time()
        _CACHE['report'] = report
        return {'ok': False, 'cached': False, **report}

    backtest = await _call_tool(
        cmd, 'run_shadow_backtest',
        {
            'shadow_id': shadow_id,
            'window_start': one_year_ago,
            'window_end': today,
            'markets': markets,
            'journal_path': journal_path,
        },
        180.0, 170.0,
    )
    bdata = backtest.get('data')
    steps_out.append({
        'step': 3,
        'name': 'run_shadow_backtest',
        'ok': bool(backtest.get('ok')),
        'error': backtest.get('error'),
        'preview_keys': list(bdata.keys())[:8] if isinstance(bdata, dict) else None,
    })

    report_call = await _call_tool(
        cmd, 'render_shadow_report',
        {'shadow_id': shadow_id, 'include_today_signals': True, 'journal_path': journal_path},
        120.0, 110.0,
    )
    report_data = report_call.get('data') if report_call.get('ok') else None
    report_path = ''
    if isinstance(report_data, dict):
        for k in ('report_path', 'html_path', 'output_path', 'path', 'file', 'filename'):
            v = report_data.get(k)
            if isinstance(v, str) and v.strip():
                report_path = v.strip()
                break
    elif isinstance(report_data, str) and report_data.strip():
        report_path = report_data.strip()
    steps_out.append({
        'step': 4,
        'name': 'render_shadow_report',
        'ok': bool(report_call.get('ok')),
        'error': report_call.get('error'),
        'report_path': report_path or None,
    })

    signals = await _call_tool(
        cmd, 'scan_shadow_signals',
        {'shadow_id': shadow_id, 'date': today, 'per_market': 3},
        60.0, 55.0,
    )
    sdata = signals.get('data')
    steps_out.append({
        'step': 5,
        'name': 'scan_shadow_signals',
        'ok': bool(signals.get('ok')),
        'error': signals.get('error'),
        'signal_preview': sdata if isinstance(sdata, list) else None,
    })

    ok_count = sum(1 for s in steps_out if s.get('ok'))
    report = {
        'steps': steps_out,
        'shadow_id': shadow_id,
        'journal_sha256_16': journal_sha,
        'report_path': report_path or None,
        'ok_count': ok_count,
        'summary': 'all 5 steps succeeded' if ok_count == len(steps_out) else str(ok_count) + '/' + str(len(steps_out)) + ' steps succeeded',
    }

    _CACHE['key'] = cache_key
    # Stamp AFTER the 5-step loop returns, not from the `now` captured before
    # it. The loop takes tens of seconds, so with a 300s TTL the old stamp was
    # often already stale the instant it was written and the cache never hit.
    _CACHE['fetched_at'] = time.time()
    _CACHE['report'] = report
    return {'ok': True, 'cached': False, **report}


_REPORT_MAX_BYTES = 2 * 1024 * 1024

# The only places a rendered shadow report may live. `_read_report_html` used
# to accept ANY absolute path up to 2MB and return it to any API caller, so
# `{"action": "report_html", "path": "/a0/usr/settings.json"}` served the whole
# Agent Zero settings file -- API keys included -- back over the plugin API.
# Reports are written by the upstream server, so the allow-list is the plugin
# root plus the upstream state dir; anything else is refused.
def _allowed_report_roots() -> List[str]:
    roots = [
        PLUGIN_ROOT,
        os.path.join(os.path.expanduser('~'), '.vibe-trading'),
    ]
    out: List[str] = []
    for root in roots:
        try:
            out.append(os.path.realpath(root))
        except OSError:
            continue
    return out


# Files inside an allowed root that must NEVER be served, however well the
# path resolves. The plugin root is allow-listed wholesale, and
# `config.json` is the one file there holding API tokens in cleartext
# (see api/sync_mcp.py::ALLOWED_OVERRIDE_KEYS). Serving it as "report HTML"
# would defeat the point of the confinement fix, even though the endpoint is
# auth+CSRF gated. Deny by exact resolved path AND by basename, so a copy
# under a different directory is still refused.
_DENIED_REPORT_NAMES = frozenset({
    'config.json',            # API tokens (tushare, finnhub, alphavantage, ...)
    'default_config.yaml',    # reveals every key name and default
    '.env',
    'settings.json',
    'watch_rules.json',
})


def _report_is_denied(real_path: str) -> bool:
    try:
        base = os.path.basename(real_path)
        if base.lower() in _DENIED_REPORT_NAMES:
            return True
        # .env.* variants (e.g. .env.local)
        if base.lower().startswith('.env.'):
            return True
    except (TypeError, ValueError):
        return True
    return False


def _path_within_roots(path: str, roots: List[str]) -> bool:
    '''True only when `path` really lives under one of `roots`.

    realpath() first, so `..` segments, symlinks and `//` tricks cannot walk
    out of the allowed roots.
    '''
    try:
        real = os.path.realpath(path)
    except OSError:
        return False
    for root in roots:
        if real == root:
            return True
        if real.startswith(root.rstrip(os.sep) + os.sep):
            return True
    return False


def _read_report_html(path: str) -> Dict[str, Any]:
    p = (path or '').strip()
    if not p:
        return {'ok': False, 'error': 'path is required'}
    if not os.path.isabs(p):
        return {'ok': False, 'error': 'path must be absolute'}
    roots = _allowed_report_roots()
    if not _path_within_roots(p, roots):
        return {
            'ok': False,
            'error': 'path is outside the allowed report directories',
            'allowed_roots': roots,
        }
    # Deny-list applies to the RESOLVED path, so `..` and symlinks cannot be
    # used to slip past it.
    try:
        resolved = os.path.realpath(p)
    except OSError:
        return {'ok': False, 'error': 'path could not be resolved'}
    if _report_is_denied(resolved):
        return {
            'ok': False,
            'error': 'this file is never served as a report (it holds '
                     'credentials or plugin configuration)',
        }
    if not os.path.isfile(p):
        return {'ok': False, 'error': 'report file not found: ' + p}
    try:
        size = os.path.getsize(p)
    except OSError as e:
        return {'ok': False, 'error': 'stat failed: ' + str(e)}
    if size > _REPORT_MAX_BYTES:
        return {'ok': False, 'error': 'report too large to display (' + str(size) + ' bytes)'}
    try:
        with open(p, 'r', encoding='utf-8', errors='replace') as f:
            text = f.read()
    except Exception as e:
        return {'ok': False, 'error': 'read failed: ' + str(e)}
    return {'ok': True, 'path': p, 'size_bytes': size, 'html': text}


class Shadow(ApiHandler):
    async def process(self, input_data: Dict[str, Any], request) -> Dict[str, Any]:
        action = str(input_data.get('action') or 'run_loop').strip().lower()
        if action == 'report_html':
            # _read_report_html does realpath/isfile/getsize plus a read of up
            # to 2MB, on the 9p-backed plugin root. Off the event loop.
            return {
                'success': True,
                'action': action,
                **await asyncio.to_thread(
                    _read_report_html, str(input_data.get('path') or '')),
            }

        if action != 'run_loop':
            return {'success': False, 'error': "unknown action: '" + action + "' (expected 'run_loop' or 'report_html')"}

        res = await _run_loop(input_data)
        ok = bool(res.get('ok'))
        return {'success': ok, 'action': action, **res}
