"""
Vibe-Trading plugin - welcome-screen discovery banner (v2.2 format).

Appends a dismissible feature card to the welcome screen so the user learns
about the plugin on their first session after enabling it. Modeled on the
ui_loader_optimizer and caveman discovery banners.

Extension point: banners (v2.2)
Reference: /a0/usr/plugins/caveman/extensions/python/banners/_10_caveman_discovery.py

The card only appears when:
  - the plugin is enabled in the Plugins UI (caveman pattern), AND
  - the vibe-trading-ai Python package is importable, AND
  - the vibe-trading-mcp console script resolves, AND
  - a live stdio probe of that server succeeded recently.

That way the card is never shown for a broken / unconfigured install.

RENDER PATH IS NON-BLOCKING (audit finding 10). `execute()` is a sync hook on
the welcome-screen critical path. It used to spin a thread and wait up to 6s on
a 3s probe that cannot possibly win the 8-25s cold start right after a restart,
so every first render stalled for seconds and the card still did not appear.
Now `execute()` only READS an in-process memo (a dict lookup); when the memo is
stale it kicks a background prober and returns immediately. The card shows up
on a later render once the probe has actually succeeded.
"""

from __future__ import annotations

import asyncio
import importlib.util as _ilu
import os
import sys
import threading
import time

from helpers import plugins as plugins_helper  # type: ignore


PLUGIN_NAME = "vibe_trading"
CARD_ID = "vibe_trading_discovery_v1"

# Two-venv trap: the welcome banner runs INSIDE the A0 app process, whose PATH
# is /opt/venv-a0/bin only. config.json pins the registered server to
# /opt/venv/bin, so a bare shutil.which here would probe a different binary
# than the agent actually uses -- and the banner would advertise a tool count
# the live server does not have.
#
# The plugin root is deliberately NOT added to sys.path: a second runtime
# plugin that ships a colliding top-level module would win by insertion order,
# and re-adding the root here is what used to resurrect the double-instance
# bug (a second api/tools.py with its own cache). Load by absolute path
# instead. See vibe_trading_loader.py.
_PLUGIN_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
_vt = sys.modules.get('vibe_trading_loader')
if _vt is None:
    _spec = _ilu.spec_from_file_location(
        'vibe_trading_loader', os.path.join(_PLUGIN_ROOT, 'vibe_trading_loader.py'))
    _vt = _ilu.module_from_spec(_spec)
    sys.modules['vibe_trading_loader'] = _vt
    _spec.loader.exec_module(_vt)
_bin = _vt.load('vibe_trading_bin')
# Shared warm MCP session pool. The banner must NOT build its own
# stdio_client: it would pay a full 8-25s cold boot for a cosmetic card, and
# AGENTS.md invariant 22 forbids it outside the pool.
_mcp = _vt.load('vibe_trading_mcp')

# How long a successful/failed probe result stays good for. Long enough that
# the banner boots the server at most once per window, short enough that a
# plugin the user fixed shows up again without a restart.
_PROBE_TTL_S = 900.0
_probe_memo: dict = {"at": 0.0, "live": False, "checked": False}
_probe_lock = threading.Lock()
_prober_started = False


def _config_says_enabled() -> bool:
    """Read the plugin's OWN effective config (defaults + config.json merged).

    `plugins_helper.get_plugin_config(name)` returns only the user overrides --
    it does NOT merge default_config.yaml. The banner therefore read
    `enabled` / `mcp_enabled` from a config that never had those keys unless
    config.json happened to carry them, and silently hid the card on a
    perfectly healthy install. `_bin.effective_config()` is the canonical merge
    (the same one hooks.install() uses), so the banner now sees exactly what
    the boot hook saw.

    Truthiness matches hooks._is_truthy(): a config of `mcp_enabled: 1` or
    `"yes"` registers the server, so it must also show the card. Using `is
    True` here hid it for exactly those users.
    """
    def _truthy(v) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return v != 0
        return str(v).strip().lower() in ('1', 'true', 'yes', 'on')

    try:
        cfg = _bin.effective_config() or {}
    except Exception:
        cfg = {}
    if isinstance(cfg, dict) and _truthy(cfg.get("enabled")):
        return True
    if isinstance(cfg, dict) and _truthy(cfg.get("mcp_enabled")):
        return True
    # Fall back to the framework view only if the plugin config says nothing.
    try:
        fw = plugins_helper.get_plugin_config(PLUGIN_NAME) or {}
    except Exception:
        fw = {}
    if not isinstance(fw, dict):
        return False
    return _truthy(fw.get("enabled")) or _truthy(fw.get("mcp_enabled"))


def _vibe_trading_ai_installed() -> bool:
    try:
        import importlib.metadata as md
        return md.version("vibe-trading-ai") is not None
    except Exception:
        return False


def _vibe_trading_ai_version() -> str:
    try:
        import importlib.metadata as md
        return md.version("vibe-trading-ai") or ""
    except Exception:
        return ""


def _console_script_exists() -> bool:
    return _bin.resolve_mcp_command() is not None


async def _mcp_live(timeout: float = 3.0) -> bool:
    """Probe the server through the shared warm pool (never a private session)."""
    cmd = _bin.resolve_mcp_command()
    if not cmd:
        return False
    try:
        res = await _mcp.list_tools(command=cmd, inner=timeout, outer=_bin.call_budget(timeout + 5.0, timeout))
    except Exception:
        return False
    return bool(res.get('ok') and res.get('tools'))


def _known_mcp_live() -> bool:
    """Memoised probe result. Never blocks; returns False when unknown."""
    with _probe_lock:
        if not _probe_memo["checked"]:
            return False
        if (time.time() - _probe_memo["at"]) >= _PROBE_TTL_S:
            return False
        return bool(_probe_memo["live"])


def _start_prober() -> None:
    """Kick a background prober, at most once per process. Returns instantly.

    The prober owns a private, long-lived event loop, so the pool keeps its
    warm session in it between renders instead of booting the 8-25s server
    again on every welcome-screen visit.
    """
    global _prober_started
    with _probe_lock:
        if _prober_started:
            return
        _prober_started = True

    def _run() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            # ONE probe, then stop. This used to be `while True`, and the
            # comment right below it claimed the thread would exit on the memo
            # TTL -- but `loop.stop` only ends `run_forever`, so control
            # returned to the top of the loop and probed again. The result was
            # a permanent daemon thread that booted a full 74-module server
            # every 15 minutes forever, including after the plugin was
            # disabled, and the pool it warmed lived on this private loop, so
            # the WebUI never shared that warm session anyway.
            #
            # One probe is all the banner needs: the memo is read for
            # _PROBE_TTL_S afterwards, and _start_prober is idempotent.
            try:
                live = bool(loop.run_until_complete(_mcp_live(timeout=3.0)))
            except Exception:
                live = False
            with _probe_lock:
                _probe_memo["at"] = time.time()
                _probe_memo["live"] = live
                _probe_memo["checked"] = True
        except Exception:
            pass
        finally:
            try:
                loop.close()
            except Exception:
                pass

    threading.Thread(target=_run, name='vibe_trading_banner_probe', daemon=True).start()


def execute(banners: list, **kwargs):
    """v2.2 banner contract: append a Vibe-Trading discovery card to the list."""
    for existing in banners or []:
        if isinstance(existing, dict) and existing.get("id") == CARD_ID:
            return

    if not _config_says_enabled():
        return
    if not _vibe_trading_ai_installed():
        return
    if not _console_script_exists():
        return

    if not _known_mcp_live():
        # Unknown or stale: refresh in the background. NEVER block the render
        # path on this -- it is a cosmetic welcome card.
        _start_prober()
        return

    banners.append({
        "id": CARD_ID,
        "type": "feature",
        "priority": 50,
        "title": "Vibe-Trading research tools are live",
        "description": (
            "74 finance-research MCP tools (backtest, factor analysis, options, "
            "shadow account, 462 alphas, 30 swarm presets) are now available. "
            "Pick the 'vibe-trader' agent profile to start, or open the "
            "plugin settings to add Tushare / LLM keys."
        ),
        "icon": "trending-up",
        "cta_text": "Open Vibe-Trading settings",
        # v2.5 `executeBannerAction` only dispatches `open-modal:` and
        # `open-url:`. The v2.2-era `open-plugin-config:<name>` string is
        # not handled by the framework and was a silent no-op.
        "cta_action": "open-modal:/usr/plugins/vibe_trading/webui/config.html",
        "dismissible": True,
        "meta": {
            "plugin": PLUGIN_NAME,
            "mcp_command": _bin.resolve_mcp_command(),
            # Follow the installed upstream package (version_sync policy);
            # the banner only renders when the package IS installed.
            "version": _vibe_trading_ai_version() or "unknown",
        },
    })
