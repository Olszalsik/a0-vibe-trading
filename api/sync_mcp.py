"""
Vibe-Trading — sync plugin config into Agent Zero's MCP settings.

Route: POST /api/plugins/vibe_trading/sync_mcp

Body: optional overrides dict (e.g. {"tushare_token": "...", "risk_tier": "paper"}).
       Any field in the body overrides the corresponding value in
       usr/plugins/vibe_trading/config.json for this sync, then we re-run
       hooks.install() to register/refresh the MCP server entry.

This is the endpoint the WebUI's "Save" button calls.
"""

from __future__ import annotations

import asyncio
import importlib.util as _ilu
import json
import os
import sys
import threading
from typing import Any, Dict

from helpers.api import ApiHandler  # type: ignore


PLUGIN_NAME = "vibe_trading"
# --- plugin-internal modules, resolved by ABSOLUTE PATH (AGENTS.md invariant 26)
# The plugin root is deliberately NOT added to sys.path; see vibe_trading_loader.py.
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

# Resolved through the shared resolver, NOT the hardcoded
# `/a0/usr/plugins/vibe_trading/config.json` this used to build. Off-container
# the writer and every reader pointed at different files, so a Settings save
# was silently discarded.
USER_CONFIG_PATH = _bin.user_config_path()

# Serialises the read-modify-write cycle across concurrent saves.
_config_lock = threading.Lock()

# Only these keys may be written by a request body. Anything else is a
# programming error or an injection attempt and is reported, not persisted.
ALLOWED_OVERRIDE_KEYS = (
    "mcp_enabled",
    "mcp_command",
    "mcp_args",
    "llm_provider",
    "llm_model",
    "temperature",
    "timeout_seconds",
    "tushare_token",
    "finnhub_api_key",
    "alphavantage_api_key",
    "tiingo_api_key",
    "fmp_api_key",
    "fred_api_key",
    "iwencai_key",
    "qveris_api_key",
    "qveris_base_url",
    "gildata_token",
    "gildata_base_url",
    "market_data_order_json",
    "data_cache",
    "risk_tier",
    "max_drawdown_pct",
    "require_explicit_confirmation",
    "trade_journal_path",
    "auto_load_uploads",
)


def _read_user_config(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            current = json.load(f) or {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return current if isinstance(current, dict) else {}


def _write_user_config_atomic(path: str, payload: Dict[str, Any]) -> None:
    """tmp + os.replace, so a crash mid-write cannot truncate the real file.

    Same pattern as hooks._set_settings_delta(). os.replace is atomic on both
    POSIX and Windows, so a reader sees either the old file or the new one.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _persist_overrides(overrides: Dict[str, Any]) -> None:
    """Merge the whitelisted overrides into config.json under the lock.

    Read-modify-write is serialised by `_config_lock` so two concurrent
    Settings saves cannot lose each other's keys, and the write is atomic
    (tmp + os.replace) so a crash cannot truncate the file and lose the
    load-bearing mcp_command pin.
    """
    with _config_lock:
        current = _read_user_config(USER_CONFIG_PATH)
        current.update({k: v for k, v in overrides.items() if v is not None})
        _write_user_config_atomic(USER_CONFIG_PATH, current)
        # The config is an input to the resolver memo (mcp_command is the
        # load-bearing pin). The memo keys on config.json's (mtime_ns, size),
        # so this is belt-and-braces for a same-second rewrite -- but a
        # Settings save that appears to do nothing is a bug report waiting to
        # happen, so make the invalidation explicit and unconditional.
        _bin.invalidate_caches()


class SyncMcp(ApiHandler):
    async def process(self, input_data: Dict[str, Any], request) -> Dict[str, Any]:
        _hooks = _vt.load('hooks')  # absolute path; see vibe_trading_loader.py

        overrides = input_data.get("overrides") or {}
        if not isinstance(overrides, dict):
            return {"success": False, "error": "overrides must be a dict"}

        rejected = sorted(
            k for k in overrides
            if k not in ALLOWED_OVERRIDE_KEYS
        )
        if rejected:
            return {
                "success": False,
                "error": "unsupported override key(s): " + ", ".join(rejected),
                "allowed": list(ALLOWED_OVERRIDE_KEYS),
            }

        if overrides:
            # Persist overrides to usr/plugins/vibe_trading/config.json so
            # they survive across reloads.
            #
            # Off the event loop: this does makedirs + a full read/merge/fsync
            # write of config.json against the 9p mount. config.json carries
            # the load-bearing mcp_command pin, so a stalled write must not
            # also stall every open chat. See AGENTS.md invariant 23.
            try:
                await asyncio.to_thread(_persist_overrides, overrides)
            except Exception as e:  # pragma: no cover
                return {"success": False, "error": f"failed to persist config: {e}"}

        result = _hooks.sync_now()
        snap = _hooks.get_status()
        return {"success": bool(result.get("ok")), "hooks_result": result, "status": snap}
