'''
Vibe-Trading -- finance knowledge-skill browser.

Route: POST /api/plugins/vibe_trading/skills

Two actions:
  - list   -> proxies MCP list_skills, grouped by category, with a per-skill
              preview title (single-line summary of the description).
              Cached for 5 minutes.
  - load   -> proxies MCP load_skill for one skill name and returns its full
              SKILL.md body as markdown text. Cached 30s. force=true skips.

The page (skills.html) uses this for the searchable skill browser.

Single-quote string literals only (plugin-wide constraint).
'''

from __future__ import annotations

import hashlib
import importlib.util as _ilu
import os
import sys
import time
from typing import Any, Dict, List, Optional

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

# Two-venv trap: shared canonical binary resolver (plugin root, shadow-proof).
# Resolves the SAME absolute binary hooks.install() registers, instead of a
# bare PATH lookup that picks the app venv. See vibe_trading_bin.py.
_bin = _vt.load('vibe_trading_bin')
# Shared warm MCP session pool (plugin root, shadow-proof).
_mcp = _vt.load('vibe_trading_mcp')


_LIST_TTL = 300.0
_LOAD_TTL = 30.0
_INNER_TIMEOUT = 15.0
_INIT_TIMEOUT = _bin.MCP_INIT_TIMEOUT_S
_OUTER_TIMEOUT = _bin.call_budget(25.0, _INNER_TIMEOUT)


_CATEGORY_KEYWORDS = [
    ('options', ['option', 'put', 'call', 'greeks', 'volatility', 'iv']),
    ('factor', ['factor', 'alpha', 'quant', 'ic ', 'ir ']),
    ('macro', ['macro', 'fed', 'treasury', 'cpi', 'gdp', 'rate']),
    ('technical', ['candle', 'elliott', 'ichimoku', 'smc', 'fibonacci', 'harmonic', 'pattern']),
    ('risk', ['risk', 'drawdown', 'var', 'cvar', 'sharpe']),
    ('crypto', ['crypto', 'bitcoin', 'btc', 'eth', 'okx']),
    ('journal', ['journal', 'trade diary', 'behaviour', 'behavior']),
    ('research', ['report', 'research', 'analyst', 'swarm', 'sec', 'filing']),
    ('screening', ['screen', 'filter', 'rank', 'scan']),
    ('execution', ['order', 'execution', 'broker', 'connect']),
    ('ml', ['ml', 'model', 'lstm', 'transformer', 'neural']),
]


def _categorize(name: str, description: str) -> str:
    blob = (name + ' ' + (description or '')).lower()
    for cat, kws in _CATEGORY_KEYWORDS:
        for kw in kws:
            if kw in blob:
                return cat
    return 'general'


def _mcp_cmd() -> Optional[str]:
    # Two-venv trap: honour the pinned absolute command, not bare PATH.
    return _bin.resolve_mcp_command()


async def _call_tool(cmd: str, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    # Shared warm session pool -- no per-call server boot.
    return await _mcp.call_tool(name, arguments, command=cmd,
                               outer=_OUTER_TIMEOUT, inner=_INNER_TIMEOUT,
                               raw_limit=6000)


async def _list_skills() -> Dict[str, Any]:
    cmd = _mcp_cmd()
    if not cmd:
        return {'ok': False, 'error': 'vibe-trading-mcp not found; check mcp_command and the plugin install'}

    res = await _call_tool(cmd, 'list_skills', {})
    if not res.get('ok'):
        return res

    payload = res.get('data', res.get('raw', ''))
    rows: List[Dict[str, Any]] = []

    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                nm = str(item.get('name') or item.get('id') or '').strip()
                desc = str(item.get('description') or '').strip()
                if nm:
                    rows.append({
                        'name': nm,
                        'description': desc,
                        'category': _categorize(nm, desc),
                    })
            elif isinstance(item, str):
                rows.append({
                    'name': item.strip(),
                    'description': '',
                    'category': 'general',
                })
    elif isinstance(payload, dict):
        inner = payload.get('skills') or payload.get('data') or payload.get('items')
        if isinstance(inner, list):
            for item in inner:
                if isinstance(item, dict):
                    nm = str(item.get('name') or item.get('id') or '').strip()
                    desc = str(item.get('description') or '').strip()
                    if nm:
                        rows.append({
                            'name': nm,
                            'description': desc,
                            'category': _categorize(nm, desc),
                        })

    if not rows and isinstance(payload, str):
        text = payload
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if ':' in line:
                left, _, right = line.partition(':')
                nm = left.strip().lstrip('-').strip()
                desc = right.strip()
                if nm and ' ' not in nm and '.' not in nm[:1]:
                    rows.append({
                        'name': nm,
                        'description': desc,
                        'category': _categorize(nm, desc),
                    })

    rows.sort(key=lambda r: (r['category'], r['name']))
    by_cat: Dict[str, int] = {}
    for r in rows:
        by_cat[r['category']] = by_cat.get(r['category'], 0) + 1
    return {
        'ok': True,
        'fetched_at': int(time.time()),
        'total': len(rows),
        'categories': by_cat,
        'skills': rows,
    }


async def _load_skill(skill_name: str) -> Dict[str, Any]:
    cmd = _mcp_cmd()
    if not cmd:
        return {'ok': False, 'error': 'vibe-trading-mcp not found; check mcp_command and the plugin install'}
    res = await _call_tool(cmd, 'load_skill', {'name': skill_name})
    if not res.get('ok'):
        return res
    data = res.get('data', res.get('raw', ''))
    body: str = ''
    if isinstance(data, dict):
        body = str(data.get('body') or data.get('text') or data.get('content') or '')
    elif isinstance(data, str):
        body = data
    if not body and res.get('raw'):
        body = str(res.get('raw', ''))
    return {
        'ok': True,
        'name': skill_name,
        'body': body[:60000],
    }


class Skills(ApiHandler):
    async def process(self, payload: Dict[str, Any], request: Any = None) -> Dict[str, Any]:
        # NOTE: NOT `from helpers import cache` -- inside the A0 server the framework
        # helpers package shadows the plugin's, and its cache API is (area, key)-shaped
        # with no TTL. This plugin-root module is shadow-proof. See vibe_trading_cache.py.
        _cache = _vt.load('vibe_trading_cache')  # absolute path; see vibe_trading_loader.py

        action = (payload or {}).get('action') or 'list'
        force = bool((payload or {}).get('force'))

        if action == 'list':
            cache_key = 'skills.list'
            if not force:
                hit = _cache.get(cache_key)
                if hit is not None:
                    return {
                        'ok': True,
                        'action': 'list',
                        'cached': True,
                        'data': hit,
                    }
            rows = await _list_skills()
            if rows.get('ok'):
                _cache.set(cache_key, rows, ttl=_LIST_TTL)
            return {
                'ok': bool(rows.get('ok')),
                'action': 'list',
                'cached': False,
                'data': rows,
            }

        if action == 'load':
            skill_name = (payload or {}).get('name') or ''
            if not isinstance(skill_name, str):
                return {'ok': False, 'error': 'name must be a string for action=load'}
            skill_name = skill_name.strip()
            if not skill_name:
                return {'ok': False, 'error': 'name is required for action=load'}
            # The name is user input AND it becomes a cache key, so bound it.
            # Without a length cap and a control-character check, an arbitrary
            # caller could grow the in-process cache without limit and poison
            # cache keys with newlines.
            if len(skill_name) > 128:
                return {'ok': False, 'error': 'name is too long (max 128 characters)'}
            if any(ch in skill_name for ch in '\r\n\t\x00') or any(ord(ch) < 32 for ch in skill_name):
                return {'ok': False, 'error': 'name contains control characters'}
            # Hash rather than concatenate: a fixed-width key cannot be used to
            # collide with another namespace, and the name never has to be
            # escaped into the key space.
            cache_key = 'skills.load.' + hashlib.sha256(
                skill_name.encode('utf-8')).hexdigest()[:32]
            if not force:
                hit = _cache.get(cache_key)
                if hit is not None:
                    return {
                        'ok': True,
                        'action': 'load',
                        'cached': True,
                        'name': skill_name,
                        'data': hit,
                    }
            body = await _load_skill(skill_name)
            if body.get('ok'):
                _cache.set(cache_key, body, ttl=_LOAD_TTL)
            return {
                'ok': bool(body.get('ok')),
                'action': 'load',
                'cached': False,
                'data': body,
            }

        return {
            'ok': False,
            'error': 'unknown action: ' + str(action),
            'supported': ['list', 'load'],
        }
