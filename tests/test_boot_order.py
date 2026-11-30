'''
Boot-order regression (P1 #11 follow-up).

Agent Zero imports a plugin's hooks.py FIRST (helpers/plugins.py:
call_plugin_hook) and only later loads api/*.py. Every handler used to put the
plugin root on sys.path and rely on bare-name imports, which meant:
  * hooks.py could not import its own siblings at all, because nothing had
    put the plugin root on sys.path yet -> ModuleNotFoundError at boot;
  * any other runtime plugin shipping hooks.py / api/ / version_sync.py could
    win or lose purely on sys.path ordering.

This test loads every handler exactly the way helpers/modules.py:import_module
does -- anonymous basename, never registered in sys.modules -- from a clean
interpreter whose ONLY path entry for this plugin is a DECOY directory, and
asserts all of it still works.
'''

import importlib
import importlib.util
import os
import shutil
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.abspath(os.path.join(HERE, os.pardir))
APP_ROOT = os.path.abspath(os.path.join(PLUGIN, os.pardir, os.pardir, os.pardir))

# The app's own `helpers/` has no __init__.py, so it resolves as a NAMESPACE
# package: the first sys.path entry containing a `helpers/` directory wins and
# is then cached for the process. 33 bundled plugins ship their own helpers/,
# so this must be settled before the handlers are imported. The handlers
# legitimately `from helpers.api import ApiHandler` -- that is the framework's
# package, and making it resolve correctly is exactly this test's job.
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)

# If the app package is not importable at all (a bare plugin checkout, or an
# env where the namespace resolved elsewhere), handlers will fail on
# `from helpers.api import ApiHandler` for reasons that have nothing to do with
# import order. Detect that once and report it honestly rather than reporting
# 17 phantom failures.
_APP_IMPORTABLE = True
try:  # noqa: SIM105
    importlib.import_module('helpers.api')
except Exception:  # noqa: BLE001
    _APP_IMPORTABLE = False

# A decoy that would win a bare `import hooks` / `from api import tools` if the
# plugin root were on sys.path ahead of the real one.
DECOY = os.path.join(HERE, '_decoy_plugin_root')


def _framework_load(path):
    '''Byte-for-byte what helpers/modules.py:import_module does.

    Crucially it does NOT insert the module into sys.modules, so a handler's
    own `from api import x` can never return the object the router executed.
    '''
    name = os.path.basename(path).replace('.py', '')
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_decoy():
    shutil.rmtree(DECOY, ignore_errors=True)
    os.makedirs(os.path.join(DECOY, 'api'), exist_ok=True)
    for rel, body in (
        ('hooks.py', 'WHO = "DECOY"\n'),
        ('version_sync.py', 'FALLBACK = "DECOY"\n'),
        ('vibe_trading_bin.py', 'MARKER = "DECOY"\n'),
        ('api/tools.py', 'WHO = "DECOY"\n'),
    ):
        with open(os.path.join(DECOY, rel), 'w', encoding='utf-8') as f:
            f.write(body)
    # FIRST on sys.path: this is the trap the old code fell into. It is a
    # bare directory (no helpers/), so it cannot disturb the app's namespace.
    sys.path.insert(0, DECOY)


def _drop_decoy():
    shutil.rmtree(DECOY, ignore_errors=True)
    while DECOY in sys.path:
        sys.path.remove(DECOY)


def test_every_handler_imports_without_the_plugin_root_on_sys_path():
    '''The whole plugin must load from a hostile sys.path, with no leakage.'''
    if not _APP_IMPORTABLE:
        pytest.skip('the Agent Zero app package (helpers.api) is not importable here')

    _write_decoy()
    try:
        failures = []
        api_dir = os.path.join(PLUGIN, 'api')
        for fname in sorted(f for f in os.listdir(api_dir) if f.endswith('.py')):
            try:
                _framework_load(os.path.join(api_dir, fname))
            except Exception as e:  # noqa: BLE001 - report every one
                failures.append('{0}: {1}: {2}'.format(fname[:-3], type(e).__name__, e))

        assert not failures, 'handlers failed to import without sys.path help:\n  ' + \
            '\n  '.join(failures)

        leaked = [p for p in sys.path
                  if os.path.realpath(p or '.') == os.path.realpath(PLUGIN)]
        assert not leaked, \
            'a module re-added the plugin root to sys.path: {0}'.format(leaked)
    finally:
        _drop_decoy()


def test_hooks_loads_before_any_handler_and_gets_the_real_version_sync():
    '''hooks.py is imported first by the framework, so it must be self-sufficient.

    It used to do `from version_sync import ...` at module scope, which raised
    ModuleNotFoundError at boot because nothing had put the plugin root on
    sys.path yet. hooks.py has no `helpers` dependency, so this one runs
    everywhere.
    '''
    _write_decoy()
    try:
        hooks = _framework_load(os.path.join(PLUGIN, 'hooks.py'))
        # The real version_sync, not the decoy's FALLBACK.
        assert hooks.PLUGIN_VERSION != 'DECOY', \
            "hooks.py bound the decoy version_sync instead of the plugin's own"
        assert hooks.PLUGIN_VERSION, 'PLUGIN_VERSION must still resolve'
        # And it resolved the real bin resolver.
        assert hasattr(hooks._bin, 'resolve_mcp_command'), \
            'hooks._bin must be the real vibe_trading_bin module'
    finally:
        _drop_decoy()

