"""Local QQQ option-history access for 0DTE/expiry-aware replay and data checks.

The quote collector stores minute bars in SQLite while older research snapshots
are stored as JSON files.  This module keeps the SQLite details out of the
Strategy Lab and exposes the same replay-shaped rows for both consumers.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Any


_DB_ENV_NAMES = (
    "MULTITRADING_OPTION_QUOTE_DB_PATH",
    "QQQ_0DTE_QUOTE_DB_PATH",
    "QQQ_0DTE_QUOTE_COLLECTOR_DB_PATH",
)
_DEFAULT_DB_NAMES = (
    "multi_underlying_0dte_quotes.sqlite3",
    "qqq_0dte_quotes.sqlite3",
)
_HISTORY_CACHE_LOCK = threading.RLock()
_HISTORY_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, dict[str, list[dict[str, Any]]]], dict[str, Any]]] = {}
_SUMMARY_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]] = {}


def _is_us_market_trading_day(day: date) -> bool:
    """Use the collector holiday rules without requiring exchange_calendars."""

    from api.qqq_0dte_quote_collector_worker import is_us_market_trading_day

    return bool(is_us_market_trading_day(day))


def shift_us_trading_day(day: date, offset: int) -> date:
    """Shift a date by US market sessions, skipping weekends and holidays."""

    steps = int(offset)
    if steps == 0:
        return day
    direction = 1 if steps > 0 else -1
    remaining = abs(steps)
    current = day
    while remaining:
        current += timedelta(days=direction)
        if _is_us_market_trading_day(current):
            remaining -= 1
    return current


def _expiry_matches_signal_day(signal_day: str, expiry: str, offset: int) -> bool:
    try:
        signal = date.fromisoformat(str(signal_day)[:10])
        expected = date.fromisoformat(str(expiry)[:10])
    except (TypeError, ValueError):
        return False
    return shift_us_trading_day(signal, offset) == expected


def _db_signature(path: Path) -> tuple[int, int, int, int]:
    try:
        db_stat = path.stat()
    except OSError:
        return (0, 0, 0, 0)
    wal = path.with_name(path.name + "-wal")
    try:
        wal_stat = wal.stat()
        wal_size, wal_mtime = wal_stat.st_size, wal_stat.st_mtime_ns
    except OSError:
        wal_size, wal_mtime = 0, 0
    return db_stat.st_size, db_stat.st_mtime_ns, wal_size, wal_mtime


def _repo_root(root: Path | None = None) -> Path:
    return (Path(root) if root is not None else Path(__file__).resolve().parents[2]).resolve()


def _resolve_path(root: Path, raw: Any) -> Path | None:
    value = str(raw or "").strip()
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _config_paths(root: Path) -> list[Path]:
    paths = [
        root / "data" / "qqq_0dte" / "live_worker_config.json",
        root / "data" / "qqq_0dte_quote_collector" / "collector_config.json",
        root / ".qqq_0dte_quote_collector.runtime.json",
    ]
    owners = root / "data" / "owners"
    if owners.is_dir():
        paths.extend(sorted(owners.glob("*/qqq_0dte/live_worker_config.json")))
        paths.extend(sorted(owners.glob("*/qqq_0dte_quote_collector/collector_config.json")))
    return paths


def resolve_option_quote_db_path(root: Path | None = None) -> Path | None:
    """Return the configured local quote DB, preferring an existing file."""

    repo = _repo_root(root)
    candidates: list[Path] = []
    for env_name in _DB_ENV_NAMES:
        value = os.getenv(env_name)
        path = _resolve_path(repo, value)
        if path is not None:
            candidates.append(path)
    for config_path in _config_paths(repo):
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(raw, dict):
            continue
        for key in ("quote_collector_db_path", "option_flow_db_path", "db_path"):
            path = _resolve_path(repo, raw.get(key))
            if path is not None:
                candidates.append(path)
    option_dir = repo / "data" / "option_quotes"
    candidates.extend(option_dir / name for name in _DEFAULT_DB_NAMES)
    seen: set[str] = set()
    for path in candidates:
        key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        if path.is_file():
            return path
    return None


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _first_positive(*values: Any) -> float | None:
    for value in values:
        number = _positive(value)
        if number is not None:
            return number
    return None


def _mid_or_last_close(row: sqlite3.Row) -> float | None:
    bid = _positive(row["bid_close"])
    ask = _positive(row["ask_close"])
    if bid is not None and ask is not None and ask >= bid:
        return (bid + ask) / 2.0
    return _first_positive(row["mid_close"], row["last_close"], row["close"] if "close" in row.keys() else None)


def _bar_from_row(row: sqlite3.Row) -> dict[str, Any] | None:
    minute = str(row["minute_et"] or "").strip()
    symbol = str(row["option_symbol"] or "").strip().upper()
    expiry = str(row["expiry"] or "").strip()[:10]
    if not minute or not symbol or len(expiry) != 10:
        return None
    if int(row["stale"] or 0):
        return None
    bid_close = _positive(row["bid_close"])
    ask_close = _positive(row["ask_close"])
    mid_close = _positive(row["mid_close"])
    last_close = _positive(row["last_close"])
    open_price = _first_positive(row["last_open"], row["mid_open"], row["bid_open"], row["ask_open"], _mid_or_last_close(row))
    high_price = _first_positive(row["last_high"], row["mid_high"], row["bid_high"], row["ask_high"], open_price)
    low_price = _first_positive(row["last_low"], row["mid_low"], row["bid_low"], row["ask_low"], open_price)
    close_price = _first_positive(last_close, mid_close, bid_close, ask_close, open_price)
    if close_price is None:
        return None
    return {
        # last_ts_utc is the time at which the minute's close was observed.
        # Using minute_et (the bucket start) would leak a close quote backward
        # into a signal emitted earlier within that minute.
        "date": str(row["last_ts_utc"] or minute),
        "open": open_price or close_price,
        "high": high_price or close_price,
        "low": low_price or close_price,
        "close": close_price,
        "volume": row["volume"],
        "bid_close": bid_close,
        "ask_close": ask_close,
        "mid_close": mid_close,
        "last_close": last_close,
        "quote_count": int(row["samples"] or 0),
        "source": "local_quote_db",
        "quote_source": str(row["quote_source"] or "") or None,
        "first_ts_utc": str(row["first_ts_utc"] or "") or None,
        "last_ts_utc": str(row["last_ts_utc"] or "") or None,
    }


def _open_readonly(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def load_local_option_history(
    root: Path | None = None,
    *,
    underlying: str = "QQQ.US",
    expiry_offset_days: int = 0,
) -> tuple[dict[str, dict[str, list[dict[str, Any]]]], dict[str, Any]]:
    """Load valid, non-stale local minute bars grouped by expiry and symbol."""

    path = resolve_option_quote_db_path(root)
    offset = int(expiry_offset_days)
    if offset < 0:
        raise ValueError("expiry_offset_days_must_be_non_negative")
    empty_meta = {
        "available": False,
        "source": "local_quote_db",
        "path": str(path) if path else None,
        "expiry_offset_days": offset,
        "days": 0,
        "option_symbol_count": 0,
        "bar_count": 0,
        "stale_bar_count": 0,
    }
    if path is None:
        return {}, empty_meta
    normalized_underlying = str(underlying or "QQQ.US").strip().upper()
    cache_key = f"{path}|{normalized_underlying}|offset={offset}"
    signature = _db_signature(path)
    with _HISTORY_CACHE_LOCK:
        cached = _HISTORY_CACHE.get(cache_key)
        if cached is not None and cached[0] == signature:
            return cached[1], dict(cached[2])
    history: dict[str, dict[str, list[dict[str, Any]]]] = {}
    total_rows = 0
    stale_rows = 0
    try:
        with _open_readonly(path) as conn:
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='option_minute_bars'"
            ).fetchone()
            if table is None:
                return {}, empty_meta
            day_filter = (
                "AND substr(minute_et, 1, 10) = substr(expiry, 1, 10)"
                if offset == 0
                else "AND substr(expiry, 1, 10) > substr(minute_et, 1, 10)"
            )
            rows = conn.execute(
                f"""
                SELECT minute_et, option_symbol, underlying, expiry,
                       last_open, last_high, last_low, last_close,
                       bid_open, bid_high, bid_low, bid_close,
                       ask_open, ask_high, ask_low, ask_close,
                       mid_open, mid_high, mid_low, mid_close,
                       volume, samples, first_ts_utc, last_ts_utc,
                       quote_source, stale
                FROM option_minute_bars
                WHERE UPPER(underlying) = ?
                  {day_filter}
                ORDER BY expiry, minute_et, option_symbol
                """,
                (normalized_underlying,),
            )
            for row in rows:
                total_rows += 1
                if int(row["stale"] or 0):
                    stale_rows += 1
                    continue
                if offset and not _expiry_matches_signal_day(row["minute_et"], row["expiry"], offset):
                    continue
                bar = _bar_from_row(row)
                if bar is None:
                    continue
                expiry = str(row["expiry"] or "").strip()[:10]
                symbol = str(row["option_symbol"] or "").strip().upper()
                history.setdefault(expiry, {}).setdefault(symbol, []).append(bar)
    except (OSError, sqlite3.Error):
        return {}, empty_meta
    symbol_count = sum(len(symbols) for symbols in history.values())
    bar_count = sum(len(bars) for symbols in history.values() for bars in symbols.values())
    meta = {
        "available": bool(history),
        "source": "local_quote_db",
        "path": str(path),
        "expiry_offset_days": offset,
        "days": len(history),
        "option_symbol_count": symbol_count,
        "bar_count": bar_count,
        "raw_bar_count": total_rows,
        "stale_bar_count": stale_rows,
    }
    with _HISTORY_CACHE_LOCK:
        _HISTORY_CACHE[cache_key] = (_db_signature(path), history, dict(meta))
    return history, meta


def local_option_history_summary(
    root: Path | None = None,
    *,
    underlying: str = "QQQ.US",
    expiry_offset_days: int = 0,
) -> dict[str, Any]:
    """Return a cheap summary of local DB coverage without loading all bars."""

    path = resolve_option_quote_db_path(root)
    offset = int(expiry_offset_days)
    if offset < 0:
        raise ValueError("expiry_offset_days_must_be_non_negative")
    base = {
        "available": False,
        "source": "local_quote_db",
        "path": str(path) if path else None,
        "expiry_offset_days": offset,
        "days": 0,
        "start_date": None,
        "end_date": None,
        "option_symbol_count": 0,
        "bar_count": 0,
        "raw_bar_count": 0,
        "stale_bar_count": 0,
        "files": [],
    }
    if path is None:
        return base
    normalized_underlying = str(underlying or "QQQ.US").strip().upper()
    cache_key = f"{path}|{normalized_underlying}|offset={offset}"
    signature = _db_signature(path)
    with _HISTORY_CACHE_LOCK:
        cached = _SUMMARY_CACHE.get(cache_key)
        if cached is not None and cached[0] == signature:
            cached_result = dict(cached[1])
            cached_result["files"] = list(cached[1].get("files") or [])
            return cached_result
    try:
        with _open_readonly(path) as conn:
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='option_minute_bars'"
            ).fetchone()
            if table is None:
                return base
            day_filter = (
                "AND substr(minute_et, 1, 10) = substr(expiry, 1, 10)"
                if offset == 0
                else "AND substr(expiry, 1, 10) > substr(minute_et, 1, 10)"
            )
            rows = conn.execute(
                f"""
                SELECT substr(expiry, 1, 10) AS expiry,
                       substr(minute_et, 1, 10) AS signal_day,
                       COUNT(*) AS raw_bar_count,
                       SUM(CASE WHEN COALESCE(stale, 0) = 0 AND (
                           COALESCE(last_close, 0) > 0 OR COALESCE(mid_close, 0) > 0 OR
                           COALESCE(bid_close, 0) > 0 OR COALESCE(ask_close, 0) > 0
                       ) THEN 1 ELSE 0 END) AS bar_count,
                       COUNT(DISTINCT CASE WHEN COALESCE(stale, 0) = 0 AND (
                           COALESCE(last_close, 0) > 0 OR COALESCE(mid_close, 0) > 0 OR
                           COALESCE(bid_close, 0) > 0 OR COALESCE(ask_close, 0) > 0
                       ) THEN option_symbol END) AS symbol_count,
                       SUM(CASE WHEN COALESCE(stale, 0) <> 0 THEN 1 ELSE 0 END) AS stale_bar_count
                FROM option_minute_bars
                WHERE UPPER(underlying) = ?
                  {day_filter}
                GROUP BY substr(expiry, 1, 10), substr(minute_et, 1, 10)
                HAVING SUM(CASE WHEN COALESCE(stale, 0) = 0 AND (
                           COALESCE(last_close, 0) > 0 OR COALESCE(mid_close, 0) > 0 OR
                           COALESCE(bid_close, 0) > 0 OR COALESCE(ask_close, 0) > 0
                       ) THEN 1 ELSE 0 END) > 0
                ORDER BY expiry
                """,
                (normalized_underlying,),
            ).fetchall()
            if offset:
                rows = [
                    row for row in rows
                    if _expiry_matches_signal_day(row["signal_day"], row["expiry"], offset)
                ]
    except (OSError, sqlite3.Error):
        return base
    dates = [str(row["expiry"] or "") for row in rows if str(row["expiry"] or "")]
    if not dates:
        return base
    result = {
        **base,
        "available": True,
        "expiry_offset_days": offset,
        "days": len(dates),
        "start_date": dates[0],
        "end_date": dates[-1],
        "option_symbol_count": sum(int(row["symbol_count"] or 0) for row in rows),
        "bar_count": sum(int(row["bar_count"] or 0) for row in rows),
        "raw_bar_count": sum(int(row["raw_bar_count"] or 0) for row in rows),
        "stale_bar_count": sum(int(row["stale_bar_count"] or 0) for row in rows),
        "files": [
            {
                "expiry": str(row["expiry"] or ""),
                "signal_day": str(row["signal_day"] or ""),
                "symbol_count": int(row["symbol_count"] or 0),
                "bar_count": int(row["bar_count"] or 0),
                "raw_bar_count": int(row["raw_bar_count"] or 0),
                "stale_bar_count": int(row["stale_bar_count"] or 0),
                "source": "local_quote_db",
            }
            for row in rows
        ],
    }
    with _HISTORY_CACHE_LOCK:
        _SUMMARY_CACHE[cache_key] = (_db_signature(path), result)
    return result
