"""
Live smoke test for the shared warm MCP session pool.

Runs a real stdio MCP server (a tiny FastMCP app written to a temp dir) and
asserts the properties the production-readiness audit demanded:

  1. the spawn parameters mirror the REGISTERED entry (mcp_args are passed
     through, the env block reaches the server);
  2. the server process is spawned ONCE for N sequential calls, so the 8-25s
     cold start is amortised instead of re-paid per call;
  3. concurrent callers queue rather than corrupting one ClientSession;
  4. a transport failure reports cleanly and the next call recovers;
  5. tools/list works, and an unresolvable command fails without raising.

Run explicitly:  python usr/plugins/vibe_trading/tests/test_mcp_pool_live.py
Deliberately NOT collected by `pytest tests/`: it spawns a real stdio MCP
server subprocess. It is otherwise hermetic -- it writes its fake registration
into a THROWAWAY settings file under the temp dir (by rebinding
`_bin._SETTINGS_PATH`) and never touches the real usr/settings.json, so it is
safe to run at any time.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HERE)
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

# Resolve the siblings through the SAME loader the pool uses. A bare
# `import vibe_trading_bin` here would create a SECOND module object
# (`vibe_trading.vibe_trading_bin` vs `vibe_trading_bin`), and rebinding
# `_bin._SETTINGS_PATH` on the test's copy would leave the pool's copy
# pointing at the real usr/settings.json — so the test would spawn the REAL
# vibe-trading-mcp instead of the fixture. That is the double-instance hazard
# AGENTS.md invariant 26 exists to prevent, reproduced by the test itself.
import importlib.util as _ilu  # noqa: E402

_vt = sys.modules.get('vibe_trading_loader')
if _vt is None:
    _spec = _ilu.spec_from_file_location(
        'vibe_trading_loader',
        os.path.join(PLUGIN_ROOT, 'vibe_trading_loader.py'))
    _vt = _ilu.module_from_spec(_spec)
    sys.modules['vibe_trading_loader'] = _vt
    _spec.loader.exec_module(_vt)
import vibe_trading_mcp as mcp  # noqa: E402

_bin = _vt.load('vibe_trading_bin')
# Guard the invariant this whole failure mode depends on.
assert mcp._bin is _bin, (
    'the pool and the test must share ONE vibe_trading_bin instance; two '
    'copies mean the test rebinds settings on a module the pool never reads'
)


SERVER_SRC = '''
import json, os, sys

# mcp 2.x renamed FastMCP -> MCPServer (from mcp.server.mcpserver); mcp 1.x
# only has FastMCP. Probe both so this smoke server works on either SDK --
# otherwise the spawned child dies at import and the pool correctly reports
# a failure that looks like a plugin bug.
try:
    from mcp.server.mcpserver import MCPServer as _Server  # mcp >= 2
except ImportError:
    from mcp.server.fastmcp import FastMCP as _Server      # mcp < 2

mcp = _Server("pool-smoke")

# Counts how many times this PROCESS was booted, and records the argv/env it
# was launched with, so the parent can assert reuse and parameter fidelity.
marker = os.environ["POOL_SMOKE_MARKER"]
boot = 0
try:
    boot = int(open(marker).read().strip())
except Exception:
    boot = 0
with open(marker, "w") as f:
    f.write(str(boot + 1))
with open(marker + ".argv", "w") as f:
    f.write(json.dumps(sys.argv[1:]))
with open(marker + ".env", "w") as f:
    f.write(json.dumps({k: v for k, v in os.environ.items()
                        if k.startswith("POOL_SMOKE_")}))

@mcp.tool()
def echo(value: str = "") -> str:
    """Return the value plus a boot marker."""
    return json.dumps({"value": value, "boot": boot})

if __name__ == "__main__":
    mcp.run()
'''


class Check:
    def __init__(self) -> None:
        self.failures = []
        self.passes = 0

    def ok(self, condition, label: str) -> None:
        if condition:
            self.passes += 1
            print('  PASS  ' + label)
        else:
            self.failures.append(label)
            print('  FAIL  ' + label)

    def eq(self, actual, expected, label: str) -> None:
        self.ok(actual == expected, label + ' (got {0!r})'.format(actual))


def _boots(marker: str) -> int:
    try:
        with open(marker, 'r', encoding='utf-8') as f:
            return int(f.read().strip())
    except Exception:
        return 0


def _read_json(path: str):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _register(server_path: str, env, flag: str = '--registered-arg') -> None:
    '''Publish a fake registered MCP entry so probe_params() mirrors it.'''
    settings = {
        'mcp_servers': json.dumps({
            'mcpServers': {
                _bin.MCP_SERVER_KEY: {
                    'command': sys.executable,
                    'args': [server_path, flag],
                    'env': env,
                },
            },
        }),
    }
    path = _bin._SETTINGS_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(settings, f)


async def main() -> int:
    c = Check()
    tmp = tempfile.mkdtemp(prefix='vibe_pool_')
    # Point the resolver at a THROWAWAY settings file for the whole run.
    #
    # It used to fake a registration by overwriting the real
    # usr/settings.json and restoring it in `finally`, which is why the test
    # could not be run casually. Redirecting `_SETTINGS_PATH` into the temp
    # dir exercises the same code path -- `registered_mcp_entry()` reads
    # `_SETTINGS_PATH` either way -- while making the run impossible to harm
    # production state even if the process is killed mid-test.
    real_settings_path = _bin._SETTINGS_PATH
    settings_path = os.path.join(tmp, 'settings.json')
    _bin._SETTINGS_PATH = settings_path
    try:
        server_path = os.path.join(tmp, 'pool_smoke_server.py')
        with open(server_path, 'w', encoding='utf-8') as f:
            f.write(SERVER_SRC)
        marker = os.path.join(tmp, 'boots.txt')
        env = {'POOL_SMOKE_MARKER': marker}
        _register(server_path, env)
        cmd = sys.executable

        # --- 1: probe fidelity -------------------------------------------
        print('\n[1/6] probe_params mirrors the registered entry')
        params = _bin.probe_params(cmd)
        c.eq(params.get('args'), [server_path, '--registered-arg'],
              'probe_params mirrors the registered args')
        c.eq(params.get('env'), env, 'probe_params mirrors the registered env')

        # --- 2: one boot for N sequential calls --------------------------
        print('\n[2/6] sequential calls reuse ONE warm session')
        all_ok = True
        for i in range(4):
            res = await mcp.call_tool('echo', {'value': 'call-' + str(i)},
                                      command=cmd, outer=60.0, inner=30.0)
            if not res.get('ok'):
                c.ok(False, 'call {0} failed: {1}'.format(i, res.get('error')))
                all_ok = False
                break
            c.eq((res.get('data') or {}).get('value'), 'call-' + str(i),
                 'call {0} round-trips its payload'.format(i))
        if all_ok:
            c.eq(_boots(marker), 1,
                 '4 sequential calls booted the server exactly once')
        c.ok('--registered-arg' in (_read_json(marker + '.argv') or []),
             'the spawned server received the registered args')
        c.eq((_read_json(marker + '.env') or {}).get('POOL_SMOKE_MARKER'), marker,
             'the spawned server received the registered env')

        # --- 3: concurrency ----------------------------------------------
        print('\n[3/6] concurrent callers queue, they do not interleave')
        results = await asyncio.gather(*[
            mcp.call_tool('echo', {'value': 'par-' + str(i)}, command=cmd,
                          outer=60.0, inner=30.0)
            for i in range(3)
        ])
        c.ok(all(r.get('ok') for r in results), 'no concurrent call failed')
        got = sorted((r.get('data') or {}).get('value')
                     for r in results if r.get('ok'))
        c.eq(got, ['par-0', 'par-1', 'par-2'],
             'each concurrent call got its own payload back')

        # --- 4: a dead session is retired, not handed out -----------------
        print('\n[4/6] a server that dies reports cleanly instead of hanging')
        # Re-register pointing at a script that exits immediately: stdio_client
        # sees EOF during initialize(). The call must come back as a bounded
        # ok=False, never hang and never raise. (The pool takes its args from
        # the registered entry, so the entry has to be repointed AND the warm
        # session dropped -- otherwise the pool correctly reuses the healthy
        # session and never spawns the dead one.)
        dead = os.path.join(tmp, 'dead_server.py')
        with open(dead, 'w', encoding='utf-8') as f:
            f.write('import sys\nsys.exit(3)\n')
        await mcp.shutdown()
        _register(dead, env)
        bad = await mcp.call_tool('echo', {'value': 'x'}, command=sys.executable,
                                  outer=30.0, inner=20.0)
        c.ok(bad.get('ok') is False, 'a dead server returns ok=False')
        c.ok(bool(bad.get('error')), 'the failure carries an error message: '
             + str(bad.get('error'))[:120])
        c.ok(isinstance(bad.get('error'), str) and len(bad['error']) <= 400,
             'the error string is bounded')

        # --- 5: recovery on a fresh session -------------------------------
        print('\n[5/6] the pool recovers on a freshly booted session')
        _register(server_path, env)  # point the entry back at the good server
        recovered = await mcp.call_tool('echo', {'value': 'after-recovery'},
                                        command=cmd, outer=60.0, inner=30.0)
        c.ok(recovered.get('ok'), 'a call after the failure succeeds again')
        if recovered.get('ok'):
            c.eq((recovered.get('data') or {}).get('value'), 'after-recovery',
                 'the recovered call returns the right payload')

        # --- 6: tools/list, not-found path, stats, shutdown ---------------
        print('\n[6/6] list_tools, the not-found path, and shutdown')
        lt = await mcp.list_tools(command=cmd, inner=30.0, outer=60.0)
        c.ok(lt.get('ok'), 'list_tools succeeds on the warm session')
        c.ok('echo' in (lt.get('tools') or []), 'list_tools reports the echo tool')

        # The not-found path: no registered entry and a resolver that gives
        # nothing must fail with an explanatory error, never raise.
        if os.path.isfile(settings_path):
            os.remove(settings_path)
        real_resolve = _bin.resolve_mcp_command
        _bin.resolve_mcp_command = lambda: None
        try:
            missing = await mcp.call_tool('echo', {})
        finally:
            _bin.resolve_mcp_command = real_resolve
        c.ok(missing.get('ok') is False, 'an unresolvable command fails cleanly')
        c.ok('not found' in str(missing.get('error', '')).lower(),
             'the not-found error explains itself')
        _register(server_path, env)

        c.ok(mcp.stats().get('total_calls', 0) >= 9,
             'the pool counted its calls ({0})'.format(mcp.stats().get('total_calls')))
        c.ok(mcp.stats().get('total_boots', 0) >= 1,
             'the pool counted its boots ({0})'.format(mcp.stats().get('total_boots')))
        c.ok(mcp.stats().get('sessions', 0) >= 1, 'at least one warm session was live')

        # --- 7: a changed registration must not reuse the old session ------
        print('\n[7/7] a changed registration spawns a new session')
        before_boots = _boots(marker)
        # Same command, different ARGS: the pool must not hand back the session
        # running the old argument set, or the probe would report on a server
        # the agent no longer uses -- the two-venv split, one level up.
        other = os.path.join(tmp, 'other_server.py')
        with open(other, 'w', encoding='utf-8') as f:
            f.write(SERVER_SRC)
        _register(other, env, flag='--other-arg')
        switched = await mcp.call_tool('echo', {'value': 'after-switch'},
                                       command=cmd, outer=60.0, inner=30.0)
        c.ok(switched.get('ok'), 'the call after re-registration succeeds')
        c.ok('--other-arg' in (_read_json(marker + '.argv') or []),
             'the call after the change used the NEW args')
        c.ok(_boots(marker) > before_boots,
             'a changed registration booted a fresh server ({0} -> {1})'.format(
                 before_boots, _boots(marker)))

        await mcp.shutdown()
        c.eq(mcp.stats().get('sessions'), 0, 'shutdown closes every warm session')
    finally:
        await mcp.shutdown()
        # Restore the module attribute so a caller that imported this file
        # keeps working; the temp dir (and the fake settings inside it) goes
        # away with the run. The real usr/settings.json was never touched.
        _bin._SETTINGS_PATH = real_settings_path
        shutil.rmtree(tmp, ignore_errors=True)

    print('\n{0} passed, {1} failed'.format(c.passes, len(c.failures)))
    for f in c.failures:
        print('  FAILED: ' + f)
    return 1 if c.failures else 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
