"""Per-service history rankings for ETF pair scans. Never cache live decisions."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from mcp_server.backtest_engine import Bar, coerce_bar_datetime

_PERIOD = timedelta(minutes=5)
Rows = list[dict[str, Any]]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _closed_bars(bars: list[Bar], as_of: datetime) -> tuple[list[Bar], datetime | None]:
    cutoff = as_of.replace(tzinfo=None) - _PERIOD  # UTC; internal bar times are UTC-naive
    closed = []
    latest = None
    for bar in bars:
        opened = coerce_bar_datetime(bar.date)
        if opened <= cutoff:
            closed.append(bar)
            if latest is None or opened > latest:
                latest = opened
    close_time = (latest + _PERIOD).replace(tzinfo=timezone.utc) if latest is not None else None
    return closed, close_time


class PairHistoryScores:
    """Owned by the scan service; pair scans are serialized by its scan lock."""

    def __init__(self, capacity: int = 128):
        self._entries: OrderedDict[str, tuple[datetime, Rows]] = OrderedDict()
        self._capacity = capacity

    def score(self, key: str, days: int, fetch: Callable[[int], list[Bar]], backtest: Callable[[list[Bar]], Rows]) -> Rows:
        previous = self._entries.get(key)
        now = _utc_now()
        observed = None
        if previous:
            last_close, saved = previous
            self._entries.move_to_end(key)
            # Within this interval no later 5m candle can have closed yet.
            hit = last_close <= now < last_close + _PERIOD
            if not hit and days > 1 and now >= last_close + _PERIOD:
                # Outside session or delayed feed: check a short tail before fetching the full window.
                try:
                    _, observed = _closed_bars(fetch(1), now)
                    hit = observed == last_close
                except Exception:
                    pass  # The normal history request below is authoritative.
            if hit:
                return [dict(row, history_reused=True) for row in deepcopy(saved)]

        # Take the cutoff BEFORE fetching: a slow request can straddle a close.
        as_of = _utc_now()
        closed, closed_at = _closed_bars(fetch(days), as_of)
        if closed_at is None:
            return []
        # A shorter feed request can see a newly published candle before the
        # full window catches up. Retry next scan instead of ranking stale data.
        if (observed and closed_at < observed) or (previous and closed_at < previous[0]):
            raise ValueError("historical 5m window is behind the observed candle")
        if previous and closed_at == previous[0]:
            return [dict(row, history_reused=True) for row in deepcopy(previous[1])]
        rows = backtest(closed)
        for row in rows:
            row.update(history_bar_closed_at=closed_at.isoformat(), history_reused=False)
        if rows and not any('error' in row for row in rows):
            self._entries[key] = (closed_at, deepcopy(rows))
            self._entries.move_to_end(key)
            if len(self._entries) > self._capacity:
                self._entries.popitem(last=False)
        return rows
