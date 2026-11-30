'''
Vibe-Trading -- market watch alerts (Phase 9).

Route: POST /api/plugins/vibe_trading/watch

A lightweight, persisted price-alert watchlist the user manages from the
Market Watch page (webui/watch.html). Rules live in watch_rules.json at
the plugin root (gitignored -- runtime user data, never published).

This handler NEVER places an order. It only reads market data and
compares it against user-set thresholds.

Actions:
    list    -> all persisted watch rules
    add     -> add one rule (symbol, condition, threshold, note?, source?)
    remove  -> remove one rule by id
    check   -> evaluate every rule against the live quote (MCP
               get_market_data via the dashboard quote path) and return
               triggered flags. Also stamps each rule with its last state.

A rule is:
    { id, symbol, source, condition: 'price_above' | 'price_below',
      threshold: float, note: str, created: iso8601,
      last_triggered: bool }

Evaluation is on-demand (page refresh or "Check now"), never a background
worker -- the plugin registers no scheduled tasks (AGENTS.md contract).

Single-quote string literals only.
'''

from __future__ import annotations

import asyncio
import datetime
import importlib.util as _ilu
import json
import logging
import os
import re
import sys
import threading
import uuid
from typing import Any, Dict, List, Optional

from helpers.api import ApiHandler  # type: ignore


PLUGIN_NAME = 'vibe_trading'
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

log = logging.getLogger('vibe_trading.watch')

# Runtime user data -- gitignored, never publish (see .gitignore).
WATCH_FILE = os.path.join(PLUGIN_ROOT, 'watch_rules.json')

CONDITIONS = ('price_above', 'price_below')

_CLOSE_KEYS = ('close', 'Close', 'close_price', 'last', 'price')
_ROW_KEYS = ('data', 'rows', 'bars', 'items', 'records')

# Serializes the read-modify-write cycles in add/remove/check so two
# concurrent requests cannot lose a rule (watch_rules.json has no other
# locking; a simple process-wide lock is enough for the WebUI use case).
_rules_lock = threading.Lock()


def _quarantine_corrupt(reason: str) -> None:
    '''Move an unparseable watch_rules.json aside instead of silently resetting.

    A corrupt file used to be treated as "no rules", so the next add() overwrote
    it with a one-element list and the user's rules were gone with no trace.
    Keep a timestamped copy for recovery and report the problem.
    '''
    stamp = datetime.datetime.now().strftime('%Y%m%dT%H%M%S')
    dest = '{0}.corrupt-{1}'.format(WATCH_FILE, stamp)
    try:
        os.replace(WATCH_FILE, dest)
    except OSError:
        return
    try:
        with open(dest + '.why.txt', 'w', encoding='utf-8') as f:
            f.write(reason + '\n')
    except OSError:
        pass
    log.warning(
        'vibe_trading: watch_rules.json was unreadable (%s); moved to %s',
        reason, dest,
    )


def _read_watches() -> List[Dict[str, Any]]:
    try:
        with open(WATCH_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, list):
            return [w for w in data if isinstance(w, dict)]
    except FileNotFoundError:
        pass
    except json.JSONDecodeError as e:
        _quarantine_corrupt('invalid JSON: ' + str(e))
    except Exception as e:  # pragma: no cover - unreadable mount
        _quarantine_corrupt('read failed: ' + str(e))
    return []


def _write_watches(watches: List[Dict[str, Any]]) -> bool:
    tmp = WATCH_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(watches, f, indent=2, ensure_ascii=False)
        os.replace(tmp, WATCH_FILE)
        return True
    except Exception:
        return False


def _clean_symbol(symbol: Any) -> str:
    return str(symbol or '').replace(' ', '').strip()


def time_now_iso() -> str:
    return datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S')


def extract_last_close(res: Dict[str, Any]) -> Optional[float]:
    '''Best-effort: pull the most recent close price out of a get_market_data
    response envelope. The upstream payload shape varies by loader; handle
    the common shapes and otherwise give up gracefully (None).'''
    data = res.get('data')

    def _row_close(row: Any) -> Optional[float]:
        if not isinstance(row, dict):
            return None
        for ck in _CLOSE_KEYS:
            v = row.get(ck)
            if isinstance(v, (int, float)) and v > 0:
                return float(v)
        return None

    if isinstance(data, dict):
        for ck in _CLOSE_KEYS:
            v = data.get(ck)
            if isinstance(v, (int, float)) and v > 0:
                return float(v)

    rows: List[Any] = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        for rk in _ROW_KEYS:
            inner = data.get(rk)
            if isinstance(inner, list):
                rows = inner
                break
        if not rows:
            # {symbol: [rows]} or {symbol: {close: ...}} keyed maps
            for v in data.values():
                if isinstance(v, list):
                    rows = v
                    break
                if isinstance(v, dict):
                    for ck in _CLOSE_KEYS:
                        v2 = v.get(ck)
                        if isinstance(v2, (int, float)) and v2 > 0:
                            return float(v2)

    for row in reversed(rows):
        close = _row_close(row)
        if close is not None:
            return close
    return None


def _evaluate(rule: Dict[str, Any], res: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        'id': rule.get('id'),
        'symbol': rule.get('symbol'),
        'condition': rule.get('condition'),
        'threshold': rule.get('threshold'),
        'note': rule.get('note') or '',
        'last_close': None,
        'triggered': False,
        'error': None,
    }
    if not res.get('ok'):
        out['error'] = str(res.get('error') or 'quote failed')[:200]
        return out
    close = extract_last_close(res)
    if close is None:
        out['error'] = 'no close price found in quote payload'
        return out
    out['last_close'] = close
    try:
        threshold = float(rule.get('threshold'))
    except (TypeError, ValueError):
        out['error'] = 'rule has invalid threshold'
        return out
    if rule.get('condition') == 'price_above':
        out['triggered'] = close >= threshold
    elif rule.get('condition') == 'price_below':
        out['triggered'] = close <= threshold
    return out


class Watch(ApiHandler):
    async def process(self, input_data: Dict[str, Any], request) -> Dict[str, Any]:
        action = (input_data.get('action') or '').strip().lower()

        if action == 'list':
            # Off-loop: this is a blocking open()/json.load() on the 9p mount.
            return {'success': True, 'watches': await asyncio.to_thread(_read_watches)}

        if action == 'add':
            symbol = _clean_symbol(input_data.get('symbol'))
            condition = (input_data.get('condition') or '').strip().lower()
            try:
                threshold = float(input_data.get('threshold'))
            except (TypeError, ValueError):
                return {'success': False, 'error': 'threshold must be a number'}
            if not symbol:
                return {'success': False, 'error': 'symbol is required'}
            if not re.match(r'^[\w./:^=-]+$', symbol):
                return {'success': False, 'error': 'symbol contains invalid characters'}
            if condition not in CONDITIONS:
                return {'success': False, 'error': 'condition must be one of: ' + ', '.join(CONDITIONS)}
            if threshold <= 0:
                return {'success': False, 'error': 'threshold must be > 0'}

            note = str(input_data.get('note') or '')[:200]
            source = (input_data.get('source') or 'auto').strip() or 'auto'

            def _add() -> Dict[str, Any]:
                # The whole read-modify-write runs inside the lock AND inside a
                # worker thread: it is blocking file I/O on the 9p mount, and
                # holding the lock across it is what stops two concurrent adds
                # from erasing each other's rule. See AGENTS.md invariant 23.
                with _rules_lock:
                    watches = _read_watches()
                    watches.append({
                        'id': _new_id(),
                        'symbol': symbol,
                        'source': source,
                        'condition': condition,
                        'threshold': threshold,
                        'note': note,
                        'created': time_now_iso(),
                    })
                    if not _write_watches(watches):
                        return {'success': False, 'error': 'could not write watch_rules.json'}
                    return {'success': True, 'watches': watches}

            return await asyncio.to_thread(_add)

        if action == 'remove':
            rid = str(input_data.get('id') or '').strip()

            def _remove() -> Dict[str, Any]:
                with _rules_lock:
                    watches = _read_watches()
                    remaining = [w for w in watches if w.get('id') != rid]
                    if len(remaining) == len(watches):
                        return {'success': False, 'error': 'no rule with id: ' + repr(rid)}
                    # The write result was discarded, so a failed write (a
                    # read-only or wedged 9p mount) reported success while
                    # the rule was still on disk. The user would delete it
                    # again, or assume it was gone and act on a stale alert.
                    if not _write_watches(remaining):
                        return {'success': False,
                                'error': 'could not write watch_rules.json'}
                    return {'success': True, 'watches': remaining}

            return await asyncio.to_thread(_remove)

        if action == 'check':
            return await _check()

        return {'success': False, 'error': "missing or unknown 'action' (one of: list, add, remove, check)"}


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


async def _check() -> Dict[str, Any]:
    # Absolute-path import: the plugin root is not on sys.path, and
    # `from api import dashboard` would resolve a *second* copy of that module
    # (see vibe_trading_loader.py), defeating its shared quote cache.
    _db = _vt.load('dashboard', 'api')  # reuse the cached quote path

    # Read outside the lock (it is only a snapshot for evaluation), but do the
    # last-triggered write INSIDE the lock and re-read the file there. The old
    # code read once, awaited N quote round-trips, then wrote that stale list
    # back -- so a rule added while the quotes were in flight was silently
    # erased. Off-loop file I/O also keeps the 9p stat-wedge off the event loop.
    watches = await asyncio.to_thread(_read_watches)
    if not watches:
        return {'success': True, 'checked_at': time_now_iso(), 'results': [], 'triggered': 0}

    results: List[Dict[str, Any]] = []
    for rule in watches:
        res = await _db._quote(codes=[rule.get('symbol') or ''], source=rule.get('source') or 'auto')
        results.append(_evaluate(rule, res))

    # Stamp last-triggered state so the page can colour rules after a
    # reload too. Re-read under the lock and merge onto the CURRENT file
    # contents: a rule added mid-check is preserved. A storage failure never
    # fails the request.
    triggered_ids = {r['id'] for r in results if r.get('triggered')}
    await asyncio.to_thread(_stamp_triggered, triggered_ids)

    return {
        'success': True,
        'checked_at': time_now_iso(),
        'results': results,
        'triggered': sum(1 for r in results if r.get('triggered')),
    }


def _stamp_triggered(triggered_ids: set) -> None:
    '''Merge the last-triggered flags back onto the on-disk rule set.

    Must run under `_rules_lock`. Reads the file fresh (so rules added while
    the check was running survive) and only rewrites when something changed.
    '''
    with _rules_lock:
        current = _read_watches()
        if not current:
            return
        changed = False
        for w in current:
            flag = w.get('id') in triggered_ids
            if bool(w.get('last_triggered')) != flag:
                w['last_triggered'] = flag
                changed = True
        if changed:
            _write_watches(current)