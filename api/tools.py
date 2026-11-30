"""
Vibe-Trading — list live MCP tools exposed by the Vibe-Trading server.

Route: POST /api/plugins/vibe_trading/tools

Returns the list of MCP tool names currently advertised by `vibe-trading-mcp`.
Caches the result for a few seconds so rapid page refreshes don't spawn a
new stdio MCP client per call. Failure is non-fatal — returns an empty list
with an error message so the UI can show "MCP not running".
"""

from __future__ import annotations

import asyncio
import importlib.util as _ilu
import os
import sys
from typing import Any, Dict, Optional

from helpers.api import ApiHandler  # type: ignore


PLUGIN_NAME = "vibe_trading"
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
# This module is the shared 15s-cached probe every other handler reuses, so it
# MUST resolve the same absolute binary hooks.install() registered.
_bin = _vt.load('vibe_trading_bin')
# Shared warm MCP session pool (plugin root, shadow-proof). Spawns the server
# once and reuses it, so a 15s cache miss no longer costs a 25s cold boot.
_mcp = _vt.load('vibe_trading_mcp')
# Shared TTL cache (plugin root, shadow-proof).
#
# The probe result lives HERE, not in this module's globals. A0 loads each
# handler under a bare basename without registering it in sys.modules, so the
# router's copy of this file and the loader's copy are two objects -- and
# measured, `router._CACHE is loader._CACHE` was False. Every module-level
# cache was therefore instantiated twice, and a `/stats` call (which reaches
# `_get_tools` through the loader) could not see the entry a `/tools` call
# had just populated: invariant 7 ("a page load triggers at most one stdio
# boot") was silently false across the two endpoints. `vibe_trading_cache` is
# shared by both instances because both reach it through the loader, which is
# exactly what the plugin's module layout is for.
_cache = _vt.load('vibe_trading_cache')

_CACHE_NS = 'tools.list'
_CACHE_TTL_SECONDS = 15.0
# Serialise the probe so two parallel page loads share ONE cold boot instead of
# racing two.
#
# This MUST be an asyncio.Lock. It is held ACROSS an `await` (the probe), and a
# threading.Lock there is a P1: the Settings page fires /stats and /tools
# concurrently (webui/config.html uses Promise.all), the second caller skips
# the cache reads on `force=True` but still enters the lock, and
# threading.Lock.acquire() on the single loop thread blocks EVERYTHING --
# chats, websockets, heartbeats -- while the only holder cannot resume,
# because resuming it needs the very loop that is blocked. Reproduced: the
# loop stalls permanently and the process needs a kill.
#
# An asyncio.Lock suspends the waiter instead of blocking the thread, which is
# exactly the semantics needed when the critical section contains an await.
# It is safe to construct lazily because Python 3.10+ binds it to the running
# loop on first use, not at construction.
_CACHE_LOCK: Optional[asyncio.Lock] = None


def _cache_lock() -> asyncio.Lock:
    global _CACHE_LOCK
    if _CACHE_LOCK is None:
        _CACHE_LOCK = asyncio.Lock()
    return _CACHE_LOCK


async def _probe_tools() -> Dict[str, Any]:
    cmd = _bin.resolve_mcp_command_async()
    if not cmd:
        return {"tools": [], "error": "vibe-trading-mcp not found (checked the pinned "
                                      "mcp_command, usr/settings.json, PATH and the "
                                      "well-known venv bin dirs). Run: "
                                      "pip install -U vibe-trading-ai"}
    res = await _mcp.list_tools(command=cmd, inner=15.0, outer=45.0)
    if not res.get("ok"):
        return {"tools": [], "error": str(res.get("error") or "probe failed")[:300]}
    return {"tools": res.get("tools") or [], "error": None}


async def _get_tools(force: bool = False) -> Dict[str, Any]:
    if not force:
        hit = _cache.get(_CACHE_NS)
        if isinstance(hit, dict):
            return {"tools": hit.get("tools", []), "error": hit.get("error"),
                    "cached": True}
    # Lock so the WebUI pages that call /stats and /tools in parallel share a
    # single stdio probe instead of racing two cold server boots. Re-check
    # inside: another coroutine may have populated the shared cache while we
    # waited. The lock is an asyncio.Lock because the critical section awaits.
    async with _cache_lock():
        if not force:
            hit = _cache.get(_CACHE_NS)
            if isinstance(hit, dict):
                return {"tools": hit.get("tools", []), "error": hit.get("error"),
                        "cached": True}
        res = await _probe_tools()
        payload = {"tools": res.get("tools", []), "error": res.get("error")}
        # Store a fresh dict and let the shared cache stamp it AT THIS MOMENT.
        # Capturing the timestamp before awaiting the 8-25s server start was
        # invariant 25's original bug: with a 15s TTL every entry was already
        # expired on write and the cache could never hit.
        _cache.set(_CACHE_NS, payload, ttl=_CACHE_TTL_SECONDS)
        return {"tools": payload["tools"], "error": payload["error"],
                "cached": False}


class Tools(ApiHandler):
    async def process(self, input_data: Dict[str, Any], request) -> Dict[str, Any]:
        force = bool(input_data.get("force", False))
        result = await _get_tools(force=force)
        return {
            "success": result.get("error") is None,
            "tools": result.get("tools", []),
            "count": len(result.get("tools", [])),
            "error": result.get("error"),
            "cached": result.get("cached", False),
        }
