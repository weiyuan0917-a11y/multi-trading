"""Persist normalized QQQ minute inputs without coupling research to order logic."""
from __future__ import annotations

import json
import math
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from api.services.qqq_daily_research_calendar import NY, parse_session_date, session_bounds, utc_now

_LOCK = threading.RLock()


def underlying_capture_daily_health(
    session_date: str,
    *,
    root: Path,
    now: datetime | None = None,
    late_after_seconds: float = 120.0,
) -> dict[str, Any]:
    """Summarize locally captured QQQ minutes due by ``now`` for one session."""
    day = parse_session_date(session_date)
    current = utc_now(now)
    bounds = session_bounds(day)
    base = {
        "session_date": day.isoformat(),
        "as_of": current.isoformat(),
        "late_after_seconds": max(0.0, float(late_after_seconds)),
        "session_expected_bars": 0,
        "expected_bars": 0,
        "observed_bars": 0,
        "missing_bars": 0,
        "max_gap_minutes": 0,
        "late_bars": 0,
        "max_lateness_seconds": None,
        "unknown_receipt_bars": 0,
        "latest_expected_bar_at": None,
        "latest_observed_bar_at": None,
        "read_error": None,
        "capture_path": str(Path(root) / "data" / "qqq_0dte" / "underlying_research" / f"{day.isoformat()}.json"),
    }
    if bounds is None:
        return {**base, "status": "no_session"}

    session_open = bounds[0].astimezone(timezone.utc)
    session_close = bounds[1].astimezone(timezone.utc)
    session_expected = max(0, int((session_close - session_open).total_seconds() // 60))
    due_bars = max(0, int((min(current, session_close) - session_open).total_seconds() // 60))
    due_bars = min(session_expected, due_bars)
    expected_stamps = [session_open + timedelta(minutes=offset) for offset in range(due_bars)]
    expected_keys = {stamp.isoformat() for stamp in expected_stamps}

    path = Path(base["capture_path"])
    read_error = None
    items: list[Any] = []
    if path.exists():
        try:
            with _LOCK:
                payload = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(payload, dict) and isinstance(payload.get("items"), list):
                items = payload["items"]
            else:
                read_error = "invalid_capture_payload"
        except (OSError, ValueError):
            read_error = "capture_read_failed"

    observed: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            stamp = datetime.fromisoformat(str(item.get("date") or "").replace("Z", "+00:00"))
            stamp = stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        key = stamp.isoformat()
        if key in expected_keys:
            observed.setdefault(key, item)

    longest_gap = 0
    current_gap = 0
    for stamp in expected_stamps:
        if stamp.isoformat() in observed:
            current_gap = 0
        else:
            current_gap += 1
            longest_gap = max(longest_gap, current_gap)

    late_threshold = float(base["late_after_seconds"])
    lateness: list[float] = []
    unknown_receipt = 0
    for stamp_key, item in observed.items():
        try:
            received = datetime.fromisoformat(str(item.get("first_received_at") or "").replace("Z", "+00:00"))
            received = received.replace(tzinfo=timezone.utc) if received.tzinfo is None else received.astimezone(timezone.utc)
            stamp = datetime.fromisoformat(stamp_key)
            lateness.append(max(0.0, (received - (stamp + timedelta(minutes=1))).total_seconds()))
        except (TypeError, ValueError):
            unknown_receipt += 1

    observed_count = len(observed)
    missing_count = max(0, due_bars - observed_count)
    late_count = sum(value > late_threshold for value in lateness)
    if read_error:
        status = "capture_read_error"
    elif due_bars == 0:
        status = "pending"
    elif observed_count == 0:
        status = "missing"
    elif missing_count:
        status = "partial"
    elif late_count or unknown_receipt:
        status = "complete_with_late_or_unknown_receipts"
    else:
        status = "complete"
    return {
        **base,
        "status": status,
        "session_expected_bars": session_expected,
        "expected_bars": due_bars,
        "observed_bars": observed_count,
        "missing_bars": missing_count,
        "max_gap_minutes": longest_gap,
        "late_bars": late_count,
        "max_lateness_seconds": round(max(lateness), 3) if lateness else None,
        "unknown_receipt_bars": unknown_receipt,
        "latest_expected_bar_at": expected_stamps[-1].isoformat() if expected_stamps else None,
        "latest_observed_bar_at": max(observed) if observed else None,
        "read_error": read_error,
    }


def capture_underlying_payload(payload: dict[str, Any], *, root: Path, now: datetime | None = None) -> dict[str, Any]:
    """Keep the first completed observation; revisions cannot rewrite it.

    The existing market reader explicitly declares normalized UTC bar timestamps.
    Unknown wall clocks are rejected, not guessed. Persist only a bounded recent
    range and numeric market data, never arbitrary upstream payloads.
    """
    if payload.get("symbol") != "QQQ.US" or payload.get("kline") != "1m":
        return {"status": "not_applicable", "added_bars": 0}
    if payload.get("item_date_timezone") != "UTC":
        return {"status": "timezone_unverified", "added_bars": 0}
    current = utc_now(now)
    by_day: dict[str, list[dict[str, Any]]] = {}
    for item in payload.get("items", []):
        if not isinstance(item, dict):
            continue
        try:
            stamp = datetime.fromisoformat(str(item["date"]).replace("Z", "+00:00"))
            stamp = stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
            if stamp.second or stamp.microsecond or stamp + timedelta(minutes=1) > current or stamp < current - timedelta(days=35):
                continue
            day = stamp.astimezone(NY).date().isoformat()
            bounds = session_bounds(day)
            if bounds is None or not bounds[0] <= stamp < bounds[1]:
                continue
            numbers = {key: float(item[key]) for key in ("open", "high", "low", "close", "volume")}
            if not all(math.isfinite(value) for value in numbers.values()) or any(numbers[k] <= 0 for k in ("open", "high", "low", "close")) or numbers["volume"] < 0:
                continue
            if numbers["high"] < max(numbers["open"], numbers["close"]) or numbers["low"] > min(numbers["open"], numbers["close"]):
                continue
            by_day.setdefault(day, []).append({"date": stamp.isoformat(), **numbers, "first_received_at": current.isoformat(), "source": str(payload.get("source") or "normalized_market_reader")[:100]})
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    added = 0
    directory = Path(root) / "data" / "qqq_0dte" / "underlying_research"
    with _LOCK:
        for day, rows in by_day.items():
            path = directory / f"{day}.json"
            existing = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
            seen = {row["date"]: row for row in existing.get("items", [])}
            before = len(seen)
            for row in rows:
                seen.setdefault(row["date"], row)
            if len(seen) == before:
                continue
            directory.mkdir(parents=True, exist_ok=True)
            result = {"meta": {"symbol": "QQQ.US", "kline": "1m", "item_date_timezone": "UTC", "session_date": day, "saved_at": current.isoformat(), "observation_policy": "first_completed_observation", "source": "daily_research_capture"}, "items": sorted(seen.values(), key=lambda row: row["date"])}
            temp = path.with_name(f".{day}.{uuid4().hex}.tmp")
            try:
                temp.write_text(json.dumps(result, ensure_ascii=False, allow_nan=False), encoding="utf-8")
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
            added += len(seen) - before
    return {"status": "captured" if added else "unchanged", "added_bars": added, "session_dates": sorted(by_day)}


def refresh_underlying_inputs(*, owner_id: str, session_date: str, root: Path, now: datetime | None = None) -> dict[str, Any]:
    """One EOD read through the existing market adapter, without order calls.

    Failure is returned to the scheduler; a missing-data archive is still built.
    Older manual backfills remain local-only to avoid large implicit downloads.
    """
    current = utc_now(now)
    day = parse_session_date(session_date)
    age = (current.astimezone(NY).date() - day).days
    if age < 0 or age > 7:
        return {"status": "outside_recent_refresh_window"}
    try:
        from api import runtime_bridge as rt

        runtime = rt._m()
        bars = runtime._fetch_bars_calendar_days(
            "QQQ.US", max(5, age + 5), "1m", _skip_gateway=True,
            owner_id=owner_id, use_server_kline_cache=False, bypass_mem_cache=True,
        )
        payload = {"symbol": "QQQ.US", "kline": "1m", "item_date_timezone": "UTC", "source": "eod_existing_market_reader", "items": [
            {"date": row.date.isoformat(), "open": row.open, "high": row.high, "low": row.low, "close": row.close, "volume": row.volume}
            for row in bars
        ]}
        result = capture_underlying_payload(payload, root=root, now=current)
        return {**result, "requested_session": session_date}
    except Exception:
        return {"status": "unavailable", "reason": "underlying_market_refresh_failed"}
