'''
Vibe-Trading -- trading connector proxy (read-only).

Route: POST /api/plugins/vibe_trading/connectors

All actions delegate to the MCP trading_* tools. NONE of these actions
may place a live order -- there is no order-placement MCP tool exposed
by the upstream server, and this plugin will never add one.

Actions:
    list      -> trading_connections()                         action 'list'
    select    -> trading_select_connection(connection)        action 'select'
    check     -> trading_check(connection, ...)                action 'check'
    account   -> trading_account(connection, ...)              action 'account'
    positions -> trading_positions(connection, ...)            action 'positions'
    orders    -> trading_orders(connection, account, ie)        action 'orders'
    quote     -> trading_quote(symbol, connection, ...)        action 'quote'
    history   -> trading_history(symbol, connection, ...)      action 'history'

Single-quote string literals only.
'''

from __future__ import annotations

import hashlib
import importlib.util as _ilu
import json
import os
import sys
from typing import Any, Dict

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

# NOTE: NOT `from helpers import cache` -- inside the A0 server the framework
# helpers package shadows the plugin's, and its cache API is (area, key)-shaped
# with no TTL. This plugin-root module is shadow-proof. See vibe_trading_cache.py.
_cache = _vt.load('vibe_trading_cache')
# Two-venv trap: shared canonical binary resolver (plugin root, shadow-proof).
_bin = _vt.load('vibe_trading_bin')
# Shared warm MCP session pool (plugin root, shadow-proof).
_mcp = _vt.load('vibe_trading_mcp')

# Theme B: per-action TTL for connector read-only responses.
_LIST_NS = 'connectors.list'
_LIST_TTL_SECONDS = 300.0
_ACCOUNT_NS = 'connectors.account'
_ACCOUNT_TTL_SECONDS = 60.0
_POSITIONS_NS = 'connectors.positions'
_POSITIONS_TTL_SECONDS = 30.0


async def _call_tool(cmd: str, name: str, arguments: Dict[str, Any], outer: float, inner: float) -> Dict[str, Any]:
    # Shared warm session pool -- no per-call server boot.
    return await _mcp.call_tool(name, arguments, command=cmd, outer=outer,
                               inner=inner, raw_limit=6000)


def _connection_opt(payload: Dict[str, Any]) -> str:
    conn = payload.get('connection') or ''
    return conn if isinstance(conn, str) else ''


def _populate(arguments: Dict[str, Any], payload: Dict[str, Any], keys) -> Dict[str, Any]:
    for k in keys:
        v = payload.get(k)
        if v is not None and v != '':
            arguments[k] = v
    return arguments


def _args_cache_key(ns: str, arguments: Dict[str, Any]) -> str:
    '''Unambiguous cache key for a tool argument dict.

    The old key was a joined string of `k="v"` pairs, which is injectable: a
    caller passing `connection='x"|host="y'` produced the SAME key as a caller
    passing `{'connection': 'x', 'host': 'y'}` and was served the other
    account's cached `trading_account` payload. Hash a canonical JSON encoding
    instead -- sorted keys, exact types, and an escape-free representation, so
    two different argument dicts can never share a key.
    '''
    try:
        blob = json.dumps(arguments, sort_keys=True, default=str)
    except Exception:
        blob = repr(sorted((str(k), str(v)) for k, v in arguments.items()))
    return ns + '|' + hashlib.sha256(blob.encode('utf-8')).hexdigest()[:32]


async def _dispatch(action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    cmd = _bin.resolve_mcp_command_async()
    if not cmd:
        return {'ok': False, 'error': 'vibe-trading-mcp not found; check mcp_command and the plugin install'}

    if action == 'list':
        hit = _cache.get(_LIST_NS)
        if hit is not None:
            return {'ok': True, 'data': hit, 'cached': True}
        res = await _call_tool(cmd, 'trading_connections', {}, 15.0, 10.0)
        if res.get('ok') and isinstance(res.get('data'), (list, dict)):
            _cache.set(_LIST_NS, res.get('data'), ttl=_LIST_TTL_SECONDS)
        return res

    if action == 'select':
        connection = _connection_opt(payload)
        if not connection:
            return {'ok': False, 'error': 'connection is required for select'}
        return await _call_tool(cmd, 'trading_select_connection', {'connection': connection}, 15.0, 10.0)

    if action == 'check':
        arguments: Dict[str, Any] = {}
        _populate(arguments, payload, ('connection', 'host', 'port', 'client_id', 'account'))
        if not arguments:
            return {'ok': False, 'error': 'at least one of (connection, host, port, client_id, account) is required for check'}
        return await _call_tool(cmd, 'trading_check', arguments, 15.0, 10.0)

    if action == 'account':
        arguments = {}
        _populate(arguments, payload, ('connection', 'host', 'port', 'client_id', 'account'))
        _account_key = _args_cache_key(_ACCOUNT_NS, arguments)
        hit = _cache.get(_account_key)
        if hit is not None:
            return {'ok': True, 'data': hit, 'cached': True}
        res = await _call_tool(cmd, 'trading_account', arguments, 20.0, 15.0)
        if res.get('ok') and isinstance(res.get('data'), (list, dict)):
            _cache.set(_account_key, res.get('data'), ttl=_ACCOUNT_TTL_SECONDS)
        return res

    if action == 'positions':
        arguments = {}
        _populate(arguments, payload, ('connection', 'host', 'port', 'client_id', 'account'))
        _positions_key = _args_cache_key(_POSITIONS_NS, arguments)
        hit = _cache.get(_positions_key)
        if hit is not None:
            return {'ok': True, 'data': hit, 'cached': True}
        res = await _call_tool(cmd, 'trading_positions', arguments, 20.0, 15.0)
        if res.get('ok') and isinstance(res.get('data'), (list, dict)):
            _cache.set(_positions_key, res.get('data'), ttl=_POSITIONS_TTL_SECONDS)
        return res

    if action == 'orders':
        arguments: Dict[str, Any] = {'include_executions': bool(payload.get('include_executions', False))}
        _populate(arguments, payload, ('connection', 'host', 'port', 'client_id', 'account'))
        return await _call_tool(cmd, 'trading_orders', arguments, 20.0, 15.0)

    if action == 'quote':
        symbol = str(payload.get('symbol') or '').strip()
        if not symbol:
            return {'ok': False, 'error': 'symbol is required for quote'}
        arguments: Dict[str, Any] = {'symbol': symbol}
        _populate(arguments, payload, ('connection', 'host', 'port', 'client_id', 'account', 'exchange', 'currency', 'sec_type'))
        return await _call_tool(cmd, 'trading_quote', arguments, 20.0, 15.0)

    if action == 'history':
        symbol = str(payload.get('symbol') or '').strip()
        if not symbol:
            return {'ok': False, 'error': 'symbol is required for history'}
        arguments: Dict[str, Any] = {'symbol': symbol}
        _populate(arguments, payload, ('connection', 'host', 'port', 'client_id', 'account', 'exchange', 'currency', 'sec_type', 'duration', 'bar_size', 'what_to_show', 'use_rth'))
        return await _call_tool(cmd, 'trading_history', arguments, 30.0, 25.0)

    return {'ok': False, 'error': 'unknown connector action: ' + repr(action)}


class Connectors(ApiHandler):
    async def process(self, input_data: Dict[str, Any], request) -> Dict[str, Any]:
        action = str(input_data.get('action') or '').strip().lower()
        if not action:
            return {
                'success': False,
                'error': "missing 'action' (one of: list, select, check, account, positions, orders, quote, history)",
            }

        res = await _dispatch(action, input_data)
        ok = bool(res.get('ok'))
        return {'success': ok, 'action': action, **res}
