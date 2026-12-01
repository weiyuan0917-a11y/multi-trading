from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Header, Query

from api import runtime_bridge as rt
from api.routers.local_context import get_local_context
from api.routers.notifications import notifications_status
from api.services.agent_strategy_lab_service import lab_status
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig

router = APIRouter(prefix="/workflow", tags=["workflow"])


def _owner_id(authorization: str | None, x_local_owner: str | None, x_api_key: str | None) -> str | None:
    return get_local_context(authorization, x_local_owner, x_api_key).owner_id


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_hash(value: Any) -> str:
    raw = json.dumps(value if isinstance(value, dict) else {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _record_time(row: dict[str, Any]) -> str:
    for key in ("occurred_at", "created_at", "updated_at", "timestamp", "at", "time", "entry_at", "exit_at"):
        value = row.get(key)
        if value not in (None, ""):
            return str(value)
    ts = row.get("ts")
    if ts not in (None, ""):
        try:
            return datetime.fromtimestamp(float(ts) / 1000.0, tz=timezone.utc).isoformat()
        except Exception:
            return str(ts)
    return _now_iso()


def _event(node_id: str, event_type: str, row: dict[str, Any], *, source: str, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    nested_action = row.get("action") if isinstance(row.get("action"), dict) else {}
    nested_detail = nested_action.get("detail") if isinstance(nested_action.get("detail"), dict) else {}
    strategy = str(
        row.get("strategy_variant")
        or row.get("entry_strategy_variant")
        or nested_action.get("strategy_variant")
        or nested_action.get("entry_strategy_variant")
        or nested_detail.get("strategy_variant")
        or nested_detail.get("entry_strategy_variant")
        or ""
    ).strip().lower() or None
    return {
        "event_id": str(row.get("event_id") or row.get("id") or f"{source}:{_record_time(row)}:{node_id}"),
        "run_id": row.get("run_id") or row.get("session_id") or row.get("trade_id"),
        "occurred_at": _record_time(row),
        "node_id": node_id,
        "event_type": event_type,
        "source": source,
        "strategy_variant": strategy,
        "symbol": (
            row.get("symbol")
            or row.get("underlying")
            or row.get("option_symbol")
            or nested_action.get("symbol")
            or nested_detail.get("symbol")
        ),
        "reason": (
            row.get("reason")
            or row.get("message")
            or row.get("error")
            or row.get("close_reason")
            or nested_action.get("reason")
            or nested_action.get("message")
            or nested_action.get("error")
        ),
        "detail": detail or row,
    }


def _replay_action(row: dict[str, Any]) -> str:
    action = row.get("action")
    if isinstance(action, dict):
        action = action.get("action") or action.get("event") or action.get("message")
    return str(action or row.get("event") or row.get("message") or "").strip().lower()


def _is_replay_noise(row: dict[str, Any]) -> bool:
    """Exclude heartbeat/no-op decisions that do not represent a trading decision."""
    action = _replay_action(row)
    reason = str(row.get("reason") or "").strip().lower()
    return (
        action == "no_trade"
        or action.startswith("no_trade_")
        or action in {"noop_no_new_bars", "no_new_bars"}
        or reason in {"no_trade", "noop_no_new_bars", "no_new_bars"}
    )


def _normalize_events(
    *,
    pending_signals: dict[str, Any],
    executed_signals: dict[str, Any],
    qqq_tail: dict[str, Any],
    qqq_trades: dict[str, Any],
    swing_tail: dict[str, Any],
    swing_trades: dict[str, Any],
    session_date: str | None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    for source, payload, node, event_type in (
        ("stock_signal_pending", pending_signals, "signal-center", "pending"),
        ("stock_signal_executed", executed_signals, "signal-center", "executed"),
    ):
        for row in payload.get("items") if isinstance(payload.get("items"), list) else []:
            if isinstance(row, dict):
                if _is_replay_noise(row):
                    continue
                events.append(_event(node, event_type, row, source=source))

    for source, payload in (("qqq_0dte_decision", qqq_tail), ("stock_options_swing_decision", swing_tail)):
        for row in payload.get("items") if isinstance(payload.get("items"), list) else []:
            if not isinstance(row, dict):
                continue
            if _is_replay_noise(row):
                continue
            action = _replay_action(row) or "decision"
            node = "signal-center"
            if any(token in action for token in ("enter", "order", "submit", "fill")):
                node = "order-execution"
            elif any(token in action for token in ("exit", "close", "stop", "take_profit")):
                node = "position-management"
            events.append(_event(node, action[:48] or "decision", row, source=source))

    for source, payload in (("qqq_0dte_trade", qqq_trades), ("stock_options_swing_trade", swing_trades)):
        for row in payload.get("items") if isinstance(payload.get("items"), list) else []:
            if isinstance(row, dict):
                if _is_replay_noise(row):
                    continue
                action = str(row.get("event") or row.get("side") or "trade").lower()
                node = "position-management" if "exit" in action or "sell" in action else "order-execution"
                events.append(_event(node, action[:48], row, source=source))

    if session_date:
        events = [item for item in events if session_date in str(item.get("occurred_at") or "") or session_date in str(item.get("detail") or "")]
    return sorted(events, key=lambda item: str(item.get("occurred_at") or ""), reverse=True)


def _validate_strategy_config(strategy_config: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        cfg = Qqq0dteConfig.from_dict(strategy_config)
    except Exception as exc:
        return {
            "valid": False,
            "errors": [f"invalid strategy config: {exc}"],
            "warnings": [],
            "strategy_variant": str(strategy_config.get("strategy_variant") or "").strip().lower() or None,
            "config_hash": _json_hash(strategy_config),
        }
    variant = str(cfg.strategy_variant or "reaction_zone").strip().lower()

    def minutes(value: Any, field: str) -> int | None:
        try:
            hour, minute = (int(x) for x in str(value).split(":", 1))
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
            return hour * 60 + minute
        except Exception:
            errors.append(f"{field} must be HH:MM")
            return None

    variants = [variant]
    if variant == "multi_strategy":
        variants = [x.strip().lower() for x in str(cfg.multi_strategy_variants or "").replace(";", ",").split(",") if x.strip()]
    for item in variants:
        effective = cfg.for_variant(item) if variant == "multi_strategy" else cfg
        if item in {"reaction_zone", "reaction_zone_pro"}:
            start = minutes(effective.reaction_zone_entry_start_hhmm_et, f"{item}.reaction_zone_entry_start_hhmm_et")
            end = minutes(effective.reaction_zone_entry_end_hhmm_et, f"{item}.reaction_zone_entry_end_hhmm_et")
            close = minutes(effective.reaction_zone_force_close_hhmm_et, f"{item}.reaction_zone_force_close_hhmm_et")
        elif item in {"morning_strangle", "morning_strangle_pro", "morning_double_strangle", "morning_directional"}:
            start = minutes(effective.strangle_entry_start_hhmm_et, f"{item}.strangle_entry_start_hhmm_et")
            end = minutes(effective.strangle_entry_end_hhmm_et, f"{item}.strangle_entry_end_hhmm_et")
            close = minutes(effective.strangle_force_close_hhmm_et, f"{item}.strangle_force_close_hhmm_et")
        elif item == "gamma_scalping":
            start = minutes(effective.gamma_entry_start_hhmm_et, f"{item}.gamma_entry_start_hhmm_et")
            end = minutes(effective.gamma_entry_end_hhmm_et, f"{item}.gamma_entry_end_hhmm_et")
            close = minutes(effective.gamma_force_close_hhmm_et, f"{item}.gamma_force_close_hhmm_et")
        elif item == "gamma_pro":
            start = minutes(effective.gamma_pro_entry_start_hhmm_et, f"{item}.gamma_pro_entry_start_hhmm_et")
            end = minutes(effective.gamma_pro_entry_end_hhmm_et, f"{item}.gamma_pro_entry_end_hhmm_et")
            close = minutes(effective.gamma_pro_force_close_hhmm_et, f"{item}.gamma_pro_force_close_hhmm_et")
        elif item == "opening_orb_retest_pro":
            start = minutes(effective.orb_retest_entry_start_hhmm_et, f"{item}.orb_retest_entry_start_hhmm_et")
            end = minutes(effective.orb_retest_entry_end_hhmm_et, f"{item}.orb_retest_entry_end_hhmm_et")
            close = minutes(effective.orb_retest_force_close_hhmm_et, f"{item}.orb_retest_force_close_hhmm_et")
        elif item == "oa_orb_60m_0dte":
            errors.append("research_only_strategy_not_live_publishable:oa_orb_60m_0dte 仅支持 0DTE 回测和影子研究。")
            continue
        elif item == "oa_orb_credit_60m_0dte":
            from mcp_server.strategy_qqq_0dte.credit_spread import validate_config
            try:
                validate_config(effective)
            except ValueError as exc:
                errors.append(str(exc))
            if variant == "multi_strategy":
                errors.append("native_credit_spread_requires_standalone_0dte_worker")
            continue
        elif item in {"iron_butterfly", "iron_condor"}:
            errors.append(
                f"research_only_strategy_not_live_publishable:{item} "
                "铁蝶/铁鹰目前仅支持参数登记、回测和模拟研究，四腿原生组合执行尚未接入 Worker。"
            )
            continue
        else:
            warnings.append(f"unsupported_strategy_variant:{item}")
            continue
        if start is not None and end is not None and start >= end:
            errors.append(f"{item} entry start must be before entry end")
        if end is not None and close is not None and end >= close:
            errors.append(f"{item} entry end must be before force close")
    if int(cfg.max_trades_per_day or 0) < 1:
        errors.append("max_trades_per_day must be at least 1")
    return {"valid": not errors, "errors": errors, "warnings": warnings, "strategy_variant": variant, "config_hash": _json_hash(strategy_config)}


@router.get("/status")
def workflow_status(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _owner_id(authorization, x_local_owner, x_api_key)
    services = rt.setup_services_status(owner_id=owner_id)
    market = rt.market_data_provider_status(owner_id=owner_id)
    auto_trading = rt.auto_trading_status(owner_id=owner_id)
    stock_status = rt.auto_trader_status(owner_id=owner_id)
    option_lab = lab_status(instance="0dte", owner_id=owner_id)
    pending = rt.auto_trader_signals(status="pending", owner_id=owner_id)
    executed = rt.auto_trader_signals(status="executed", owner_id=owner_id)
    notifications = notifications_status(
        authorization=authorization,
        x_local_owner=x_local_owner,
        x_api_key=x_api_key,
    )
    qqq_config = rt.qqq_live_worker_config_get("0dte", owner_id=owner_id)
    strategy_config = qqq_config.get("strategy_config") if isinstance(qqq_config.get("strategy_config"), dict) else {}
    deployment = option_lab.get("deployment") if isinstance(option_lab.get("deployment"), dict) else {}
    return {
        "ok": True,
        "schema": "workflow.status.v1",
        "generated_at": _now_iso(),
        "services": services,
        "market": market,
        "auto_trading": auto_trading,
        "stock_status": stock_status,
        "option_lab": option_lab,
        "signals": {"pending": pending, "executed": executed},
        "notifications": notifications,
        "lineage": {
            "qqq_0dte": {
                "config_hash": _json_hash(strategy_config),
                "strategy_config": strategy_config,
                "strategy_variant": strategy_config.get("strategy_variant"),
                "multi_strategy_variants": strategy_config.get("multi_strategy_variants"),
                "deployment_state": deployment.get("state") or deployment.get("status"),
                "runtime_release_id": deployment.get("runtime", {}).get("strategy_release_release_id") if isinstance(deployment.get("runtime"), dict) else None,
            },
            "stock_auto_trader": {
                "config_hash": _json_hash(stock_status.get("config") if isinstance(stock_status.get("config"), dict) else {}),
                "last_scan_at": (
                    stock_status.get("last_scan_at")
                    or stock_status.get("runtime", {}).get("last_scan_at")
                    if isinstance(stock_status.get("runtime"), dict)
                    else stock_status.get("last_scan_at")
                ),
            },
        },
    }


@router.get("/events")
def workflow_events(
    limit: int = Query(80, ge=1, le=300),
    session_date: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _owner_id(authorization, x_local_owner, x_api_key)
    decision_scan_limit = min(500, max(300, limit * 2))
    qqq_decisions = (
        rt.qqq_0dte_live_worker_decision_archive_get(
            session_date=session_date,
            limit=decision_scan_limit,
            owner_id=owner_id,
        )
        if session_date
        else rt.qqq_0dte_live_worker_decision_tail_get(limit=decision_scan_limit, owner_id=owner_id)
    )
    events = _normalize_events(
        pending_signals=rt.auto_trader_signals(status="pending", owner_id=owner_id),
        executed_signals=rt.auto_trader_signals(status="executed", owner_id=owner_id),
        qqq_tail=qqq_decisions,
        qqq_trades=rt.qqq_0dte_live_worker_trade_records_get(limit=min(limit, 100), owner_id=owner_id),
        swing_tail=rt.stock_options_swing_decision_tail_get(limit=min(limit, 100), owner_id=owner_id),
        swing_trades=rt.stock_options_swing_trade_records_get(limit=min(limit, 100), owner_id=owner_id),
        session_date=session_date,
    )[:limit]
    return {"ok": True, "schema": "workflow.events.v1", "generated_at": _now_iso(), "session_date": session_date, "items": events, "returned": len(events), "source": "derived_from_existing_ledgers"}


@router.post("/drafts/validate")
def workflow_draft_validate(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    # Pure local schema validation: no account data is read and nothing is persisted.
    strategy_config = body.get("strategy_config") if isinstance(body.get("strategy_config"), dict) else {}
    return {"ok": True, "schema": "workflow.draft.validation.v1", **_validate_strategy_config(strategy_config)}


@router.post("/drafts/preview")
def workflow_draft_preview(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _owner_id(authorization, x_local_owner, x_api_key)
    scope = str(body.get("scope") or "qqq_0dte").strip().lower()
    candidate = body.get("strategy_config") if isinstance(body.get("strategy_config"), dict) else {}
    if scope != "qqq_0dte":
        return {"ok": False, "error": "only_qqq_0dte_preview_supported"}
    current_payload = rt.qqq_live_worker_config_get("0dte", owner_id=owner_id)
    current = current_payload.get("strategy_config") if isinstance(current_payload.get("strategy_config"), dict) else {}
    keys = sorted(set(current) | set(candidate))
    diff = [{"key": key, "before": current.get(key), "after": candidate.get(key)} for key in keys if current.get(key) != candidate.get(key)]
    validation = _validate_strategy_config(candidate)
    return {"ok": True, "schema": "workflow.draft.preview.v1", "scope": scope, "current_config_hash": _json_hash(current), "candidate_config_hash": _json_hash(candidate), "diff": diff, "validation": validation, "writes_config": False, "requires_existing_approval": True}
