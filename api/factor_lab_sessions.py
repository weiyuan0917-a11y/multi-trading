"""Closed daily sessions shared by factor research and frozen strategies."""
from datetime import datetime, timedelta

import exchange_calendars as xcals
import pandas as pd


def calendar_for(market: str):
    return xcals.get_calendar({"us": "XNYS", "hk": "XHKG", "cn": "XSHG"}[market])


def completed_session(market: str, now: datetime) -> pd.Timestamp:
    if now.tzinfo is None:
        raise ValueError("signal_timestamp_timezone_required")
    calendar = calendar_for(market)
    schedule = calendar.schedule
    today = pd.Timestamp(now.astimezone(calendar.tz).date())
    if today < schedule.index[0] or today > schedule.index[-1]:
        raise ValueError("signal_calendar_out_of_range")
    complete = schedule[schedule["close"] <= pd.Timestamp(now - timedelta(minutes=15))]
    if complete.empty:
        raise ValueError("signal_no_completed_session")
    return complete.index[-1]


def validate_signal_snapshot(snapshot: dict) -> None:
    """Reject unchecked historical snapshots as well as incomplete new ones."""
    shadow = snapshot.get("shadow_plan") or {}
    check = shadow.get("data_check") or {}
    version = check.get("version")
    if version not in {"closed_cross_section_v1", "closed_cross_section_v2"}:
        raise ValueError("shadow_data_check_required")
    if shadow.get("status") != "shadow_only" or check.get("status") != "ready":
        raise ValueError("shadow_cross_section_incomplete")
    top_k = (snapshot.get("config") or {}).get("top_k", check.get("requested_top_k"))
    targets = shadow.get("target_positions") or []
    if not isinstance(top_k, int) or top_k < 1 or check.get("requested_top_k") != top_k or len(targets) != top_k:
        raise ValueError("shadow_top_k_not_met")
    if version == "closed_cross_section_v1":
        if check.get("missing_symbols") or check.get("invalid_factor_symbols") or check.get("available_count", 0) != check.get("universe_count"):
            raise ValueError("shadow_cross_section_incomplete")
    elif check.get("available_count", 0) < top_k:
        raise ValueError("shadow_top_k_not_met")
    if check.get("as_of") != shadow.get("as_of"):
        raise ValueError("shadow_signal_date_mismatch")
    # A later publish time must not make an intraday-created signal valid.
    stamp = datetime.fromisoformat(str(snapshot["generated_at"]).replace("Z", "+00:00"))
    calendar = calendar_for(snapshot["market"])
    signal_date = pd.Timestamp(shadow["as_of"])
    if signal_date not in calendar.sessions or signal_date > completed_session(snapshot["market"], stamp):
        raise ValueError("shadow_session_not_closed")
