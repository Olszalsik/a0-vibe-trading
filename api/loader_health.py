'''
Vibe-Trading -- upstream data-loader health probe.

Route: POST /api/plugins/vibe_trading/loader_health

Lightweight healthcheck that asks the MCP get_market_data tool for one
bar per known loader, measures latency, and reports per-loader status.

Cache: 30 seconds per loader-set. force=true skips the cache. Each loader
probe is bounded by asyncio.wait_for(...) so a slow loader cannot stall
the whole dashboard.

Single-quote string literals only (plugin-wide constraint).
'''

from __future__ import annotations

import asyncio
import importlib.util as _ilu
import os
import sys
import time
from typing import Any, Dict, List

from helpers.api import ApiHandler  # type: ignore


PLUGIN_NAME = 'vibe_trading'
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_vt = sys.modules.get('vibe_trading_loader')
if _vt is None:
    _spec = _ilu.spec_from_file_location(
        'vibe_trading_loader', os.path.join(PLUGIN_ROOT, 'vibe_trading_loader.py'))
    _vt = _ilu.module_from_spec(_spec)
    sys.modules['vibe_trading_loader'] = _vt
    _spec.loader.exec_module(_vt)

# Theme B: helpers.cache is the canonical TTL cache for the plugin.
# NOTE: NOT `from helpers import cache` -- inside the A0 server the framework
# helpers package shadows the plugin's, and its cache API is (area, key)-shaped
# with no TTL. This plugin-root module is shadow-proof. See vibe_trading_cache.py.
_cache = _vt.load('vibe_trading_cache')
# Two-venv trap: shared canonical binary resolver (plugin root, shadow-proof).
_bin = _vt.load('vibe_trading_bin')
# Shared warm MCP session pool (plugin root, shadow-proof).
_mcp = _vt.load('vibe_trading_mcp')

# Bounded fan-out: this handler runs several concurrent health probes. The old
# code used asyncio.gather over an unbounded list, so a large tool set opened
# dozens of stdio servers at once and OOMed the container.
_MAX_CONCURRENT_PROBES = 4


_CACHE_NS = 'loader_health.probe'
_CACHE_TTL_SECONDS = 30.0


_SYMBOL_PLAN: List[Dict[str, str]] = [
    {'loader': 'yfinance',    'code': 'AAPL.US',    'source': 'yfinance'},
    {'loader': 'akshare',     'code': '600519.SH',  'source': 'akshare'},
    {'loader': 'baostock',    'code': 'sh.600000',  'source': 'baostock'},
    {'loader': 'tencent',     'code': '600519.SH',  'source': 'tencent'},
    {'loader': 'eastmoney',   'code': '600519.SH',  'source': 'eastmoney'},
    {'loader': 'mootdx',      'code': '600519.SH',  'source': 'mootdx'},
    {'loader': 'tushare',     'code': '000001.SZ',  'source': 'tushare'},
    {'loader': 'okx',         'code': 'BTC-USDT',   'source': 'okx'},
    {'loader': 'finnhub',     'code': 'AAPL',       'source': 'finnhub'},
    {'loader': 'alphavantage','code': 'AAPL',       'source': 'alphavantage'},
    {'loader': 'fmp',         'code': 'AAPL',       'source': 'fmp'},
    {'loader': 'fred',        'code': 'DGS10',      'source': 'fred'},
    {'loader': 'ccxt',        'code': 'BTC/USDT',   'source': 'ccxt'},
]


async def _call_tool(cmd: str, name: str, arguments: Dict[str, Any], outer: float, inner: float) -> Dict[str, Any]:
    # Shared warm session pool -- no per-call server boot.
    return await _mcp.call_tool(name, arguments, command=cmd, outer=outer,
                               inner=inner, raw_limit=4000)


async def _probe_one(cmd: str, plan: Dict[str, str]) -> Dict[str, Any]:
    started = time.time()
    today = time.strftime('%Y-%m-%d')
    today_minus_7 = time.strftime('%Y-%m-%d', time.gmtime(time.time() - 7 * 86400))
    res = await _call_tool(
        cmd,
        'get_market_data',
        {
            'codes': [plan['code']],
            'start_date': today_minus_7,
            'end_date': today,
            'source': plan['source'],
            'interval': '1D',
            'max_rows': 2,
        },
        12.0,
        8.0,
    )
    elapsed_ms = int((time.time() - started) * 1000)
    if not res.get('ok'):
        return {
            'loader': plan['loader'],
            'code': plan['code'],
            'source': plan['source'],
            'ok': False,
            'latency_ms': elapsed_ms,
            'error': str(res.get('error', 'unknown error'))[:240],
        }
    raw = res.get('data', res.get('raw'))
    return {
        'loader': plan['loader'],
        'code': plan['code'],
        'source': plan['source'],
        'ok': True,
        'latency_ms': elapsed_ms,
        'rows': 1 if raw else 0,
    }


async def _probe_all(force: bool = False) -> Dict[str, Any]:
    now = time.time()
    cached_payload = _cache.get(_CACHE_NS)
    if not force and cached_payload is not None:
        return {'cached': True, **cached_payload}

    cmd = _bin.resolve_mcp_command_async()
    if not cmd:
        out = {'mcp_available': False, 'error': 'vibe-trading-mcp not found; check mcp_command and the plugin install', 'results': []}
        _cache.set(_CACHE_NS, out, ttl=_CACHE_TTL_SECONDS)
        return out

    out: Dict[str, Any] = {'mcp_available': True, 'results': []}
    sem = asyncio.Semaphore(_MAX_CONCURRENT_PROBES)

    async def _guarded(plan: Dict[str, str]):
        async with sem:
            return await _probe_one(cmd, plan)

    try:
        tasks = [asyncio.create_task(_guarded(p)) for p in _SYMBOL_PLAN]
        results = await asyncio.gather(*tasks, return_exceptions=False)
        out['results'] = results
    except Exception as e:
        out['results'] = []
        out['error'] = 'gather failed: ' + str(e)

    out['ok_count'] = sum(1 for r in out['results'] if r.get('ok'))
    out['fail_count'] = sum(1 for r in out['results'] if not r.get('ok'))

    _cache.set(_CACHE_NS, out, ttl=_CACHE_TTL_SECONDS)
    return {'cached': False, **out}


class LoaderHealth(ApiHandler):
    async def process(self, input_data: Dict[str, Any], request) -> Dict[str, Any]:
        action = str(input_data.get('action') or 'probe').strip().lower()
        if action != 'probe':
            return {'success': False, 'error': "unknown action: '" + action + "' (expected 'probe')"}
        force = bool(input_data.get('force', False))
        res = await _probe_all(force=force)
        ok = bool(res.get('mcp_available')) and (res.get('error') is None)
        return {'success': ok, 'action': action, **res}
