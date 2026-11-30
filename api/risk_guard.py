'''
Vibe-Trading -- live-trade risk guard (Phase 6).

Route: POST /api/plugins/vibe_trading/risk_guard

This handler is OPT-IN and GATED. The plugin default `risk_tier` is
`research`, which keeps every code path read-only. This handler surfaces:

  - the current `risk_tier` from plugin config (or environment override)
  - whether the confirmation gate is required
  - which broker connectors are reachable (read-only via MCP)
  - a dry-run of what would change if the user moved from `research` to
    `paper` or `live`
  - a banner message for the dashboard explaining the current gate

This handler NEVER places an order. It only surfaces state.

Actions:
    state         -> risk snapshot + banner           action \'state\'
    connectors    -> trading_connections()            action \'connectors\'
    check_broker  -> trading_check(connection)        action \'check_broker\'
    simulate      -> dry-run promotion path           action \'simulate\'

Single-quote string literals only.
'''

from __future__ import annotations

import asyncio
import hashlib
import importlib.util as _ilu
import json
import os
import sys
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
# Also the canonical EFFECTIVE-CONFIG merge used by _read_plugin_config().
_bin = _vt.load('vibe_trading_bin')
# Shared warm MCP session pool (plugin root, shadow-proof).
_mcp = _vt.load('vibe_trading_mcp')

# NOTE: NOT `from helpers import cache` -- inside the A0 server the framework
# helpers package shadows the plugin's, and its cache API is (area, key)-shaped
# with no TTL. This plugin-root module is shadow-proof. See vibe_trading_cache.py.
_cache = _vt.load('vibe_trading_cache')

# Theme B (Phase 6): TTL-cached read-only responses.
_STATE_NS = 'risk_guard.state'
_STATE_TTL_SECONDS = 60.0
_CONNECTORS_NS = 'risk_guard.connectors'
_CONNECTORS_TTL_SECONDS = 300.0
_CHECK_NS = 'risk_guard.check'
_CHECK_TTL_SECONDS = 60.0


VALID_TIERS = ['research', 'paper', 'live']
TIER_DESCRIPTIONS = {
    'research': 'Read-only research. All trading_* tools return data; no order placement possible.',
    # The upstream MCP server exposes ZERO order-placement tools (verified
    # through 0.1.15). The old text promised simulated and real order
    # execution that cannot happen, which is exactly the kind of claim that
    # makes a user believe they are protected by a tier that does nothing.
    # The tier is a soft policy surfaced in the agent persona, not an
    # enforcement layer (AGENTS.md invariant 12).
    'paper': 'Paper-trading POLICY label only. The installed MCP server exposes no order-placement tool, so this tier does not execute anything; it only changes the guidance the agent profile is given.',
    'live': 'Live-trading POLICY label only. No order-placement tool exists on this MCP surface, so no real order can be sent. Treat this as advisory until an enforcement layer exists.',
}
TIER_BANNER_COLORS = {
    'research': '#2e7d32',
    'paper':    '#f57c00',
    'live':     '#c62828',
}


def _read_plugin_config() -> Dict[str, Any]:
    # Two-venv-era local loader: read config.json if present, else defaults.
    # NOTE: the effective merged config (default_config.yaml overlaid by
    # config.json, same precedence as hooks._merge_configs) is now available
    # from the shared resolver -- prefer it so the risk tier this handler
    # enforces can never diverge from the tier the boot hook registered.
    cfg = _bin.effective_config()
    if cfg:
        return cfg
    cfg_path = os.path.join(PLUGIN_ROOT, 'config.json')
    if not os.path.exists(cfg_path):
        cfg_path = os.path.join(PLUGIN_ROOT, 'default_config.yaml')
    try:
        import yaml
        with open(cfg_path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _registered_env_value(name: str) -> str:
    '''Value of `name` in the env block hooks.install() registered.

    hooks._build_mcp_entry writes VIBE_TRADING_* into the SPAWNED MCP
    SERVER's environment, not into the Agent Zero process environment. Reading
    os.environ here therefore never saw it, and the branch was dead code that
    reported the gate as "always the config default". Read the registered
    entry instead -- that is literally what the running server was started
    with. Falls back to os.environ, because an operator CAN still export the
    var into the app process.
    '''
    try:
        entry = _bin.registered_mcp_entry() or {}
    except Exception:
        entry = {}
    env = entry.get('env')
    if isinstance(env, dict):
        val = env.get(name)
        if val is not None and str(val).strip():
            return str(val).strip()
    return os.environ.get(name, '').strip()


def _resolve_risk_tier() -> str:
    env_tier = _registered_env_value('VIBE_TRADING_RISK_TIER').strip().lower()
    if env_tier in VALID_TIERS:
        return env_tier
    cfg = _read_plugin_config()
    cfg_tier = str(cfg.get('risk_tier', 'research')).strip().lower()
    return cfg_tier if cfg_tier in VALID_TIERS else 'research'


def _resolve_require_confirmation() -> bool:
    env_val = _registered_env_value('VIBE_TRADING_REQUIRE_CONFIRMATION').lower()
    if env_val in ('0', 'false', 'no', 'off'):
        return False
    if env_val in ('1', 'true', 'yes', 'on'):
        return True
    cfg = _read_plugin_config()
    val = cfg.get('require_explicit_confirmation', True)
    return bool(val) if isinstance(val, bool) else True


def _build_state_payload(tier: str, require_confirm: bool, connectors_cached: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        'ok': True,
        'risk_tier': tier,
        'risk_tier_description': TIER_DESCRIPTIONS.get(tier, 'unknown'),
        'require_explicit_confirmation': require_confirm,
        'banner_color': TIER_BANNER_COLORS.get(tier, '#666'),
        'valid_tiers': list(VALID_TIERS),
        'is_research_default': (tier == 'research'),
        # The installed MCP server exposes ZERO order-placement tools
        # (probe-verified through 0.1.15). These two fields used to be
        # `tier in ('paper','live')` and `tier == 'live'`, so a user who set
        # the tier was shown "order placement: enabled" and "live orders:
        # enabled" for capability that does not exist. That is the most
        # dangerous possible misreport on a risk page: it reads as "the system
        # will trade for you, here is the toggle".
        #
        # `order_placement_enabled` is therefore the conjunction of the tier
        # LABEL and the absence of any enforcing tool, and is always False
        # today. `*_by_tier` keeps the old computation so the UI can still show
        # which policy is selected without conflating it with capability.
        'order_placement_enabled': False,
        'live_order_enabled': False,
        'order_placement_enabled_by_tier': (tier in ('paper', 'live')),
        'live_order_enabled_by_tier': (tier == 'live'),
        'tier_is_advisory': True,
        'order_placement_tools_exposed': [],
        'tier_caveat': (
            'The installed vibe-trading-mcp exposes no order-placement tool '
            '(probe-verified through 0.1.15). The risk tier is an advisory '
            'label on the agent profile, not an enforcement layer: setting it '
            'to paper or live does not enable trading.'
        ),
        'plugin_root': PLUGIN_ROOT,
        'config_resolved_from': (
            'env:VIBE_TRADING_RISK_TIER' if _registered_env_value('VIBE_TRADING_RISK_TIER') else 'plugin_config'
        ),
    }
    if connectors_cached is not None:
        payload['connectors'] = connectors_cached
    return payload


async def _call_tool(cmd: str, name: str, arguments: Dict[str, Any], outer: float, inner: float) -> Dict[str, Any]:
    # Shared warm session pool -- no per-call server boot. The pool truncates
    # the text it returns, so a huge risk report can neither blow out the cache
    # entry nor the HTTP response.
    res = await _mcp.call_tool(name, arguments, command=cmd, outer=outer,
                               inner=inner, raw_limit=6000)
    # Upstream error text is unbounded: it reached the HTTP response verbatim
    # here, so a broker returning a megabyte of diagnostics produced a
    # megabyte response. Cap it at the same 300 chars the other handlers use.
    if not res.get('ok') and res.get('error') is not None:
        res['error'] = str(res.get('error'))[:300]
    return res


class RiskGuardHandler(ApiHandler):
    async def process(self, input: Dict[str, Any], request: Dict[str, Any]) -> Dict[str, Any]:
        action = str(input.get('action', 'state')).strip().lower()
        if action == 'state':
            return await self._state()
        if action == 'connectors':
            return await self._connectors()
        if action == 'check_broker':
            return await self._check_broker(input)
        if action == 'simulate':
            return await self._simulate(input)
        if action == 'governance':
            return await asyncio.to_thread(self._governance, input)
        return {'ok': False, 'error': 'unknown action: ' + action}

    async def _state(self) -> Dict[str, Any]:
        cached = _cache.get(_STATE_NS)
        if cached is not None and isinstance(cached, dict):
            return {**cached, 'cached': True}
        tier = _resolve_risk_tier()
        require_confirm = _resolve_require_confirmation()
        connectors_cached = _cache.get(_CONNECTORS_NS)
        payload = _build_state_payload(tier, require_confirm, connectors_cached if isinstance(connectors_cached, dict) else None)
        _cache.set(_STATE_NS, payload, ttl_seconds=_STATE_TTL_SECONDS)
        return {**payload, 'cached': False}

    async def _connectors(self) -> Dict[str, Any]:
        cached = _cache.get(_CONNECTORS_NS)
        if cached is not None and isinstance(cached, dict):
            return {'ok': True, 'connectors': cached, 'cached': True}
        cmd = _bin.resolve_mcp_command_async()
        if not cmd:
            return {'ok': False, 'error': 'vibe-trading-mcp not found; check mcp_command and package installation'}
        res = await _call_tool(cmd, 'trading_connections', {}, outer=15.0, inner=12.0)
        if not res.get('ok'):
            return {'ok': False, 'error': res.get('error', 'mcp failure')}
        data = res.get('data') or {}
        _cache.set(_CONNECTORS_NS, data, ttl_seconds=_CONNECTORS_TTL_SECONDS)
        return {'ok': True, 'connectors': data, 'cached': False}

    async def _check_broker(self, input: Dict[str, Any]) -> Dict[str, Any]:
        connection = str(input.get('connection', '')).strip()
        if not connection:
            return {'ok': False, 'error': 'connection (broker id) is required'}
        # Hash it: `connection` is a raw user string, and a `_CHECK_NS + '|' +
        # connection` key is unbounded in cardinality and collidable (the same
        # class fixed in connectors.py and skills.py).
        cache_key = _CHECK_NS + '|' + hashlib.sha256(
            connection.encode('utf-8')).hexdigest()[:32]
        cached = _cache.get(cache_key)
        if cached is not None and isinstance(cached, dict):
            return {'ok': True, 'result': cached, 'cached': True}
        cmd = _bin.resolve_mcp_command_async()
        if not cmd:
            return {'ok': False, 'error': 'vibe-trading-mcp not found; check mcp_command and package installation'}
        res = await _call_tool(cmd, 'trading_check', {'connection': connection}, outer=15.0, inner=12.0)
        if not res.get('ok'):
            return {'ok': False, 'error': res.get('error', 'mcp failure')}
        data = res.get('data') or res.get('raw') or {}
        _cache.set(cache_key, data, ttl_seconds=_CHECK_TTL_SECONDS)
        return {'ok': True, 'result': data, 'cached': False}

    async def _simulate(self, input: Dict[str, Any]) -> Dict[str, Any]:
        target = str(input.get('target_tier', '')).strip().lower()
        if target not in VALID_TIERS:
            return {'ok': False, 'error': 'target_tier must be one of ' + str(VALID_TIERS)}
        current = _resolve_risk_tier()
        require_confirm = _resolve_require_confirmation()
        actions_to_take: List[str] = []
        if target == current:
            actions_to_take.append('No-op: already at ' + target)
        else:
            actions_to_take.append('Set plugin config risk_tier: ' + current + ' -> ' + target)
            if target in ('paper', 'live') and current == 'research':
                actions_to_take.append('Enable connector profiles (run trading_select_connection + trading_check)')
            if target == 'live':
                actions_to_take.append('Verify require_explicit_confirmation is true (advisory gate: it shapes the agent persona, it does not intercept orders)')
            actions_to_take.append('Restart Agent Zero so hooks.py re-registers the MCP server with new risk_tier')
        return {
            'ok': True,
            'current_tier': current,
            'target_tier': target,
            'require_explicit_confirmation': require_confirm,
            'would_change': (target != current),
            'actions': actions_to_take,
            'note': 'DRY RUN -- nothing was changed. Apply via plugin.yaml / env / Settings UI to actually promote.',
            'tier_is_advisory': True,
            'tier_caveat': 'The installed MCP server exposes no order-placement tool. Changing the tier changes the guidance in the agent profile and the risk badge in the WebUI; it cannot enable trading that does not exist.',
        }

    def _governance(self, input: Dict[str, Any]) -> Dict[str, Any]:
        '''v0.2.0: surface the upstream governance state (kill-switch latch,
        hash-chained audit ledger) if the user runs the upstream vibe-trading
        backend locally. Read-only best-effort: we SCAN ~/.vibe-trading for
        governance-named state files and return their parsed contents (trunc-
        ated). Nothing here fabricates state -- if the upstream is used purely
        via MCP stdio (no local artifacts), we say so plainly instead.

        Hard size bound: at most 6 files, at most 24 KiB each.'''
        home = os.path.expanduser('~')
        vt_dir = os.path.join(home, '.vibe-trading')
        out: Dict[str, Any] = {'ok': True, 'vibe_trading_dir': vt_dir, 'dir_exists': os.path.isdir(vt_dir)}
        if not out['dir_exists']:
            out['note'] = ('No ~/.vibe-trading directory found -- the upstream backend ('
                           'governance ledger / kill switch) has never run here. '
                           'MCP-only usage keeps every path read-only regardless.')
            return out

        candidates: List[str] = []
        for name in sorted(os.listdir(vt_dir)):
            low = name.lower()
            if not low.endswith(('.json', '.jsonl')):
                continue
            if any(marker in low for marker in ('governance', 'killswitch', 'kill_switch', 'audit', 'ledger', 'mandate', 'live_gate')):
                candidates.append(name)
        out['found'] = []
        for name in candidates[:6]:
            path = os.path.join(vt_dir, name)
            try:
                with open(path, 'r', encoding='utf-8', errors='replace') as f:
                    body = f.read(24576)
                entry: Dict[str, Any] = {'file': name, 'size': os.path.getsize(path)}
                try:
                    entry['parsed'] = json.loads(body)
                except Exception:
                    entry['text'] = body
                # JSONL: show the last few entries (most recent) instead of
                # one truncated blob.
                if name.lower().endswith('.jsonl') and 'parsed' not in entry:
                    lines = [ln for ln in body.splitlines() if ln.strip()]
                    parsed_lines: List[Any] = []
                    for ln in lines[-6:]:
                        try:
                            parsed_lines.append(json.loads(ln))
                        except Exception:
                            parsed_lines.append(ln)
                    entry['last_entries'] = parsed_lines
                    entry['total_lines'] = len(lines)
                    entry.pop('text', None)
                out['found'].append(entry)
            except Exception as e:
                out['found'].append({'file': name, 'error': str(e)[:200]})
        out['note'] = ('Read-only scan of ~/.vibe-trading governance artifacts. '
                       'The plugin cannot cancel or reset the kill switch -- use the upstream CLI.')
        return out
