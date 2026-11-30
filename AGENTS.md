# AGENTS.md — operating contract for `vibe_trading` (Agent Zero plugin)

You are working on an Agent Zero plugin that wires the
[HKUDS/Vibe-Trading](https://github.com/HKUDS/Vibe-Trading) finance-research workspace into A0 as
a registered MCP server. The plugin exposes 74 research-only MCP tools (backtest, factor analysis,
options, market data, swarm, trade-journal, shadow-account, 90 finance skills, 462 alphas) and a
dedicated `vibe-trader` agent profile. Live order placement is opt-in and gated.

A mistake here causes silent tool absence (MCP `init_timeout` 10s vs cold-start cost of 74 tool
modules), a broken Settings CTA on the welcome banner, an action button that does nothing when
clicked, or the agent falling back to default profiles because the plugin's agent wasn't
discovered. Follow these rules.

## What this plugin is
A self-contained A0 plugin (id `vibe_trading`, version `0.1.15` — follows the
installed upstream `vibe-trading-ai` via `version_sync` auto-sync, invariant 13):

- An MCP server registration — on `install()` the plugin writes a single
  `mcpServers["vibe-trading"]` entry into `usr/settings.json` so A0's MCP client spawns the
  `vibe-trading-mcp` console script on every boot (`hooks.py:install()`).
- Seventeen async API handlers under `api/`: `stats` (file/installation/MCP-live snapshot),
  `sync_mcp` (persist overrides + re-register), `tools` (cached list of live MCP tool names),
  `dashboard`, `loader_health`, `swarms`, `shadow`, `alphazoo`, `connectors`, `deep_dive`,
  `skills`, `watch`, `portfolio`, `risk_guard`, `journal`, `journal_upload`, `research_goals`.
  Each is a class subclassing `helpers.api.ApiHandler` with `async def process(self,
  input_data, request)` (`helpers/api.py:206-272` auto-dispatches the URL).
- A dedicated agent profile at `agents/vibe-trader/agent.yaml` (research-first persona with a
  hard "no live orders" rule and explicit per-action confirmation policy).
- A WebUI settings page at `webui/config.html` (Alpine + `plugin-settings-store`) with a live
  status panel and tool-list grid; a companion `webui/page.html` info page.
- A `get_tool_message_handler` extension that turns backtest / factor / options / trade-journal
  / shadow-backtest JSON envelopes into stat-tile cards with action buttons.
- A `banners` extension that shows a dismissible discovery card on the welcome screen once the
  plugin is fully wired and the MCP server is reachable.
- A `page-head` extension that injects a meta tag and two CSS variables (`--vibe-trading-accent`,
  `--vibe-trading-accent-soft`) for theming.
- A v2.2 contract check (`scripts/check_v22_contract.py`) run from `execute.py` that catches
  regressions to legacy `def announce(` banners or missing toggle.
- A self-check / health script at `execute.py` (file presence, manifest, install state, MCP
  live probe) callable from the Plugins UI or the terminal, plus a
  `verify-resolver` subcommand that reports the two-venv state.
- Two plugin-root support modules, both named so the framework cannot shadow them:
  `vibe_trading_cache.py` (TTL cache — see invariant 17) and
  `vibe_trading_bin.py` (upstream-binary resolver — see invariant 18).

## HARD INVARIANTS — never violate
1. **`mcp_client_init_timeout` must be ≥ 30s.** A0 v2.5 (`helpers/mcp_handler.py:1402`) reads
   the timeout from settings (`mcp_client_init_timeout`, default 10). The upstream
   `vibe-trading-mcp` is a Python stdio server that imports 74 tool modules and warms a 462-alpha
   registry on startup — measured cold start is 8–25s depending on venv state and host FS
   latency. A 10s timeout produces the "McpError: Timed out while waiting for response to
   ClientRequest. Waited 10.0 seconds" warning in `a0 logs`, empties the advertised tool list,
   and silently disables the plugin for the session. The user settings file ships at 30s after
   the 2026-07 fix; do not lower it.
2. **The MCP entry must set `disabled: false`.** `hooks.py:_build_mcp_entry` always emits
   `entry["disabled"] = False`. Removing the field causes A0's MCP config merge to default the
   server to "enabled" but the `_normalize_server` step in `helpers/mcp_handler.py` will treat a
   missing flag as a parse error in some branches. Always emit the field explicitly.
3. **The MCP `command` must be an absolute path or `shutil.which`-resolved.** `hooks.py:148-161`
   resolves `mcp_command` through `shutil.which` so the framework can spawn the server even when
   its PATH is empty (the A0 venv differs from the venv where `pip install vibe-trading-ai`
   landed). Never set `command` to a bare name without resolution — the framework's
   `_create_stdio_transport` will raise `ValueError("Command 'vibe-trading-mcp' not found")`
   (`helpers/mcp_handler.py:1533`).
4. **LLM env vars must be sent under BOTH the legacy and current upstream names.** Upstream
   currently reads `LANGCHAIN_PROVIDER` + `LLM_MODEL` (the model var lost the LANGCHAIN_ prefix
   at some point) but older builds still look for `LANGCHAIN_MODEL_NAME`. `hooks.py` writes
   `LANGCHAIN_PROVIDER`, both `LLM_MODEL` and `LANGCHAIN_MODEL_NAME`, `LANGCHAIN_TEMPERATURE`,
   and `TIMEOUT_SECONDS`. If upstream renames again, ADD the new name — do not delete the old
   one until you've confirmed the new one is in a published release.
5. **Plugin hooks are sync `def install/pre_update/uninstall`.** A0 v2.5 supports both sync
   and async hooks — `helpers/plugins.py:853-881` (`call_plugin_hook`) checks
   `iscoroutinefunction(hook)` and adapts. The vibe-trading hooks do pure file I/O
   (read `default_config.yaml`, write `usr/settings.json` via `set_settings_delta`) which is
   sub-millisecond; making them async would just wrap `asyncio.run` around the same body and
   would NOT improve the event-loop situation. Keep them sync. (Counter-example: `omniroute`'s
   hooks are async because they call into the framework's API handlers — different reason.)
6. **`hooks.install()` is idempotent and non-raising.** A broken plugin install must not break
   framework boot (`hooks.py:install` wraps the body in `try/except` and returns `{"ok": False,
   "error": ...}` instead of raising). Don't tighten this to raise — the user may have an
   unconfigured `vibe-trading-ai` and the rest of A0 should still boot.
7. **API handler MCP probes must wrap stdio in `asyncio.wait_for(...)` and never block
   indefinitely.** The shared probe in `api/tools.py` bounds the whole run to 45s and the inner
   session `initialize()`/`list_tools()` to 25s/15s. The earlier 12s budget LOST the cold-start
   race (invariant 1: 8–25s) on every panel refresh right after an A0 restart — the panel showed
   "MCP server down" while a warmed CLI probe passed. Budgets must stay ≥ the cold-start ceiling
   AND strictly bounded (a hung `vibe-trading-mcp` must never block the API handler's loop).
   `api/stats.py` does NOT probe on its own — it reuses `api.tools._get_tools()` (15s cache +
   asyncio.Lock) so a page load triggers at most one stdio boot.
8. **The banner's `cta_action` must use `open-modal:<path>`, not `open-plugin-config:<name>`.**
   v2.5's `welcomeStore.executeBannerAction` (`webui/components/welcome/welcome-store.js:159-172`)
   only dispatches `open-modal:<path>` and `open-url:<url>`. The v2.2-era
   `open-plugin-config:vibe_trading` string is NOT handled and renders as a no-op button. The
   plugin's banner (`extensions/python/banners/_10_vibe_trading_discovery.py`) uses
   `open-modal:/usr/plugins/vibe_trading/webui/config.html`. If you change the modal target,
   change both the file and this rule.
9. **Tool message handler action buttons must use `createActionButton(icon, text, handler)`
   from the v2.5 framework.** The handler at
   `extensions/webui/get_tool_message_handler/vibe-trading-backtest-card.js` imports from
   `/components/messages/action-buttons/simple-action-buttons.js`. The v2.2-era pattern of
   returning `{label, action: "open-plugin-config:<name>"}` objects DOES NOT render in v2.5
   — `drawProcessStep` calls `createActionButton` on each entry and only the 3-arg shape works.
   The handler builds its own `openConfig` / `openPage` closures that call
   `window.Alpine?.store?.("pluginSettingsPrototype")?.openConfig("vibe_trading")` for
   settings, or navigate to the plugin page URL for the Alpha Zoo.
10. **Asset URLs in the WebUI use `/usr/plugins/vibe_trading/...`, not `/plugins/...`.** v2.5's
    asset server (`helpers/ui_server.py:158,164`) serves built-in plugins from
    `/plugins/<name>/<path>` and user plugins from `/usr/plugins/<name>/<path>`. The `vibe-trading`
    plugin lives under `usr/plugins/`, so the user-plugin route is the canonical one. Built-in
    route 404s. Banner `cta_action`, settings links, and the Alpha Zoo button all use
    `/usr/plugins/vibe_trading/webui/...`.
11. **The `banners` discovery card must NEVER be shown for a broken install.** The
    `_10_vibe_trading_discovery.py` card only renders when ALL of: plugin toggle is on,
    `vibe-trading-ai` package is importable, `vibe-trading-mcp` console script is on PATH, AND
    the MCP server actually responds to `initialize`+`list_tools` within 3s. A 3s probe is
    shorter than the main MCP client's 30s init timeout — the banner is a "fully-healthy"
    signal, not a "registered" signal. Don't loosen this without thinking about false-positives.
12. **Risk tier is a soft policy, not an enforcement layer.** The `risk_tier` setting
    (`research` | `paper` | `live`) is surfaced in the agent persona's prompt and in the env
    var `VIBE_TRADING_RISK_TIER`, but the MCP server does not expose order-placement tools at
    all. If you ever add a real enforcement layer, do it as a separate extension
    (`_20_vibe_trading_risk_guard.py`) that intercepts tool calls, not by changing the persona
    prompt. **Corollary, enforced by test:** never derive a capability flag from the tier
    string. `order_placement_enabled` must reflect whether an order tool actually exists, not
    whether the user picked the `live` label — otherwise the risk page tells them trading is
    enabled when it is not.
13. **Plugin version follows the upstream `vibe-trading-ai` package — keep the five static
    version sites in lockstep.** `plugin.yaml:version` is auto-synced to the installed upstream
    package by `version_sync.sync_plugin_version()` (runs via `hooks.py` post-install /
    pre_update). `version_sync.py:FALLBACK` and `execute.py:EXPECTED_VERSION` must be bumped by
    hand to the same value whenever the upstream package version changes (currently `0.1.15`).
    The banner's `meta` dict derives from `plugin.yaml` (`hooks.py:PLUGIN_VERSION`). WebUI labels
    (`dashboard.js versionLabel`, `page.html` h1 tag, the `page-head` meta) are hardcoded — bump
    them in the same commit. `scripts/check_v22_contract.py` check 4 fails when the five static
    sites disagree, and warns (without failing) when `plugin.yaml` or the installed package
    differs — a package upgrade legitimately lands before the static bump. `execute.py` prints a
    WARN if `plugin.yaml` disagrees with `EXPECTED_VERSION`.
14. **The plugin does NOT install `vibe-trading-ai`.** `hooks.py` only detects whether the
    package is importable (`_is_vibe_trading_installed`) and logs a one-line INFO; the actual
    `pip install vibe-trading-ai` is documented in README and the user does it. Do not add a
    `pip install` call to `install()` — it would slow every boot, race with the user's venv
    manager, and break air-gapped installs.
15. **The plugin does NOT modify Agent Zero framework code.** No edits to `helpers/`,
    `webui/components/`, `initialize.py`, or any other file outside `usr/plugins/vibe_trading/`.
    If a v2.5 framework contract blocks something the plugin needs (e.g. a new banner action
    verb), the right fix is to add a new action verb and dispatch it from the framework — not
    to monkey-patch the framework from the plugin.

16. **Every page under `webui/` is served RAW — it must be self-sufficient.**
    `helpers/ui_server.py` serves plugin assets with a plain `send_file` (no wrapping, no
    injected scripts, no framework). A plugin page therefore MUST, in this order:
    (a) define its Alpine component function in a plain `<script>` BEFORE the Alpine include,
    (b) load its own CSS (`dashboard.css` carries the shared `.vt-*` classes),
    (c) end with `<script defer src="/vendor/alpine/alpine.min.js"></script>` — the ONLY
    sanctioned Alpine source, served same-origin by the A0 app (`webui/js/initFw.js:16`).
    The 2026-08-31 bug this rule encodes: `dashboard.html` never referenced `dashboard.js`
    (component function undefined) or `dashboard.css`, and NO page loaded Alpine standalone —
    six pages rendered raw unstyled markup or frozen static text in a fresh tab. Alpine must be
    the LAST script (it auto-starts on DOMContentLoaded). Exception: `config.html` is a
    Settings-modal x-component fragment — the app supplies Alpine and the `config` binding;
    do not wrap it or give it its own Alpine include.
    All page-to-page links MUST use `/usr/plugins/vibe_trading/webui/<page>.html` — root-level
    `/usr/plugins/vibe_trading/<page>.html` 403s (invariant 10).

17. **Inside API handlers, NEVER `from helpers import <anything plugin-local>`.** Inside the
    running A0 server, `helpers` is ALREADY in `sys.modules` as the FRAMEWORK package
    (`/a0/helpers`), so a relative-looking plugin import silently resolves to framework code.
    The 2026-08-31 bug this rule encodes: 12 handlers did `from helpers import cache as _cache`
    — at runtime that bound the FRAMEWORK's `helpers/cache.py` (API: `get(area, key, default)`,
    `add()`, no TTL) instead of the plugin's `helpers/cache.py` (`get(key)`, TTL). Every cached
    call then raised `TypeError: get() missing 1 required positional argument: 'key'` and the
    dashboard showed "Snapshot failed: bad JSON from server" with all tiles at `—`.
    Fix: plugin-local modules used by handlers live at the PLUGIN ROOT as top-level modules
    the framework does not shadow (`vibe_trading_cache.py`), imported as
    `import vibe_trading_cache as _cache` — a top-level name cannot be shadowed. The plugin's
    own `helpers/cache.py` remains only for standalone tools (`execute.py`, unit tests) that
    import outside the A0 server process. Every `import vibe_trading_cache` site must come
    AFTER the file's `sys.path.insert(0, PLUGIN_ROOT)`.

## Build discipline
- **Sync `default_config.yaml` keys with `webui/config.html` inputs.** Every `<input
  x-model="config.<key>">` in `webui/config.html` must have a matching default in
  `default_config.yaml` — otherwise the framework's `get_default_value("vibe_trading__<key>",
  None)` returns `None` and the UI shows an empty input. Use the same key list everywhere:
  `mcp_enabled, mcp_command, mcp_args, llm_provider, llm_model, temperature, timeout_seconds,
  tushare_token, finnhub_api_key, alphavantage_api_key, tiingo_api_key, fmp_api_key,
  fred_api_key, iwencai_key, qveris_api_key, qveris_base_url, gildata_token, gildata_base_url,
  market_data_order_json, data_cache, risk_tier, max_drawdown_pct, require_explicit_confirmation,
  trade_journal_path, auto_load_uploads`. (`gildata_token`, `gildata_base_url`,
  `trade_journal_path` and `auto_load_uploads` were missing from this list while
  being present in `default_config.yaml` and `webui/config.html`; the list is
  now the full set, mirrored by `api/sync_mcp.py:ALLOWED_OVERRIDE_KEYS`.)
- **Per change:** run `python -m py_compile` on every `.py` you touched. Verify the plugin's
  WebUI parses by `import`-stripping `webui/config.html` and `webui/page.html` then running
  them through `new Function(src)`. Keep `default_config.yaml` ↔ `webui/config.html` keys in
  sync. Bump `plugin.yaml:version` AND `hooks.py:PLUGIN_VERSION` AND
  `execute.py:EXPECTED_VERSION` together. Re-run `python usr/plugins/vibe_trading/execute.py`
  to confirm the v2.2 contract check still passes and the live MCP probe (if the upstream is
  installed) still discovers the expected tool count.
- **The v2.2 contract check is the floor, not the ceiling.** `scripts/check_v22_contract.py`
  ensures `.toggle-1` exists, every banner file has `def execute(banners, **kwargs)` (no
  legacy `def announce(`), and `hooks.py` defines all three lifecycle hooks. It does NOT
  verify v2.5 compatibility. The audit work for v2.5 is in `AGENTS.md` (this file).
- **Restart-required changes.** Bumping `mcp_client_init_timeout` in `usr/settings.json`
  requires a full A0 restart (the framework caches `MCPConfig` per process). Plugin config
  changes via the Settings UI do NOT require a restart — the `sync_mcp` handler re-writes
  `usr/settings.json` but the in-process `MCPConfig` only refreshes on the next
  `MCPConfig.update(...)` call, which happens on agent-config rebuild.
- **Don't bundle upstream code.** The plugin wraps an installed PyPI package
  (`vibe-trading-ai`) — it does not clone, vendor, or download the upstream repo. The
  `LICENSE` file at the plugin root is the upstream MIT, included for license compliance.

## Knowledge map (one source of truth each — never duplicate)
- **User-facing install / quickstart / FAQ:** `README.md`.
- **Config defaults + inline rationale:** `default_config.yaml` (the canonical key list + meanings).
- **Manifest / version / settings UI surface:** `plugin.yaml`.
- **Lifecycle hooks (MCP register/unregister):** `hooks.py`.
- **v2.2 contract regression check:** `scripts/check_v22_contract.py`.
- **Unit tests:** `tests/test_plugin_internals.py` — plain pytest on the host
  venv (no A0 runtime needed): version lockstep, the contract checker on real
  + synthetic trees, `hooks._build_mcp_entry` translation, TTL-cache semantics,
  and source-contract guards for the runtime-only `api/` modules.
- **Self-check / maintenance script:** `execute.py` (run from Plugins UI or
  `python /a0/usr/plugins/vibe_trading/execute.py`).
- **API endpoints (one handler per file):** `api/stats.py` (POST `/api/plugins/vibe_trading/stats`),
  `api/sync_mcp.py` (POST `/api/plugins/vibe_trading/sync_mcp`),
  `api/tools.py` (POST `/api/plugins/vibe_trading/tools`),
  `api/watch.py` (POST `/api/plugins/vibe_trading/watch` — persisted price alerts in
  gitignored `watch_rules.json`; evaluation is on-demand only, never a background worker),
  `api/portfolio.py` (POST `/api/plugins/vibe_trading/portfolio` — MCP
  `portfolio_summary` when exposed, upstream-CLI aggregation fallback with
  `refresh`/`sources` actions (0.1.15+; the tool is registry-only
  upstream-side and NOT MCP-exposed), + shared connectors dispatch).
- **Settings UI:** `webui/config.html` (Alpine + `plugin-settings-store`). Its top
  *Plugin pages* grid is the SINGLE entry point to every plugin page — since v0.1.11 there
  is deliberately no sidebar extension (the 5 sidebar buttons collided with the WebUI
  model card; all root-level URLs like `/usr/plugins/vibe_trading/dashboard.html` are
  unserved anyway — always use `/usr/plugins/vibe_trading/webui/<page>.html`).
- **Page routing gotcha:** the sidebar-start extension was REMOVED in v0.1.11. Do not
  re-add it silently; if the user wants page links again they live in `webui/config.html`.
- **Info page:** `webui/page.html` (full tool list + status + upstream links).
- **WebUI injection points:** `extensions/webui/page-head/vibe-trading-head.html` (meta + CSS
  vars), `extensions/python/banners/_10_vibe_trading_discovery.py` (welcome screen discovery
  card), `extensions/webui/get_tool_message_handler/vibe-trading-backtest-card.js` (backtest
  / factor / options / journal / shadow-backtest / indicators / sentiment / DCF / comps /
  portfolio stat tiles), and
  `extensions/webui/chat-input-bottom-actions-end/vibe-trading-btn.html` (chat-input button,
  gated since v0.2.0 to show only when a `vibe*` agent profile is selected — falls back to
  always-visible if the framework's `settings` Alpine store is unreachable).
- **Agent profile:** `agents/vibe-trader/agent.yaml`. The plugin ships exactly ONE profile —
  do not add siblings (the WebUI picker iterates every subdirectory of `agents/` and would
  show broken entries if a sibling lacks `agent.yaml`).
- **MCP server contract:** documented in
  [HKUDS/Vibe-Trading](https://github.com/HKUDS/Vibe-Trading) (MIT, the project this plugin
  wraps). The `pyproject.toml` `console_scripts` entry installs `vibe-trading-mcp` →
  `mcp_server:main`. The MCP server reads `LANGCHAIN_PROVIDER`, `LLM_MODEL` /
  `LANGCHAIN_MODEL_NAME`, `LANGCHAIN_TEMPERATURE`, `TIMEOUT_SECONDS`, plus data-source tokens
  `TUSHARE_TOKEN`, `FINNHUB_API_KEY`, `ALPHAVANTAGE_API_KEY`, `TIINGO_API_KEY`, `FMP_API_KEY`,
  `FRED_API_KEY`, `VIBE_TRADING_IWENCAI_KEY`, `QVERIS_API_KEY`, `QVERIS_BASE_URL`,
  `GILDATA_TOKEN`, `GILDATA_BASE_URL`, and the
  per-market source-order overrides `MARKET_DATA_ORDER_<MARKET>` (13 markets declared in
  upstream's env schema; `hooks.py` whitelists exactly those).

## Verified A0 v2.5 mechanics (don't re-derive — confirm against the LIVE instance; versions move)
- API dispatch: `helpers/api.py:206-272` resolves `POST /api/plugins/<name>/<handler>` →
  `usr/plugins/<name>/api/<handler>.py` → instantiates the `ApiHandler` subclass and awaits
  `self.process(input_data, request)`. The handler MUST be `async def process`.
- Asset server: `helpers/ui_server.py:158,164` registers BOTH `/plugins/<name>/<path>` (built-in)
  and `/usr/plugins/<name>/<path>` (user). The path-traversal guard at `helpers/ui_server.py:303-327`
  allows only `webui/` and `extensions/webui/` subdirs. Files at the plugin root (e.g.
  `install.ps1`, `LICENSE`) are NOT served.
- WebUI config injection: `webui/components/plugins/plugin-settings-store.js:434-437` injects
  `<x-component path="/plugins/${name}/webui/config.html">` (or `/usr/plugins/...` for user
  plugins) into the Settings page. The store contract is `init(config, context)`,
  `bindConfig(config)`, `cleanup()`.
- Settings open: `Alpine.store("pluginSettingsPrototype").openConfig("vibe_trading")` is the
  v2.5 public API. There is no `window.openPluginSettings` and no `open-plugin-settings` event.
- Hooks: `helpers/plugins.py:853-881` (`call_plugin_hook`) supports both sync and async hooks;
  the `iscoroutinefunction` branch wraps async ones in `asyncio.run(safe_call(...))`. The
  vibe-trading hooks are deliberately sync (file I/O only).
- MCP `init_timeout`: `helpers/mcp_handler.py:1402` reads `mcp_client_init_timeout` from
  settings. 10s is the default; 30s is the recommended value for this plugin (see Invariant 1).
- Banner `executeBannerAction`: `webui/components/welcome/welcome-store.js:159-172` dispatches
  `open-modal:<path>` and `open-url:<url>` only. The `open-plugin-config:` string is not
  handled and renders as a no-op.
- Action buttons: `webui/components/messages/action-buttons/simple-action-buttons.js:68`
  exports `createActionButton(icon, text, handler)`. `drawProcessStep` (`webui/js/messages.js:342`)
  calls this on each entry in its `actionButtons` array. The v2.2 `{label, action}` object
  shape is not handled.

## What this plugin does NOT do
- Does not install `vibe-trading-ai` via `pip`. The user runs `pip install vibe-trading-ai`
  in their active venv (documented in README).
- Does not start, stop, or manage the upstream service. The upstream is a stdio MCP server
  spawned per-session by A0's MCP client.
- Does not place live orders. The MCP server exposes zero order-placement tools; the
  `trading_*` tools are read-only.
- Does not write outside `usr/plugins/vibe_trading/` (and the single `usr/settings.json`
  entry it manages for the MCP server).
- Does not register scheduled tasks or background workers.
- Does not modify Agent Zero framework code in `helpers/`, `webui/components/`, or `initialize.py`.
- Does not expose API keys, host IPs, or local paths in shipped files. `config.json` and
  `.toggle-*` are gitignored.

## The two-venv trap (incident 2026-09-22 — read before any upgrade or health check)

The container has TWO installs of `vibe-trading-ai`:

| Venv | Python | Role |
|---|---|---|
| `/opt/venv` | 3.13 | interactive/CLI venv; the one `execute.py` and bare `docker exec` shells resolve |
| `/opt/venv-a0` | 3.12 | the A0 **app process's** venv — what `hooks.install()` sees on boot |

Consequences, all observed live: a PATH-resolved registration lands on
whichever venv owns the calling process's PATH; `version_sync` (running in
the app context) rewrites `plugin.yaml` to the version of the *app's* copy
— so upgrading only `/opt/venv` leaves the runtime on the old version while
every in-container check passes. Mitigations in place:

- `config.json` pins `"mcp_command": "/opt/venv/bin/vibe-trading-mcp"`
  (absolute; `_build_mcp_entry` trusts absolute commands as-is).
- `/opt/venv-a0` is kept at the same version as `/opt/venv` (both 0.1.15).

**Upgrade rule:** run `pip install -U vibe-trading-ai` in BOTH venvs, then
restart A0, then verify — in this order — (1) the registered
`command` in `usr/settings.json`, (2) `plugin.yaml:version`, (3) a stdio
probe of the REGISTERED binary (not `shutil.which`), (4) the tool count.
`execute.py`'s probe alone is NOT sufficient evidence post-restart, because
its `shutil.which` resolves in the exec-shell context, not the app's.

## The two-venv split is now closed (2026-09-26) — read before adding a probe

The 2026-09-22 fix was **partial**: it pinned `config.json` and made
`hooks._build_mcp_entry` + `execute._resolve_mcp_command` honour the pin, but
every API handler and the discovery banner still called
`shutil.which('vibe-trading-mcp')` directly. Verified live: the A0 app
process runs with `PATH=/opt/venv-a0/bin:...` (`/proc/986/environ`), so those
call sites resolved `/opt/venv-a0/bin/vibe-trading-mcp` while the agent's
registered server used `/opt/venv/bin/...`. Two different binaries behind one
plugin: the WebUI panels could report a different tool count, a different
version banner, and a different portfolio roll-up than the agent.

**Invariant 18 — resolve the upstream binaries ONLY through
`vibe_trading_bin`.** Never call `shutil.which('vibe-trading...')` in a
handler, hook, extension, or script. Use:

| Need | Call |
|---|---|
| MCP console script | `import vibe_trading_bin as _bin; _bin.resolve_mcp_command()` |
| Upstream CLI (`vibe-trading`) | `_bin.resolve_cli_command()` |
| Effective config (defaults + user) | `_bin.effective_config()` |
| Health/report bundle | `_bin.resolve_or_none()` |

`tests/test_plugin_internals.py::test_handlers_do_not_bare_which_the_mcp_binary`
fails if a bare `shutil.which('vibe-trading...')` reappears anywhere under
`api/` or `extensions/`. The resolver precedence — config pin ->
`usr/settings.json` -> `PATH` -> well-known venv bin dirs — is intentional;
the CLI deliberately prefers the MCP pin's sibling directory so
`portfolio show` can never read a different install's state than the MCP
tools write. Diagnose a regression with
`python execute.py verify-resolver`; `probe_matches_registered: false` means
the split is live.

**Invariant 19 — MCP request deadlines must cover cold initialization plus
the tool call.** Every `session.initialize()` uses
`vibe_trading_bin.MCP_INIT_TIMEOUT_S` (25s); every outer request deadline uses
`call_budget(outer, inner)` so it cannot expire before initialization and the
bounded tool call complete. Do not set an outer timeout independently below
that combined budget.

**Invariant 21 — keep `known_order_markets` in sync with upstream's loader
registry.** The per-market source-priority field maps market ->
`MARKET_DATA_ORDER_<MARKET>`, and the whitelist **drops unknown markets by
design**. That is safe against injection but means a market upstream added
later is a *silent* no-op: the user sets an override, the server never sees
it. Two were lost this way — `UK_EQUITY` (upstream 2026-09-09, missed by the
Tier 4 sweep) and `AR_EQUITY` (upstream 2026-09-26, BYMA `.BA`). The list now
matches upstream's 15 keys, and
`test_market_order_whitelist_matches_upstream` pins the exact set so a future
upstream market fails the build instead of silently doing nothing. When
bumping, read the keys from the **installed** package
(`<site-packages>/backtest/loaders/registry.py`), not the git checkout — the
installed layout is `backtest/`, not `vibe_trading_ai/`.

**Invariant 22 — ALL MCP traffic goes through `vibe_trading_mcp`
(plugin root), including `execute.py`.** Never build a `stdio_client` or a
`StdioServerParameters` in a handler, extension, **or script**. The Plugins UI
runs `execute.py` in-process, so a private client there paid a full cold boot
per health check and could strand a server subprocess after the process
finished; the probe now uses the pool and calls `shutdown()` in a `finally`. `vibe-trading-mcp` costs 8–25s to boot (it
imports ~74 tool modules and warms the alpha registry), so the pre-2026-09-28
per-call `stdio_client` cost one cold boot *per tool call*: 13 for one
`loader_health` probe, up to 15 for one `alphazoo` bench, 5 for one shadow
loop, and 4 **concurrent** for one deep-dive page load. The pool spawns the
server once per event loop and amortises it.

```python
import vibe_trading_mcp as _mcp

res = await _mcp.call_tool(name, arguments, command=cmd, outer=30.0, inner=25.0)
tools = await _mcp.list_tools(command=cmd, inner=15.0, outer=45.0)
```

- `outer` bounds the whole request and is stretched by
  `vibe_trading_bin.call_budget`, so it still covers the cold start on the
  first call after a restart (invariant 19).
- Spawn parameters come from `vibe_trading_bin.probe_params()`, which mirrors
  the **registered** entry's `command` + `mcp_args` + `env`. A bare
  `StdioServerParameters(command=cmd, args=[], env=None)` drops the provider
  keys, `MARKET_DATA_ORDER_*` and the data-cache flag, so the probe reports on
  a differently configured server than the agent runs.
- Tune with `VIBE_TRADING_MCP_POOL` (default 3 warm sessions) and
  `VIBE_TRADING_MCP_IDLE_TTL` (default 600s before an idle session is reaped).
- `vibe_trading_mcp.stats()` reports live and cumulative call/boot counts;
  `await vibe_trading_mcp.shutdown()` closes everything (tests, maintenance).

`test_handlers_use_the_shared_session_pool` fails if a `stdio_client` or
`StdioServerParameters` reappears under `api/`, and
`test_no_bare_empty_env_probes_outside_the_pool` covers `extensions/` and
`execute.py`. `tests/test_mcp_pool_live.py` proves the behaviour against a real
stdio MCP server (4 sequential calls → exactly 1 boot).

**Everything that reads `vibe_trading_bin` must resolve it through
`vibe_trading_loader`, including the tests.** A bare `import
vibe_trading_bin` creates a second module object whose `_SETTINGS_PATH` and
config memo are invisible to the pool, and the resulting failure mode is a
25s initialize timeout that looks like a server problem rather than an import
problem. `test_mcp_pool_and_its_consumers_share_one_vibe_trading_bin` asserts
`mcp._bin is <the one you imported>`.

**Set `VIBE_TRADING_MCP_DEBUG=1` to diagnose a spawn failure.** The worker
prints the parameters it used plus the full traceback. Without it a
`vibe-trading-mcp` that will not start reports only
`mcp session failed to start: <leaf>`, and the leaf is often
`MCPError: Connection closed` — true, but it does not distinguish a broken
binary from a mis-targeted one.

**A tool that raises is a SUCCESSFUL protocol response.** The MCP spec returns
`isError: true` with the message in `content` — not a protocol-level error.
`parse_tool_result()` is the only place the plugin translates that, and it is
load-bearing for every handler. While it ignored `is_error`, a loader that
raised was graded healthy, a failed backtest was cached for 24h, and a raw
`ValueError` reached the page as data. **Any change to the shape of the pool's
return value must preserve `ok: False` on `isError`**, and any handler that
grades a result must test `res['ok']`, not "did I get output".
Pinned by `test_parse_tool_result_honours_the_mcp_is_error_flag`.

**A cancelled cold boot must unwind the session.** `CancelledError` is a
`BaseException`, so `except Exception` in `acquire()` does not catch it. A
caller disconnected mid-boot would otherwise leave a `busy=True` session (and
a live subprocess) in the pool permanently, and after `POOL_MAX` of those the
pool is saturated until restart. Use an explicit `except
asyncio.CancelledError` that removes the session, closes it, and re-raises.

**Never give a boot budget a positive floor.** `max(1.0, deadline - now)`
means an already-expired caller still spawns a full server, gives it one
second, and then pays the `aclose()` unwind (measured up to 53s here) while
holding the pool lock. Check the deadline *before* booting, and cap a single
boot independently of the caller's budget.

**Invariant 23 — never block the event loop from an async handler.** The
portfolio CLI is bounded at 240s and used to run `subprocess.run` inline,
freezing the whole Agent Zero server (every open chat, every websocket) for up
to four minutes on one click. Use `await asyncio.to_thread(...)` around any
blocking call, including state-file `open()`/`json.load()` on the 9p mount.
And **a non-zero exit code is a failure**: report it rather than returning
`ok: True` whenever stdout happened to be non-empty.

Every handler action that touches a state file goes through `asyncio.to_thread`
— `journal`, `journal_upload`, `sync_mcp`, and **all four** `watch` actions
(list / add / remove / check), not just the read paths. `watch`'s add and
remove take the `_rules_lock` **inside** the worker function: holding it across
the whole read-modify-write is what stops a concurrent add from being erased,
and the lock must be acquired on the thread that does the I/O.

`test_portfolio_cli_runs_off_the_event_loop` and
`test_state_file_io_runs_off_the_event_loop` pin this.

**Invariant 24 — a `report_html` read is confined to its allow-listed roots.**
`api/shadow.py::_read_report_html` used to return *any* absolute path up to 2MB,
so `{"action": "report_html", "path": "/a0/usr/settings.json"}` served the whole
Agent Zero settings file — API keys included — back over the plugin API. Reads go
through `_path_within_roots()`, which `realpath()`s first and matches against
`_allowed_report_roots()`, so `..` segments, symlinks and sibling-prefix
directories cannot escape.
`test_shadow_path_confinement_rejects_traversal_and_siblings` exercises the
helper directly.

**Invariant 25 — stamp a cache AFTER the work, never before.** `api/tools.py`
captured `now` before awaiting an 8–25s probe and stored it with a 15s TTL, so
every entry was already expired on write and the cache could never hit;
`api/shadow.py` did the same with a 300s TTL after its 5-step loop. Take the
timestamp at the moment you store.
`test_caches_stamp_their_ttl_after_the_probe` pins both.

The sibling trap is **mutating the stored dict**. Storing `res` and then
writing `res['cached'] = False` edits the object now living in the cache, so
the next hit returns `cached: false`. Either build the payload without the
flag and add it on the way out, or store a copy. This hit
`api/dashboard.py::_backtest` even after it was fixed in `api/alphazoo.py`.
`test_dashboard_backtest_hit_reports_cached_true` and
`test_alphazoo_hit_and_miss_return_the_same_fields` pin it.

**Cache keys must be injective.** A key built by joining `k="v"` pairs is
injectable: `connection='x"|host="y'` produced the same key as
`{connection:'x', host:'y'}` and served one caller the other's cached broker
payload. Hash a canonical JSON encoding instead
(`api/connectors.py::_args_cache_key`). The same applies to any user-supplied
string used verbatim as a key (`api/skills.py` now hashes and validates the
skill name). Pinned by `test_cache_keys_are_hashed_not_string_joined`.

**Invariant 27 — never hardcode `/a0/…`; resolve paths through
`vibe_trading_bin`.** `api/sync_mcp.py` once wrote `config.json` to
`/a0/usr/plugins/vibe_trading/config.json` while
`vibe_trading_bin.effective_config()` read a `__file__`-relative one, and
`hooks.py` hardcoded `/a0/usr/settings.json` in two more places. Inside the
container all four agree, so every check passed; on a checkout, a different
mount, or any non-`/a0` install the writer and the readers pointed at
**different files** and a Settings save was silently discarded.

| Need | Call |
|---|---|
| `usr/settings.json` | `_bin.settings_path()` |
| This plugin's `config.json` | `_bin.user_config_path()` |
| `default_config.yaml` | `os.path.join(PLUGIN_ROOT, 'default_config.yaml')` |

`settings_path()` prefers the framework's own
`helpers.settings.SETTINGS_FILE`, then walks up from `PLUGIN_ROOT` to
`<app>/usr/settings.json`, and only falls back to the `/a0` literal as a
documented last resort. `user_config_path()` sits next to
`default_config.yaml` by construction, so the writer and every reader agree
without two independently hardcoded strings.
`test_config_paths_are_not_hardcoded_to_the_container` fails if a container
literal reappears in `hooks.py` or `api/sync_mcp.py`.

## Shipped-file manifest lives in hooks.py (2026-09-26)

`execute.py` and `hooks.self_check()` used to carry independent
copy-pasted required-file lists. They had already drifted: the list named 24
files while the plugin ships 51, so `api/dashboard.py`, `api/shadow.py`, all
but two webui pages, `version_sync.py` and two of three extensions went
unchecked while the health check still printed "all required files present".

**Invariant 20 — `hooks.REQUIRED_FILES` / `hooks.API_HANDLERS` are the single
source of truth.** Add new handlers and pages there; `check_required_files()`
also folds in the `webui:` list from `plugin.yaml`, so a page declared in the
manifest but missing on disk is a failure (it renders as a dead tab).
`test_shipped_file_manifest_is_complete` fails if any shipped
`.py/.html/.js/.css` under `api/` or `webui/` is absent from the manifest.

---

# Production Readiness Audit — 2026-09-28 (external, read-only)

Full-code audit of the plugin (~6.2k LOC Python + webui + extensions), triggered by
an operator request to reach production-ready standards. **Constraints honoured:
no project file was created, modified, moved, or deleted except this audit
section; no process was started, signalled, or interfered with; no test suite or
plugin script was executed (execute.py/tests mutate production state — known
pollution); no network calls.** `config.json` was key-inventoried only (no
secret values read or quoted; it contains none). Nested repo HEAD at audit
time: `900439d` (v0.1.15 line, untagged).

Severity: **P1** = production blocker / correctness or stability risk live today;
**P2** = latent bug or degraded behaviour under realistic conditions; **P3** =
cosmetic / dead code / doc drift.

## Summary

| # | Sev | File | Finding |
|---|-----|------|---------|
| 1 | P1 | api/portfolio.py | Blocking `subprocess.run` inside async handler freezes the entire A0 event loop up to 240s |
| 2 | P1 | api/loader_health.py (+7 handlers) | Cold MCP server boot **per tool call** — 13 boots per loader probe, ~15 min worst-case bench |
| 3 | P1 | api/shadow.py:247-266 | `report_html` reads ANY absolute path ≤2MB and returns it to any API caller (arbitrary file read) |
| 4 | P1 | api/watch.py:242-263 | `watch_rules.json` read/write outside `_rules_lock` after a long await → lost update, silent rule erasure |
| 5 | P1 | api/tools.py:97, api/shadow.py:115 | Cache timestamp captured **before** the probe → cache immediately stale after any slow probe |
| 6 | P2 | hooks.py:215 vs :308 | `data_cache` truthy-set mismatch ("True" missing in status) → status reports false while env is set |
| 7 | P2 | api/research_goals.py | Wildcard cache invalidate is a no-op (`goal\|` keys can never match `.*` wildcard rules) |
| 8 | P2 | api/journal.py | Config read is XOR (config.json OR defaults, no merge) — diverges from risk_guard's `effective_config()` |
| 9 | P2 | api/sync_mcp.py | Non-atomic `config.json` write + no override-key whitelist + no file locking (crash = lost mcp_command pin) |
| 10 | P2 | banners/_10_vibe_trading_discovery.py | `_is_enabled()` uses no-merge `get_plugin_config`; `execute()` blocks the banner pipeline up to 6s |
| 11 | P2 | hooks.py:36,41; api/*.py | Bare `import version_sync`/`from api import tools` depend on sys.path mutation — namespace-shadowing hazard |
| 12 | P2 | api/watch.py, research_goals.py, journal.py | Sync file I/O in the event loop on the flaky 9p mount (stat-wedge freezes all turns) |
| 13 | P2 | dashboard, swarms, journal(_upload), alphazoo | Uncaught `int()`/`float()` conversions → HTTP 500 on malformed input |
| 14 | P2 | api/tools.py:62 (+ all probes) | `StdioServerParameters(args=[], env=None)` ignores configured `mcp_args`/env — probe ≠ registered entry |
| 15 | P2 | execute.py:275, return 0 | `verify-resolver` runs the full side-effecting health check first, then always exits 0 |
| 16 | P2 | api/dashboard.py `_backtest` | Cache key = run_dir only, 24h TTL → stale results served after re-run; no force flag |
| 17 | P3 | api/alphazoo.py | Cached bench hit reports `cached: false` (stale inner flag wins dict spread) |
| 18 | P3 | api/journal.py `_summary_from_rows` | Median is upper-middle element — wrong for even row counts |
| 19 | P3 | api/watch.py:139-143 | Duplicate dead scan loop in `extract_last_close` |
| 20 | P3 | risk_guard.py:105 | `VIBE_TRADING_REQUIRE_CONFIRMATION` env var read but never written by `hooks._build_mcp_entry` |
| 21 | P3 | api/risk_guard.py TIER_DESCRIPTIONS | `paper` text describes order execution the upstream MCP server does not expose |
| 22 | P3 | api/journal.py, journal_upload.py | `datetime.utcnow()`/`utcfromtimestamp()` deprecated (Python 3.12) |
| 23 | P3 | api/deep_dive.py | `hit['_cached'] = True` mutates the shared cached object in place |
| 24 | P3 | api/connectors.py | Cache keys built by string format without escaping — collision possible |
| 25 | P3 | api/skills.py | Cache key cardinality unbounded + user-controlled (`skills.load.<name>`) |
| 26 | P3 | api/risk_guard.py `_call_tool` | Error strings passed through untruncated (other handlers cap at 300 chars) |
| 27 | P3 | api/dashboard.py:293 | Error message lists actions but omits `patterns` |
| 28 | P3 | api/swarms.py | Negative `wait_seconds` accepted → negative inner timeout → immediate confusing failure |
| 29 | P3 | AGENTS.md config key list | Canonical key list missing `gildata_token`, `gildata_base_url`, `trade_journal_path`, `auto_load_uploads` (all present in default_config.yaml AND config.html — DOX drift only) |
| 30 | P3 | api/tools.py:16, stats.py, dashboard.py, journal.py, skills.py | Unused `import shutil` (leftover from pre-resolver era; invariant 18 test correctly ignores plain imports) |
| 31 | P3 | extensions/.../vibe-trading-backtest-card.js | "Add to Shadow Account" button opens plugin settings, not shadow.html (UX quirk) |
| 32 | P3 | webui/dashboard.js | `loading` flag mixes `0`/`true` types (cosmetic) |

## P1 findings — detail

### 1. Event-loop freeze: blocking `subprocess.run` in `api/portfolio.py`
`_run_cli` calls `subprocess.run(..., timeout=90/240/30)` **directly inside
`async def process()`** — no `asyncio.to_thread`, no executor. Every
refresh/summary/sources click blocks the **shared A0 event loop** for the full
CLI runtime (cold venv CLI 5–20s, refresh up to 240s). On this host the hazard
is amplified: the 9p mount wedges D-state under stat storms
([[9p-wedged-stat-freezes-all-turns]]), and a wedged loop here freezes *every*
open chat, not just the portfolio page. This is the single worst stability
finding in the plugin.

**Fix:** wrap in `await asyncio.to_thread(subprocess.run, ...)` (the framework
convention per the v2.5 plugin contract), or convert to
`asyncio.create_subprocess_exec`. The same audit pattern applies to the banner
extension's `_ex.submit(...).result(timeout=6.0)` (finding 10), which blocks a
framework thread rather than the loop but stalls first paint by up to 6s.

**Also in `_run_cli`:** it returns `ok: True` whenever stdout is non-empty even
when `exit_code != 0` — CLI failures are masked as data. Check `returncode`
first and attach stdout as a detail field.

### 2. Cold MCP server boot per tool call (8 handlers)
Every handler spawns a fresh `stdio_client` + `ClientSession` per tool call:
`dashboard._call_tool`, `loader_health` (13 probes × boot each,
`Semaphore(4)`), `swarms`, `shadow` (5 sequential boots per run_loop),
`deep_dive` (4 concurrent boots per fetch), `alphazoo` (`_bench`: up to
5 zoos × 3 samples = 15 sequential boots ≈ 15 min worst case), `connectors`,
`portfolio._call_tool`. Only `api/tools.py` caches its probe (15s), and
`stats` reuses it (invariant 7, correct).

Cold start is 8–25s (invariant 1), so a dashboard page issuing 3 tool calls
waits 30–75s; the loader-health probe is effectively a 13× server-start storm.
The long-term fix is a **shared long-lived stdio session** (a small connection
manager module at plugin root, `vibe_trading_mcp_session.py`, respawn-on-death,
one `init_timeout` on boot and per-call `call_budget` thereafter), with the
per-call boot retained only as a fallback. Interim mitigations, cheapest first:
- `loader_health`: batch all 13 probes through **one** session (`list_tools`
  already returns everything needed to grade most loaders).
- `alphazoo._bench`: one session for the whole bench loop; cap
  `zoos × sample_per_zoo` products server-side.
- `shadow.run_loop` / `deep_dive`: one session per action, not per step.

### 3. Unscoped absolute-path read in `api/shadow.py`
`_read_report_html(path)` opens any absolute path the request supplies (cap
2MB) and returns the contents to the API caller. The shadow page needs its own
report dir, nothing more. `GET`-style POSTs to `/api/plugins/vibe_trading/shadow`
with `action: report_html` and `path: /a0/usr/settings.json` would return
framework API keys to any authenticated WebUI caller. Fix: resolve the path,
then require `os.path.realpath(p).startswith(os.path.realpath(REPORT_DIR) + os.sep)`
before reading; reject symlink escapes. This is the only security-class finding.

### 4. Lost-update race in `api/watch.py`
`_check()` (line 242) reads `watch_rules.json` without `_rules_lock`, and the
mutation path awaits tool calls **between** read and `_write_watches(watches)`
(line 262, outside the lock). Two concurrent requests (a triggered rule firing
while the user adds a rule) interleave: the add is erased on write-back. The
lock exists but only covers the synchronous add/remove RMW. Fix: hold the lock
across the whole check-and-write sequence (it is a threading.Lock, so wrap the
await in `asyncio.to_thread` with the lock held inside the thread fn, or
convert the lock to an `asyncio.Lock` held across the mutation window). Also:
corrupt `watch_rules.json` is silently treated as empty and then overwritten —
quarantine the bad file (rename `*.corrupt`) before resetting, matching the
SkillOpt staging-quarantine pattern.

### 5. Cache timestamp taken before the probe
`api/tools.py:85-98`: `now = time.time()` is captured, then under the lock the
double-check reuses the **first** `now`, and after the probe finishes
`_CACHE["fetched_at"] = now` — a value captured before a probe that itself may
run 25–45s. With a 15s TTL, the very next caller re-probes (another cold boot),
defeating the cache exactly when it matters. `api/shadow.py:115` repeats the
bug with a 300s TTL and runs up to ~410s — the cache can literally never hit on
slow runs. Fix: stamp `_CACHE["fetched_at"] = time.time()` **after** the probe
returns.

## P2 findings — detail (condensed)

- **6. truthy-set mismatch** — `hooks.py:215` accepts `"True"` (so a YAML
  boolean `True` sets `VIBE_TRADING_DATA_CACHE=1`), `:308` does not, so the
  status panel reports the cache off while the server actually has it on.
  Extract one shared `_truthy()` helper; pin with a test.
- **7. `|`-namespace wildcard invalidate is a no-op** — `vibe_trading_cache.invalidate()`
  requires the argument to end `.*` and stored keys to contain `.`;
  `research_goals.py` passes `'research_goals.goal|*'`. Fix either the call
  site (dot-namespace keys) or extend the wildcard contract to the `|`
  namespace; today each per-goal save leaves stale goal detail cached ≤30s.
- **8. journal config XOR-merge** — `_read_user_journal_path`/`_auto_load_uploads`
  read `config.json` and fall back to `default_config.yaml` as a *file-level*
  XOR instead of key-level merge. Benign today (config.json lacks the keys) but
  breaks the moment a user overrides one key in config.json and the default
  matters for the other. Use `_bin.effective_config()` as risk_guard already
  does.
- **9. non-atomic config.json write** — `sync_mcp.py` `open(path, "w")` with no
  tmp+`os.replace` (contrast `hooks._set_settings_delta`, which does it right),
  no whitelist of override keys, no lock. A crash mid-write loses the
  load-bearing `mcp_command` pin. Fix: tmp+`os.replace`, whitelist against the
  DOX canonical key list, best-effort `fcntl`/`msvcrt` lock or serialize
  through a plugin-level asyncio.Lock.
- **10. banner** — `_is_enabled()` via framework `get_plugin_config` (known
  no-default-merge gotcha; benign today because config.json carries
  `mcp_enabled: true`, but a future config.json without that key hides the
  banner); `execute()` blocks the framework banner pipeline up to 6s per
  welcome render for a probe that cannot succeed within 3s after a restart
  (cold boot 8–25s). Consider a cached last-known probe result file instead of
  a live probe on the render path.
- **11. sys.path / namespace shadowing hazard** — hooks.py does bare
  `import version_sync` / `import vibe_trading_bin`; every api handler does
  `sys.path.insert(0, PLUGIN_ROOT)`. Safe only while vibe_trading is the sole
  runtime plugin mutating sys.path with a colliding top-level name. A second
  plugin shipping `api/` or `hooks.py` on sys.path would win by insertion
  order. Prefer explicit `importlib` resolution from `__file__`-derived paths,
  or keep the framework's synthetic-module loader contract in mind (extension
  classes are NOT in sys.modules — patching them canonically is a silent
  no-op, see [[extension-synthetic-class-gotcha]]).
- **12. sync I/O on 9p** — watch/goals/journal/sync_mcp do blocking
  `open()/json.load()` in async handlers. Given the documented 9p stat-wedge
  behaviour on this host, move all state-file I/O to `asyncio.to_thread` (or
  the bounded `files.exists` pattern the framework now uses).
- **13. unvalidated numeric input** — `int(payload.get('top_n') or 10)`
  (dashboard), `int(limit/wait_seconds)` (swarms), `int(size_bytes or 0)`
  (journal_upload), `float(pnl_pct or 0.0)` on CSV rows (journal),
  `int(sample_per_zoo or 3)` (alphazoo — raised in the cache-key helper before
  any validation). All produce an unhandled ValueError → 500. Wrap in
  try/except returning a 200 with `{"success": false, "error": ...}`.
- **14. probe fidelity** — every probe builds
  `StdioServerParameters(command=cmd, args=[], env=None)`, ignoring configured
  `mcp_args` and the env block that `hooks._build_mcp_entry` registers. A
  server whose behaviour depends on `MARKET_DATA_ORDER_*` or keys probes
  differently than it runs. Fix: route all probes through one
  `_bin.build_probe_params(cfg)` helper that mirrors the registered entry.
- **15. execute.py** — `verify-resolver` dispatches at line 275 *after* the
  full health check (writes settings.json + plugin.yaml, 45s stdio probe) and
  `return 0` unconditionally, so CI/ops cannot trust the exit code. Dispatch
  diagnostic subcommands first, and `sys.exit(0 if ok else 1)` from
  `verify_resolver()`'s result.
- **16. backtest cache staleness** — cache key is run_dir only with a 24h TTL;
  a re-run into the same dir serves the old metrics for up to a day. Include
  the run_dir's mtime/size in the key (the `effective_config()` memo trick) or
  expose a force flag on the dashboard button.

## Optimization opportunities (ranked by expected impact)

1. **Shared MCP session manager** (finding 2) — removes 8–25s × N cold boots
   per action. Biggest UX and stability win; also cuts container memory churn
   (each boot imports 74 tool modules).
2. **`asyncio.to_thread` for portfolio CLI + journal/watch file I/O**
   (findings 1, 12) — eliminates the loop-freeze class on this 9p-fragile host.
3. **loader_health single-session batch** — 13 boots → 1.
4. **alphazoo bench single-session + product cap** — 15 boots → 1, and bound
   the worst case.
5. **Cache-stamp fix** (finding 5) — makes the existing 15s/300s caches
   actually effective at zero risk.
6. **shadow report_html scoping** (finding 3) — security hardening, small diff.
7. **Backtest cache key including content mtime** (finding 16) — removes the
   only stale-data path a finance user can act on.

## What is correct (verified)

- Version lockstep 0.1.15 across plugin.yaml, dashboard.js versionLabel,
  page-head extension, and the other static sites (invariant 13).
- `hooks.REQUIRED_FILES`/`API_HANDLERS` complete vs. the tree (invariant 20).
- Invariant 16 page pattern: all 13 webui pages load `alpine.min.js` exactly
  once and last.
- Invariants 17/18/19 honoured across handlers (`vibe_trading_cache`,
  `vibe_trading_bin`, `call_budget`) — risk_guard's `effective_config()` use is
  the model journal.py should copy.
- v2.2 contracts (banner `execute(banners, **kwargs)`, extension get_tool_message_handler)
  and the v2.5 `createActionButton` migration in the backtest card.
- `hooks._set_settings_delta` writes settings.json atomically (tmp + os.replace) —
  note this is the pattern sync_mcp.py is missing.
- `scripts/check_v22_contract.py` — no issues found.
- webui/shared.js + dashboard.js — clean; export/import prefs round-trip works.
- The backtest message card (extension) parses defensively and falls back to
  the default renderer on any unrecognised payload.

## Remediation status (2026-09-28 — closed over TWO passes; read this before trusting the table)

The audit findings were fixed in two passes. The first pass wrote this table
and declared all 32 closed. **Re-verification against the actual tree found
that pass had shipped new breakage**, including five handlers that crashed on
import. The table below is the state after the second pass, and every row was
checked against the source, not against the first pass's own claims.

Guard: `pytest usr/plugins/vibe_trading/tests/test_plugin_internals.py -q`
(**149 pass**, 2 skipped). `tests/test_mcp_pool_live.py` proves the session
pool against a real stdio MCP server (**27 pass**) — it is hermetic (it writes
its fake registration into a throwaway settings file under the temp dir by
rebinding `_bin._SETTINGS_PATH`, so it never touches the real
`usr/settings.json`) and safe to run at any time.

### A THIRD pass found four more defects the first two missed (2026-09-29)

A dedicated adversarial review — told explicitly to assume the test suite was
incomplete — found four issues that 125 passing tests had not covered. **All
are fixed.** The important one is first: it is a *correctness* bug on a finance
surface, not a robustness nit.

| Defect | Severity | Fix | Pinned by |
|---|---|---|---|
| **`parse_tool_result` never read `is_error`.** The MCP spec requires a tool that *raised* to come back as a **successful protocol response carrying `isError: true`**, with the message in `content`. Reading only `content` meant every upstream failure was reported as `ok: True`. Consequences: `loader_health` graded a failing loader as **healthy** (its `fail_count` was structurally 0 for tool-level errors, so a board could read 13/13 green with every loader broken — expired API key, upstream regression, network down), a **failed backtest was written into the 24h cache** and served to the user as a green result, and a raw `ValueError: no API key configured` reached the page as if it were data. Verified directly: `CallToolResult(is_error=True)` → `{'ok': True, ...}` before the fix | **P1** | `is_error` is honoured; the upstream message becomes `error`, `data` is withheld, and `structured_content` is no longer silently dropped when there is no text block | `test_parse_tool_result_honours_the_mcp_is_error_flag` (constructs a real `CallToolResult`), `test_loader_health_cannot_report_a_failed_loader_as_healthy` |
| **A cancelled cold boot permanently burned a pool slot.** `acquire()` cleaned up with `except Exception`, but `asyncio.CancelledError` is a **`BaseException`** and is not caught. A caller cancelled inside the 8–25s start window (a client disconnect mid-boot) left the session in `_sessions` with `busy=True` forever: `_reap` skips busy sessions, `release()` never ran because `acquire()` never returned, and the worker task kept a live server subprocess alive. After `POOL_MAX` such cancellations the pool was **permanently saturated** — every later call returned "all 3 warm MCP sessions are busy" until restart | **P1** | Explicit `except asyncio.CancelledError` removes the session, closes it, and re-raises | `test_pool_releases_the_slot_when_a_cold_boot_is_cancelled` |
| **An already-expired caller still booted a server.** The boot budget had a `max(1.0, …)` floor and no expiry check, so a caller past its deadline spawned the full 74-module server, gave it 1s, timed out, and then paid the `aclose()` unwind this plugin has measured at up to **53s** — while still holding the pool lock, stalling every other caller | P2 | Expiry guard before the boot, plus a hard `_MAX_BOOT_S` ceiling per boot | `test_pool_does_not_boot_a_server_for_an_expired_caller` (AST-based: a `if False:` mutation still leaves the message text behind) |
| **A malformed tuning env var broke the whole plugin.** `int(os.environ.get('VIBE_TRADING_MCP_POOL', '3'))` runs at **import** time, and eleven handlers load `vibe_trading_mcp` in their own module bodies. `VIBE_TRADING_MCP_POOL=3x` raised `ValueError` during import → HTTP 500 for **eleven endpoints at once**. The DOX actively tells users to tune these variables | P2 | `_env_num()` coerces and falls back to the default | `test_pool_env_tuning_vars_cannot_break_the_module_import` |

**Standing caveat: this plugin is NOT "bug free" and was never verified as
such.** Two passes declared "all findings closed" while shipping new breakage;
a third pass found four more the moment it was asked to assume the tests were
incomplete. Treat every "fixed" table here as "fixed as of that date and not
re-verified since". The honest claim is narrower: the defects that have been
*looked for* are fixed, each with a mutation-checked guard.

### Known-remaining issues — CLOSED in a fourth pass (2026-09-29)

The list below was written by the third pass as "found, not fixed, out of
scope". The fourth pass fixed every entry. Nine items, all mutation-checked.

| Was | Severity | Now | Pinned by |
|---|---|---|---|
| `shadow._allowed_report_roots` allow-listed the whole `PLUGIN_ROOT`, so `config.json` — every API token in cleartext — was still readable via `action: report_html` | P2 (security) | A deny-list applied to the **resolved** path: `config.json`, `default_config.yaml`, `.env*`, `settings.json`, `watch_rules.json` are never served, and real report paths still are | `test_shadow_report_html_never_serves_the_plugins_secret_store` |
| `execute.py` did `sys.path.insert` + bare `import hooks` / `import vibe_trading_bin` | P1 (invariant 26) | Resolved through `vibe_trading_loader`. The Plugins UI runner imports this file **in-process**, so the duplicate `vibe_trading_bin` — the exact failure that made the live pool test spawn the real server — was live, not theoretical | `test_execute_script_resolves_modules_by_absolute_path` |
| `execute.py` built its own `stdio_client` (invariant 22) | P1 | The health probe routes through the shared pool and shuts it down, so a CLI run no longer pays a private 8–25s cold boot and does not strand a server subprocess | same |
| `shadow._run_loop` hashed the **whole** journal file inline in `async def`; `report_html` did realpath/stat plus a 2MB read inline | P2 (invariant 23) | Both via `asyncio.to_thread` | `test_shadow_and_risk_governance_io_runs_off_the_event_loop` |
| `risk_guard._governance` did a `listdir` plus up to 6 file reads inline | P2 | `to_thread` | same |
| `risk_guard._check_broker` used a raw user string as a cache key | P2 | Hashed, like the connectors/skills keys | `test_risk_guard_hashes_its_broker_cache_key` |
| `journal._entries` keyed the cache on the **raw** input, so an arbitrary string became a cache key and a hit could serve a response built for a different limit | P2 | Coerce, clamp, then key | `test_journal_entries_key_is_coerced_before_use` |
| `journal_upload` stamped filenames at second resolution, so two uploads of the same name inside one second silently overwrote each other | P2 | Millisecond stamp plus an existence check | `test_journal_upload_filenames_cannot_collide_within_a_second` |
| `watch._remove` discarded the write result — a failed write reported `success: True` while the rule stayed on disk | P2 | The write result is checked and reported | `test_watch_remove_reports_a_failed_write` |
| `swarms` with `wait_seconds=0` produced `inner=0`, so `wait_for` cancelled the call instantly, the pool called the session failed, and it re-booted the whole server to repeat the guaranteed failure | P2 | `inner` has a 30s floor; `run_swarm` with `wait_seconds=0` still returns immediately | `test_swarms_wait_seconds_zero_does_not_force_a_server_reboot` |
| The banner's prober was `while True` + `loop.call_later(TTL, loop.stop)`, which returns to the top and probes **again** — contradicting the comment right below it. A permanent daemon thread booting a 74-module server every 15 minutes forever, on a private loop the WebUI never shared | P2 | One probe, then exit | `test_banner_prober_runs_once_and_exits` |

### Two open items, measured 2026-09-29 — BOTH NOW IMPLEMENTED

Both were re-investigated with measurements rather than left as prose. The
first one I had **called** unfixable in-plugin; that was wrong, and the
measurement below says why. The fix and its new invariants are in
**Resolver memoisation + shared probe cache** above.

**1. `api/tools.py` keeps its cache in a module-level dict — FIXABLE, ~5 lines.**

The router loads `api/tools.py` under the bare name `tools` and does not
register it in `sys.modules`, so the router's copy and the loader's copy are
two objects and each holds its own `_CACHE`. Measured:

```
same object                        : False
router _CACHE is loader _CACHE     : False
vibe_trading_bin    shared         : True     <-- via the loader
vibe_trading_mcp    shared         : True     <-- via the loader
```

So only state stored in `tools.py` itself is split. **I previously wrote that
this "cannot be fixed from inside a plugin". That is wrong.** The duplicate
*module* is the framework's doing, but the duplicate *state* is the plugin's
choice: `vibe_trading_cache` is already shared by both instances because both
reach it through the loader. Moving `_CACHE`/`_CACHE_TTL_SECONDS` there makes
`/stats` and `/tools` share one probe again, restoring invariant 7 as written.
Caveat: `vibe_trading_cache` is TTL-based, not asyncio.Lock-based, so the
double-checked locking that prevents a thundering herd on a cold boot has to be
kept (a `threading.Lock` in the handler is fine — it is only held across an
`await`, never across threads doing I/O).

**2. The resolver makes ~400 filesystem probes per call — the real item.**

Not "~6 synchronous reads". Measured per call, on this host:

| Call | Cost | Why |
|---|---|---|
| `effective_config()` | 0.035 ms | memoised on mtime+size; 2 `os.stat` |
| `registered_mcp_entry()` | 0.398 ms | re-reads `usr/settings.json` (2.2 KB) every call, **not** memoised |
| `shutil.which()` | **7.9 ms** | **408 `os.path.exists()` probes** across 42 PATH entries |
| `resolve_mcp_command()` | **11.1 ms** | calls `which` |

`resolve_mcp_command()` is called **once per handler request** in 12 of 13
handlers and twice in `risk_guard.py` — so a single uncached page load pays
~11 ms locally, and `risk_guard` pays it twice. Directory enumeration is the
operation a network filesystem slows most, so on the 9p mount the documented
"9p is fragile" hazard applies directly: at 5× the metadata penalty this is
~55 ms per call, at 20× (contended) ~220 ms — per handler, on the event loop,
on the request path.

Recommended order:
1. Memoise `registered_mcp_entry()` on the same mtime+size key
   `effective_config()` already uses (trivial, ~6 lines, removes a per-request
   re-read).
2. Memoise the `_resolve()` result, keyed on the config key that is actually
   read, with a short TTL (~5–15 s). This is the one that removes the 408
   probes.
3. Optionally move the resolution into `asyncio.to_thread` at the call sites,
   so even a cold miss cannot block the loop. This is the belt-and-braces fix
   and should be last, because 1+2 make misses rare.

All three are implemented; the measured result and the new invariants are
recorded under **Resolver memoisation + shared probe cache** below.

### Sixth pass (2026-09-30) — one P1 that the previous pass INTRODUCED

A fresh adversarial scan, run against the explicit instruction to assume the
143 tests were incomplete, found five issues. The first is the important one,
because **pass five created it**.

| Defect | Severity | Fix | Pinned by |
|---|---|---|---|
| **`api/tools.py` held a `threading.Lock` across an `await`** — a permanent event-loop deadlock. Pass five moved the probe result into the shared cache and changed the lock to `threading.Lock` on the reasoning that it was "never held across file I/O". It IS held across an `await` (the probe). `/stats` acquires it and suspends; `/tools` with `force=True` skips both cache *reads* but still enters the lock and calls `threading.Lock.acquire()` on the single loop thread. The loop blocks, and the only holder can never resume because resuming it needs the loop that is now blocked. `webui/config.html` fires exactly those two requests concurrently via `Promise.all`, so the Settings refresh button triggers it on demand | **P1** | Back to `asyncio.Lock` entered with `async with` — it suspends the waiter instead of blocking the thread. Reproduced as a real hang before fixing | `test_concurrent_tools_probe_does_not_deadlock_the_event_loop` (behavioural, with a timeout, because the failure mode is a hang), `test_tools_lock_is_entered_asynchronously` |
| The pool's expired-caller `raise` sat **after** `append`/`busy=True` and **before** the try/except that unwinds, leaking a `busy=True` session exactly as the CancelledError branch does. Reachable whenever a caller has looped (pool full → sleep → reap frees a slot) and its budget drains: `deep_dive` fires 4 concurrent calls at `POOL_MAX=3`, `loader_health` fires 13 | P2 | The expiry guard now runs **before** the session is appended | `test_pool_expired_caller_does_not_leak_a_busy_session` |
| `_serve`'s cancel branch re-raised without settling the in-flight future. That item was already removed by `queue.get()`, so `_drain` cannot reach it and the caller sat on `wait_for(fut, outer)` for its whole budget (up to 136s for a backtest). The transport-error branch always did settle it; only cancel leaked | P2 | Settle the in-flight caller, then re-raise | `test_pool_settles_the_inflight_caller_when_the_session_is_cancelled` |
| `dashboard._run_dir_stamp` is a recursive `os.walk` that stats every file, and it runs **before** the cache lookup — so even a cache hit paid for it. Directory enumeration + stat storms are what wedge this host's 9p mount (invariant 23) | P2 | `async` + `asyncio.to_thread`, awaited at both call sites | `test_dashboard_run_dir_walk_runs_off_the_event_loop` |
| `hooks._set_settings_delta` had no lock, and `mcp_servers` is a **shared** framework key: `_set_current_mcp_servers` replaces the whole map, so an interleaved write drops another plugin's registration. The fallback path also never refreshed the framework's process-global settings cache, so a later write anywhere rebuilt the file from the stale map and re-deleted our entry | P2 | An `RLock` around the read-modify-write, plus a cache refresh after the fallback write | `test_settings_read_modify_write_is_serialised` |

**The lesson, and it is the same one as pass three.** Pass five's test
*asserted the bug in*: `assert 'threading.Lock' in src` / `assert
'asyncio.Lock' not in src`, with a comment saying the lock is never held
across I/O. I wrote a guard that made the correct fix fail. A test that
encodes a **reasoning error** as an assertion is worse than no test, because
the next reader trusts it.

So the fix came in two parts: the lock type was corrected, and a
**behavioural** test was added that runs the real shape and requires both
callers to finish. Source greps pin structure; they cannot tell a working
lock from a deadlock.

**The other lesson: the guards that missed.** `test_state_file_io_runs_off_the_event_loop`
enumerates four files by name and never gained `dashboard.py`. Hand-kept file
lists rot silently. Prefer an assertion that would catch a new offender
anywhere — a tree-wide scan for `os.walk`/`open`/`subprocess` inside `async
def` — over a per-file checklist.

### Still open (accepted, documented)

- Three sync helpers (`dashboard._resolve_mcp_cmd`, `deep_dive._mcp_cmd`,
  `skills._mcp_cmd`) still do the ~408-probe scan inline on a memo miss. Since
  negatives are deliberately never cached, on a host without the upstream that
  is every request. They are one call deep from an async path; converting them
  means a thread hop per call. Recorded rather than silently left.
- `outer` bounds `acquire()` but not the total request: a cold boot is capped
  at `_MAX_BOOT_S = 90`, so worst case is `90 + budget`, not the documented
  `outer`. Bounded, but the documented bound is wrong.


Both "still open" items above are now closed. Measured before/after:

| Call | Before | After |
|---|---|---|
| `resolve_mcp_command()` (resolvable pin) | ~11.1 ms | **0.053 ms** (~210×) |
| `resolve_mcp_command()` (upstream NOT installed) | ~11.1 ms | ~11.1 ms — **deliberate**, see below |
| `registered_mcp_entry()` | 0.398 ms | ~0.035 ms |
| `resolve_mcp_command_async()` on a slow scan | 300 ms loop stall | **18 ms** loop stall |

**Invariant 28 — the resolver memo is keyed on every input it reads, never on
time alone.** `vibe_trading_bin._resolve()` keys on the basename, the config
values for the consulted keys, whether settings are consulted, the registered
command, the resolved MCP peer (the CLI path prefers the MCP pin's sibling, so
that result is an input too), and `PATH`. Editing `mcp_command`, re-running
`hooks.install()`, or changing `PATH` all miss and re-resolve. A plain TTL
would let a user edit the pin and have the plugin keep spawning the old binary
— the exact "two binaries behind one registration" failure invariant 18
exists to prevent. The 15s TTL is a **backstop only**, for a binary appearing
or disappearing under an otherwise-identical key.

**Negative results are never memoised.** A miss is usually transient (venv
being written, bind mount not landed, user mid-install); caching `None` would
report a plugin that becomes healthy within the TTL as broken for the whole
window. The cost is that a host without the upstream still pays the full scan
per request — which is what step 3 below is for.

**`registered_mcp_entry()` is keyed on settings.json's `(mtime_ns, size)`**,
like `effective_config()`. A settings write invalidates it on the next call
with no TTL to expire. `invalidate_caches()` is called explicitly by
`hooks._set_current_mcp_servers()` and by `sync_mcp._persist_overrides()` —
belt-and-braces for same-second rewrites where mtime granularity can leave the
stamp unchanged, and for a Settings save that would otherwise look like it did
nothing.

**Async handlers must use `resolve_mcp_command_async()`.** It is
`asyncio.to_thread(resolve_mcp_command)`. The three *sync* helpers
(`dashboard._mcp_cmd`, `deep_dive._mcp_cmd`, `skills._mcp_cmd`) still call the
sync form on purpose: they are one call deep from an async path, and a thread
hop per call would cost more than the single scan it replaces.

**The tools probe result moved to `vibe_trading_cache`.** `api/tools.py` no
longer holds a module-level `_CACHE` dict. Measured before: the router's copy
and the loader's copy were different objects, so a `/stats` call could not see
### Resolver memoisation + shared probe cache (fifth pass, 2026-09-29)

Both "still open" items from the fourth pass were closed here. Measured
before/after:

| Call | Before | After |
|---|---|---|
| `resolve_mcp_command()` (resolvable pin) | ~11.1 ms | **0.053 ms** (~210×) |
| `resolve_mcp_command()` (upstream NOT installed) | ~11.1 ms | ~11.1 ms — **deliberate**, see below |
| `registered_mcp_entry()` | 0.398 ms | ~0.035 ms |
| `resolve_mcp_command_async()` on a slow scan | 300 ms loop stall | **18 ms** loop stall |

**Invariant 28 — the resolver memo is keyed on every input it reads, never on
time alone.** `vibe_trading_bin._resolve()` keys on the basename, the config
values for the consulted keys, whether settings are consulted, the registered
command, the resolved MCP peer (the CLI path prefers the MCP pin's sibling, so
that result is an input too), and `PATH`. Editing `mcp_command`, re-running
`hooks.install()`, or changing `PATH` all miss and re-resolve. A plain TTL
would let a user edit the pin and have the plugin keep spawning the old binary
— the exact "two binaries behind one registration" failure invariant 18
exists to prevent. The 15s TTL is a **backstop only**, for a binary appearing
or disappearing under an otherwise-identical key.

**Negative results are never memoised.** A miss is usually transient (venv
being written, bind mount not landed, user mid-install); caching `None` would
report a plugin that becomes healthy within the TTL as broken for the whole
window. The cost is that a host without the upstream still pays the full scan
per request.

**`registered_mcp_entry()` is keyed on settings.json's `(mtime_ns, size)`**,
like `effective_config()`. A settings write invalidates it on the next call
with no TTL to expire. `invalidate_caches()` is called explicitly by
`hooks._set_current_mcp_servers()` and by `sync_mcp._persist_overrides()`.

**Async handlers must use `resolve_mcp_command_async()`.** It is
`asyncio.to_thread(resolve_mcp_command)`. The three *sync* helpers
(`dashboard._mcp_cmd`, `deep_dive._mcp_cmd`, `skills._mcp_cmd`) still call the
sync form on purpose: they are one call deep from an async path, and a thread
hop per call would cost more than the single scan it replaces. (The sixth pass
records that this reasoning has a limit — see Still open.)

**The tools probe result moved to `vibe_trading_cache`.** `api/tools.py` no
longer holds a module-level `_CACHE` dict. Measured before: the router's copy
and the loader's copy were different objects, so a `/stats` call could not see
the entry `/tools` had just populated and invariant 7 was false across the two
endpoints. The per-instance lock became a `threading.Lock` (never held across
file I/O) and now only prevents a cold-boot stampede within one process.

Pinned by `test_resolver_memo_cannot_serve_a_stale_command_pin`,
`test_resolver_memo_never_caches_a_negative`,
`test_registered_entry_memo_is_keyed_on_the_file_stamp`,
`test_writers_invalidate_the_resolver_memos`,
`test_tools_probe_result_lives_in_the_shared_cache_not_module_globals`.
All five are mutation-checked, including a mutation that reverts the memo key
to time-only and one that restores negative caching.

> **Superseded in part by the sixth pass.** The `threading.Lock` introduced in
> this pass is the P1 above: it is held across an `await`, not just file I/O.
> The cache move itself stands; the lock type did not.




### Verification actually performed (2026-09-29)

- `test_mcp_pool_live.py`: **27 pass, 0 fail** against a real stdio MCP
  server — 4 sequential calls boot the server exactly once, concurrent callers
  queue, a dead server returns `ok: False` in ~1.5s, the pool recovers on a
  fresh boot, and a changed registration spawns a new session.
- Framework non-regression, proven by A/B: the framework suite was run twice
  over the 49 failing files, once with `usr/plugins/vibe_trading` present and
  once with the directory renamed aside — **147 failed / 560 passed in both
  runs, with zero tests differing**. The remaining framework failures are
  environmental (Linux-only `fcntl`/`resource`, missing optional deps) and
  pre-date this work; the plugin appears in none of them.
- `webui` parse check and the v2.2 contract check both exit 0.
- The production `usr/settings.json` was hash-compared before and after every
  live run and is byte-identical.

**Do not "just run" `test_mcp_pool_live.py` on a host with `mcp` 1.x vs 2.x.**
The fixture server probes `mcp.server.mcpserver.MCPServer` (2.x) and falls
back to `mcp.server.fastmcp.FastMCP` (1.x). On an SDK that has neither, the
child dies at import and the test reports a pool failure that is not one —
check the child's error before believing the pool is broken.

### Three defects the live pool test exposed (only reachable by running it)

| Defect | Severity | Fix | Pinned by |
|---|---|---|---|
| **`test_mcp_pool_live.py` imported `vibe_trading_bin` by BARE name** while `vibe_trading_mcp` loaded it through the loader as `vibe_trading.vibe_trading_bin`. Two module objects, two `_SETTINGS_PATH` attributes: the test redirected its copy, the pool read the **real** `usr/settings.json`, and every "call" tried to boot the real 74-module `vibe-trading-mcp`. It surfaced as a 25s initialize timeout indistinguishable from a pool bug — this is invariant 26's double-instance hazard, reproduced by the very test written to prove the pool | P1 (test) | The test resolves the siblings through `vibe_trading_loader` and asserts `mcp._bin is _bin` | `test_live_pool_test_shares_the_pools_resolver_instance`, `test_mcp_pool_and_its_consumers_share_one_vibe_trading_bin` |
| **`_Session.start()` awaited `ready` unbounded.** A server that dies at import leaves anyio's task-group teardown to unwind — measured **53s against a 30s caller deadline**, while holding the pool lock, so every other caller queued behind one broken binary | P1 | `start()` takes a required deadline and fails fast; a session that cannot START is no longer retried (that doubled a ~25s failure into ~50s for a binary that will never appear) | `test_mcp_pool_bounds_a_cold_boot_and_reports_the_real_cause` |
| **The worker resolved `ready` with a fixed "closed before it was ready" string**, discarding the real error. `ExceptionGroup("unhandled errors in a TaskGroup")` never mentions the subprocess failure, so "died at import" and "hung during initialize()" were indistinguishable to every caller | P2 | `_describe()` unwraps the `ExceptionGroup` to its leaf; `VIBE_TRADING_MCP_DEBUG=1` prints the full traceback | same |

**The lesson worth keeping.** Three separate, individually plausible causes
were each eliminated by experiment — env replacement, extra argv, the
`asyncio.Queue`, nested `wait_for`, separate-task spawning, and import-time
file I/O were all verified *not* to matter, one probe at a time. The real
cause was a one-line `import` that a source-level audit of the plugin could
not see, because the defect lived in a test's import, not in shipped code.
Reading the actual spawn parameters (rather than reasoning about them) is
what found it. The `VIBE_TRADING_MCP_DEBUG` hook exists for the same reason.


### Defects the first pass introduced or left behind (all now fixed)

| Defect | Severity | Fix | Pinned by |
|---|---|---|---|
| `api/stats.py`, `api/skills.py`, `api/risk_guard.py`, `api/loader_health.py`, `api/journal_upload.py` called `_ilu.spec_from_file_location` **without importing `importlib.util`** → `NameError` at exec time, i.e. HTTP 500 for the whole endpoint. Masked only because the boot order happened to load another handler first | **P1** | Each imports it; every handler is now asserted to load standalone, exactly as the router loads it | `test_every_handler_imports_the_module_it_uses`, `test_every_handler_loads_standalone` (parametrised over all 17) |
| `api/portfolio.py` + `api/dashboard.py` still did `from api.tools import …` / `from api.dashboard import …` after the plugin root was deliberately taken off `sys.path` → `ModuleNotFoundError` (HTTP 500 on the portfolio summary) or, once an extension re-added the root, a **second** `api.tools` with its own cache | **P1** | `_vt.load('tools', 'api')` / `_vt.load('dashboard', 'api')`; no handler or extension mutates `sys.path` or imports the `api` package | `test_no_handler_mutates_sys_path_or_imports_the_api_package` |
| The banner still did `sys.path.insert(0, _PLUGIN_ROOT)` — the exact line that resurrects the double-instance bug | P1 | Absolute-path loader, like every handler | `test_banner_does_not_mutate_sys_path` |
| `api/dashboard.py::_backtest` stored `res` and **then** stamped `res['cached'] = False`, mutating the dict in the cache, so every hit reported `cached: false` — finding 17's own bug, one function over | P2 | `cached` is written last, after the spread; the stored payload carries no `cached` key | `test_dashboard_backtest_hit_reports_cached_true` |
| `api/connectors.py` cache keys were `'\|'.join('{}="{}"')` — **injectable**: `connection='x"\|host="y'` produced the key of `{connection:'x', host:'y'}` and served one caller the other's broker account payload | P2 | `_args_cache_key()` hashes a canonical JSON encoding | `test_cache_keys_are_hashed_not_string_joined` |
| `api/skills.py` used the raw user-supplied name as a cache key, with no length or control-character bound | P2 | Hashed key + name validated (string, ≤128 chars, no control chars) | `test_skills_load_validates_the_user_supplied_name` |
| `api/shadow.py` still did `int(payload.get('min_support') or 3)` unguarded → HTTP 500 (finding 13 survived here) | P2 | Coerced and range-checked | `test_shadow_run_loop_coerces_its_numeric_arguments` |
| `api/journal_upload.py` kept `datetime.utcnow()` / `utcfromtimestamp()` (finding 22 was only half-applied) | P2 | `datetime.now(timezone.utc)` / `fromtimestamp(…, timezone.utc)` | `test_no_deprecated_utc_datetime_calls` |
| `api/journal.py`, `api/journal_upload.py`, `api/sync_mcp.py`, and `watch`'s **add/remove** all still did blocking `open()`/`json.*` inline in `async def` (finding 12 was only half-applied) | P2 | All state-file actions dispatched through `asyncio.to_thread`; `watch`'s add/remove hold `_rules_lock` **inside** the worker so the read-modify-write cannot interleave | `test_state_file_io_runs_off_the_event_loop` |
| The banner's `execute()` still blocked up to 6s on `.result(timeout=6.0)` for a 3s probe that cannot win an 8-25s cold start, and still built its **own** `stdio_client` (violating invariant 22) | P2 | The render path only reads an in-process memo; a background thread owns a long-lived loop and refreshes it through the shared pool. The card appears on a later render | `test_banner_uses_the_merged_config_and_memoises_its_probe`, `test_banner_probes_through_the_shared_session_pool` |
| The banner used `cfg.get("mcp_enabled") is True` while `hooks.install()` used truthiness, so `mcp_enabled: 1` registered the server but **hid the card** | P3 | Shared truthiness semantics | `test_banner_uses_the_merged_config_and_memoises_its_probe` |
| `api/watch.py` still had the dead duplicate `for symbol_rows in data.values()` loop (finding 19 was never applied) | P3 | Removed | `test_watch_has_no_dead_duplicate_scan_loop` |
| `api/risk_guard.py` error strings were unbounded — the pool caps at 400, the table claimed 300 | P3 | Capped at 300 at the handler | `test_risk_guard_truncates_upstream_error_strings` |
| `api/risk_guard.py` read `VIBE_TRADING_REQUIRE_CONFIRMATION` from `os.environ`, but `hooks` writes it into the **spawned MCP server's** env block, so the branch was dead code (finding 20 was only half-applied) | P3 | `_registered_env_value()` reads the registered entry's env, falling back to `os.environ` | `test_risk_guard_reads_the_registered_env_not_the_app_process_env` |
| `api/alphazoo.py` a cache **hit** returned `{rows, cached}` while a **miss** returned `ok_count`/`fail_count`/`window`/`codes` — the page lost its summary once the cache warmed | P3 | One payload built and stored whole; `cached` added on the way out | `test_alphazoo_hit_and_miss_return_the_same_fields` |
| `api/loader_health.py` declared `_MAX_CONCURRENT_PROBES = 4` but hardcoded `asyncio.Semaphore(4)`, so the documented bound was not the enforced one | P3 | Semaphore uses the constant | `test_loader_health_uses_its_concurrency_constant` |
| `vibe_trading_mcp.py` had an **unreachable `return`** after `stats()` and a duplicated reap loop | P3 | Both removed | `test_mcp_pool_has_no_unreachable_code_and_one_reap_pass` |
| Unused imports (incl. 4× `shutil`) across 14 modules | P3 | Removed | `test_no_unused_shutil_imports` (+ a whole-tree scan) |
| Finding 16's `force` bypass was API-only: `webui/dashboard.js` never sent it, so no user could reach it | P3 | Dashboard sends `force`; the Backtest pane has a "Force refresh" checkbox and a cached-result hint | `test_dashboard_webui_exposes_the_force_flag` |
| Finding 32 (loading flags mixing `0`/`true`) was only half-applied — 5 sites still assigned `0` | P3 | Booleans everywhere | `test_dashboard_webui_exposes_the_force_flag` |
| `webui/alphazoo.html` offered `max="10"` samples/zoo while the API silently capped at 5 | P3 | UI capped to match the API | `test_alphazoo_ui_cap_matches_the_api_cap` |
| `tests/test_plugin_internals.py::test_loader_resolves_…` failed in a **combined** run with `test_boot_order.py`: it treated a missing `flask` (`"No module named 'flask'"`) as a loader failure because the guard only looked for `'helpers'` in the message | P2 (test-only) | Skips on any module-resolution failure, which is what the condition actually means | `test_boot_order.py` + internals now pass in either order |
| **Config-path divergence.** `api/sync_mcp.py` wrote `config.json` to a hardcoded `/a0/usr/plugins/vibe_trading/config.json` while `vibe_trading_bin.effective_config()` read a `__file__`-relative one, and `hooks.py` hardcoded `/a0/usr/settings.json` twice more. Off-container the writer and every reader pointed at **different files**, so a Settings save was silently discarded | P2 | `vibe_trading_bin.settings_path()` / `.user_config_path()` resolve once (framework `SETTINGS_FILE` first, then app-root walk-up, `/a0` only as a documented last resort); `hooks` and `sync_mcp` both delegate | `test_config_paths_are_not_hardcoded_to_the_container`, `test_registered_mcp_entry_is_read_from_the_resolved_settings_file` |
| **The risk page claimed trading capability that does not exist.** Finding 21 was never applied: the `paper` tier said connectors "may execute simulated orders", `live` said "Real orders, real money", and `order_placement_enabled` / `live_order_enabled` were computed as `tier in ('paper','live')` / `tier == 'live'` — so setting the tier rendered **"order placement: enabled"** for an MCP surface that exposes zero order-placement tools | P2 | Tier copy states it is a policy label; `*_enabled` now report real capability (`False`) with `*_by_tier` retained for the selected policy, plus `tier_is_advisory` and `order_placement_tools_exposed`; `simulate` returns a `tier_caveat`; the page shows the caveat | `test_risk_page_does_not_claim_order_execution` |

**Why the risk page mattered most.** A stale cache or a wrong TTL is a
performance bug. A risk panel that tells a user "order placement: enabled"
when no order tool exists is a safety bug: it invites exactly the confident,
unhedged trade the persona's "no live orders" rule exists to prevent. If you
touch `TIER_DESCRIPTIONS` or the state payload, re-read
`test_risk_page_does_not_claim_order_execution` before you commit.

### Original audit findings

| # | Fix | Pinned by |
|---|---|---|
| 1 | `portfolio._run_cli` is now `await asyncio.to_thread(_run_cli_sync, …)`; a non-zero exit reports `ok: False` with stderr | `test_portfolio_cli_runs_off_the_event_loop` |
| 2 | New `vibe_trading_mcp.py` warm session pool; all 8 handlers + the banner + `execute.py` route through it | `test_handlers_use_the_shared_session_pool`, `test_mcp_pool_live.py` |
| 3 | `shadow._read_report_html` confined via `realpath` + root allow-list | `test_shadow_report_html_is_confined_to_allowed_roots`, `…rejects_traversal_and_siblings` |
| 4 | `watch._stamp_triggered` re-reads under `_rules_lock` and merges; corrupt JSON is quarantined, not reset | `test_watch_rules_are_written_under_the_lock` |
| 5 | `tools.py` and `shadow.py` stamp their TTL *after* the work | `test_caches_stamp_their_ttl_after_the_probe` |
| 6 | Single `hooks._is_truthy()` used by both the env builder and the status snapshot | `test_data_cache_truthiness_is_defined_once` |
| 7 | `_GOAL_WILDCARD = 'research_goals.*'` — the cache only understands a trailing `.*` | `test_research_goals_invalidation_uses_the_cache_wildcard_contract` |
| 8 | `journal.py` reads `_bin.effective_config()` (the merge), not config.json XOR defaults | `test_journal_reads_the_merged_effective_config` |
| 9 | `sync_mcp` writes tmp + `os.replace`, whitelists override keys, holds a lock | `test_sync_mcp_write_is_atomic_whitelisted_and_locked`, `…covers_every_config_ui_key` |
| 10 | Banner reads the merged config and memoises its probe for 15 min | `test_banner_uses_the_merged_config_and_memoises_its_probe` |
| 11 | Session params resolve through `vibe_trading_bin.probe_params()`; see the note below | `test_no_bare_empty_env_probes_outside_the_pool` |
| 12 | `watch.list` / `watch.check` / `sync_mcp` writes moved to `asyncio.to_thread` | invariant 23 |
| 13 | Coercion helpers in dashboard/swarms/alphazoo/journal/journal_upload | `test_numeric_inputs_are_coerced_not_crashed` |
| 14 | Probes mirror the registered entry (see invariant 22) | `test_no_bare_empty_env_probes_outside_the_pool` |
| 15 | `verify-resolver` dispatches first and returns 0/1 from its own result | `test_execute_verify_resolver_dispatches_before_the_health_check` |
| 16 | Backtest/patterns cache key includes a run-dir content fingerprint; `force` bypasses | `test_dashboard_backtest_cache_key_tracks_run_dir_content` |
| 17 | The stored alphazoo payload carries no `cached` key, so a hit cannot report `cached: false` | — |
| 18 | True median (mean of the two middles) via `_median()` | `test_journal_median_handles_even_row_counts` |
| 19 | Dead duplicate keyed-map loop removed from `extract_last_close` | — |
| 20 | `VIBE_TRADING_REQUIRE_CONFIRMATION` is now actually emitted by `_build_mcp_entry` | `test_require_confirmation_env_is_actually_emitted` |
| 21 | `paper` tier text no longer promises order execution the MCP server cannot do | — |
| 22 | `datetime.utcnow()` → `datetime.now(timezone.utc)` in journal + journal_upload | — |
| 23 | `deep_dive` copies the cached payload instead of stamping it in place | `test_deep_dive_does_not_mutate_the_cached_payload` |
| 24 | connectors cache keys are hashed canonical JSON, not string-joined values | — |
| 25 | skills load keys are hashed and the name is length/control-char validated | — |
| 26 | `risk_guard` truncates upstream error strings to 300 chars | — |
| 27 | The dashboard unknown-action error lists `patterns` | — |
| 28 | Negative `wait_seconds` rejected; `limit` bounded to 1..500 | `test_numeric_inputs_are_coerced_not_crashed` |
| 29 | The DOX canonical key list now carries all 25 keys, mirroring `ALLOWED_OVERRIDE_KEYS` | `test_sync_mcp_whitelist_covers_every_config_ui_key` |
| 30 | Unused `shutil` imports removed across the api handlers, hooks, and the banner | — |
| 31 | "Add to Shadow Account" opens `shadow.html`; the Alpha Zoo button opens `alphazoo.html` | `tests/check_webui_js.mjs` |
| 32 | Loading flags are booleans everywhere; the alphazoo failure path no longer strands the Run button disabled | `tests/check_webui_js.mjs` |

**Finding 11 (sys.path / namespace shadowing) — now CLOSED, not accepted.**
The first pass left this open as "a larger regression risk than the hazard it
removes". That was the wrong trade: leaving the root on `sys.path` meant a
`from api.tools import …` silently produced a **second** `tools.py` with its
own `_CACHE`/`_CACHE_LOCK`, so a cross-handler call missed the TTL cache the
other handler had populated — and with the root off `sys.path` the same line
raised `ModuleNotFoundError` instead. Both outcomes are worse than the hazard.

Every handler and the banner now resolve plugin modules through
`vibe_trading_loader.load(name[, subdir])`, which imports by absolute path,
publishes under the namespaced key `vibe_trading.<subdir>.<name>`, and never
touches `sys.path`. Nothing under `api/` or `extensions/` imports a bare
top-level name or the `api` package.
`test_no_handler_mutates_sys_path_or_imports_the_api_package` fails if either
form reappears. `tests/test_boot_order.py` proves it against a decoy plugin
root planted ahead of the real one.

Two consequences to remember:
- Because A0 loads each handler under a **bare** basename without registering
  it in `sys.modules`, the router's instance and the loader's instance are two
  objects. That is inherent to `helpers/modules.py` and is not fixable from
  inside a plugin. Keep all shared/process state in the plugin-root modules
  (`vibe_trading_cache`), never in an `api/*.py` module-level variable.
- A handler that uses `_ilu` MUST `import importlib.util as _ilu`. Five
  handlers briefly did not, and the failure was an HTTP 500 that only stayed
  hidden because of load order. The parametrised import tests catch it.

**Invariant 26 — plugin-internal modules are resolved by ABSOLUTE PATH,
everywhere: handlers, extensions, `execute.py`, and the tests.** A handler or
extension opens with the same block, keyed on `vibe_trading_loader`:

```python
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_vt = sys.modules.get('vibe_trading_loader')
if _vt is None:
    _spec = _ilu.spec_from_file_location(
        'vibe_trading_loader', os.path.join(PLUGIN_ROOT, 'vibe_trading_loader.py'))
    _vt = _ilu.module_from_spec(_spec)
    sys.modules['vibe_trading_loader'] = _vt
    _spec.loader.exec_module(_vt)
_cache = _vt.load('vibe_trading_cache')
```

Sibling modules under `api/` load as `_vt.load('dashboard', 'api')`. The
`sys.modules` publish-before-`exec_module` order is what makes a circular
import between two plugin modules resolve instead of re-executing one of them.
`test_no_handler_mutates_sys_path_or_imports_the_api_package` enforces the
negative space under `api/` and `extensions/`;
`test_execute_script_resolves_modules_by_absolute_path` extends the same rule
to `execute.py`, which the Plugins UI runner imports **in-process** — so a bare
`import vibe_trading_bin` there produced a live duplicate whose `_SETTINGS_PATH`
the pool never saw.

## Verification commands

```bash
# offline unit + source-contract suite (no A0 runtime, no side effects)
pytest usr/plugins/vibe_trading/tests/test_plugin_internals.py -q      # 149 pass

# same suite plus the hostile-sys.path decoy test, in one session
pytest usr/plugins/vibe_trading/tests/test_boot_order.py \
       usr/plugins/vibe_trading/tests/test_plugin_internals.py -q

# live stdio MCP server: proves 4 sequential calls => 1 server boot.
# HERMETIC: it rebinds _bin._SETTINGS_PATH to a temp file, so the real
# usr/settings.json is never written. 27 pass, ~40s.
python usr/plugins/vibe_trading/tests/test_mcp_pool_live.py

# every webui page + extension script still parses
node usr/plugins/vibe_trading/tests/check_webui_js.mjs

# the v2.2 floor
python usr/plugins/vibe_trading/scripts/check_v22_contract.py
```

**When a live MCP failure looks like a pool bug, print the spawn parameters
first.** `VIBE_TRADING_MCP_DEBUG=1 python usr/plugins/vibe_trading/tests/test_mcp_pool_live.py`
dumps the params the pool used and the full traceback of the spawn failure. The
`ExceptionGroup` message an mcp stdio failure produces is
`"unhandled errors in a TaskGroup (1 sub-exception)"` and carries no
information about which subprocess line died; the pool unwraps it to the leaf,
but the traceback is the only thing that shows a *wrong-server* failure (a stale
`_SETTINGS_PATH`, a double `vibe_trading_bin` instance) as opposed to a genuine
one.

**Guard rails, in one place.** `_code_only()` in the test file blanks comments
and docstrings before matching, because every one of these findings is of the
form "this code still does X" and each fix commit explains the removal in a
comment — asserting against raw source would otherwise test prose.

**Do not trust a fix table; re-verify it.** The first remediation pass marked
all 32 findings closed and shipped two P1s (five handlers dead on import, a
`ModuleNotFoundError` on the portfolio summary) alongside nine half-applied
fixes. A second pass found three more, one of which was a bug in the very test
written to prove the pool. A third pass, run against the explicit instruction
to assume 125 passing tests were incomplete, found four more including a P1
that reported every upstream tool failure as success. Every row in the tables
above was checked against the tree, and the tests are mutation-checked:
reintroducing each original defect one at a time makes the corresponding test
fail.

Three things this taught, worth keeping:

1. **A green suite is evidence about the cases it covers, not about the
   software.** 125 passing tests hid a P1 that would have shipped a "all
   healthy" board with every data loader broken. Ask what the tests do *not*
   exercise — the answer was `is_error`, because the live pool fixture only
   ever called a tool that succeeds.
2. **Prefer a behavioural test over a source-grep where one is possible.** A
   regex on the source passes while the surrounding code is wrong. Where a
   guard had to be textual, `if False:` proved the weakness: the message text
   is still present in dead code. `test_pool_does_not_boot_a_server_for_an_expired_caller`
   is AST-based for exactly that reason.
3. **When a test is skipped, the whole idea is unverified.** Two guards had to
   skip on a host without `flask`; that is a real gap, and it is why the
   framework suite was re-run in a venv with the dependencies present.

A fourth pass then worked the "known-remaining" list end to end and closed
all nine entries. The fifth thing worth keeping: **a comment stating an
invariant is not evidence of it.** `loop.call_later(TTL, loop.stop)` sat three
lines under a comment saying "then stop", and `while True` made that false. The
same held for `execute.py`'s in-process import. Read the code, never the
sentence about the code.

