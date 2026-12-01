"""Trading-day boundaries for research; never infer a session from quote availability.

Use the existing exchange-calendars dependency so holidays, DST and half-days
share one clock. Research ends at the underlying regular close (not the later
ETF-option trading cutoff). No network or broker calls are made here.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
ARCHIVE_GRACE_MINUTES = 20


def parse_session_date(value: str | date) -> date:
    if isinstance(value, datetime):
        raise ValueError("invalid_session_date")
    if isinstance(value, date):
        return value
    try:
        parsed = date.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_session_date") from exc
    if parsed.isoformat() != value:
        raise ValueError("invalid_session_date")
    return parsed


@lru_cache(maxsize=8)
def _calendar(year: int):
    import exchange_calendars

    return exchange_calendars.get_calendar(
        "XNYS", start=f"{year - 1}-01-01", end=f"{year + 1}-12-31"
    )


def session_bounds(day: str | date) -> tuple[datetime, datetime] | None:
    parsed = parse_session_date(day)
    calendar = _calendar(parsed.year)
    if not calendar.is_session(parsed.isoformat()):
        return None
    return (
        calendar.session_open(parsed.isoformat()).to_pydatetime().astimezone(NY),
        calendar.session_close(parsed.isoformat()).to_pydatetime().astimezone(NY),
    )


def utc_now(now: datetime | None = None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("timezone_required")
    return current.astimezone(timezone.utc)


def latest_completed_session(now: datetime | None = None) -> str:
    current = utc_now(now)
    day = current.astimezone(NY).date()
    for _ in range(40):
        bounds = session_bounds(day)
        if bounds and current >= bounds[1] + timedelta(minutes=ARCHIVE_GRACE_MINUTES):
            return day.isoformat()
        day -= timedelta(days=1)
    raise ValueError("completed_session_unavailable")


def completed_sessions(start: str | date, end: str | date) -> list[str]:
    first, last = parse_session_date(start), parse_session_date(end)
    if first > last:
        raise ValueError("invalid_date_range")
    if (last - first).days > 366:
        raise ValueError("date_range_too_large")
    days = []
    day = first
    while day <= last:
        if session_bounds(day):
            days.append(day.isoformat())
        day += timedelta(days=1)
    return days
