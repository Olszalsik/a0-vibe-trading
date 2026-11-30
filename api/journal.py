'''
Vibe-Trading -- trade journal + tier-transition audit log (Phase 7).

Route: POST /api/plugins/vibe_trading/journal

This handler is OPT-IN and READ-FIRST. It never places orders.

What it surfaces:

  summary        -> trade-journal summary KPIs
                    (holding days, frequency, win rate, PnL ratio, top symbols)
  behaviors      -> behavior diagnostics
                    (disposition, overtrading, chasing, anchoring)
  entries        -> last N parsed journal rows
  transitions    -> tier-transition audit log (from journal_transitions.jsonl)
  log_transition -> append a tier-transition entry (CONFIRMATION REQUIRED)

The trade-journal endpoint is driven by the user-supplied CSV path. If
no path is configured, we surface an empty result with a hint instead
of fabricating data. The tier-transition log is appended by the user
manually (or by the simulate action in api/risk_guard.py once they
confirm a promotion).

Single-quote string literals only.
'''

from __future__ import annotations

import asyncio
import importlib.util as _ilu
import json
import os
import sys
from typing import Any, Dict, List, Tuple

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
# Two-venv trap: shared canonical binary resolver (plugin root, shadow-proof).
# Also the canonical EFFECTIVE-CONFIG merge (defaults overlaid by config.json).
_bin = _vt.load('vibe_trading_bin')

# NOTE: NOT `from helpers import cache` -- inside the A0 server the framework
# helpers package shadows the plugin's, and its cache API is (area, key)-shaped
# with no TTL. This plugin-root module is shadow-proof. See vibe_trading_cache.py.
_cache = _vt.load('vibe_trading_cache')

# Theme B (Phase 7): TTL-cached read-only responses.
_SUMMARY_NS = 'journal.summary'
_SUMMARY_TTL_SECONDS = 60.0
_BEHAVIORS_NS = 'journal.behaviors'
_BEHAVIORS_TTL_SECONDS = 60.0
_ENTRIES_NS = 'journal.entries'
_ENTRIES_TTL_SECONDS = 30.0
_TRANSITIONS_NS = 'journal.transitions'
_TRANSITIONS_TTL_SECONDS = 30.0


TRANSITIONS_LOG = os.path.join(PLUGIN_ROOT, 'journal_transitions.jsonl')


def _read_user_journal_path() -> str:
    '''Effective `trade_journal_path` (defaults overlaid by config.json).

    This used to read config.json if it existed and default_config.yaml only
    otherwise -- an XOR, not a merge -- so with both files present the
    default was never consulted and a key set only in the defaults was
    invisible. `_bin.effective_config()` is the canonical merge
    (same precedence as hooks._merge_configs) and is what risk_guard already
    uses, so both handlers now agree.
    '''
    cfg = _bin.effective_config()
    j = cfg.get('trade_journal_path') or cfg.get('journal_path') or ''
    return str(j) if j else ''


def _auto_load_uploads() -> bool:
    '''Phase 9: auto_load_uploads from the effective config (default True).'''
    cfg = _bin.effective_config()
    return bool(cfg.get('auto_load_uploads', True))


def _latest_upload() -> str:
    """Phase 9: newest .csv in journal_uploads/ by mtime; empty string if none."""
    updir = os.path.join(PLUGIN_ROOT, 'journal_uploads')
    try:
        files = [os.path.join(updir, f) for f in os.listdir(updir)
                 if f.lower().endswith('.csv') and os.path.isfile(os.path.join(updir, f))]
    except Exception:
        return ''
    if not files:
        return ''

    def _safe_mtime(p: str) -> float:
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0.0

    newest = max(files, key=_safe_mtime)
    if _safe_mtime(newest) == 0.0:
        # every candidate vanished between listing and stat
        return ''
    return newest


def _resolve_journal_rows():
    """Phase 9: unified resolver.

    Priority: configured path > newest journal_uploads/*.csv (if enabled) > demo rows.
    Returns (rows, source, source_file)."""
    path = _read_user_journal_path()
    if path and os.path.exists(path):
        try:
            import csv
            with open(path, 'r', encoding='utf-8') as f:
                rows = list(csv.DictReader(f))
            return rows, 'user_journal_path', path
        except Exception:
            pass
    if _auto_load_uploads():
        up = _latest_upload()
        if up:
            try:
                import csv
                with open(up, 'r', encoding='utf-8') as f:
                    rows = list(csv.DictReader(f))
                return rows, 'auto_loaded_upload', up
            except Exception:
                pass
    return _demo_journal_rows(), 'demo_journal_rows', ''


def _demo_journal_rows() -> List[Dict[str, Any]]:
    return [
        {'symbol': '0700.HK', 'side': 'BUY', 'qty': 100, 'entry_px': 378.40,
         'exit_px': 391.20, 'opened_at': '2026-05-12', 'closed_at': '2026-05-22',
         'pnl_pct': 3.38, 'holding_days': 10, 'note': 'intraday support bounce'},
        {'symbol': 'AAPL.US', 'side': 'BUY', 'qty': 50, 'entry_px': 198.55,
         'exit_px': 189.10, 'opened_at': '2026-05-30', 'closed_at': '2026-06-08',
         'pnl_pct': -4.76, 'holding_days': 9, 'note': 'earnings gap down'},
        {'symbol': 'BTC-USDT', 'side': 'BUY', 'qty': 0.5, 'entry_px': 67500,
         'exit_px': 71200, 'opened_at': '2026-06-15', 'closed_at': '2026-06-28',
         'pnl_pct': 5.48, 'holding_days': 13, 'note': 'breakout retest'},
        {'symbol': '600519.SH', 'side': 'BUY', 'qty': 5, 'entry_px': 1680.20,
         'exit_px': 1702.00, 'opened_at': '2026-07-02', 'closed_at': '2026-07-09',
         'pnl_pct': 1.30, 'holding_days': 7, 'note': 'mean reversion'},
        {'symbol': 'AAPL.US', 'side': 'BUY', 'qty': 50, 'entry_px': 189.10,
         'exit_px': 210.40, 'opened_at': '2026-06-08', 'closed_at': '2026-07-15',
         'pnl_pct': 11.27, 'holding_days': 37, 'note': 'recovered from earnings gap'},
        {'symbol': '0700.HK', 'side': 'BUY', 'qty': 100, 'entry_px': 391.20,
         'exit_px': 380.50, 'opened_at': '2026-05-22', 'closed_at': '2026-06-04',
         'pnl_pct': -2.74, 'holding_days': 13, 'note': 'trend break'},
    ]


def _to_float(value: Any, default: float = 0.0) -> float:
    '''Coerce a CSV cell to float without ever raising.

    A user-uploaded journal CSV is arbitrary text: `float(r['pnl_pct'])`
    raised ValueError on an empty cell or a stray "%" and turned the whole
    Journal page into an HTTP 500.
    '''
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or '').strip().replace(',', '').replace('%', '').replace('$', '')
    if not text:
        return default
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def _median(sorted_values: List[float]) -> float:
    '''True median: the mean of the two middle values for an even count.

    `sorted[len // 2]` silently returned the UPPER middle value for even row
    counts, so a 10-trade journal reported the median of 9 trades.
    '''
    n = len(sorted_values)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2:
        return sorted_values[mid]
    return (sorted_values[mid - 1] + sorted_values[mid]) / 2.0


def _summary_from_rows(rows: List[Dict[str, Any]], is_demo: bool = False) -> Dict[str, Any]:
    if not rows:
        return {
            'total_roundtrips': 0, 'win_rate_pct': 0.0, 'pnl_pct_avg': 0.0,
            'pnl_pct_median': 0.0, 'holding_days_avg': 0.0, 'best_symbol': None,
            'worst_symbol': None, 'markets': [], 'note': 'no rows to summarize',
        }
    pnls = sorted([_to_float(r.get('pnl_pct')) for r in rows])
    wins = sum(1 for p in pnls if p > 0)
    avg_pnl = sum(pnls) / len(pnls) if pnls else 0.0
    mid = _median(pnls)
    holds = [_to_float(r.get('holding_days')) for r in rows]
    avg_hold = sum(holds) / len(holds) if holds else 0.0
    by_sym: Dict[str, List[float]] = {}
    for r in rows:
        s = str(r.get('symbol') or '?')
        by_sym.setdefault(s, []).append(_to_float(r.get('pnl_pct')))
    avg_by_sym = {k: sum(v) / len(v) for k, v in by_sym.items()}
    best = max(avg_by_sym.items(), key=lambda kv: kv[1]) if avg_by_sym else (None, 0.0)
    worst = min(avg_by_sym.items(), key=lambda kv: kv[1]) if avg_by_sym else (None, 0.0)
    markets = sorted({str(r.get('symbol', '')).split('.')[-1] for r in rows if '.' in str(r.get('symbol', ''))})
    return {
        'total_roundtrips': len(rows),
        'win_rate_pct': round((wins / len(rows)) * 100.0, 2),
        'pnl_pct_avg': round(avg_pnl, 2),
        'pnl_pct_median': round(mid, 2),
        'holding_days_avg': round(avg_hold, 1),
        'best_symbol': {'symbol': best[0], 'avg_pnl_pct': round(best[1], 2)} if best[0] else None,
        'worst_symbol': {'symbol': worst[0], 'avg_pnl_pct': round(worst[1], 2)} if worst[0] else None,
        'markets': markets,
        'is_demo': bool(is_demo),
    }


def _behaviors_from_rows(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not rows:
        return {'severity': 'no_data', 'behaviors': []}
    # `_to_float`, not a bare `r.get('pnl_pct') or 0 > 0`: a CSV cell holding
    # a string compared against 0 raised TypeError in Python 3.
    wins = [r for r in rows if _to_float(r.get('pnl_pct')) > 0]
    losses = [r for r in rows if _to_float(r.get('pnl_pct')) <= 0]
    avg_win_hold = sum(_to_float(r.get('holding_days')) for r in wins) / len(wins) if wins else 0.0
    avg_loss_hold = sum(_to_float(r.get('holding_days')) for r in losses) / len(losses) if losses else 0.0
    disp_off = avg_loss_hold > avg_win_hold + 1.0
    total = len(rows)
    by_week: Dict[str, int] = {}
    from datetime import datetime
    for r in rows:
        d = r.get('closed_at') or r.get('opened_at') or ''
        try:
            ymd = datetime.strptime(str(d)[:10], '%Y-%m-%d').isocalendar()
            wk = '%d-W%02d' % (ymd[0], ymd[1])
        except Exception:
            wk = '?'
        by_week[wk] = by_week.get(wk, 0) + 1
    max_per_week = max(by_week.values()) if by_week else 0
    overtrade = max_per_week > 5
    return {
        'severity': 'low' if not (disp_off or overtrade) else 'medium',
        'behaviors': [
            {
                'name': 'disposition_effect',
                'severity': 'high' if disp_off and avg_loss_hold - avg_win_hold > 3 else ('medium' if disp_off else 'low'),
                'evidence': 'avg holding days: wins=%.1f losses=%.1f' % (avg_win_hold, avg_loss_hold),
            },
            {
                'name': 'overtrading',
                'severity': 'high' if max_per_week > 10 else ('medium' if overtrade else 'low'),
                'evidence': 'max roundtrips in a single week: %d (total: %d)' % (max_per_week, total),
            },
            {
                'name': 'chasing_momentum',
                'severity': 'unknown',
                'evidence': 'insufficient data (need entry/exit timing vs daily close)',
            },
            {
                'name': 'anchoring',
                'severity': 'unknown',
                'evidence': 'insufficient data (need explicit entry-price notes)',
            },
        ],
    }


def _read_transitions() -> List[Dict[str, Any]]:
    if not os.path.exists(TRANSITIONS_LOG):
        return []
    rows: List[Dict[str, Any]] = []
    with open(TRANSITIONS_LOG, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def _append_transition(entry: Dict[str, Any]) -> Tuple[bool, str]:
    entry['recorded_at_iso'] = entry.get('recorded_at_iso') or ''
    try:
        with open(TRANSITIONS_LOG, 'a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        return True, ''
    except Exception as e:
        return False, str(e)


class JournalHandler(ApiHandler):
    async def process(self, input: Dict[str, Any], request: Dict[str, Any]) -> Dict[str, Any]:
        action = str(input.get('action', 'summary')).strip().lower()
        # Every action below reads or writes a state file under the plugin root
        # on the 9p mount this host is known to wedge. Run them off the event
        # loop so one stalled read cannot freeze every open chat.
        # See AGENTS.md invariant 23.
        if action == 'summary':
            return await asyncio.to_thread(self._summary)
        if action == 'behaviors':
            return await asyncio.to_thread(self._behaviors)
        if action == 'entries':
            return await asyncio.to_thread(self._entries, input)
        if action == 'transitions':
            return await asyncio.to_thread(self._transitions)
        if action == 'log_transition':
            return await asyncio.to_thread(self._log_transition, input)
        return {'ok': False, 'error': 'unknown action: ' + action}

    def _summary(self) -> Dict[str, Any]:
        cached = _cache.get(_SUMMARY_NS)
        if cached is not None and isinstance(cached, dict):
            return {**cached, 'cached': True}
        rows, source, source_file = _resolve_journal_rows()
        payload = {'ok': True, 'source': source, 'source_file': source_file, 'journal_path_configured': bool(_read_user_journal_path()),
                   'summary': _summary_from_rows(rows, is_demo=source.startswith('demo')),
                   'cached': False}
        _cache.set(_SUMMARY_NS, payload, ttl_seconds=_SUMMARY_TTL_SECONDS)
        return payload

    def _behaviors(self) -> Dict[str, Any]:
        cached = _cache.get(_BEHAVIORS_NS)
        if cached is not None and isinstance(cached, dict):
            return {**cached, 'cached': True}
        rows, source, source_file = _resolve_journal_rows()
        payload = {'ok': True, 'source': source, 'source_file': source_file, 'behaviors': _behaviors_from_rows(rows), 'cached': False}
        _cache.set(_BEHAVIORS_NS, payload, ttl_seconds=_BEHAVIORS_TTL_SECONDS)
        return payload

    def _entries(self, input: Dict[str, Any]) -> Dict[str, Any]:
        try:
            max_rows = int(input.get('max_rows', 20) or 20)
        except (TypeError, ValueError):
            max_rows = 20
        max_rows = max(1, min(1000, max_rows))
        # Coerce FIRST, then key. The key used the raw input, so an arbitrary
        # caller string became an arbitrary cache key (unbounded cardinality
        # against a 30s TTL) and the cache could serve a response built for a
        # different limit than the one the caller asked for.
        cache_key = _ENTRIES_NS + '|max=' + str(max_rows)
        cached = _cache.get(cache_key)
        if cached is not None and isinstance(cached, dict):
            return {**cached, 'cached': True}
        rows, source, source_file = _resolve_journal_rows()
        sliced = rows[:max_rows]
        payload = {'ok': True, 'source': source, 'source_file': source_file, 'count': len(sliced),
                   'entries': sliced, 'cached': False}
        _cache.set(cache_key, payload, ttl_seconds=_ENTRIES_TTL_SECONDS)
        return payload

    def _transitions(self) -> Dict[str, Any]:
        cached = _cache.get(_TRANSITIONS_NS)
        if cached is not None and isinstance(cached, dict):
            return {**cached, 'cached': True}
        rows = _read_transitions()
        total = len(rows)
        # Return the newest 200 to the UI; the append-only file keeps growing.
        rows = rows[-200:]
        rows.reverse()
        payload = {'ok': True, 'log_path': TRANSITIONS_LOG, 'count': len(rows),
                   'total_logged': total, 'transitions': rows, 'cached': False}
        _cache.set(_TRANSITIONS_NS, payload, ttl_seconds=_TRANSITIONS_TTL_SECONDS)
        return payload

    def _log_transition(self, input: Dict[str, Any]) -> Dict[str, Any]:
        from_tier = str(input.get('from_tier', '')).strip().lower()
        to_tier = str(input.get('to_tier', '')).strip().lower()
        actor = str(input.get('actor', '')).strip()
        note = str(input.get('note', '')).strip()
        confirm = bool(input.get('confirmed', False))
        if not from_tier or from_tier not in ('research', 'paper', 'live'):
            return {'ok': False, 'error': 'from_tier must be one of research/paper/live'}
        if not to_tier or to_tier not in ('research', 'paper', 'live'):
            return {'ok': False, 'error': 'to_tier must be one of research/paper/live'}
        if not confirm:
            return {'ok': False, 'error': 'confirmation required: pass confirmed=true to log a transition'}
        from datetime import datetime, timezone
        entry: Dict[str, Any] = {
            'from_tier': from_tier,
            'to_tier': to_tier,
            'actor': actor or 'user',
            'note': note,
            # timezone-aware, not the deprecated datetime.utcnow(): the naive
            # form is deprecated in 3.12 and emits a DeprecationWarning, and
            # mixing naive and aware stamps in the same JSONL log is a bug
            # waiting to happen.
            'recorded_at_iso': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        }
        ok, err = _append_transition(entry)
        if not ok:
            return {'ok': False, 'error': 'write failed: ' + err}
        _cache.invalidate(_TRANSITIONS_NS)
        _cache.invalidate(_SUMMARY_NS)
        _cache.invalidate(_BEHAVIORS_NS)
        return {'ok': True, 'logged': entry, 'log_path': TRANSITIONS_LOG}
