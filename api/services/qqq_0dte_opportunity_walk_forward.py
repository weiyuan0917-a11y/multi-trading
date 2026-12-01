"""Read-only walk-forward research over archived QQQ 0DTE opportunity events.

The service deliberately reads *only* daily-research archives.  It never
opens a worker configuration, starts a worker, calls a broker, or writes a
candidate back to the strategy.  That keeps the first research phase
observational and prevents current settings or later outcomes from leaking
into an earlier training window.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from statistics import median
from typing import Any


SCHEMA_VERSION = "qqq_0dte_opportunity_walk_forward.v1"
MAX_ARCHIVED_SESSIONS = 365
_OWNER_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,79}")
_OPPORTUNITY_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,191}")
_FACT_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,79}")

# These are intentionally a short, reviewed list of scalar strategy knobs.
# Runtime paths, credentials, strategy lists, and switching/enablement flags
# do not become research features merely because a historical event contained
# them.
SAFE_STRATEGY_PARAMETER_KEYS = frozenset(
    {
        "reaction_zone_half_width_pct",
        "volume_spike_multiplier",
        "max_hold_minutes",
        "take_profit_pct",
        "stop_loss_pct",
        "strangle_range_pct",
        "strangle_take_profit_return",
        "strangle_stop_loss_return",
        "directional_down_pct",
        "directional_up_pct",
        "directional_take_profit_return",
        "gamma_hard_stop_loss_pct",
        "gamma_take_profit_min_return",
        "gamma_take_profit_max_return",
        "gamma_pro_hard_stop_loss_pct",
        "gamma_pro_take_profit_return",
        "orb_retest_hard_stop_loss_pct",
        "orb_retest_take_profit_return",
        "orb_retest_volume_ratio_min",
        "max_bid_ask_spread_pct",
    }
)
MAX_BOOLEAN_ENTRY_CONDITIONS = 32


class OpportunityWalkForwardError(ValueError):
    """Raised when a read-only research request is malformed."""


def _owner(value: Any) -> str:
    owner = str(value or "").strip().lower()
    if not _OWNER_RE.fullmatch(owner):
        raise OpportunityWalkForwardError("invalid_owner_id")
    return owner


def _session_date(value: Any, *, field: str) -> str:
    if isinstance(value, datetime):
        raise OpportunityWalkForwardError(f"invalid_{field}")
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value or "")
    try:
        parsed = date.fromisoformat(raw)
    except (TypeError, ValueError) as exc:
        raise OpportunityWalkForwardError(f"invalid_{field}") from exc
    if parsed.isoformat() != raw:
        raise OpportunityWalkForwardError(f"invalid_{field}")
    return raw


def _optional_session_date(value: Any) -> str | None:
    return None if value is None else _session_date(value, field="end_date")


def _positive_int(value: Any, *, field: str, maximum: int) -> int:
    if isinstance(value, bool):
        raise OpportunityWalkForwardError(f"invalid_{field}")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise OpportunityWalkForwardError(f"invalid_{field}") from exc
    if parsed < 1 or parsed > maximum or str(parsed) != str(value).strip():
        raise OpportunityWalkForwardError(f"invalid_{field}")
    return parsed


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _clean_text(value: Any, *, lower: bool = False, maximum: int = 160) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > maximum:
        return None
    return text.lower() if lower else text


def _valid_opportunity_id(value: Any) -> str | None:
    candidate = _clean_text(value, maximum=192)
    return candidate if candidate and _OPPORTUNITY_ID_RE.fullmatch(candidate) else None


def _safe_parameter_value(value: Any) -> bool | int | float | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return round(value, 10)
    return None


def _feature_key(kind: str, field: str, value: bool | int | float | str) -> str:
    return json.dumps([kind, field, value], ensure_ascii=True, separators=(",", ":"))


def _feature(kind: str, field: str, value: bool | int | float | str) -> dict[str, Any]:
    return {"kind": kind, "field": field, "value": value, "key": _feature_key(kind, field, value)}


def _event_action(event: dict[str, Any]) -> dict[str, Any]:
    action = event.get("action")
    return action if isinstance(action, dict) else {}


def _event_variant(event: dict[str, Any]) -> str | None:
    action = _event_action(event)
    return (
        _clean_text(event.get("strategy_variant"), lower=True)
        or _clean_text(event.get("entry_strategy_variant"), lower=True)
        or _clean_text(action.get("strategy_variant"), lower=True)
        or _clean_text(action.get("entry_strategy_variant"), lower=True)
    )


def _decision_snapshot(link: dict[str, Any]) -> dict[str, Any]:
    """Choose a recorded entry-evaluation event without looking beyond the link."""
    decisions = [item for item in link.get("decisions") or [] if isinstance(item, dict)]
    decisions.sort(key=lambda item: (str(item.get("known_at") or item.get("at") or ""), str(item.get("event_id") or item.get("decision_id") or "")))
    for decision in decisions:
        if isinstance(decision.get("entry_conditions"), dict) or isinstance(decision.get("strategy_parameters"), dict):
            return decision
    return decisions[0] if decisions else {}


def _rejection_reasons(link: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for decision in [item for item in link.get("decisions") or [] if isinstance(item, dict)]:
        raw = decision.get("rejection_reasons")
        if isinstance(raw, str):
            raw = [raw]
        if isinstance(raw, list):
            values.extend(item for item in raw if isinstance(item, str))
    return list(dict.fromkeys(value for item in values if (value := _clean_text(item, maximum=160))))


def _trip_is_exact_for_opportunity(trip: dict[str, Any], opportunity_id: str) -> bool:
    if str(trip.get("opportunity_id") or "") != opportunity_id:
        return False
    return str(trip.get("opportunity_linkage_status") or "") == "exact_opportunity_id"


def _label_from_link(link: dict[str, Any], opportunity_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Return a net-PnL label only for complete, explicitly attributed fills."""
    all_trips = [item for item in link.get("round_trips") or [] if isinstance(item, dict)]
    trips = [item for item in all_trips if _trip_is_exact_for_opportunity(item, opportunity_id)]
    fills = [item for item in link.get("execution_fills") or [] if isinstance(item, dict)]
    if not trips:
        if all_trips:
            return None, "ambiguous_round_trip_attribution"
        return None, "no_closed_round_trip" if fills else "no_confirmed_round_trip"

    fill_by_id = {str(item.get("fill_id") or ""): item for item in fills if str(item.get("fill_id") or "")}
    trip_fill_ids: set[str] = set()
    seen_trip_ids: set[str] = set()
    total = 0.0
    for trip in trips:
        trip_id = str(trip.get("round_trip_id") or "")
        if trip_id and trip_id in seen_trip_ids:
            continue
        if trip_id:
            seen_trip_ids.add(trip_id)
        if str(trip.get("matching_method") or "") != "same_account_contract_fifo":
            return None, "unconfirmed_round_trip"
        if str(trip.get("fee_status") or "") != "known":
            return None, "round_trip_net_pnl_unknown"
        net = _finite_number(trip.get("net_pnl_usd"))
        entry_id = str(trip.get("entry_fill_id") or "")
        exit_id = str(trip.get("exit_fill_id") or "")
        if net is None or not entry_id or not exit_id:
            return None, "round_trip_net_pnl_unknown"
        trip_fill_ids.update((entry_id, exit_id))
        total += net

    if not fill_by_id or not trip_fill_ids.issubset(fill_by_id):
        return None, "round_trip_fill_evidence_missing"
    if any(str(fill_by_id[fill_id].get("fill_status") or "") != "confirmed" for fill_id in trip_fill_ids):
        return None, "unconfirmed_round_trip"
    # A linked fill that never enters an observed matching round trip leaves
    # the opportunity's result incomplete, even if one partial trip is known.
    if set(fill_by_id) - trip_fill_ids:
        return None, "confirmed_fill_not_closed"
    return {
        "net_pnl_usd": round(total, 6),
        "round_trip_count": len(seen_trip_ids) if seen_trip_ids else len(trips),
        "fill_count": len(trip_fill_ids),
    }, None


def _sample_features(link: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    decision = _decision_snapshot(link)
    variant = _event_variant(decision) or _clean_text(link.get("strategy_variant"), lower=True)
    features: list[dict[str, Any]] = []
    if variant:
        features.append(_feature("strategy_variant", "strategy_variant", variant))

    parameters = decision.get("strategy_parameters") if isinstance(decision.get("strategy_parameters"), dict) else {}
    for key in sorted(SAFE_STRATEGY_PARAMETER_KEYS):
        if key in parameters and (value := _safe_parameter_value(parameters[key])) is not None:
            features.append(_feature("strategy_parameter", key, value))

    conditions = decision.get("entry_conditions") if isinstance(decision.get("entry_conditions"), dict) else {}
    selected = 0
    for key in sorted(conditions):
        if selected >= MAX_BOOLEAN_ENTRY_CONDITIONS:
            break
        if not _FACT_NAME_RE.fullmatch(str(key)) or not isinstance(conditions[key], bool):
            continue
        features.append(_feature("entry_condition", str(key), conditions[key]))
        selected += 1
    return decision, features


def _outcome_from_link(session_date: str, link: dict[str, Any]) -> dict[str, Any]:
    opportunity_id = _valid_opportunity_id(link.get("opportunity_id"))
    rejections = _rejection_reasons(link)
    outcome: dict[str, Any] = {
        "session_date": session_date,
        "opportunity_id": opportunity_id,
        "rejection_reasons": rejections,
        "decision_event_count": len([item for item in link.get("decisions") or [] if isinstance(item, dict)]),
        "shadow_event_count": len([item for item in link.get("shadow_events") or [] if isinstance(item, dict)]),
    }
    if opportunity_id is None:
        outcome.update(label_status="unlabelled", unlabelled_reason="invalid_opportunity_id")
        return outcome
    label, reason = _label_from_link(link, opportunity_id)
    if label is None:
        outcome.update(label_status="unlabelled", unlabelled_reason=reason or "unknown_label_gap")
        return outcome
    decision, features = _sample_features(link)
    outcome.update(
        label_status="confirmed_net_pnl",
        unlabelled_reason=None,
        sample={
            "session_date": session_date,
            "opportunity_id": opportunity_id,
            "net_pnl_usd": label["net_pnl_usd"],
            "round_trip_count": label["round_trip_count"],
            "fill_count": label["fill_count"],
            "strategy_variant": _event_variant(decision) or _clean_text(link.get("strategy_variant"), lower=True),
            "features": features,
            "decision_event_id": _clean_text(decision.get("event_id") or decision.get("decision_id"), maximum=192),
        },
    )
    return outcome


def _stats(samples: list[dict[str, Any]]) -> dict[str, Any]:
    values = [sample["net_pnl_usd"] for sample in samples]
    if not values:
        return {
            "sample_count": 0,
            "session_count": 0,
            "net_pnl_usd": None,
            "avg_net_pnl_usd": None,
            "median_net_pnl_usd": None,
            "win_count": 0,
            "loss_count": 0,
            "breakeven_count": 0,
            "win_rate_pct": None,
        }
    wins = sum(value > 0 for value in values)
    losses = sum(value < 0 for value in values)
    return {
        "sample_count": len(values),
        "session_count": len({sample["session_date"] for sample in samples}),
        "net_pnl_usd": round(sum(values), 6),
        "avg_net_pnl_usd": round(sum(values) / len(values), 6),
        "median_net_pnl_usd": round(float(median(values)), 6),
        "win_count": wins,
        "loss_count": losses,
        "breakeven_count": len(values) - wins - losses,
        "win_rate_pct": round(wins / len(values) * 100, 4),
    }


def _coverage(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    unlabelled = Counter(str(item.get("unlabelled_reason") or "unknown") for item in outcomes if item.get("label_status") != "confirmed_net_pnl")
    rejected = Counter(reason for item in outcomes for reason in item.get("rejection_reasons") or [])
    labelled = [item["sample"] for item in outcomes if isinstance(item.get("sample"), dict)]
    return {
        "opportunity_link_count": len(outcomes),
        "labelled_opportunity_count": len(labelled),
        "unlabelled_opportunity_count": len(outcomes) - len(labelled),
        "unlabelled_counts_by_reason": dict(sorted(unlabelled.items())),
        "rejected_opportunity_count": sum(bool(item.get("rejection_reasons")) for item in outcomes),
        "rejection_reason_counts": dict(sorted(rejected.items())),
        "decision_event_count": sum(int(item.get("decision_event_count") or 0) for item in outcomes),
        "shadow_event_count": sum(int(item.get("shadow_event_count") or 0) for item in outcomes),
    }


def _samples(outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item["sample"] for item in outcomes if isinstance(item.get("sample"), dict)]


def _candidate_id(feature: dict[str, Any]) -> str:
    encoded = json.dumps([feature["kind"], feature["field"], feature["value"]], ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return "wfc_" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:20]


def _feature_groups(samples: list[dict[str, Any]]) -> dict[str, tuple[dict[str, Any], list[dict[str, Any]]]]:
    groups: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    for sample in samples:
        seen: set[str] = set()
        for feature in sample.get("features") or []:
            if not isinstance(feature, dict):
                continue
            key = str(feature.get("key") or "")
            if not key or key in seen:
                continue
            seen.add(key)
            if key not in groups:
                groups[key] = (feature, [])
            groups[key][1].append(sample)
    return groups


def _window_candidates(training_samples: list[dict[str, Any]], test_samples: list[dict[str, Any]], *, min_samples: int) -> list[dict[str, Any]]:
    training_groups = _feature_groups(training_samples)
    test_groups = _feature_groups(test_samples)
    candidates = []
    for key, (feature, train_group) in training_groups.items():
        if len(train_group) < min_samples:
            continue
        test_group = test_groups.get(key, ({}, []))[1]
        candidates.append(
            {
                "candidate_id": _candidate_id(feature),
                "group": {name: feature[name] for name in ("kind", "field", "value")},
                "selection": {
                    "selected_from": "training_window_only",
                    "minimum_training_samples": min_samples,
                    "status": "descriptive_candidate_not_strategy_recommendation",
                },
                "training": _stats(train_group),
                "test": _stats(test_group),
            }
        )
    return sorted(
        candidates,
        key=lambda item: (
            -(item["training"]["avg_net_pnl_usd"] if item["training"]["avg_net_pnl_usd"] is not None else float("-inf")),
            -item["training"]["sample_count"],
            item["candidate_id"],
        ),
    )


def _load_archived_reports(owner: str, root: Path | None, end_date: str | None) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, int]]:
    # Importing this service is safe: it only reads content-addressed daily
    # archives.  In particular, do not call archive_daily_research here.
    from api.services import qqq_daily_research_service as daily_research

    inventory = daily_research.list_daily_research(owner_id=owner, root=root, limit=MAX_ARCHIVED_SESSIONS)
    reports: list[tuple[str, dict[str, Any]]] = []
    skipped = Counter()
    seen: set[str] = set()
    for pointer in inventory.get("items") or []:
        if not isinstance(pointer, dict):
            skipped["invalid_archive_pointer"] += 1
            continue
        try:
            day = _session_date(pointer.get("session_date"), field="archive_session_date")
        except OpportunityWalkForwardError:
            skipped["invalid_archive_pointer"] += 1
            continue
        if day in seen or (end_date is not None and day > end_date):
            continue
        seen.add(day)
        fetched = daily_research.get_daily_research(day, owner_id=owner, root=root)
        report = fetched.get("report") if isinstance(fetched, dict) else None
        if not isinstance(report, dict):
            skipped["missing_or_corrupt_archive"] += 1
            continue
        if str(report.get("session_date") or "") != day:
            skipped["session_date_mismatch"] += 1
            continue
        report_owner = str(report.get("owner_id") or "").strip().lower()
        if report_owner and report_owner != owner:
            skipped["owner_mismatch"] += 1
            continue
        reports.append((day, report))
    reports.sort(key=lambda item: item[0])
    return reports, dict(sorted(skipped.items()))


def build_opportunity_walk_forward(
    owner_id: str,
    root: Path | None = None,
    end_date: str | date | None = None,
    train_sessions: int = 20,
    test_sessions: int = 5,
    min_samples: int = 5,
) -> dict[str, Any]:
    """Evaluate archived opportunity groups with strictly prior rolling windows.

    This public function is suitable for a read-only API route.  It selects a
    group only from the training dates that precede its test dates.  The output
    intentionally contains no config patch, publication action, or broker
    instruction.
    """
    owner = _owner(owner_id)
    end = _optional_session_date(end_date)
    train_size = _positive_int(train_sessions, field="train_sessions", maximum=120)
    test_size = _positive_int(test_sessions, field="test_sessions", maximum=60)
    sample_minimum = _positive_int(min_samples, field="min_samples", maximum=10_000)
    reports, skipped = _load_archived_reports(owner, root, end)

    outcomes_by_day: dict[str, list[dict[str, Any]]] = {}
    report_metadata = []
    reports_with_links = 0
    for day, report in reports:
        opportunity_links = report.get("opportunity_links") if isinstance(report.get("opportunity_links"), dict) else {}
        links = [item for item in opportunity_links.get("items") or [] if isinstance(item, dict)]
        if links:
            reports_with_links += 1
        outcomes_by_day[day] = [_outcome_from_link(day, link) for link in links]
        report_metadata.append(
            {
                "session_date": day,
                "content_hash": _clean_text(report.get("content_hash"), maximum=64),
                "revision": report.get("revision") if isinstance(report.get("revision"), int) else None,
                "opportunity_link_count": len(links),
            }
        )

    session_dates = [day for day, _ in reports]
    all_outcomes = [outcome for day in session_dates for outcome in outcomes_by_day[day]]
    windows = []
    for start in range(train_size, len(session_dates) - test_size + 1, test_size):
        train_dates = session_dates[start - train_size:start]
        test_dates = session_dates[start:start + test_size]
        train_outcomes = [outcome for day in train_dates for outcome in outcomes_by_day[day]]
        test_outcomes = [outcome for day in test_dates for outcome in outcomes_by_day[day]]
        train_samples, test_samples = _samples(train_outcomes), _samples(test_outcomes)
        candidates = _window_candidates(train_samples, test_samples, min_samples=sample_minimum)
        windows.append(
            {
                "window_id": len(windows) + 1,
                "data_cutoff_session_date": train_dates[-1],
                "training": {
                    "session_dates": train_dates,
                    "coverage": _coverage(train_outcomes),
                    "label_statistics": _stats(train_samples),
                    "candidate_count": len(candidates),
                    "candidate_selection": "training_window_only",
                },
                "test": {
                    "session_dates": test_dates,
                    "coverage": _coverage(test_outcomes),
                    "label_statistics": _stats(test_samples),
                    "out_of_sample": True,
                },
                "candidates": candidates,
            }
        )

    overall_coverage = _coverage(all_outcomes)
    required_sessions = train_size + test_size
    if not reports:
        history_status = "missing_archived_reports"
    elif not all_outcomes:
        history_status = "opportunity_event_history_missing"
    elif not overall_coverage["labelled_opportunity_count"]:
        history_status = "no_confirmed_labelled_round_trips"
    elif len(session_dates) < required_sessions:
        history_status = "insufficient_archived_sessions"
    elif not any(window["candidates"] for window in windows):
        history_status = "insufficient_labelled_training_samples"
    else:
        history_status = "ready"

    return {
        "schema_version": SCHEMA_VERSION,
        "owner_id": owner,
        "research_only": True,
        "request": {
            "end_date": end,
            "train_sessions": train_size,
            "test_sessions": test_size,
            "min_samples": sample_minimum,
        },
        "source": {
            "kind": "archived_daily_research_only",
            "archive_session_count": len(session_dates),
            "reports_with_opportunity_links": reports_with_links,
            "sessions": report_metadata,
            "skipped_reports": skipped,
        },
        "coverage": overall_coverage,
        "history": {
            "status": history_status,
            "available_archived_sessions": len(session_dates),
            "required_archived_sessions_for_first_window": required_sessions,
            "complete_test_window_count": len(windows),
        },
        "windows": windows,
        "safety": {
            "daily_reports_are_read_only": True,
            "current_strategy_config_used": False,
            "strategy_config_written": False,
            "worker_or_broker_called": False,
            "outcome_label_policy": "exact_opportunity_id_with_confirmed_fifo_round_trip_and_known_net_pnl_only",
            "candidate_selection_policy": "training_window_only",
        },
        "limitations": [
            "仅使用已归档日报中的机会关联，不按时间邻近关系补配成交。",
            "仅在机会 ID 精确归属、成交已确认、费用完整且净收益已知时生成标签；其余机会保留为未标注。",
            "候选仅为历史描述性分组，不会修改策略参数、发布候选或触发影子/实盘交易。",
            "训练窗按已归档交易日滚动，测试窗完全位于训练截止日之后；末尾不足完整测试窗的日期不纳入评估。",
        ],
    }
