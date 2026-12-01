"""Rolling on-disk OHLCV history for ETF pair scans."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from mcp_server.backtest_engine import Bar, coerce_bar_datetime

_MINUTES = {"1m": 1, "5m": 5, "10m": 10, "15m": 15, "30m": 30, "1h": 60,
            "2h": 120, "4h": 240, "1d": 1440}


class PairBarStore:
    def __init__(self, directory: Path, source: Callable[[], str]):
        self.directory = directory
        self.source = source

    def load(self, source: str, symbol: str, days: int, period: str, fetch: Callable[[int], list[Bar]],
             *, now: datetime | None = None) -> list[Bar]:
        if period not in _MINUTES:
            return fetch(days)
        now = now or datetime.now(timezone.utc)
        today = now.astimezone().date()  # Calendar-day API uses the server's date.today().
        days = max(1, days)
        since = today - timedelta(days=days)
        closed = coerce_bar_datetime(now) - timedelta(minutes=_MINUTES[period])
        key = json.dumps([source, symbol.strip().upper(), period]).encode()
        filename = hashlib.sha256(key).hexdigest() + '.sqlite3'
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logging.getLogger(__name__).warning('Cannot create pair candle cache: %s', exc)
            return fetch(days)
        try:
            with closing(sqlite3.connect(self.directory / filename, timeout=5)) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS bars (stamp TEXT PRIMARY KEY, o REAL, h REAL, l REAL, c REAL, v REAL) WITHOUT ROWID')
                db.execute('CREATE TABLE IF NOT EXISTS coverage (id INTEGER PRIMARY KEY, since TEXT, days INTEGER)')
                # A separate database per series keeps unrelated symbols independent.
                db.execute('BEGIN IMMEDIATE')
                meta = db.execute('SELECT since,days FROM coverage WHERE id=1').fetchone()
                anchor = db.execute('SELECT stamp,o,h,l,c FROM bars ORDER BY stamp DESC LIMIT 1').fetchone()
                horizon = max(meta[1] if meta else 0, days)
                span = horizon
                if anchor and meta and date.fromisoformat(meta[0]) <= since:
                    span = min(horizon, max(1, (today - date.fromisoformat(anchor[0][:10])).days + 1))
                rows = self._rows(fetch(span))
                if not rows:
                    return []
                rebuild = span == horizon
                if not rebuild:
                    # A truncated tail or revised (e.g. split-adjusted) anchor cannot be spliced safely.
                    overlap = rows.get(anchor[0])
                    if overlap is None or overlap[:4] != anchor[1:]:
                        rows = self._rows(fetch(horizon))
                        if not rows:
                            return []
                        rebuild = True
                if anchor and max(rows) < anchor[0]:
                    raise ValueError('pair candle response is older than the stored history')
                keep_from = today - timedelta(days=horizon)
                if rebuild:
                    if anchor and anchor[0] >= keep_from.isoformat() and min(rows) > anchor[0]:
                        raise ValueError('pair candle response does not cover the history gap')
                    db.execute('DELETE FROM bars')
                    first = date.fromisoformat(min(rows)[:10])
                    covered = max(keep_from, first - timedelta(days=5))  # allow weekends/holidays
                else:
                    covered = max(keep_from, date.fromisoformat(meta[0]))
                    db.execute('DELETE FROM bars WHERE stamp < ?', (keep_from.isoformat(),))
                close_cutoff = closed.isoformat()
                db.executemany('INSERT OR REPLACE INTO bars VALUES(?,?,?,?,?,?)',
                               ((stamp, *values) for stamp, values in rows.items()
                                if keep_from.isoformat() <= stamp <= close_cutoff))
                db.execute('INSERT OR REPLACE INTO coverage VALUES(1,?,?)', (covered.isoformat(), horizon))
                records = list(db.execute('SELECT * FROM bars WHERE stamp >= ? ORDER BY stamp', (since.isoformat(),)))
                records.extend((stamp, *rows[stamp]) for stamp in sorted(rows) if stamp > close_cutoff and stamp >= since.isoformat())
                return [Bar(datetime.fromisoformat(stamp), *values) for stamp, *values in records]
        except sqlite3.Error as exc:
            logging.getLogger(__name__).warning('Pair candle cache unavailable for %s %s: %s', symbol, period, exc)
            return fetch(days)

    @staticmethod
    def _rows(bars: list[Bar]) -> dict[str, tuple[float, ...]]:
        rows = {}
        for bar in bars:
            values = tuple(float(v) for v in (bar.open, bar.high, bar.low, bar.close, bar.volume))
            if not all(math.isfinite(v) for v in values):
                raise ValueError('non-finite pair candle')
            rows[coerce_bar_datetime(bar.date).isoformat()] = values
        return rows
