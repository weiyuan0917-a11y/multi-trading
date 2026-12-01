"""Closed-bar signals shared by the shadow observer and opt-in ETF pair entry strategy."""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from api.etf_pair_trading import MTF_ENTRY as RULE, mtf_proxy_for_pair
from mcp_server.backtest_engine import coerce_bar_datetime

NY = ZoneInfo('America/New_York')
ENTRY_CLAIM_MAX_ATTEMPTS = 2
ENTRY_CLAIM_RETRY_DELAY_SECONDS = 15
ENTRY_CLAIM_RESERVATION_LEASE_SECONDS = 30


def _closed(rows, minutes, cutoff):
    # Data adapters normalize bar OPEN times to naive UTC. Only consider actual trades.
    valid = {}
    for b in rows:
        start = coerce_bar_datetime(b.date).replace(tzinfo=timezone.utc)
        end = start + timedelta(minutes=minutes)
        if end > cutoff or start.minute % minutes or start.second or start.microsecond:
            continue
        if all(math.isfinite(x) and x > 0 for x in (b.close, b.high, b.volume)) and b.high >= b.close:
            valid[end] = b
    return sorted(valid.items())


def observe(asof, load, market='us', long_symbol='SOXL.US', short_symbol='SOXS.US'):
    """load(symbol, days, period); timestamps are aligned to the last closed 5m bar."""
    local = asof.astimezone(NY)
    session = 'premarket' if time(4) <= local.time() < time(9, 30) else 'regular' if time(9, 30) <= local.time() < time(16) else 'outside'
    proxy = mtf_proxy_for_pair(market, long_symbol, short_symbol)
    out = {'rule': RULE, 'mode': 'shadow', 'session': session, 'proxy': proxy}
    if proxy is None:
        return {**out, 'status': 'unsupported'}
    if local.weekday() >= 5 or session == 'outside':
        return {**out, 'status': 'outside'}
    utc = asof.astimezone(timezone.utc)
    end5 = utc.replace(minute=utc.minute // 5 * 5, second=0, microsecond=0)
    end15 = end5.replace(minute=end5.minute // 15 * 15)
    bars = _closed(load(proxy, 10, '15m'), 15, end5)
    # Never carry a previous session's direction into a new session. Historical
    # observations may warm the averages but cannot replace the latest candle.
    start = datetime.combine(local.date(), time(4) if session == 'premarket' else time(9, 30), NY)
    if len(bars) < 60 or bars[-1][0] != end15 or end15 - timedelta(minutes=15) < start:
        return {**out, 'status': 'direction_missing', 'history_count': len(bars)}
    closes = [b.close for _, b in bars[-60:]]
    price, fast, slow = closes[-1], sum(closes[-20:])/20, sum(closes)/60
    side = 'long' if price > fast > slow else 'short' if price < fast < slow else None
    out.update(direction=side or 'neutral', direction_end=end15.isoformat(), proxy_close=price, ma20=fast, ma60=slow)
    if not side:
        return {**out, 'status': 'neutral'}
    symbol = long_symbol if side == 'long' else short_symbol
    out['symbol'] = symbol
    leg = _closed(load(symbol, 5, '5m'), 5, end5)
    if len(leg) < 20 or leg[-1][0] != end5 or leg[-2][0] != end5 - timedelta(minutes=5):
        return {**out, 'status': 'entry_missing'}
    close, high, average = leg[-1][1].close, leg[-2][1].high, sum(b.close for _, b in leg[-20:])/20
    return {**out, 'entry_end': end5.isoformat(), 'close': close, 'previous_high': high, 'entry_ma20': average,
            'status': 'triggered' if close > high and close > average else 'no_breakout'}


class ShadowObserver:
    """Service-local calculation cache; durable idempotency scoped by data route + pair + bar."""
    def __init__(self):
        self.slot = None
        self.results = {}

    def sample(self, now, source, load, market='us', long_symbol='SOXL.US', short_symbol='SOXS.US'):
        slot = int(now.timestamp()) // 300
        if self.slot != slot:
            self.slot, self.results = slot, {}
        cache_key = (
            source,
            str(market or '').strip().lower(),
            str(long_symbol or '').strip().upper(),
            str(short_symbol or '').strip().upper(),
        )
        cached = self.results.get(cache_key)
        if cached and (cached[1]['status'] not in {'direction_missing', 'entry_missing'} or now.timestamp() - cached[0] < 30):
            return dict(cached[1])
        result = observe(now, load, market=market, long_symbol=long_symbol, short_symbol=short_symbol)
        self.results[cache_key] = (now.timestamp(), result)
        return dict(result)


def record_candidate(directory: Path, source, pair_id, sample):
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / 'shadow_candidates.sqlite3', timeout=1)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS candidates (source TEXT, pair_id TEXT, rule TEXT, entry_end TEXT, payload TEXT NOT NULL, PRIMARY KEY(source,pair_id,rule,entry_end))')
        cur = db.execute('INSERT OR IGNORE INTO candidates VALUES (?,?,?,?,?)',
                         (source, pair_id, RULE, sample['entry_end'], json.dumps(sample, ensure_ascii=False, allow_nan=False)))
        return cur.rowcount == 1


def _ensure_claim_table(db):
    db.execute(
        'CREATE TABLE IF NOT EXISTS claims ('
        'source TEXT, pair_id TEXT, rule TEXT, bar_end TEXT, paper INTEGER, '
        'status TEXT NOT NULL DEFAULT \'consumed\', attempt_count INTEGER NOT NULL DEFAULT 1, '
        'updated_at TEXT NOT NULL DEFAULT \'\', '
        'PRIMARY KEY(source,pair_id,rule,bar_end,paper))'
    )
    columns = {row[1] for row in db.execute('PRAGMA table_info(claims)')}
    # Existing claims predate outcome tracking; keep them consumed to avoid replaying
    # entries whose broker submission result can no longer be reconstructed.
    migrations = (
        ('status', "TEXT NOT NULL DEFAULT 'consumed'"),
        ('attempt_count', 'INTEGER NOT NULL DEFAULT 1'),
        ('updated_at', "TEXT NOT NULL DEFAULT ''"),
    )
    for name, declaration in migrations:
        if name not in columns:
            db.execute(f'ALTER TABLE claims ADD COLUMN {name} {declaration}')


def _claim_timestamp(now=None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def claim_entry(
    directory: Path,
    source: str,
    pair_id: str,
    bar_end: str,
    paper: bool,
    *,
    now=None,
    retry_delay_seconds: int = ENTRY_CLAIM_RETRY_DELAY_SECONDS,
) -> bool:
    """Reserve a bar once; allow one delayed retry only after a definite no-submit result."""
    directory.mkdir(parents=True, exist_ok=True)
    now_dt = _claim_timestamp(now)
    now_text = now_dt.isoformat()
    with closing(sqlite3.connect(directory / 'mtf_entry_claims.sqlite3', timeout=1)) as db, db:
        _ensure_claim_table(db)
        cur = db.execute(
            'INSERT OR IGNORE INTO claims '
            '(source,pair_id,rule,bar_end,paper,status,attempt_count,updated_at) '
            'VALUES (?,?,?,?,?,?,?,?)',
            (source, pair_id, RULE, bar_end, int(paper), 'reserved', 1, now_text),
        )
        if cur.rowcount == 1:
            return True
        row = db.execute(
            'SELECT status,attempt_count,updated_at FROM claims '
            'WHERE source=? AND pair_id=? AND rule=? AND bar_end=? AND paper=?',
            (source, pair_id, RULE, bar_end, int(paper)),
        ).fetchone()
        if not row:
            return False
        try:
            last_attempt = datetime.fromisoformat(row[2]).astimezone(timezone.utc)
        except (TypeError, ValueError):
            return False
        elapsed = (now_dt - last_attempt).total_seconds()
        if row[0] == 'reserved':
            if elapsed < ENTRY_CLAIM_RESERVATION_LEASE_SECONDS:
                return False
            cur = db.execute(
                'UPDATE claims SET updated_at=? '
                'WHERE source=? AND pair_id=? AND rule=? AND bar_end=? AND paper=? '
                'AND status=? AND updated_at=?',
                (now_text, source, pair_id, RULE, bar_end, int(paper), 'reserved', row[2]),
            )
            return cur.rowcount == 1
        if row[0] != 'retryable_failure' or int(row[1] or 0) >= ENTRY_CLAIM_MAX_ATTEMPTS:
            return False
        if elapsed < max(0, int(retry_delay_seconds)):
            return False
        cur = db.execute(
            'UPDATE claims SET status=?,attempt_count=attempt_count+1,updated_at=? '
            'WHERE source=? AND pair_id=? AND rule=? AND bar_end=? AND paper=? '
            'AND status=? AND attempt_count=?',
            ('reserved', now_text, source, pair_id, RULE, bar_end, int(paper), 'retryable_failure', int(row[1])),
        )
        return cur.rowcount == 1


def begin_entry_dispatch(directory: Path, source: str, pair_id: str, bar_end: str, paper: bool, *, now=None) -> bool:
    """Persist the point after which a process crash makes submission outcome ambiguous."""
    with closing(sqlite3.connect(directory / 'mtf_entry_claims.sqlite3', timeout=1)) as db, db:
        _ensure_claim_table(db)
        cur = db.execute(
            'UPDATE claims SET status=?,updated_at=? '
            'WHERE source=? AND pair_id=? AND rule=? AND bar_end=? AND paper=? AND status=?',
            ('submitting', _claim_timestamp(now).isoformat(), source, pair_id, RULE, bar_end, int(paper), 'reserved'),
        )
        return cur.rowcount == 1


def finish_entry_claim(
    directory: Path,
    source: str,
    pair_id: str,
    bar_end: str,
    paper: bool,
    submission_outcome: str,
    *,
    now=None,
) -> dict:
    """Release only definitive no-submit failures; preserve ambiguous and accepted claims."""
    outcome = str(submission_outcome or '').strip().lower()
    with closing(sqlite3.connect(directory / 'mtf_entry_claims.sqlite3', timeout=1)) as db, db:
        _ensure_claim_table(db)
        row = db.execute(
            'SELECT attempt_count FROM claims WHERE source=? AND pair_id=? AND rule=? AND bar_end=? AND paper=?',
            (source, pair_id, RULE, bar_end, int(paper)),
        ).fetchone()
        if not row:
            return {'status': 'missing', 'attempt_count': 0}
        attempts = int(row[0] or 0)
        if outcome == 'not_submitted':
            status = 'retryable_failure' if attempts < ENTRY_CLAIM_MAX_ATTEMPTS else 'failed'
        elif outcome == 'unknown':
            status = 'submission_unknown'
        else:
            status = 'consumed'
        db.execute(
            'UPDATE claims SET status=?,updated_at=? '
            'WHERE source=? AND pair_id=? AND rule=? AND bar_end=? AND paper=?',
            (status, _claim_timestamp(now).isoformat(), source, pair_id, RULE, bar_end, int(paper)),
        )
        return {'status': status, 'attempt_count': attempts}


def entry_claim_status(directory: Path, source: str, pair_id: str, bar_end: str, paper: bool) -> dict | None:
    with closing(sqlite3.connect(directory / 'mtf_entry_claims.sqlite3', timeout=1)) as db, db:
        _ensure_claim_table(db)
        row = db.execute(
            'SELECT status,attempt_count FROM claims WHERE source=? AND pair_id=? AND rule=? AND bar_end=? AND paper=?',
            (source, pair_id, RULE, bar_end, int(paper)),
        ).fetchone()
    return {'status': row[0], 'attempt_count': int(row[1] or 0)} if row else None
