
'''
Vibe-Trading — dashboard backend endpoint.

Route: POST /api/plugins/vibe_trading/dashboard

Single ApiHandler with multiple actions so the WebUI dashboard can issue
one round-trip per action rather than mounting every upstream surface as a
separate endpoint.

Actions (selected via input_data["action"]):
    snapshot  — one-shot bundle for the Overview tab:
                  plugin stats (hooks.self_check) + MCP tool list + recent
                  swarm runs + loader-health probe summary. 15s cache.
    quote     — proxy to MCP `get_market_data` with the smallest useful
                  window (1D, max_rows=5). 5s cache. Designed for marquee
                  tickers in the Markets tab.
    backtest  — proxy to MCP `backtest(run_dir=...)`. Caller supplies a
                  fully-built run_dir (config.json + code/signal_engine.py).
                  No caching — every call runs a fresh backtest.
    patterns  — proxy to MCP `pattern_recognition(run_dir=...)`: chart-pattern
                  detection over run_dir/artifacts/ohlcv_*.csv. 30min cache
                  (patterns derive from stored CSVs, not live data).
    factor    — proxy to MCP `factor_analysis(codes=[...], factor_name=...,
                  start_date=..., end_date=..., source="auto", top_n=10,
                  bottom_n=10)`. No caching.

Every MCP round-trip is bounded by `asyncio.wait_for(...)` so a hung
vibe-trading-mcp cannot freeze the dashboard frame. The base pattern is
copied from api/tools.py:55-58 and api/stats.py:75-78.

Single-quote string literals only (plugin-wide constraint).
'''

from __future__ import annotations

import importlib.util as _ilu
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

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
# Theme B: replaced inline dict caches with the shared helpers.cache module.
# Per-action TTL preserved. helpers.cache is thread-safe.
# NOTE: NOT `from helpers import cache` -- inside the A0 server the framework
# helpers package shadows the plugin's, and its cache API is (area, key)-shaped
# with no TTL. This plugin-root module is shadow-proof. See vibe_trading_cache.py.
_cache = _vt.load('vibe_trading_cache')
# Two-venv trap: shared canonical binary resolver (plugin root, shadow-proof).
_bin = _vt.load('vibe_trading_bin')
# Shared warm MCP session pool. The dashboard is the busiest caller, so it gains
# most from not re-paying the 8-25s server cold start on every request.
_mcp = _vt.load('vibe_trading_mcp')

_QUOTE_NS = 'dashboard.quote'
_QUOTE_TTL_SECONDS = 5.0

_SNAPSHOT_NS = 'dashboard.snapshot'
_SNAPSHOT_TTL_SECONDS = 15.0

# Phase 4: cache for expensive MCP calls (backtest + factor).
import hashlib

_BACKTEST_NS = 'dashboard.backtest'
_BACKTEST_TTL_SECONDS = 86400.0  # 24h

_FACTOR_NS = 'dashboard.factor'
_FACTOR_TTL_SECONDS = 86400.0  # 24h

_PATTERNS_NS = 'dashboard.patterns'
_PATTERNS_TTL_SECONDS = 1800.0  # 30min -- patterns derive from stored OHLCV CSVs


def _coerce_int(value: Any, default: int, *, low: int = 1, high: int = 10000) -> int:
    '''Never let a bad request body become an HTTP 500.

    `int(payload.get('top_n'))` raised ValueError on a string like "abc" or
    None, which surfaced as an unhandled 500 instead of a 200 with an error.
    '''
    try:
        out = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, out))


def _factor_cache_key(payload: Dict[str, Any]) -> str:
    key_data = {
        'codes': sorted(payload.get('codes') or []),
        'factor_name': str(payload.get('factor_name') or '').strip(),
        'start_date': str(payload.get('start_date') or '').strip(),
        'end_date': str(payload.get('end_date') or '').strip(),
        'source': str(payload.get('source') or 'auto').strip(),
        'top_n': _coerce_int(payload.get('top_n'), 10, low=1, high=1000),
        'bottom_n': _coerce_int(payload.get('bottom_n'), 10, low=1, high=1000),
    }
    h = hashlib.sha256(json.dumps(key_data, sort_keys=True).encode('utf-8')).hexdigest()
    return _FACTOR_NS + '|' + h[:16]


def _resolve_mcp_cmd() -> Optional[str]:
    # Two-venv trap: bare shutil.which() inside the A0 app resolves to
    # /opt/venv-a0/bin, while config.json pins the registered server to
    # /opt/venv/bin. Route through the shared resolver so every probe uses
    # the SAME binary hooks.install() registered. See vibe_trading_bin.py.
    return _bin.resolve_mcp_command()


async def _call_tool(cmd: str, name: str, arguments: Dict[str, Any], outer_timeout: float = 30.0, inner_timeout: float = 25.0) -> Dict[str, Any]:
    # Shared warm session pool: no per-call stdio_client, so the 8-25s server
    # cold start is paid once for the whole process, not once per dashboard
    # action. `inner` bounds the tool call; the pool stretches `outer` by
    # call_budget() so the first call after a restart can still boot (AGENTS.md
    # invariant 19).
    return await _mcp.call_tool(name, arguments, command=cmd,
                               outer=outer_timeout, inner=inner_timeout,
                               raw_limit=8000)


def _quote_cache_key(codes: List[str], source: str) -> str:
    return _QUOTE_NS + '|' + ','.join(sorted(set(codes))) + '|' + (source or 'auto')


async def _quote(codes: List[str], source: str = 'auto') -> Dict[str, Any]:
    cmd = _resolve_mcp_cmd()
    if not cmd:
        return {'ok': False, 'error': 'vibe-trading-mcp not found; check mcp_command and the plugin install', 'cached': False}

    today = time.strftime('%Y-%m-%d')
    cache_k = _quote_cache_key(codes, source)
    hit = _cache.get(cache_k)
    if hit is not None:
        return {'ok': True, 'cached': True, **hit}

    res = await _call_tool(
        cmd,
        'get_market_data',
        {
            'codes': codes,
            'start_date': today,
            'end_date': today,
            'source': source,
            'interval': '1D',
            'max_rows': 5,
        },
        outer_timeout=15.0,
        inner_timeout=10.0,
    )
    if res.get('ok'):
        # Cache the shape the WebUI expects ({data: ...}) so a cached hit and a
        # fresh hit are the same payload.
        _cache.set(cache_k, {'data': res.get('data', res.get('raw'))}, ttl=_QUOTE_TTL_SECONDS)
    res['cached'] = False
    return res


async def _run_dir_stamp(run_dir: str) -> str:
    '''Content fingerprint of a backtest run directory.

    The backtest cache is keyed by run_dir alone with a 24h TTL, so re-running
    a strategy into the same directory kept serving the OLD metrics for up to a
    day. Folding the newest mtime/size of the directory tree into the key means
    a re-run (which rewrites config.json / code/ / artifacts/) misses the cache
    immediately, while a genuinely unchanged run still hits it.

    Runs in a worker thread. This is a recursive os.walk that stats EVERY
    file, and it runs BEFORE the cache lookup -- so even a cache HIT paid for
    the whole walk. A backtest run directory holds artifacts/ohlcv_*.csv plus
    per-run outputs, and directory enumeration plus stat storms are exactly
    what wedges this host's 9p mount; inline that is invariant 23 (one
    dashboard click stalls every chat turn for the duration).
    '''
    def _stamp() -> str:
        newest = 0.0
        size = 0
        try:
            for root, _dirs, files in os.walk(run_dir):
                for name in files:
                    path = os.path.join(root, name)
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    newest = max(newest, st.st_mtime)
                    size += st.st_size
        except OSError:
            return 'nostamp'
        return '{0:.3f}-{1}'.format(newest, size)

    try:
        return await asyncio.to_thread(_stamp)
    except Exception:
        return 'nostamp'


async def _backtest(run_dir: str, force: bool = False) -> Dict[str, Any]:
    cmd = _resolve_mcp_cmd()
    if not cmd:
        return {'ok': False, 'error': 'vibe-trading-mcp not found; check mcp_command and the plugin install'}
    run_dir = (run_dir or '').strip()
    if not run_dir:
        return {'ok': False, 'error': 'run_dir is required for action=backtest'}
    stamp = await _run_dir_stamp(run_dir)
    cache_k = _BACKTEST_NS + '|' + run_dir + '|' + stamp
    if not force:
        hit = _cache.get(cache_k)
        if hit is not None:
            # `cached` is written LAST on purpose. Storing `res` and then
            # stamping `res['cached'] = False` mutated the very dict held in
            # the cache, so this hit path returned `cached: false` -- the exact
            # bug finding 17 was raised for in alphazoo.
            return {**hit, 'ok': True, 'cached': True}
    res = await _call_tool(cmd, 'backtest', {'run_dir': run_dir}, outer_timeout=120.0, inner_timeout=110.0)
    if res.get('ok'):
        _cache.set(cache_k, res, ttl=_BACKTEST_TTL_SECONDS)
    return {**res, 'cached': False}


async def _patterns(run_dir: str, force: bool = False) -> Dict[str, Any]:
    """Chart-pattern detection over a backtest run's OHLCV artifacts.

    Upstream `pattern_recognition` reads run_dir/artifacts/ohlcv_*.csv, so
    this complements a backtest run rather than a bare symbol lookup.
    """
    run_dir = (run_dir or '').strip()
    if not run_dir:
        return {'ok': False, 'error': 'run_dir is required (path to a backtest run directory containing artifacts/ohlcv_*.csv)'}
    cmd = _resolve_mcp_cmd()
    if not cmd:
        return {'ok': False, 'error': 'vibe-trading-mcp not found; check mcp_command and the plugin install'}
    # Older upstream builds (< 0.1.10) lack the tool; surface a clear message.
    # Absolute-path load, NOT `from api.tools import _get_tools`: the plugin
    # root is deliberately not on sys.path (see vibe_trading_loader.py), so
    # that form either raised ModuleNotFoundError or -- once some other
    # extension had put the root on sys.path -- imported a SECOND copy of
    # tools.py under a different key, with its own _CACHE and _CACHE_LOCK.
    # This is the same double-instance hazard the loader exists to prevent.
    try:
        _api_tools = _vt.load('tools', 'api')
        tools_res = await _api_tools._get_tools(force=False)
        names = tools_res.get('tools') or []
        if names and 'pattern_recognition' not in names:
            return {
                'ok': False,
                'error': 'pattern_recognition is not exposed by the installed vibe-trading-mcp '
                         '(needs upstream >= 0.1.10). Re-run: pip install -U vibe-trading-ai',
            }
    except Exception:
        pass  # probe is best-effort; the direct call will error if the tool is missing

    stamp = await _run_dir_stamp(run_dir)
    cache_k = _PATTERNS_NS + '|' + run_dir + '|' + stamp
    if not force:
        hit = _cache.get(cache_k)
        if hit is not None:
            return {'ok': True, 'cached': True, **hit}
    res = await _call_tool(cmd, 'pattern_recognition', {'run_dir': run_dir}, outer_timeout=90.0, inner_timeout=80.0)
    if res.get('ok'):
        _cache.set(cache_k, {'data': res.get('data', res.get('raw'))}, ttl=_PATTERNS_TTL_SECONDS)
    return res


async def _factor(payload: Dict[str, Any]) -> Dict[str, Any]:
    codes = payload.get('codes') or []
    factor_name = payload.get('factor_name') or ''
    if not codes or not factor_name:
        return {'ok': False, 'error': 'codes (list) and factor_name (str) are required'}
    cmd = _resolve_mcp_cmd()
    if not cmd:
        return {'ok': False, 'error': 'vibe-trading-mcp not found; check mcp_command and the plugin install'}
    arguments = {
        'codes': codes,
        'factor_name': factor_name,
        'start_date': payload.get('start_date') or '',
        'end_date': payload.get('end_date') or '',
        'source': payload.get('source') or 'auto',
        'top_n': _coerce_int(payload.get('top_n'), 10, low=1, high=1000),
        'bottom_n': _coerce_int(payload.get('bottom_n'), 10, low=1, high=1000),
    }
    cache_k = _factor_cache_key(payload)
    hit = _cache.get(cache_k)
    if hit is not None:
        return {'ok': True, 'cached': True, **hit}
    res = await _call_tool(cmd, 'factor_analysis', arguments, outer_timeout=90.0, inner_timeout=80.0)
    if res.get('ok') and not res.get('cached'):
        _cache.set(cache_k, res, ttl=_FACTOR_TTL_SECONDS)
    return res


async def _snapshot(force: bool = False) -> Dict[str, Any]:
    if not force:
        hit = _cache.get(_SNAPSHOT_NS)
        if hit is not None:
            return {'ok': True, 'cached': True, **hit}

    out: Dict[str, Any] = {}
    try:
        _hooks = _vt.load('hooks')  # absolute path; see vibe_trading_loader.py
        out['stats'] = _hooks.self_check()
    except Exception as e:
        out['stats'] = {'error': f'hooks.self_check failed: {e}'}

    try:
        _api_tools = _vt.load('tools', 'api')  # absolute path; see vibe_trading_loader.py
        t = await _api_tools._get_tools(force=force)
        out['tools'] = {
            'names': t.get('tools', []),
            'count': len(t.get('tools', [])),
            'error': t.get('error'),
            'cached': t.get('cached', False),
        }
    except Exception as e:
        out['tools'] = {'names': [], 'count': 0, 'error': str(e)[:200]}

    _cache.set(_SNAPSHOT_NS, out, ttl=_SNAPSHOT_TTL_SECONDS)
    return {'ok': True, 'cached': False, **out}


class Dashboard(ApiHandler):
    async def process(self, input_data: Dict[str, Any], request) -> Dict[str, Any]:
        action = (input_data.get('action') or '').strip().lower()
        if not action:
            return {'success': False, 'error': "missing 'action' in body (one of: snapshot, quote, backtest, patterns, factor)"}

        if action == 'snapshot':
            force = bool(input_data.get('force', False))
            res = await _snapshot(force=force)
            ok = bool(res.get('ok'))
            return {'success': ok, 'action': action, **res}

        if action == 'quote':
            codes = input_data.get('codes') or []
            if isinstance(codes, str):
                codes = [c.strip() for c in codes.split(',') if c.strip()]
            if not codes or not isinstance(codes, list):
                return {'success': False, 'action': action, 'error': 'codes (list of symbols) is required'}
            source = input_data.get('source') or 'auto'
            res = await _quote(codes=codes, source=source)
            ok = bool(res.get('ok'))
            return {'success': ok, 'action': action, **res}

        if action == 'backtest':
            run_dir = input_data.get('run_dir') or ''
            # force=true re-runs even when the run_dir fingerprint is unchanged,
            # so the user is never stuck on stale metrics for 24h.
            res = await _backtest(run_dir=run_dir, force=bool(input_data.get('force', False)))
            ok = bool(res.get('ok'))
            return {'success': ok, 'action': action, **res}

        if action == 'patterns':
            res = await _patterns(input_data.get('run_dir') or '',
                                  force=bool(input_data.get('force', False)))
            ok = bool(res.get('ok'))
            return {'success': ok, 'action': action, **res}

        if action == 'factor':
            res = await _factor(input_data)
            ok = bool(res.get('ok'))
            return {'success': ok, 'action': action, **res}

        return {'success': False, 'error': f"unknown action: {action!r} (expected one of: snapshot, quote, backtest, factor, patterns)"}
