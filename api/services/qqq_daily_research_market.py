"""Read-only, bounded daily QQQ research; never produces executable orders.

The observation clock and the outcome clock are deliberately separate.  Features
use completed underlying bars and recorded option snapshots at/before known_at.
Fifteen-minute quote outcomes are hindsight labels, not fills or strategy returns.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from typing import Any

from api.services.qqq_daily_research_calendar import session_bounds
from api.services.qqq_0dte_opportunity_events import make_market_snapshot_id
from api.services.qqq_0dte_quote_store import PROVIDER_FUTURE_TOLERANCE_SECONDS, uses_verified_depth_observation

RULE_VERSION = "qqq_atm_quote_window.v1"
GRID_MINUTES = 5
HORIZON_MINUTES = 15
MAX_QUOTE_AGE_SECONDS = 90
MAX_PATH_GAP_SECONDS = 120
MAX_UNDERLYING_DATA_AGE_SECONDS = 120
MIN_PREMIUM = 0.10
MAX_RELATIVE_SPREAD = 0.20
COMMISSION_PER_SIDE_USD = 0.65
SLIPPAGE_PER_SHARE_PER_SIDE = 0.01
MULTIPLIER = 100
def _number(value: Any) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _dt(value: Any, *, naive_utc: bool = False) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            if not naive_utc:
                return None
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _uses_verified_depth_observation(row: dict[str, Any]) -> bool:
    """Only one complete direct depth response can establish quote freshness."""
    return uses_verified_depth_observation(row)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":")).encode()).hexdigest()


def _previous_session(day: str) -> str:
    current = date.fromisoformat(day)
    for offset in range(1, 15):
        previous = current - timedelta(days=offset)
        if session_bounds(previous.isoformat()):
            return previous.isoformat()
    raise ValueError("previous_session_unavailable")


def _read_quotes(root: Path, day: str, start: datetime, end: datetime) -> tuple[list[dict], dict, list[str]]:
    directory = root / "data" / "option_quotes"
    db = directory / "multi_underlying_0dte_quotes.sqlite3"
    if not db.exists():
        db = directory / "qqq_0dte_quotes.sqlite3"
    source: dict[str, Any] = {"kind": "option_quote_snapshots", "path": str(db), "available": db.exists(), "row_count": 0, "eligible_rth_row_count": 0}
    if not db.exists():
        return [], source, ["quote_database_missing"]
    try:
        # Do not use the writer's connect(), which creates tables and changes WAL.
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(option_quote_snapshots)")}
            required = {"ts_utc", "underlying", "expiry", "right", "strike", "option_symbol"}
            if not required.issubset(columns):
                return [], source, ["quote_snapshot_schema_missing"]
            wanted = [
                "ts_utc", "ts_et", "minute_et", "underlying", "underlying_price",
                "expiry", "right", "strike", "option_symbol", "bid", "ask",
                "bid_size", "ask_size", "iv", "delta", "gamma", "theta", "vega",
                "quote_source", "bid_source", "ask_source", "multiplier", "stale",
                "provider_quote_ts_utc", "collector_received_ts_utc", "quote_age_seconds",
                "quote_observed_at_utc", "quote_observation_source",
                "depth_refresh_reason", "depth_refresh_outcome",
                "priority_depth_refresh_reason", "priority_depth_refresh_outcome",
                "trade_status", "turnover", "contract_size", "greek_source", "stale_reason",
            ]
            selected = [field for field in wanted if field in columns]
            rows = [dict(row) for row in conn.execute("SELECT " + ",".join(selected) + " FROM option_quote_snapshots WHERE underlying=? AND expiry=? ORDER BY ts_utc,option_symbol", ("QQQ.US", day))]
    except sqlite3.Error as exc:
        source["error"] = type(exc).__name__
        return [], source, ["quote_database_unreadable"]
    source.update(row_count=len(rows), sha256=_digest(rows), fingerprint_scope="all stored QQQ.US snapshots with expiry equal to session_date")
    rejected = Counter()
    result = []
    for row in rows:
        stamp = _dt(row.get("ts_utc"))
        if stamp is None:
            rejected["invalid_or_naive_timestamp"] += 1
            continue
        if not start <= stamp < end:
            rejected["outside_regular_session"] += 1
            continue
        # Metadata that disagrees with the actual timestamp cannot establish PIT.
        et_stamp = _dt(row.get("ts_et")) if row.get("ts_et") else None
        minute = _dt(row.get("minute_et")) if row.get("minute_et") else None
        if (row.get("ts_et") and (et_stamp is None or et_stamp != stamp)) or (row.get("minute_et") and (minute is None or minute != stamp.replace(second=0, microsecond=0))):
            rejected["inconsistent_timestamp_metadata"] += 1
            continue
        strike = _number(row.get("strike"))
        if row.get("right") not in {"C", "P"} or not row.get("option_symbol") or strike is None or strike <= 0:
            rejected["invalid_contract_metadata"] += 1
            continue
        result.append({**row, "_at": stamp, "strike": strike})
    result.sort(key=lambda row: (row["_at"], row["option_symbol"]))
    source["eligible_rth_row_count"] = len(result)
    source["rejected_counts"] = dict(rejected)
    warnings = ["no_eligible_0dte_rth_snapshots"] if not result else []
    if rejected.get("invalid_or_naive_timestamp") or rejected.get("inconsistent_timestamp_metadata"):
        warnings.append("quote_timestamp_rows_rejected")
    return result, source, warnings


def _read_bars(root: Path, day: str, previous: str) -> tuple[list[dict], dict | None, list[dict], list[str]]:
    sources: list[dict] = []
    minutes: dict[datetime, dict] = {}
    daily: dict[str, float] = {}
    warnings: list[str] = []
    allowed_bounds = {day: session_bounds(day), previous: session_bounds(previous)}
    local_tz = allowed_bounds[day][0].tzinfo
    directory = root / "data" / "klines"
    paths = list(directory.glob("QQQ_US__1m__*.json")) + list(directory.glob("QQQ_US__1d__*.json"))
    for target in (day, previous):
        paths.extend((root / "data" / "fosun_push_minute_cache").glob("QQQ_US__1m__" + target.replace("-", "") + ".json"))
    # Frozen first-observation captures have precedence over mutable caches.
    # Legacy caches retain deterministic newest-cache precedence afterwards.
    paths.sort(key=lambda item: (item.stat().st_mtime_ns, item.name), reverse=True)
    capture_directory = root / "data" / "qqq_0dte" / "underlying_research"
    paths = [path for target in (day, previous) if (path := capture_directory / (target + ".json")).is_file()] + paths
    conflicts = 0
    for path in paths:
        try:
            raw = path.read_bytes()
            payload = json.loads(raw)
            items = payload.get("items", [])
            meta = payload.get("meta", {})
            if not isinstance(items, list) or not isinstance(meta, dict) or meta.get("symbol", "QQQ.US") != "QQQ.US":
                continue
            is_daily = "__1d__" in path.name
            is_capture = path.parent == capture_directory
            assume_utc = str(meta.get("item_date_timezone", "")).upper() == "UTC"
            accepted = 0
            invalid = 0
            received_times = []
            for row in items:
                if not isinstance(row, dict):
                    continue
                stamp = _dt(row.get("date"), naive_utc=assume_utc)
                if stamp is None:
                    invalid += 1
                    continue
                # Daily caches label the trading date (sometimes at UTC
                # midnight), whereas minute rows timestamp an actual instant.
                # Converting a daily midnight marker to NY would leak today's
                # closing price into yesterday's previous_close.
                local_day = str(row.get("date"))[:10] if is_daily else stamp.astimezone(local_tz).date().isoformat()
                if local_day not in {day, previous}:
                    continue
                close = _number(row.get("close"))
                if is_daily:
                    if local_day == previous and close is not None and close > 0:
                        daily.setdefault(previous, close)
                        accepted += 1
                    continue
                bounds = allowed_bounds[local_day]
                if bounds is None or not bounds[0] <= stamp < bounds[1] or stamp.second or stamp.microsecond:
                    continue
                values = {field: _number(row.get(field)) for field in ("open", "high", "low", "close", "volume")}
                if any(values[field] is None or values[field] <= 0 for field in ("open", "high", "low", "close")) or values["high"] < max(values["open"], values["close"]) or values["low"] > min(values["open"], values["close"]):
                    invalid += 1
                    continue
                if values["volume"] is not None and values["volume"] < 0:
                    values["volume"] = None
                bar_close = stamp + timedelta(minutes=1)
                received = _dt(row.get("first_received_at")) if row.get("first_received_at") else None
                if (is_capture or row.get("first_received_at")) and (received is None or received < bar_close):
                    invalid += 1
                    continue
                if received is not None:
                    received_times.append(received)
                bar = {**values, "_at": stamp, "_bar_close_at": bar_close, "_known_at": max(bar_close, received) if received else bar_close, "_first_received_at": received, "_input_kind": "first_completed_observation" if is_capture else "historical_cache", "_source": str(row.get("source") or meta.get("source") or "historical_cache"), "session_date": local_day}
                if stamp in minutes and any(minutes[stamp][field] != values[field] for field in values):
                    conflicts += 1
                minutes.setdefault(stamp, bar)
                accepted += 1
            if accepted or invalid:
                sources.append({"kind": "underlying_first_observation_capture" if is_capture else "underlying_daily_cache" if is_daily else "underlying_minute_cache", "path": str(path), "sha256": hashlib.sha256(raw).hexdigest(), "row_count": len(items), "relevant_rows": accepted, "invalid_rows": invalid, "saved_at": meta.get("saved_at"), "observation_policy": meta.get("observation_policy"), "first_received_at_min": _iso(min(received_times)) if received_times else None, "first_received_at_max": _iso(max(received_times)) if received_times else None, "rows_with_receipt_timestamp": len(received_times), "timestamp_assumption": "UTC for naive values" if assume_utc else "explicit timezone required"})
        except (OSError, ValueError, TypeError, AttributeError):
            warnings.append("underlying_cache_unreadable:" + path.name)
    if conflicts:
        warnings.append("overlapping_underlying_cache_conflicts:" + str(conflicts))
    bars = sorted(minutes.values(), key=lambda row: row["_at"])
    previous_end = allowed_bounds[previous][1]
    closing = next((row for row in bars if row["_bar_close_at"] == previous_end), None)
    if closing and closing["_input_kind"] == "first_completed_observation":
        previous_close = {"value": closing["close"], "known_at": closing["_known_at"], "source": closing["_source"]}
    elif previous in daily:
        previous_close = {"value": daily[previous], "known_at": previous_end, "source": "historical_daily_cache"}
    elif closing:
        previous_close = {"value": closing["close"], "known_at": closing["_known_at"], "source": closing["_source"]}
    else:
        previous_close = None
    return bars, previous_close, sources, warnings


def _quote_errors(row: dict, at: datetime, *, entry: bool = False) -> list[str]:
    errors = []
    age = (at - row["_at"]).total_seconds()
    if age < 0 or age > MAX_QUOTE_AGE_SECONDS:
        errors.append("quote_age_exceeded")
    if row.get("stale") not in (0, False):
        errors.append("quote_stale_or_staleness_unknown")
    if _uses_verified_depth_observation(row):
        source = str(row.get("quote_observation_source") or "")
        observation_label = "priority_depth" if source == "priority_depth_request_receipt" else "direct_depth"
        observed_at = _dt(row.get("quote_observed_at_utc"))
        if observed_at is None:
            errors.append(f"{observation_label}_observation_timestamp_missing")
        else:
            observed_age = (at.astimezone(timezone.utc) - observed_at).total_seconds()
            if observed_age < -PROVIDER_FUTURE_TOLERANCE_SECONDS:
                errors.append(f"{observation_label}_observation_time_in_future")
            elif observed_age > MAX_QUOTE_AGE_SECONDS:
                errors.append(f"{observation_label}_observation_age_exceeded")
    else:
        provider_stamp = _dt(row.get("provider_quote_ts_utc"))
        provider_age = _number(row.get("quote_age_seconds"))
        if provider_stamp is not None:
            provider_age = (at.astimezone(timezone.utc) - provider_stamp).total_seconds()
        if provider_age is not None:
            if provider_age < -PROVIDER_FUTURE_TOLERANCE_SECONDS:
                errors.append("provider_quote_time_in_future")
            elif provider_age > MAX_QUOTE_AGE_SECONDS:
                errors.append("provider_quote_age_exceeded")
    bid, ask = _number(row.get("bid")), _number(row.get("ask"))
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        errors.append("missing_positive_bid_ask")
    elif ask < bid:
        errors.append("crossed_market")
    else:
        if (ask - bid) / ((ask + bid) / 2) > MAX_RELATIVE_SPREAD:
            errors.append("spread_too_wide")
        if entry and ask < MIN_PREMIUM:
            errors.append("premium_below_minimum")
    if any((_number(row.get(field)) or 0) < 1 for field in ("bid_size", "ask_size")):
        errors.append("insufficient_or_missing_quote_size")
    if not row.get("bid_source") or not row.get("ask_source"):
        errors.append("bid_ask_provenance_missing")
    if _number(row.get("multiplier")) != MULTIPLIER:
        errors.append("standard_multiplier_unverified")
    return errors


def _features(at: datetime, start: datetime, end: datetime, bars: list[dict], previous_bars: list[dict], previous_close: dict | None, latest: dict[str, dict]) -> dict:
    completed = [row for row in bars if row["_known_at"] <= at]
    expected = int((at - start).total_seconds() // 60)
    cutoff = completed[-1]["_bar_close_at"] if completed else None
    data_age = (at - cutoff).total_seconds() if cutoff else None
    cutoff_expected = int((cutoff - start).total_seconds() // 60) if cutoff else 0
    recent = data_age is not None and 0 <= data_age <= MAX_UNDERLYING_DATA_AGE_SECONDS
    # A bar normally arrives a few seconds after its close. At a fixed grid
    # time, use the latest received minute rather than requiring the bar ending
    # at that exact instant. Every minute from the open to that cutoff must be
    # present, so this never repairs an internal gap by ignoring it.
    complete = recent and cutoff_expected > 0 and len(completed) == cutoff_expected
    current = completed[-1] if recent else None
    fresh = [row for row in latest.values() if 0 <= (at - row["_at"]).total_seconds() <= MAX_QUOTE_AGE_SECONDS and row.get("stale") in (0, False) and (_number(row.get("underlying_price")) or 0) > 0]
    quote_spot = max(fresh, key=lambda row: (row["_at"], row["option_symbol"])) if fresh else None
    spot = current["close"] if current else (_number(quote_spot["underlying_price"]) if quote_spot else None)
    values: dict[str, Any] = {"known_at": _iso(at), "spot": spot, "spot_source": "completed_underlying_1m_close" if current else ("option_snapshot_underlying_price" if quote_spot else None), "gap_pct": None, "vwap_deviation_pct": None, "opening_range_position": None, "relative_volume": None, "realized_volatility_pct": None, "atm_iv": None, "minutes_remaining": int((end - at).total_seconds() // 60), "missing_reasons": {}, "underlying_completed_bars": len(completed), "underlying_expected_bars": expected}
    values.update(underlying_feature_cutoff_at=_iso(cutoff.astimezone(start.tzinfo)) if cutoff else None, underlying_data_age_seconds=data_age, underlying_feature_expected_bars=cutoff_expected, underlying_contiguous_prefix_complete=bool(complete))
    reasons = values["missing_reasons"]
    delayed = [row for row in bars if row["_bar_close_at"] <= at < row["_known_at"]]
    receipts = [row["_first_received_at"] for row in completed if row["_first_received_at"] is not None]
    values["underlying_input_provenance"] = {"first_received_at": _iso(current["_first_received_at"]) if current else None, "bar_known_at": _iso(current["_known_at"]) if current else None, "first_received_at_min": _iso(min(receipts)) if receipts else None, "first_received_at_max": _iso(max(receipts)) if receipts else None, "recorded_receipt_bar_count": len(receipts), "reconstructed_cache_bar_count": len(completed) - len(receipts), "excluded_not_yet_received_bar_count": len(delayed)}
    if delayed:
        reasons["underlying_receipt"] = "completed_bars_not_yet_received_at_snapshot"
    if cutoff and not recent:
        reasons["underlying_data_age"] = "underlying_feature_cutoff_stale"
    opening = next((row for row in completed if row["_at"] == start), None)
    if opening and previous_close and previous_close["known_at"] <= at:
        values["gap_pct"] = round((opening["open"] / previous_close["value"] - 1) * 100, 6)
    else:
        reasons["gap_pct"] = "opening_bar_or_previous_session_close_missing"
    volume_valid = complete and bool(completed) and all(row["volume"] is not None for row in completed)
    volume = sum(row["volume"] for row in completed) if volume_valid else None
    if volume and spot is not None:
        vwap = sum((row["high"] + row["low"] + row["close"]) / 3 * row["volume"] for row in completed) / volume
        values["vwap_deviation_pct"] = round((spot / vwap - 1) * 100, 6)
    else:
        reasons["vwap_deviation_pct"] = "incomplete_underlying_prefix_or_volume_or_spot_missing"
    opening_range = [row for row in completed if row["_at"] < start + timedelta(minutes=15)]
    if complete and cutoff >= start + timedelta(minutes=15) and len(opening_range) == 15 and spot is not None:
        low, high = min(row["low"] for row in opening_range), max(row["high"] for row in opening_range)
        if high > low:
            values["opening_range_position"] = round((spot - low) / (high - low), 6)
        else:
            reasons["opening_range_position"] = "zero_width_opening_range"
    else:
        reasons["opening_range_position"] = "opening_15m_range_not_complete_or_spot_missing"
    cutoff_local = cutoff.astimezone(start.tzinfo) if cutoff else None
    cutoff_clock = cutoff_local.hour * 60 + cutoff_local.minute if cutoff_local else None
    prior = [row for row in previous_bars if row["_known_at"] <= at and cutoff_clock is not None and (row["_at"].astimezone(start.tzinfo).hour * 60 + row["_at"].astimezone(start.tzinfo).minute) < cutoff_clock]
    prior_volume_valid = complete and len(prior) == cutoff_expected and all(row["volume"] is not None for row in prior)
    prior_volume = sum(row["volume"] for row in prior) if prior_volume_valid else None
    if volume is not None and prior_volume and prior_volume > 0:
        values["relative_volume"] = round(volume / prior_volume, 6)
    else:
        reasons["relative_volume"] = "current_or_previous_session_same_time_volume_incomplete"
    if complete and len(completed) >= 2:
        returns = [math.log(later["close"] / earlier["close"]) for earlier, later in zip(completed, completed[1:])]
        values["realized_volatility_pct"] = round(math.sqrt(sum(value * value for value in returns)) * 100, 6)
    else:
        reasons["realized_volatility_pct"] = "incomplete_underlying_prefix"
    raw_iv: dict[str, Any] = {}
    if spot is not None:
        for right in ("C", "P"):
            chain = [row for row in fresh if row["right"] == right]
            atm = min(chain, key=lambda row: (abs(row["strike"] - spot), row["strike"], row["option_symbol"])) if chain else None
            if atm is not None:
                raw_iv[right] = {"value": _number(atm.get("iv")), "option_symbol": atm["option_symbol"], "quote_at": _iso(atm["_at"]), "quote_source": atm.get("quote_source"), "unit": "provider_raw_unverified"}
    values["atm_iv_raw_by_right"] = raw_iv
    reasons["atm_iv"] = "iv_unit_and_calculation_provenance_unverified" if any(item["value"] is not None for item in raw_iv.values()) else "fresh_atm_iv_missing"
    if spot is None:
        reasons["spot"] = "completed_bar_and_fresh_quote_spot_missing"
    return values


def _quote_public(row: dict, at: datetime) -> dict:
    observed_at = _dt(row.get("quote_observed_at_utc"))
    return {
        "quote_at": _iso(row["_at"]),
        "quote_age_seconds": round((at - row["_at"]).total_seconds(), 3),
        "provider_quote_at": row.get("provider_quote_ts_utc"),
        "collector_received_at": row.get("collector_received_ts_utc"),
        "provider_quote_age_seconds": _number(row.get("quote_age_seconds")),
        "quote_observed_at": row.get("quote_observed_at_utc"),
        "quote_observation_source": row.get("quote_observation_source"),
        "quote_observation_age_seconds": round((at - observed_at).total_seconds(), 3) if observed_at else None,
        "depth_refresh_reason": row.get("depth_refresh_reason"),
        "depth_refresh_outcome": row.get("depth_refresh_outcome"),
        "priority_depth_refresh_reason": row.get("priority_depth_refresh_reason"),
        "priority_depth_refresh_outcome": row.get("priority_depth_refresh_outcome"),
        "bid": _number(row.get("bid")),
        "ask": _number(row.get("ask")),
        "bid_size": _number(row.get("bid_size")),
        "ask_size": _number(row.get("ask_size")),
        "bid_source": row.get("bid_source"),
        "ask_source": row.get("ask_source"),
        "quote_source": row.get("quote_source"),
        "trade_status": row.get("trade_status"),
        "turnover": _number(row.get("turnover")),
        "contract_size": _number(row.get("contract_size")) or _number(row.get("multiplier")),
        "stale": row.get("stale"),
        "stale_reason": row.get("stale_reason"),
        "iv_raw": _number(row.get("iv")),
        "delta_raw": _number(row.get("delta")),
        "gamma_raw": _number(row.get("gamma")),
        "theta_raw": _number(row.get("theta")),
        "vega_raw": _number(row.get("vega")),
        "greeks_provenance": row.get("greek_source") or "provider_or_collector_model_not_distinguished",
    }


def _opportunity(at: datetime, end: datetime, right: str, snapshot: dict, latest: dict[str, dict], by_contract: dict[str, list[dict]]) -> dict:
    horizon = at + timedelta(minutes=HORIZON_MINUTES)
    result: dict[str, Any] = {"sample_id": at.isoformat() + ":" + right, "market_snapshot_id": snapshot.get("market_snapshot_id"), "known_at": _iso(at), "right": right, "rule_version": RULE_VERSION, "quantity": 1, "multiplier": MULTIPLIER, "horizon_minutes": HORIZON_MINUTES, "exit_target_at": _iso(horizon), "option_symbol": None, "strike": None, "status": "unavailable", "entry_quote_status": "unavailable", "reasons": [], "entry_quote": None, "exit_quote": None, "quote_estimated_net_pnl_usd": None, "quote_estimated_return_pct": None, "quote_estimated_mfe_usd": None, "quote_estimated_mae_usd": None, "observed_window_upper_bound_usd": None, "outcome_kind": "posthoc_quote_estimate_not_actual_fill", "path_quality": None}
    if horizon > end:
        result["reasons"] = ["insufficient_regular_session_horizon"]
        return result
    spot = snapshot["spot"]
    if spot is None:
        result["reasons"] = ["underlying_spot_missing"]
        return result
    chain = [row for row in latest.values() if row["right"] == right]
    if not chain:
        result["reasons"] = ["no_contract_known_at_snapshot"]
        return result
    # Select first, then validate. Never use future coverage or outcome to select
    # a contract, nor silently substitute the second-best strike after failure.
    entry = min(chain, key=lambda row: (abs(row["strike"] - spot), row["strike"], row["option_symbol"]))
    result.update(option_symbol=entry["option_symbol"], strike=entry["strike"], entry_quote=_quote_public(entry, at))
    errors = _quote_errors(entry, at, entry=True)
    if errors:
        result.update(status="rejected", entry_quote_status="blocked", reasons=errors)
        return result
    # This is the point-in-time executable quote decision.  Future exit-path
    # gaps are recorded separately and must not make an otherwise executable
    # entry look unavailable.
    result["entry_quote_status"] = "ready"
    future = [row for row in by_contract[entry["option_symbol"]] if at < row["_at"] <= horizon]
    valid = [row for row in future if not _quote_errors(row, row["_at"])]
    coverage_times = [at] + [row["_at"] for row in valid] + [horizon]
    max_gap = max((later - earlier).total_seconds() for earlier, later in zip(coverage_times, coverage_times[1:]))
    result["path_quality"] = {"recorded_quote_count": len(future), "valid_quote_count": len(valid), "max_valid_quote_gap_seconds": max_gap, "max_allowed_gap_seconds": MAX_PATH_GAP_SECONDS, "coverage_scope": "selected_contract_only"}
    if not future:
        result["reasons"] = ["future_contract_quotes_missing"]
        return result
    # An invalid latest quote must not be replaced by an earlier valid quote.
    exit_quote = future[-1]
    exit_errors = _quote_errors(exit_quote, horizon)
    if exit_errors:
        result["reasons"] = ["exit_" + error for error in exit_errors]
    if max_gap > MAX_PATH_GAP_SECONDS:
        result["reasons"].append("selected_contract_path_gap")
    if result["reasons"]:
        return result
    ask = float(entry["ask"])
    def net(bid: float) -> float:
        return round((bid - ask - 2 * SLIPPAGE_PER_SHARE_PER_SIDE) * MULTIPLIER - 2 * COMMISSION_PER_SIDE_USD, 4)
    # Include immediate liquidation at entry bid. Otherwise a rising path hides
    # the initial spread, slippage and fees from the adverse excursion measure.
    path = [net(float(entry["bid"]))] + [net(float(row["bid"])) for row in valid]
    pnl = net(float(exit_quote["bid"]))
    debit = (ask + SLIPPAGE_PER_SHARE_PER_SIDE) * MULTIPLIER + COMMISSION_PER_SIDE_USD
    result.update(status="estimated", exit_quote=_quote_public(exit_quote, horizon), quote_estimated_net_pnl_usd=pnl, quote_estimated_return_pct=round(pnl / debit * 100, 6), quote_estimated_mfe_usd=max(path), quote_estimated_mae_usd=min(path), observed_window_upper_bound_usd=max(path))
    return result


def build_market_research(root: Path, session_date: str) -> dict:
    """Build a local-only research document; source failures become missing data."""
    bounds = session_bounds(session_date)
    if bounds is None:
        return {"market": {"underlying": "QQQ.US", "session_date": session_date, "status": "non_trading_session"}, "feature_snapshots": [], "opportunities": [], "data_quality": {"status": "non_trading_session", "warnings": ["not_a_regular_trading_session"]}, "sources": [], "methodology": {"rule_version": RULE_VERSION}}
    start, end = bounds
    previous = _previous_session(session_date)
    quotes, quote_source, warnings = _read_quotes(Path(root), session_date, start, end)
    all_bars, previous_close, bar_sources, bar_warnings = _read_bars(Path(root), session_date, previous)
    warnings.extend(bar_warnings)
    bars = [row for row in all_bars if row["session_date"] == session_date]
    previous_bars = [row for row in all_bars if row["session_date"] == previous]
    by_contract: dict[str, list[dict]] = defaultdict(list)
    for row in quotes:
        by_contract[row["option_symbol"]].append(row)
    snapshots, opportunities = [], []
    latest: dict[str, dict] = {}
    cursor = 0
    at = start + timedelta(minutes=GRID_MINUTES)
    while at <= end:
        while cursor < len(quotes) and quotes[cursor]["_at"] <= at:
            row = quotes[cursor]
            latest[row["option_symbol"]] = row
            cursor += 1
        snapshot = _features(at, start, end, bars, previous_bars, previous_close, latest)
        snapshot["market_snapshot_id"] = make_market_snapshot_id(
            session_date=session_date,
            symbol="QQQ.US",
            bar_utc=at,
        )
        snapshots.append(snapshot)
        opportunities.extend(_opportunity(at, end, right, snapshot, latest, by_contract) for right in ("C", "P"))
        at += timedelta(minutes=GRID_MINUTES)
    expected = int((end - start).total_seconds() // 60)
    selected = sorted({row["option_symbol"] for row in opportunities if row["option_symbol"]})
    contract_quality = []
    for symbol in selected:
        rows = by_contract[symbol]
        valid = [row for row in rows if not _quote_errors(row, row["_at"])]
        times = [start] + [row["_at"] for row in valid] + [end]
        contract_quality.append({"option_symbol": symbol, "row_count": len(rows), "valid_two_sided_row_count": len(valid), "valid_quote_minutes": len({row["_at"].replace(second=0, microsecond=0) for row in valid}), "expected_session_minutes": expected, "max_valid_quote_gap_seconds_including_session_edges": max((later - earlier).total_seconds() for earlier, later in zip(times, times[1:]))})
    outcome_counts = dict(Counter(row["status"] for row in opportunities))
    entry_opportunities = [row for row in opportunities if "insufficient_regular_session_horizon" not in row.get("reasons", [])]
    selected_opportunities = [row for row in entry_opportunities if row.get("option_symbol")]
    selected_executable_opportunities = [row for row in selected_opportunities if row.get("entry_quote_status") == "ready"]
    entry_opportunity_count = len(entry_opportunities)
    selected_opportunity_count = len(selected_opportunities)
    selected_executable_opportunity_count = len(selected_executable_opportunities)
    selected_executable_quote_pct = (
        round(selected_executable_opportunity_count / entry_opportunity_count * 100.0, 4)
        if entry_opportunity_count else None
    )
    if len(bars) != expected:
        warnings.append("underlying_session_incomplete")
    receipt_delayed_snapshots = sum(snapshot["underlying_input_provenance"]["excluded_not_yet_received_bar_count"] > 0 for snapshot in snapshots)
    if receipt_delayed_snapshots:
        warnings.append("underlying_receipt_after_feature_times")
    if not outcome_counts.get("estimated"):
        warnings.append("no_complete_quote_estimates")
    quote_minutes = len({row["_at"].replace(second=0, microsecond=0) for row in quotes})
    valid_quote_rows = sum(not _quote_errors(row, row["_at"]) for row in quotes)
    status = "complete" if len(bars) == expected and not receipt_delayed_snapshots and outcome_counts.get("estimated", 0) == len(opportunities) - 2 * (HORIZON_MINUTES // GRID_MINUTES) else "partial"
    if not bars and not quotes:
        status = "missing"
    opening = next((row for row in bars if row["_at"] == start), None)
    closing = next((row for row in bars if row["_bar_close_at"] == end), None)
    market = {"underlying": "QQQ.US", "session_date": session_date, "status": status, "session_open": _iso(start), "session_close": _iso(end), "expected_minutes": expected, "previous_session_date": previous, "previous_close": previous_close["value"] if previous_close else None, "open": opening["open"] if opening else None, "close": closing["close"] if closing else None, "day_high": max((row["high"] for row in bars), default=None), "day_low": min((row["low"] for row in bars), default=None), "summary_kind": "posthoc_observed_session_summary", "range_complete": len(bars) == expected}
    quality = {"status": status, "warnings": sorted(set(warnings)), "underlying_bar_count": len(bars), "expected_session_minutes": expected, "quote_row_count": len(quotes), "valid_quote_row_count": valid_quote_rows, "valid_quote_pct": round(valid_quote_rows / len(quotes) * 100, 4) if quotes else None, "valid_quote_pct_scope": "quote_rows_only_not_minute_or_contract_coverage", "quote_minutes_any_contract": quote_minutes, "contract_count": len(by_contract), "opportunity_status_counts": outcome_counts, "entry_opportunity_count": entry_opportunity_count, "selected_opportunity_count": selected_opportunity_count, "selected_executable_opportunity_count": selected_executable_opportunity_count, "selected_executable_quote_pct": selected_executable_quote_pct, "selected_executable_quote_pct_scope": "all_entry_eligible_opportunity_slots_including_missing_contracts", "per_selected_contract": contract_quality, "quote_minute_warning": "Minutes with any contract do not establish executable coverage of any individual contract.", "point_in_time_status": "reconstructed_from_recorded_timestamps_not_verified_receipt_times", "iv_greeks_status": "raw values only; units and provider versus collector model provenance unverified"}
    quality.update(underlying_bars_with_recorded_receipt=sum(row["_first_received_at"] is not None for row in bars), snapshots_with_delayed_underlying_receipt=receipt_delayed_snapshots)
    methodology = {
        "rule_version": RULE_VERSION,
        "grid_minutes": GRID_MINUTES,
        "horizon_minutes": HORIZON_MINUTES,
        "contract_selection": "nearest strike to known spot, separately C/P; lower strike then symbol breaks ties; no future-based substitution",
        "quantity": 1,
        "multiplier": MULTIPLIER,
        "max_quote_age_seconds": MAX_QUOTE_AGE_SECONDS,
        "max_contract_path_gap_seconds": MAX_PATH_GAP_SECONDS,
        "max_underlying_data_age_seconds": MAX_UNDERLYING_DATA_AGE_SECONDS,
        "min_premium": MIN_PREMIUM,
        "max_relative_spread": MAX_RELATIVE_SPREAD,
        "minimum_bid_and_ask_size": 1,
        "commission_per_side_usd": COMMISSION_PER_SIDE_USD,
        "slippage_per_share_per_side": SLIPPAGE_PER_SHARE_PER_SIDE,
        "entry_price": "latest recorded ask at or before known_at plus fixed slippage",
        "exit_price": "latest recorded bid at or before 15-minute target minus fixed slippage",
        "feature_clock": "minute bars become available at max(start timestamp plus one minute, recorded first_received_at); use the latest received complete minute as the feature cutoff only when at most 120 seconds old and its prefix from the open has no gaps; legacy bars without receipt timestamps remain reconstructed candidates; no partial current bar",
        "vwap_definition": "session cumulative typical-price volume weighted estimate from contiguous 1m prefix ending at underlying_feature_cutoff_at",
        "relative_volume_definition": "session cumulative volume through underlying_feature_cutoff_at divided by previous trading session cumulative volume through the same NY bar cutoff; both prefixes must be complete and all inputs received by known_at",
        "realized_volatility_definition": "sqrt(sum of completed 1m log-return squares), percent, not annualized",
        "atm_iv_policy": "normalized IV is null until unit and calculation provenance are available; raw ATM values retained separately",
        "timestamp_limitations": "Frozen first_completed_observation inputs take precedence over mutable caches. Recorded first_received_at gates feature availability, including prior-session inputs; EOD backfills therefore cannot enter earlier snapshots. Legacy cache receipt times/revisions remain unverified. Option collector timestamps mark collection-cycle start, not independently verified exchange/receipt time. Features remain reconstructed causal candidates, not certified PIT data.",
        "outcome_limitations": "Overlapping independent one-contract windows are research labels, not a portfolio or actual fills. MFE/MAE and upper bound include immediate liquidation at the entry bid and subsequent observed bids of the fixed selected contract, after costs and conditional on quote quality; unobserved prices and queue fills are unknown. Fees/slippage are fixed assumptions, not broker tariffs.",
        "data_policy": "Local read-only raw snapshots only; no minute-bar option price proxy, no remote fetch, no automatic strategy update.",
    }
    return {"market": market, "feature_snapshots": snapshots, "opportunities": opportunities, "data_quality": quality, "sources": [quote_source, *bar_sources], "methodology": methodology}
