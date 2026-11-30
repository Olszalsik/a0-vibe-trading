'''
Vibe-Trading -- canonical MCP/CLI binary resolver (the two-venv fix).

WHY THIS FILE EXISTS (incident 2026-09-22, AGENTS.md "the two-venv trap"):

The container has TWO installs of vibe-trading-ai:

    /opt/venv      3.13  interactive/CLI venv
    /opt/venv-a0   3.12  the A0 APP PROCESS's venv

The A0 app process runs with PATH=/opt/venv-a0/bin:... and nothing else, so a
bare `shutil.which('vibe-trading-mcp')` evaluated inside the app resolves to
/opt/venv-a0/bin/vibe-trading-mcp. Meanwhile config.json pins the REGISTERED
MCP entry to the absolute /opt/venv/bin/vibe-trading-mcp. Before this module
the two halves disagreed: `hooks.py` and `execute.py` honoured the pin, but
every API handler and the discovery banner called `shutil.which` directly --
so the WebUI panels spawned a DIFFERENT binary than the one the agent's MCP
client uses. That is the exact split the pin exists to prevent.

RESOLUTION ORDER (first hit wins):

    1. the plugin config `mcp_command` / `cli_command` when it is absolute
       AND the file exists -- this is the pin, and it is what hooks.py
       registers, so probes and the live server always agree;
    2. a registered MCP entry already in usr/settings.json (read-only
       introspection, so we agree with whatever the boot hook last wrote);
    3. `shutil.which` (correct when the caller's PATH does own the venv);
    4. well-known venv bin dirs, preferring /opt/venv (the pinned venv).

Never returns a bare name: an unresolvable command is a clear error, not a
FileNotFoundError surfacing from deep inside the MCP client.

Dependency-free, and side-effect-free on import. Single-quote literals only.
'''

from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_NAME = 'vibe_trading'
PLUGIN_ROOT = os.path.dirname(os.path.abspath(__file__))
MCP_SERVER_KEY = 'vibe-trading'

# Ordered by preference. /opt/venv comes first because that is the venv the
# plugin config pins; /opt/venv-a0 is the app venv and is the correct fallback
# when no pin exists. /usr/local/bin covers a non-container install.
VENV_BIN_DIRS = ('/opt/venv/bin', '/opt/venv-a0/bin', '/usr/local/bin')
MCP_INIT_TIMEOUT_S = 25.0

# Backstop TTL for the resolver memo. The memo's primary key is the set of
# inputs the resolution reads, so a config pin edit, a hooks.install() rewrite,
# or a PATH change all miss on their own. This only covers a binary appearing
# or disappearing under an otherwise-unchanged key (a pip install, an
# uninstall), which no observable input captures. Keep it short: the whole
# point of the memo is to make the ~408-probe resolution cheap, and a stale
# command is the thing this must not cause.
RESOLVE_TTL_S = 15.0


def invalidate_caches() -> None:
    '''Drop every memo in this module.

    Call this after writing anything the resolver reads: `hooks.install()`
    (rewrites usr/settings.json) and `api/sync_mcp.py` (rewrites
    config.json). It is a belt-and-braces measure, NOT the correctness
    mechanism -- both memos key on the (mtime_ns, size) of the file they
    read, so a write invalidates them on the next call even if this is
    forgotten. It matters for same-second rewrites, where mtime granularity
    can leave the stamp unchanged, and for tests that rebind
    `_SETTINGS_PATH` to a different file.
    '''
    _config_cache.clear()
    _entry_cache.clear()
    _resolve_cache.clear()


def call_budget(outer: float, inner: float) -> float:
    '''Keep total deadline long enough for cold init plus one bounded call.'''
    try:
        requested = max(0.0, float(outer))
        tool = max(0.0, float(inner))
    except (TypeError, ValueError, OverflowError):
        requested, tool = 30.0, 15.0
    return max(requested, MCP_INIT_TIMEOUT_S + tool + 1.0)


def settings_path() -> str:
    '''Absolute path of the Agent Zero settings file.

    Never hardcode `/a0/...`: that only resolves inside the container. Off it
    (a local checkout, a different mount) the writer and every reader
    disagreed, so the plugin read a settings file nothing was ever writing.
    Ask the framework first -- `helpers.settings.SETTINGS_FILE` is its single
    source of truth -- and fall back to walking up from this file to the app
    root. The `/a0` literal survives only as a last resort.
    '''
    try:
        from helpers.settings import SETTINGS_FILE  # type: ignore
        if isinstance(SETTINGS_FILE, str) and SETTINGS_FILE:
            return SETTINGS_FILE
    except Exception:
        pass
    # <app>/usr/plugins/<name>/vibe_trading_bin.py -> <app>/usr/settings.json
    guess = os.path.join(os.path.dirname(PLUGIN_ROOT), os.pardir, 'settings.json')
    guess = os.path.normpath(guess)
    if os.path.isfile(guess):
        return guess
    return '/a0/usr/settings.json'


def user_config_path() -> str:
    '''Absolute path of THIS plugin's user config.json.

    Mirrors `default_config.yaml` next to it, so the writer
    (`api/sync_mcp.py`) and every reader (`effective_config()`) agree by
    construction rather than by two independently hardcoded literals.
    '''
    return os.path.join(PLUGIN_ROOT, 'config.json')


_SETTINGS_PATH = settings_path()
_config_cache: Dict[str, Any] = {}
# Memoised `registered_mcp_entry()`, keyed on settings.json's (mtime_ns, size).
# See the function for why a stat-keyed cache cannot go stale.
_entry_cache: Dict[str, Any] = {}
# Resolver results, keyed on every input the resolution actually reads. See
# _resolve() for why this is an input key rather than a plain TTL.
_resolve_cache: Dict[Any, Tuple[float, Optional[str]]] = {}


def _read_yaml(path: str) -> Dict[str, Any]:
    try:
        import yaml  # type: ignore
        with open(path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_json(path: str) -> Any:
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _config_paths() -> List[str]:
    return [
        os.path.join(PLUGIN_ROOT, 'default_config.yaml'),
        user_config_path(),
    ]


def effective_config() -> Dict[str, Any]:
    '''default_config.yaml overlaid with usr/plugins/<name>/config.json.

    Mirrors hooks._merge_configs() precedence. Memoised on file mtime/size so
    repeated handler calls do not re-parse YAML on every request.
    '''
    paths = _config_paths()
    stamps: List[Any] = []
    for p in paths:
        try:
            st = os.stat(p)
            stamps.append((p, st.st_mtime_ns, st.st_size))
        except OSError:
            stamps.append((p, None, None))
    key = tuple(stamps)
    if _config_cache.get('key') == key:
        return _config_cache['cfg']

    cfg: Dict[str, Any] = {}
    for p in paths:
        cfg.update(_read_yaml(p) if p.endswith(('.yaml', '.yml')) else _read_json(p))
    _config_cache['key'] = key
    _config_cache['cfg'] = cfg
    return cfg



def _stamp(path: str) -> Tuple[Any, ...]:
    '''Cheap identity for a file: (mtime_ns, size), or a miss marker.

    Stat-only, so this is safe to call on every request even on the 9p
    mount: it replaces a full open+parse, it does not add a read.
    '''
    try:
        st = os.stat(path)
    except OSError:
        return (None, None)
    return (st.st_mtime_ns, st.st_size)


def registered_mcp_entry() -> Optional[Dict[str, Any]]:
    '''The whole `mcpServers["vibe-trading"]` entry hooks.install() last wrote.

    Probes must mirror the REGISTERED server, not a bare
    `StdioServerParameters(command=..., args=[], env=None)`: a probe that
    drops `mcp_args` and the env block (provider keys, MARKET_DATA_ORDER_*,
    data-cache flag) exercises a different server than the one the agent
    runs. Best-effort read-only introspection; None when the plugin is not
    registered yet.

    Memoised on the file's (mtime_ns, size), exactly like `effective_config`.
    It used to re-read and re-parse settings.json on EVERY call, and the
    resolver calls it once per handler request.

    The stamp is what makes this safe to memoise: a settings write changes
    mtime, so the next call misses and re-reads. There is no TTL to expire
    and no way for a stale pin to survive a `hooks.install()`.
    '''
    key = _stamp(_SETTINGS_PATH)
    if _entry_cache.get('key') == key:
        return _entry_cache.get('entry')

    settings = _read_json(_SETTINGS_PATH)
    entry: Optional[Dict[str, Any]] = None
    if isinstance(settings, dict):
        raw = settings.get('mcp_servers')
        if isinstance(raw, str) and raw.strip():
            try:
                raw = json.loads(raw)
            except Exception:
                raw = None
        if isinstance(raw, dict):
            servers = raw.get('mcpServers')
            if isinstance(servers, dict):
                candidate = servers.get(MCP_SERVER_KEY)
                if isinstance(candidate, dict) and candidate.get('disabled') is not True:
                    entry = candidate
    _entry_cache['key'] = key
    _entry_cache['entry'] = entry
    return entry


def registered_mcp_command() -> Optional[str]:
    '''The command hooks.install() last wrote into usr/settings.json.

    Best-effort read-only introspection. Keeps probes aligned with the live
    server even if the user edits the pin after boot.
    '''
    entry = registered_mcp_entry() or {}
    cmd = entry.get('command')
    cmd = str(cmd).strip() if isinstance(cmd, str) else ''
    return cmd or None


def _config_args(cfg: Dict[str, Any]) -> List[str]:
    args = cfg.get('mcp_args') or []
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = []
    if not isinstance(args, list):
        return []
    return [str(a) for a in args if a is not None and str(a) != '']


def probe_params(command: Optional[str] = None) -> Dict[str, Any]:
    '''Single source of truth for how a PROBE spawns the upstream server.

    Mirrors the registered MCP entry (command + mcp_args + the env block
    hooks._build_mcp_entry composes) so a probe can never report on a
    differently-configured server than the agent talks to. Falls back to the
    plugin config when the entry is not registered yet.

    Returns a plain dict so this module stays dependency-free; the caller
    builds `StdioServerParameters(**params)`.
    '''
    entry = registered_mcp_entry() or {}
    cmd = command or entry.get('command') or resolve_mcp_command()
    cmd = str(cmd or '').strip()
    if not cmd:
        return {'command': '', 'args': [], 'env': None}

    args = entry.get('args')
    if not isinstance(args, list) or not args:
        args = _config_args(effective_config())
    env = entry.get('env')
    if not isinstance(env, dict) or not env:
        env = None
    return {
        'command': cmd,
        'args': [str(a) for a in args if a is not None and str(a) != ''],
        'env': env,
    }


def _executable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _probe_venv_dirs(basename: str) -> Optional[str]:
    for d in VENV_BIN_DIRS:
        candidate = os.path.join(d, basename)
        if _executable(candidate):
            return candidate
    return None


def _resolve(basename: str, config_keys, *, consult_settings: bool) -> Optional[str]:
    '''Resolve one upstream binary, memoised on its inputs.

    `shutil.which` costs ~408 `os.path.exists()` probes across 42 PATH
    entries (measured), and this runs once per handler request, so an
    uncached resolution was the single largest un-threaded cost in the
    request path — and directory enumeration is the operation a network
    filesystem slows most (the 9p hazard documented in AGENTS.md).

    The cache key is EVERY input the resolution reads: the config values for
    the keys consulted, the registered command when settings are consulted,
    and the PATH. So editing the config pin, re-running hooks.install(), or
    changing PATH all miss and re-resolve. A plain time-based TTL would NOT:
    it would let a stale `mcp_command` pin survive for the length of the TTL,
    which is exactly the failure mode the invalidation contract has to avoid.
    A short TTL is kept ONLY as a backstop for a binary being installed or
    removed underneath a stable key, which changes no input we can see.
    '''
    cfg = effective_config()
    registered = registered_mcp_command() if consult_settings else None
    # The CLI resolution reads resolve_mcp_command()'s RESULT (it prefers the
    # MCP pin's sibling directory), so that result is an input too and must be
    # in the key. Without it, a memoised CLI answer survives a change to the
    # MCP pin -- the two-venv split would then reappear silently, which is the
    # exact failure invariant 18 exists to prevent.
    mcp_peer = None if consult_settings else resolve_mcp_command()
    key = (
        basename,
        tuple(str(cfg.get(k) or '').strip() for k in config_keys),
        bool(consult_settings),
        registered,
        mcp_peer,
        os.environ.get('PATH', ''),
    )
    now = time.time()
    hit = _resolve_cache.get(key)
    if hit is not None and (now - hit[0]) < RESOLVE_TTL_S:
        return hit[1]

    result = _resolve_uncached(
        basename, config_keys, consult_settings=consult_settings,
        cfg=cfg, registered=registered, mcp_peer=mcp_peer)
    # Cache SUCCESSES ONLY. A miss is usually transient -- the venv is still
    # being written, a bind mount has not landed yet, the user is mid-install
    # -- and pinning `None` for the TTL would make a plugin that becomes
    # healthy within 15s report itself broken for the whole window. It also
    # removes the negative-result cache key entirely, which is the only state
    # that a change in the *environment* (rather than in a file we can see)
    # could otherwise leave behind.
    if result is not None:
        if len(_resolve_cache) > 32:
            _resolve_cache.clear()
        _resolve_cache[key] = (now, result)
    return result


def _resolve_uncached(basename: str, config_keys, *, consult_settings: bool,
                      cfg: Dict[str, Any], registered: Optional[str],
                      mcp_peer: Optional[str] = None) -> Optional[str]:
    '''The real resolution, run on a cache miss. See _resolve() for the policy.'''
    for key in config_keys:
        raw = str(cfg.get(key) or '').strip()
        if not raw:
            continue
        if os.path.isabs(raw):
            # An absolute pin is trusted only when it actually exists, so a
            # config carried across machines degrades to the next resolution
            # step instead of failing every probe.
            if _executable(raw):
                return raw
            continue
        # A bare `mcp_command` is the shipped default, not an install pin.
        # Defer it until after usr/settings.json, whose absolute command is
        # what hooks.install() actually registered. Otherwise the A0 process
        # PATH can win first and silently select the other venv.
        if key != 'mcp_command' or raw != basename:
            found = shutil.which(raw)
            if found:
                return found

    if consult_settings:
        if registered and _executable(registered):
            return registered

    if not consult_settings:
        # The CLI ships alongside the MCP console script in the same venv.
        # Resolve the MCP pin FIRST and prefer its sibling: the app process's
        # PATH owns the app venv, so a bare which() here would hand the CLI a
        # different install than the MCP tools actually use. `mcp_peer` is the
        # caller's already-resolved value, so the memo hits for the MCP pin
        # too instead of re-running its 408-probe scan.
        mcp = mcp_peer or resolve_mcp_command()
        if mcp:
            sibling = os.path.join(os.path.dirname(mcp), basename)
            if _executable(sibling):
                return sibling

    found = shutil.which(basename)
    if found:
        return found

    return _probe_venv_dirs(basename)


def resolve_mcp_command() -> Optional[str]:
    '''Absolute path to the vibe-trading-mcp console script, or None.'''
    return _resolve('vibe-trading-mcp', ('mcp_command',), consult_settings=True)


def resolve_cli_command() -> Optional[str]:
    '''Absolute path to the upstream `vibe-trading` CLI, or None.

    Same precedence as the MCP resolver, so `vibe-trading portfolio show` runs
    from the same venv that serves the MCP tools.
    '''
    return _resolve('vibe-trading', ('cli_command',), consult_settings=False)


async def resolve_mcp_command_async() -> Optional[str]:
    '''`resolve_mcp_command()` off the event loop.

    On a cache HIT this is a dict lookup and costs nothing either way. On a
    miss it is the full PATH scan (~408 `os.path.exists` probes, ~11 ms
    locally and far worse on the 9p mount), and misses are never memoised on
    purpose. So the case that matters is a host where the upstream is NOT
    installed: there every handler request re-scans, and inline that scan is
    un-threaded I/O in the request path (invariant 23).

    Handlers should call this instead of `resolve_mcp_command()`. The three
    sync helpers that cannot await (`dashboard._mcp_cmd`, `deep_dive._mcp_cmd`,
    `skills._mcp_cmd`) still call the sync form -- they are invoked from
    already-async paths, and paying one thread hop per call would be worse
    than the single scan it replaces.
    '''
    try:
        import asyncio
        return await asyncio.to_thread(resolve_mcp_command)
    except Exception:
        # A resolution failure must never take down the handler; the caller
        # reports "not found" exactly as it did before.
        return resolve_mcp_command()


def resolve_or_none() -> Dict[str, Any]:
    '''Resolver report for the health / snapshot surfaces.'''
    mcp = resolve_mcp_command()
    cli = resolve_cli_command()
    return {
        'mcp_command': mcp,
        'mcp_command_exists': mcp is not None,
        'cli_command': cli,
        'cli_command_exists': cli is not None,
    }
