'''
Vibe-Trading -- shared long-lived MCP stdio session pool.

WHY THIS FILE EXISTS (production-readiness audit 2026-09-28, finding 2):
`vibe-trading-mcp` has an 8-25s cold start (it imports ~74 tool modules and
warms the alpha registry). Every handler used to build its OWN
`stdio_client(...)` per tool call, so a single page click cost one cold boot
per call:

    loader_health  13 boots per probe (one per loader)
    alphazoo bench up to 15 sequential boots (~15 min wall clock)
    shadow         5 boots per run
    deep_dive      4 CONCURRENT boots (memory spike)
    dashboard / swarms / connectors / portfolio / goals / skills  1 each

That is both a latency disaster and a memory-churn generator. This module
owns ONE pool of warm sessions for the whole A0 process and hands them out
per call, so the cold start is paid once and then amortised.

DESIGN NOTES / HARD CONSTRAINTS:

* `stdio_client` and `ClientSession` are anyio context managers and MUST be
  entered and exited from the SAME asyncio task. A handler cannot hold the
  session open across requests. So every pooled session is driven by a
  dedicated worker TASK that owns the context managers and services calls
  from an `asyncio.Queue`. Callers only ever touch futures.
* On a transport failure (server crash, broken pipe) the worker tears the
  session down, fails every in-flight call with a retryable error, and the
  next acquire transparently boots a fresh one. A dead session is never
  handed out.
* Long calls (`run_swarm` can legitimately hold a session for an hour) must
  not starve the other panels, so the pool holds a small number of sessions
  and concurrent callers wait for a free one under their own deadline.
* Sessions are reaped after `IDLE_TIMEOUT_S` with no traffic so a plugin the
  user stopped using does not hold a server process forever.
* Probe fidelity (audit finding 14): parameters are built by
  `vibe_trading_bin.probe_params()`, which mirrors the REGISTERED MCP entry
  (command + mcp_args + env). Never `StdioServerParameters(args=[], env=None)`
  here.

Single-quote string literals only (plugin-wide constraint).
'''

from __future__ import annotations

import asyncio
import hashlib
import importlib.util as _ilu
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

# Absolute-path import of the sibling resolver. A bare `import
# vibe_trading_bin` only worked because some other module had put the plugin
# root on sys.path; loading it by absolute path makes the pool self-contained
# and impossible to shadow. See vibe_trading_loader.py.
_vt = sys.modules.get('vibe_trading_loader')
if _vt is None:
    _spec = _ilu.spec_from_file_location(
        'vibe_trading_loader',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'vibe_trading_loader.py'))
    _vt = _ilu.module_from_spec(_spec)
    sys.modules['vibe_trading_loader'] = _vt
    _spec.loader.exec_module(_vt)
_bin = _vt.load('vibe_trading_bin')


# Maximum warm sessions kept alive at once. 1 would serialise everything
# behind a long swarm run; more than a small number only multiplies the
# per-server memory cost.
#
# Coerced, never trusted: these are read at IMPORT time, and eleven handlers
# load this module in their own module body. `VIBE_TRADING_MCP_POOL=3x` used
# to raise ValueError here, which failed the import and returned HTTP 500 for
# eleven endpoints at once. A malformed tuning variable must degrade to the
# default, not take the plugin down.
def _env_num(name: str, default: float, cast) -> float:
    try:
        raw = os.environ.get(name)
        if raw is None or not str(raw).strip():
            return default
        return cast(raw)
    except (TypeError, ValueError, OverflowError):
        return default


POOL_MAX = max(1, int(_env_num('VIBE_TRADING_MCP_POOL', 3, int) or 3))
# A session with no traffic for this long is closed on the next acquire.
IDLE_TIMEOUT_S = _env_num('VIBE_TRADING_MCP_IDLE_TTL', 600.0, float) or 600.0

# Hard ceiling on ONE cold boot, independent of the caller's budget. Without
# it a caller with a very large deadline (a backtest carries 136s) turns a
# wedged binary into a 136s stall for everyone queued behind the pool lock.
_MAX_BOOT_S = 90.0

_ERROR_LIMIT = 400


def _fail(message: str) -> Dict[str, Any]:
    return {'ok': False, 'error': str(message)[:_ERROR_LIMIT]}


def _describe(exc: BaseException) -> str:
    '''One-line summary of an exception, unwrapping ExceptionGroup.

    anyio raises `ExceptionGroup("unhandled errors in a TaskGroup (1
    sub-exception)")` for every stdio failure, and its str() never mentions
    the subprocess error that actually caused it. Unwrap to the leaf so the
    caller sees "connection closed" or the real spawn error instead of a
    message that reads like a plugin bug.
    '''
    seen = 0
    while isinstance(exc, BaseExceptionGroup) and seen < 8:
        subs = exc.exceptions
        if not subs:
            break
        exc = subs[0]
        seen += 1
    text = str(exc).strip()
    if not text:
        text = type(exc).__name__
    cause = getattr(exc, '__cause__', None)
    if isinstance(cause, BaseException) and str(cause).strip() and str(cause) != text:
        text = text + ' (cause: ' + str(cause)[:200] + ')'
    return type(exc).__name__ + ': ' + text


def parse_tool_result(res: Any, raw_limit: int = 12000) -> Dict[str, Any]:
    '''Flatten an MCP CallToolResult into the plugin's uniform dict shape.

    Every handler used to carry its own copy of this loop (with a different
    `raw` truncation each). One implementation keeps the payloads consistent.

    `is_error` MUST be honoured. A tool that raised comes back as a
    *successful protocol response* carrying `isError: true` and the message in
    `content` -- that is what the MCP spec requires and what FastMCP/
    MCPServer do. Reading only `content` reported every upstream failure as
    `ok: True`, so an expired API key surfaced as a healthy loader, a failed
    backtest was written to the 24h cache, and a `ValueError` reached the page
    as if it were data. This function is the single point every handler goes
    through, so the mistake was load-bearing for all of them at once.
    '''
    texts: List[str] = []
    for item in (getattr(res, 'content', None) or []):
        txt = getattr(item, 'text', None)
        if txt is not None:
            texts.append(txt)
    joined = '\n'.join(texts) if texts else ''

    # mcp exposes both spellings across versions.
    is_error = bool(getattr(res, 'is_error', False)
                    or getattr(res, 'isError', False))

    # A structured-only result carries no text block; returning raw: '' would
    # silently drop it, so prefer it when present.
    structured = getattr(res, 'structured_content', None)
    if structured is None:
        structured = getattr(res, 'structuredContent', None)

    if is_error:
        return {
            'ok': False,
            'error': (joined.strip() or 'the MCP tool reported an error')[:_ERROR_LIMIT],
            'raw': joined[:raw_limit],
        }
    if not joined and structured is not None:
        return {'ok': True, 'data': structured, 'raw': json.dumps(structured)[:raw_limit]}
    try:
        parsed: Any = json.loads(joined) if joined else None
    except Exception:
        parsed = None
    if parsed is not None:
        return {'ok': True, 'data': parsed, 'raw': joined[:raw_limit]}
    return {'ok': True, 'raw': joined[:raw_limit]}


class _Session:
    '''One warm stdio session, owned by a dedicated worker task.

    `busy` is the acquire token: a session is only handed out when it is
    healthy and not busy, so a long `run_swarm` cannot have a second caller
    write into the same ClientSession concurrently.
    '''

    def __init__(self, params: Dict[str, Any]) -> None:
        self.params = params
        self.queue: asyncio.Queue = asyncio.Queue()
        self.task: Optional[asyncio.Task] = None
        self.ready: Optional[asyncio.Future] = None
        self.healthy = False
        self.busy = False
        self.last_used = time.time()
        self.calls = 0

    async def start(self, timeout: float) -> None:
        loop = asyncio.get_running_loop()
        self.ready = loop.create_future()
        self.task = loop.create_task(self._worker())
        try:
            # BOUND THE BOOT. A server that dies at import (missing
            # dependency, bad venv, wrong interpreter) makes stdio_client
            # fail, but anyio's task-group teardown can take tens of seconds
            # to unwind -- measured 53s on this host against a 30s caller
            # deadline. Unbounded, one broken binary parked a request for
            # nearly a minute and held the pool lock the whole time, so every
            # other caller queued behind it too.
            await asyncio.wait_for(self.ready, timeout=timeout)
        except asyncio.TimeoutError:
            self.healthy = False
            await self.aclose()
            raise TimeoutError(
                'mcp server did not become ready within ' + str(int(timeout)) + 's'
            )
        except Exception:
            await self.aclose()
            raise

    def _finish_ready(self, ok: bool, result: Dict[str, Any]) -> None:
        if self.ready is None or self.ready.done():
            return
        if ok:
            self.ready.set_result(result)
        else:
            self.ready.set_exception(RuntimeError(str(result.get('error'))))

    def _drain(self, result: Dict[str, Any]) -> None:
        '''Fail every queued/in-flight call so no caller hangs forever.'''
        while True:
            try:
                item = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if item is None:
                continue
            fut = item[0]
            if not fut.done():
                fut.set_result(result)

    async def _worker(self) -> None:
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except Exception as e:  # pragma: no cover - mcp is present inside A0
            err = _fail('mcp client not importable: ' + str(e))
            self._finish_ready(False, err)
            self._drain(err)
            return

        try:
            params = StdioServerParameters(**self.params)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(
                        session.initialize(), timeout=_bin.MCP_INIT_TIMEOUT_S
                    )
                    self.healthy = True
                    self._finish_ready(True, {'ok': True})
                    await self._serve(session)
        except asyncio.CancelledError:
            self._drain(_fail('mcp session cancelled'))
            self._finish_ready(False, _fail('mcp session cancelled'))
            raise
        except Exception as e:
            # Resolve `ready` HERE, with the real cause. It used to be
            # resolved in `finally` with a fixed "closed before it was ready"
            # string, which discarded the actual error -- so a server that
            # died at import (missing dependency, wrong venv) and a server
            # that hung during initialize() were indistinguishable at the
            # call site. The pool is the one place that can see the traceback.
            detail = _fail('mcp session failed to start: ' + _describe(e))
            if os.environ.get('VIBE_TRADING_MCP_DEBUG'):
                # Escape hatch when a real deployment will not start the
                # server: the ExceptionGroup str() is useless on its own, and
                # the pool is the only place that can see the traceback.
                import traceback
                import sys as _sys
                print('[vibe_trading_mcp] spawn failed:\n' + ''.join(
                    traceback.format_exception(type(e), e, e.__traceback__)),
                    file=_sys.stderr, flush=True)
            self._drain(detail)
            self._finish_ready(False, detail)
        finally:
            self.healthy = False
            self._finish_ready(False, _fail('mcp session closed before it was ready'))

    async def _serve(self, session: Any) -> None:
        while True:
            item = await self.queue.get()
            if item is None:
                return
            fut, kind, name, arguments, inner, raw_limit = item
            if fut.done():
                continue
            try:
                if kind == 'list_tools':
                    res = await asyncio.wait_for(session.list_tools(), timeout=inner)
                    names = sorted([t.name for t in (getattr(res, 'tools', None) or [])])
                    fut.set_result({'ok': True, 'tools': names})
                else:
                    res = await asyncio.wait_for(
                        session.call_tool(name, arguments or {}), timeout=inner
                    )
                    fut.set_result(parse_tool_result(res, raw_limit))
            except asyncio.CancelledError:
                # Settle the IN-FLIGHT caller before re-raising. This item was
                # already removed from the queue by `get()`, so `_drain` cannot
                # reach it: without this the caller sits on
                # `await asyncio.wait_for(fut, outer)` until its whole budget
                # expires (up to 136s for a backtest) instead of learning
                # immediately that the session went away. The transport-error
                # branch below already did this; only the cancel path leaked.
                if not fut.done():
                    fut.set_result(_fail('mcp session closed while the call was in flight'))
                raise
            except Exception as e:
                # A dead transport must never be reused: mark unhealthy so the
                # pool discards this session and boots a fresh one.
                self.healthy = False
                fut.set_result(_fail(str(e) or e.__class__.__name__))
                return

    async def aclose(self) -> None:
        self.healthy = False
        if self.task is not None and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except BaseException:
                pass
        self.task = None
        self.queue.put_nowait(None)

    async def request(self, kind: str, name: str, arguments: Dict[str, Any],
                      inner: float, raw_limit: int, outer: float) -> Dict[str, Any]:
        if not self.healthy or self.task is None or self.task.done():
            return _fail('mcp session is not healthy')
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self.queue.put_nowait((fut, kind, name, arguments, inner, raw_limit))
        self.last_used = time.time()
        self.calls += 1
        try:
            return await asyncio.wait_for(fut, timeout=outer)
        except asyncio.TimeoutError:
            # The worker is still blocked on the upstream call, so this session
            # can no longer be trusted: retire it instead of handing it on.
            self.healthy = False
            return _fail('mcp call timed out after ' + str(int(outer)) + 's')
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.healthy = False
            return _fail(str(e))


def _params_key(params: Optional[Dict[str, Any]]) -> Optional[str]:
    '''Stable identity for a set of spawn parameters.

    Two calls share a warm session only if the command, the args and the env
    block are identical. A hash keeps this cheap and order-independent, so a
    settings edit that only reorders the env dict does not needlessly re-boot.
    '''
    if not params:
        return None
    try:
        blob = json.dumps(params, sort_keys=True, default=str)
    except Exception:
        blob = repr(sorted((str(k), str(v)) for k, v in params.items()))
    return hashlib.sha256(blob.encode('utf-8')).hexdigest()[:16]


class _Pool:
    '''Warm sessions for one event loop, keyed by their spawn parameters.'''

    def __init__(self) -> None:
        self._sessions: List[_Session] = []
        self._lock = asyncio.Lock()
        # Cumulative for the process lifetime. Per-session counters are lost
        # every time a session is reaped, which made stats() report near-zero on
        # a long-lived server -- exactly when you want them.
        self.total_calls = 0
        self.total_boots = 0

    def _reap(self, params: Optional[Dict[str, Any]] = None) -> None:
        '''Retire dead, long-idle, or stale-parameter sessions.

        Caller must hold the lock. A session spawned for an older registered
        entry (the user re-ran `hooks.install()` with a new `mcp_command`, or
        edited `mcp_args`/env) must NOT be handed out: it is running the wrong
        server, which is exactly the two-venv split this plugin exists to
        prevent.
        '''
        now = time.time()
        wanted = _params_key(params) if params is not None else None
        for sess in list(self._sessions):
            if sess.busy:
                continue
            stale = wanted is not None and _params_key(sess.params) != wanted
            if stale or not sess.healthy or (now - sess.last_used) > IDLE_TIMEOUT_S:
                self._sessions.remove(sess)
                asyncio.ensure_future(sess.aclose())

    async def acquire(self, params: Dict[str, Any], deadline: float) -> _Session:
        wanted = _params_key(params)
        while True:
            async with self._lock:
                self._reap(params)
                for sess in self._sessions:
                    # Only reuse a session running the SAME server. A session
                    # left over from a previous registration would report on a
                    # binary/args/env the agent no longer uses.
                    if sess.healthy and not sess.busy and _params_key(sess.params) == wanted:
                        sess.busy = True
                        return sess
                # Never boot for a caller that is already out of time. This
                # check MUST sit BEFORE the session is appended: the expiry
                # raise was previously after `append`/`busy = True` and before
                # the try/except that unwinds, so it left a half-built session
                # (task=None, healthy=False, busy=True) in the pool forever.
                # _reap skips busy sessions and release() never runs, so a few
                # of those permanently saturated the pool -- the same symptom
                # the CancelledError branch below exists to prevent, reached
                # through a different door.
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    # Booting anyway would spawn a full server, give it the
                    # budget below, and then pay the aclose() unwind that this
                    # plugin has measured at up to 53s -- all while the pool
                    # lock is still held, stalling every other caller too.
                    raise TimeoutError(
                        'deadline expired before a warm MCP session was free'
                    )
                if len(self._sessions) < POOL_MAX:
                    sess = _Session(params)
                    self._sessions.append(sess)
                    sess.busy = True
                    self.total_boots += 1
                    _TOTALS['boots'] += 1
                    budget = min(remaining, _MAX_BOOT_S)
                    try:
                        await sess.start(budget)
                    except asyncio.CancelledError:
                        # CancelledError is a BaseException, so `except
                        # Exception` does NOT catch it. A caller cancelled
                        # during the cold-start window (a client disconnect
                        # mid-boot) would otherwise leave the session in
                        # _sessions with busy=True forever: _reap skips busy
                        # sessions, release() never runs because acquire()
                        # never returned, and the worker task kept a live
                        # server subprocess alive. After POOL_MAX of those the
                        # pool was permanently saturated and every later call
                        # returned "all 3 warm MCP sessions are busy" until
                        # restart. Unwind the half-built session, then
                        # re-raise the cancellation.
                        if sess in self._sessions:
                            self._sessions.remove(sess)
                        sess.busy = False
                        try:
                            await sess.aclose()
                        except Exception:
                            pass
                        raise
                    except Exception:
                        if sess in self._sessions:
                            self._sessions.remove(sess)
                        sess.busy = False
                        raise
                    return sess
            # Every session is busy (a long swarm run, say). Wait for one,
            # but never past the caller's own deadline.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    'all ' + str(POOL_MAX) + ' warm MCP sessions are busy'
                )
            await asyncio.sleep(min(0.2, remaining))

    async def release(self, sess: _Session) -> None:
        sess.busy = False
        sess.last_used = time.time()
        self.total_calls += 1
        _TOTALS['calls'] += 1
        async with self._lock:
            if not sess.healthy and sess in self._sessions:
                self._sessions.remove(sess)
                drop = True
            else:
                drop = False
        if drop:
            await sess.aclose()

    async def shutdown(self) -> None:
        async with self._lock:
            sessions = list(self._sessions)
            self._sessions = []
        for sess in sessions:
            await sess.aclose()

    def stats(self) -> Dict[str, Any]:
        return {
            'sessions': len(self._sessions),
            'healthy': sum(1 for s in self._sessions if s.healthy),
            'busy': sum(1 for s in self._sessions if s.busy),
            'max': POOL_MAX,
            'idle_ttl_s': IDLE_TIMEOUT_S,
            # Cumulative for the process, not just the currently-live sessions.
            'total_calls': self.total_calls,
            'total_boots': self.total_boots,
        }


_POOLS: Dict[Any, _Pool] = {}
# Module-level cumulative totals. They deliberately live OUTSIDE the pools so
# they survive a shutdown()/idle reap: counters that reset every time a session
# is retired are useless on a long-lived server, which is exactly when you
# want to read them.
_TOTALS = {'calls': 0, 'boots': 0}


def _pool() -> _Pool:
    '''One pool per running event loop (tests and threads each get their own).'''
    loop = asyncio.get_running_loop()
    pool = _POOLS.get(loop)
    if pool is None:
        pool = _Pool()
        _POOLS[loop] = pool
    return pool


_NOT_FOUND = (
    'vibe-trading-mcp not found; check mcp_command and the plugin install'
)


async def _dispatch(kind: str, name: str, arguments: Dict[str, Any],
                    cmd: str, outer: float, inner: float,
                    raw_limit: int, retry: bool) -> Dict[str, Any]:
    if not cmd:
        return _fail(_NOT_FOUND)
    # call_budget() keeps the outer deadline >= MCP_INIT_TIMEOUT_S + inner, so
    # the very first call after an A0 restart can still pay the 8-25s cold
    # start without the deadline firing first (AGENTS.md invariant 19).
    budget = _bin.call_budget(outer, inner)
    pool = _pool()
    params = _bin.probe_params(cmd)
    deadline = time.monotonic() + budget
    attempts = 2 if retry else 1
    last = _fail('mcp call never ran')

    for attempt in range(attempts):
        try:
            sess = await pool.acquire(params, deadline)
        except TimeoutError as e:
            # A busy pool, or a boot that blew the caller's deadline.
            # Neither is a transient transport blip: retrying re-spawns the
            # same server and doubles the wait for a caller that is already
            # out of time. Report and return.
            return _fail(str(e))
        except Exception as e:
            # The server could not be started at all (bad binary, missing
            # dependency, refused connection). Retrying cannot fix that and
            # used to double a ~25s failure into ~50s, so fail fast.
            return _fail('mcp session could not start: ' + str(e))
        try:
            res = await sess.request(kind, name, arguments, inner, raw_limit, budget)
        finally:
            await pool.release(sess)
        if res.get('ok') or attempt + 1 >= attempts:
            return res
        # One transparent retry covers the common "the pooled session died
        # between two page clicks" case -- a live transport that broke, which
        # a fresh boot genuinely can recover from.
        last = res
        await asyncio.sleep(0.2)
    return last


async def call_tool(name: str, arguments: Optional[Dict[str, Any]] = None, *,
                    command: Optional[str] = None,
                    outer: float = 30.0,
                    inner: float = 25.0,
                    raw_limit: int = 12000,
                    retry: bool = True) -> Dict[str, Any]:
    '''Call one MCP tool over a warm shared session.

    `inner` bounds the tool call itself; `outer` bounds the whole request
    and is stretched by `vibe_trading_bin.call_budget` so it can never expire
    before the tool call completes.
    '''
    cmd = command or _bin.resolve_mcp_command()
    return await _dispatch('call_tool', name, arguments or {}, cmd,
                           outer, inner, raw_limit, retry)


async def list_tools(*, command: Optional[str] = None,
                     inner: float = 15.0,
                     outer: float = 45.0) -> Dict[str, Any]:
    # tools/list over a warm shared session: the 8-25s cold boot is paid once
    # and reused by every later probe, instead of once per call.
    cmd = command or _bin.resolve_mcp_command()
    return await _dispatch('list_tools', '', {}, cmd, outer, inner, 0, True)


async def shutdown() -> None:
    '''Close every warm session (used by tests and the maintenance script).'''
    for pool in list(_POOLS.values()):
        await pool.shutdown()
    _POOLS.clear()


def stats() -> Dict[str, Any]:
    pool = list(_POOLS.values())[-1] if _POOLS else None
    return {
        'sessions': len(pool._sessions) if pool else 0,
        'healthy': sum(1 for s in pool._sessions if s.healthy) if pool else 0,
        'busy': sum(1 for s in pool._sessions if s.busy) if pool else 0,
        'max': POOL_MAX,
        'idle_ttl_s': IDLE_TIMEOUT_S,
        # Process-lifetime, so they survive an idle reap or an explicit shutdown.
        'total_calls': _TOTALS['calls'],
        'total_boots': _TOTALS['boots'],
    }
