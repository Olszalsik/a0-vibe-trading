'''
Vibe-Trading -- shadow-proof, absolute-path module loader.

WHY THIS FILE EXISTS (production-readiness audit 2026-09-28, finding 11):
every handler used to do

    if PLUGIN_ROOT not in sys.path:
        sys.path.insert(0, PLUGIN_ROOT)
    import vibe_trading_cache as _cache
    from api import tools as _api_tools

That makes the plugin's own modules resolvable only by *insertion order*.
A second runtime plugin that ships a top-level `hooks.py`, `api/`,
`version_sync.py`, or even a `vibe_trading_*` name wins or loses purely on
`sys.path` order, and the loser silently runs the wrong code. The plugin root
also has no `api/__init__.py`, so `from api import ...` only works because the
root is on `sys.path` at all.

THE ACTUAL FAILURE IS WORSE THAN SHADOWING. Agent Zero loads each API handler
through `helpers/modules.py:import_module()`:

    module_name = os.path.basename(path).replace('.py', '')   # -> "tools"
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)          # NOT inserted into sys.modules

So the router executes `api/tools.py` as the anonymous module `tools`, while
`from api import tools` inside another handler imports a *separate* object
under the name `api.tools`. Verified with tests/_scratch_module_identity.py:
`served is imported` -> False, and `served._CACHE is imported._CACHE` -> False.
Every module-level cache in the plugin is therefore instantiated twice, so a
cross-handler call silently misses the TTL cache the other handler populated.
The loader here removes that: one absolute path, one canonical key, one object.

CONTRACT:

  * `load(name)`        -> a module from the plugin root, e.g.
                           load('vibe_trading_cache')
  * `load(name, 'api')` -> a module from the plugin's api/ dir, e.g.
                           load('tools', 'api')
  * `load('hooks')`     -> the plugin's own hooks.py

  Each is resolved from an absolute path derived from THIS file's own
  location, executed at most once, and cached in `sys.modules` under the
  namespaced key `vibe_trading.<subdir>.<name>`. Nothing is ever added to
  `sys.path`, so no other plugin's module ordering can influence the result,
  and no two call sites can end up with different instances.

  The namespaced key (rather than a bare `tools`) is deliberate: it cannot
  collide with the framework's anonymous `tools` module, and it makes the
  plugin's real module graph visible in `sys.modules` for debugging.

  `sys.modules` is populated BEFORE `exec_module` so a circular import
  between two plugin modules resolves instead of re-executing one of them.

NOTE: helpers/modules.py loads our own api/*.py under a BARE basename, so the
router's instance and the loader's instance are two objects. That is inherent
to the framework's loader and is not fixable from inside a plugin. It is
harmless for handlers (they hold no cross-handler state -- all shared state
lives in the plugin-root modules this loader canonicalises) but it is why the
plugin must NEVER keep process state in an api/*.py module-level variable.
Use `vibe_trading_cache` for that.

Single-quote string literals only (plugin-wide constraint).
'''

from __future__ import annotations

import importlib.util
import os
import sys
from types import ModuleType
from typing import Optional

PLUGIN_ROOT = os.path.dirname(os.path.abspath(__file__))
NAMESPACE = 'vibe_trading'

# name -> resolved module, for this process. sys.modules is the real cache;
# this only guards against a partially-initialised entry from a failed exec.
_RESOLVED: dict = {}


def canonical_name(name: str, subdir: str = '') -> str:
    '''The sys.modules key this plugin owns for a given module.'''
    return NAMESPACE + '.' + (subdir.replace(os.sep, '/') + '.' if subdir else '') + name


def load(name: str, subdir: str = '') -> ModuleType:
    '''Import a module from THIS plugin by absolute path. Idempotent.

    `name` may be given with or without a trailing '.py'.
    '''
    if name.endswith('.py'):
        name = name[:-3]

    key = canonical_name(name, subdir)
    existing = sys.modules.get(key)
    if existing is not None:
        return existing
    if key in _RESOLVED:
        return _RESOLVED[key]

    path = os.path.join(PLUGIN_ROOT, subdir, name + '.py') if subdir \
        else os.path.join(PLUGIN_ROOT, name + '.py')
    if not os.path.isfile(path):
        raise ImportError(
            'vibe_trading: no module {0!r} at {1}'.format(name, path)
        )

    spec = importlib.util.spec_from_file_location(key, path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError('vibe_trading: cannot load ' + path)
    module = importlib.util.module_from_spec(spec)
    # Publish before exec so a circular import between two plugin modules
    # resolves to the in-progress module instead of re-executing it.
    sys.modules[key] = module
    _RESOLVED[key] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        # Never leave a half-executed module behind: the next caller would
        # happily import it and inherit the broken state.
        sys.modules.pop(key, None)
        _RESOLVED.pop(key, None)
        raise
    return module


def try_load(name: str, subdir: str = '') -> Optional[ModuleType]:
    '''`load()` that returns None instead of raising. For optional imports.'''
    try:
        return load(name, subdir)
    except Exception:
        return None


def loaded_modules() -> list:
    '''Every plugin module this loader has published, for diagnostics.'''
    return sorted(k for k in sys.modules if k.startswith(NAMESPACE + '.'))


if __name__ == '__main__':
    # Self-check: `python vibe_trading_loader.py` proves the loader works
    # standalone, with nothing on sys.path pointing at this plugin.
    here = os.path.dirname(os.path.abspath(__file__))
    leaked = [p for p in sys.path if os.path.abspath(p or '.') == here]
    print('plugin root on sys.path (must be empty):', leaked)

    cache = load('vibe_trading_cache')
    again = load('vibe_trading_cache')
    print('cache module:', cache.__name__)
    print('idempotent (same object):', cache is again)

    cache.set('loader-selfcheck', 42, ttl=60.0)
    print('shared state visible:',
          load('vibe_trading_cache').get('loader-selfcheck') == 42)
    cache.flush()

    print('bin module:', load('vibe_trading_bin').__name__)
    print('mcp pool module:', load('vibe_trading_mcp').__name__)
    print('registered plugin modules:', loaded_modules())
    try:
        load('definitely_not_a_module')
    except ImportError as e:
        print('missing module raises ImportError:', str(e)[:70])
