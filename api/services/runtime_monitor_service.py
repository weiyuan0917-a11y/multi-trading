"""Runtime health, position reconciliation and entry risk control.

The strategy release service owns version hand-off.  This module adds the
operational layer around it without taking ownership of exit management:
new entries can be blocked when evidence is unsafe, while existing positions
remain available to the worker's normal exit logic.
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api.services.agent_strategy_lab_service import (
    _data_dir,
    _normalize_owner_id,
    _read_json,
    _write_json_atomic,
    default_root,
    normalize_instance,
)
from api.services.audit_service import append_event
from api.services.option_short_guard import parse_option_symbol
from api.services.strategy_release_control_service import deployment_control_status


MONITOR_FILE_NAME = "runtime_monitor.json"
RISK_CONTROL_FILE_NAME = "runtime_risk_control.json"
SCHEMA_VERSION = "runtime_monitor.v1"
DEFAULT_HEARTBEAT_SECONDS = 180.0
DEFAULT_MARKET_DATA_SECONDS = 180.0
DEFAULT_OPTION_FLOW_SECONDS = 300.0
DEFAULT_MONITOR_REFRESH_SECONDS = 10.0
MONITOR_EVIDENCE_MAX_AGE_SECONDS = 45.0

# A paper broker account may be used to exercise order plumbing before a
# strategy has a validated release.  This override is deliberately narrow:
# operational and account safety failures must still block entries.
PAPER_TEST_OVERRIDE_ACTIONS = {"enable_paper_test_entries", "disable_paper_test_entries"}
PAPER_TEST_OVERRIDEABLE_REASONS = {
    "config_version_mismatch",
    "published_release_missing_from_config",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _age(value: Any, now: datetime) -> float | None:
    stamp = _parse_time(value)
    if stamp is None:
        return None
    return round((now - stamp).total_seconds(), 1)


def _float(value: Any) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _safe_number(value: Any, default: float) -> float:
    number = _float(value)
    return default if number is None else max(1.0, number)


def _scope(root: Path | None, instance: str, owner_id: str | None) -> tuple[Path, str, Path]:
    base = (root or default_root()).resolve()
    inst = normalize_instance(instance)
    owner = _normalize_owner_id(owner_id)
    if not owner:
        raise ValueError("owner_required")
    return base, owner, _data_dir(base, inst, owner)


def monitor_path(root: Path | None = None, instance: str = "0dte", owner_id: str | None = None) -> Path:
    _, _, directory = _scope(root, instance, owner_id)
    return directory / MONITOR_FILE_NAME


def risk_control_path(root: Path | None = None, instance: str = "0dte", owner_id: str | None = None) -> Path:
    _, _, directory = _scope(root, instance, owner_id)
    return directory / RISK_CONTROL_FILE_NAME


def _read_risk_control(root: Path, instance: str, owner: str) -> dict[str, Any]:
    value = _read_json(risk_control_path(root, instance, owner), {})
    return value if isinstance(value, dict) else {}


def _write_risk_control(root: Path, instance: str, owner: str, value: dict[str, Any]) -> None:
    _write_json_atomic(risk_control_path(root, instance, owner), value)


def _paper_account_declared(config: dict[str, Any]) -> bool:
    """Require an explicit paper-account marker before enabling the bypass."""
    if not isinstance(config, dict):
        return False
    for key in ("paper_account", "paper_trading", "simulation_account"):
        if config.get(key) is True:
            return True
    for key in ("account_mode", "trading_environment", "broker_environment", "execution_environment"):
        value = str(config.get(key) or "").strip().lower().replace("-", "_")
        if value in {"paper", "paper_trading", "simulation", "simulated", "sandbox"}:
            return True
    return False


def _paper_test_decision(config: dict[str, Any], control: dict[str, Any], reasons: list[str]) -> dict[str, Any]:
    enabled = bool(control.get("paper_test_entry_override"))
    declared = _paper_account_declared(config)
    original = list(dict.fromkeys(str(reason) for reason in reasons if str(reason)))
    remaining = list(original)
    if enabled and not declared:
        remaining.append("paper_account_not_declared")
    elif enabled:
        remaining = [reason for reason in remaining if reason not in PAPER_TEST_OVERRIDEABLE_REASONS]
    return {
        "enabled": enabled,
        "paper_account_declared": declared,
        "allowed": bool(enabled and declared and not [reason for reason in original if reason not in PAPER_TEST_OVERRIDEABLE_REASONS]),
        "bypassed_reasons": [reason for reason in original if reason in PAPER_TEST_OVERRIDEABLE_REASONS] if enabled and declared else [],
        "blocked_reasons": list(dict.fromkeys(remaining)),
    }


def _first_timestamp(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if row.get(key) not in (None, ""):
            return row.get(key)
    return None


def _runtime_status_row(status: dict[str, Any]) -> dict[str, Any]:
    runtime = status.get("runtime") if isinstance(status.get("runtime"), dict) else {}
    return runtime


def _position_key(row: dict[str, Any]) -> str:
    for key in ("symbol", "contract_symbol", "option_symbol", "code"):
        value = str(row.get(key) or "").strip().upper()
        if value:
            return value
    return ""


def _position_quantity(row: dict[str, Any]) -> float:
    for key in ("contracts", "quantity", "qty", "position", "available_quantity", "available_qty"):
        value = _float(row.get(key))
        if value is not None:
            return abs(value)
    return 0.0


def _normalize_underlying(value: Any) -> str:
    """Normalize a configured or broker-reported underlying symbol."""
    raw = str(value or "").strip().upper().replace(" ", "")
    if not raw:
        return ""
    parsed = parse_option_symbol(raw)
    if parsed is not None:
        raw = parsed.underlying
    if "." not in raw and raw.isalnum():
        raw = f"{raw}.US"
    return raw


def _position_underlying(row: dict[str, Any]) -> str:
    for key in ("underlying", "underlying_symbol", "underlying_code", "stock_symbol"):
        value = _normalize_underlying(row.get(key))
        if value:
            return value
    parsed = parse_option_symbol(_position_key(row))
    return _normalize_underlying(parsed.underlying if parsed is not None else "")


def _configured_position_scope(config: dict[str, Any]) -> list[str]:
    """Return the underlyings owned by this Worker for broker reconciliation."""
    if not isinstance(config, dict):
        return []
    pool = config.get("stock_pool")
    candidates = pool if isinstance(pool, list) and pool else []
    if not candidates:
        symbol = config.get("symbol")
        candidates = [symbol] if symbol else []
    if not candidates:
        strategy = config.get("strategy_config")
        if isinstance(strategy, dict):
            candidates = [strategy.get("symbol")]
    out: list[str] = []
    for candidate in candidates:
        symbol = _normalize_underlying(candidate)
        if symbol and symbol not in out:
            out.append(symbol)
    return out


def reconcile_positions(
    local_positions: list[dict[str, Any]] | None,
    broker_positions: list[dict[str, Any]] | None,
    *,
    broker_error: str | None = None,
    scope_symbols: list[str] | None = None,
) -> dict[str, Any]:
    """Compare Worker snapshots with a read-only broker position response."""
    local: list[dict[str, Any]] = []
    for row in (local_positions or []):
        if not isinstance(row, dict):
            continue
        symbols = row.get("required_symbols")
        if isinstance(symbols, list) and symbols:
            for symbol in symbols:
                value = str(symbol or "").strip().upper()
                if value:
                    local.append({**row, "symbol": value})
        else:
            local.append(row)
    if broker_error:
        return {"status": "unreadable", "reason": str(broker_error), "local_count": len(local), "broker_count": None, "items": []}
    if broker_positions is None:
        return {"status": "not_checked", "reason": "broker_read_not_requested", "local_count": len(local), "broker_count": None, "items": []}
    broker_all = [row for row in broker_positions if isinstance(row, dict)]
    scope = {_normalize_underlying(symbol) for symbol in (scope_symbols or []) if _normalize_underlying(symbol)}
    excluded: list[str] = []
    broker = []
    for row in broker_all:
        underlying = _position_underlying(row)
        if scope and underlying and underlying not in scope:
            excluded.append(_position_key(row) or "unknown")
            continue
        broker.append(row)
    if any(not _position_key(row) for row in local):
        return {
            "status": "ownership_unconfirmable",
            "reason": "local_contract_symbol_missing",
            "local_count": len(local),
            "broker_count": len(broker),
            "excluded_broker_count": len(excluded),
            "excluded_broker_symbols": sorted(set(excluded)),
            "scope_symbols": sorted(scope),
            "items": [],
        }
    local_map = {_position_key(row): row for row in local if _position_key(row)}
    broker_map = {_position_key(row): row for row in broker if _position_key(row)}
    if len(broker_map) != len(broker):
        return {
            "status": "unreadable",
            "reason": "broker_contract_symbol_missing",
            "local_count": len(local),
            "broker_count": len(broker),
            "excluded_broker_count": len(excluded),
            "excluded_broker_symbols": sorted(set(excluded)),
            "scope_symbols": sorted(scope),
            "items": [],
        }
    items: list[dict[str, Any]] = []
    keys = sorted(set(local_map) | set(broker_map))
    for key in keys:
        left = local_map.get(key)
        right = broker_map.get(key)
        local_qty = _position_quantity(left or {})
        broker_qty = _position_quantity(right or {})
        if left is None or right is None:
            kind = "contract_mismatch"
        elif abs(local_qty - broker_qty) > 1e-9:
            kind = "quantity_mismatch"
        else:
            kind = "confirmed"
        items.append({"symbol": key, "status": kind, "local_quantity": local_qty, "broker_quantity": broker_qty})
    if not items:
        overall = "confirmed"
    elif any(item["status"] == "contract_mismatch" for item in items):
        overall = "contract_mismatch"
    elif any(item["status"] == "quantity_mismatch" for item in items):
        overall = "quantity_mismatch"
    else:
        overall = "confirmed"
    return {
        "status": overall,
        "local_count": len(local),
        "broker_count": len(broker),
        "excluded_broker_count": len(excluded),
        "excluded_broker_symbols": sorted(set(excluded)),
        "scope_symbols": sorted(scope),
        "items": items,
    }


def _health(status: dict[str, Any], runtime: dict[str, Any], now: datetime) -> dict[str, Any]:
    heartbeat_stamp = _first_timestamp(runtime, ("last_loop_at", "updated_at", "heartbeat_at"))
    heartbeat_age = _age(heartbeat_stamp, now)
    heartbeat_limit = _safe_number(runtime.get("heartbeat_timeout_seconds"), DEFAULT_HEARTBEAT_SECONDS)
    process_alive = status.get("runtime", {}).get("process_alive") if isinstance(status.get("runtime"), dict) else None
    heartbeat_fresh = heartbeat_age is not None and -2 <= heartbeat_age <= heartbeat_limit

    market_stamp = _first_timestamp(runtime, ("market_data_updated_at", "last_quote_at", "quote_updated_at", "last_bar"))
    market_age = _age(market_stamp, now)
    market_limit = _safe_number(runtime.get("market_data_max_age_seconds"), DEFAULT_MARKET_DATA_SECONDS)
    market_explicit = str(runtime.get("market_data_status") or "").strip().lower()
    market_fresh = market_explicit not in {"stale", "expired", "abnormal", "error"} and (market_age is None or market_age <= market_limit)

    last_action = runtime.get("last_action") if isinstance(runtime.get("last_action"), dict) else {}
    flow_stamp = _first_timestamp(runtime, ("option_flow_updated_at", "option_flow_signal_filter_updated_at", "last_option_flow_at")) or _first_timestamp(last_action, ("option_flow_signal_filter_updated_at", "option_flow_updated_at"))
    flow_age = _age(flow_stamp, now)
    flow_limit = _safe_number(runtime.get("option_flow_max_age_seconds"), DEFAULT_OPTION_FLOW_SECONDS)
    flow_explicit = str(runtime.get("option_flow_status") or last_action.get("option_flow_status") or "").strip().lower()
    flow_fresh = flow_explicit not in {"stale", "expired", "abnormal", "error"} and (flow_age is None or flow_age <= flow_limit)
    manual_lock = bool(runtime.get("manual_review_locked") or runtime.get("manual_lock"))
    summary = runtime.get("intraday_safety_summary") if isinstance(runtime.get("intraday_safety_summary"), dict) else {}
    manual_lock = manual_lock or bool(summary.get("manual_review_locked"))
    broker_error = runtime.get("broker_last_error") or runtime.get("broker_connection_error")
    broker_status = str(runtime.get("broker_connection_status") or "").strip().lower()
    broker_healthy = broker_status not in {"error", "abnormal", "disconnected", "expired"} and not bool(broker_error)
    latest_order = _first_timestamp(runtime, ("latest_order_at", "last_order_at", "last_order_sync_at"))
    latest_position = _first_timestamp(runtime, ("latest_position_sync_at", "last_position_sync_at", "positions_updated_at"))
    return {
        "worker_status": str(runtime.get("status") or "").strip().lower() or None,
        "process_alive": process_alive,
        "heartbeat": {"observed_at": heartbeat_stamp, "age_seconds": heartbeat_age, "fresh": heartbeat_fresh, "timeout_seconds": heartbeat_limit},
        "market_data": {"observed_at": market_stamp, "age_seconds": market_age, "fresh": market_fresh, "max_age_seconds": market_limit, "status": market_explicit or None},
        "option_flow": {"observed_at": flow_stamp, "age_seconds": flow_age, "fresh": flow_fresh, "max_age_seconds": flow_limit, "status": flow_explicit or None},
        "broker": {"healthy": broker_healthy, "status": broker_status or None, "error": str(broker_error)[:240] if broker_error else None},
        "manual_lock": manual_lock,
        "latest_order_at": latest_order,
        "latest_position_sync_at": latest_position,
    }


def _state(status: dict[str, Any], health: dict[str, Any], control: dict[str, Any]) -> tuple[str, str]:
    if str(control.get("state") or "").lower() in {"rolled_back", "rollback_requested"}:
        return "rolled_back", "已请求或完成版本回滚"
    if control.get("release_missing_from_config"):
        return "paused", "当前配置缺少已审批的发布版本；需要重新审批发布"
    if health.get("worker_status") == "error":
        return "paused", "Worker 最近一次运行发生异常"
    if health.get("manual_lock"):
        return "paused", "人工复核锁定"
    runtime = status.get("runtime") if isinstance(status.get("runtime"), dict) else {}
    if not status.get("expected_release_id") and control.get("state") in {"approved", "pending_load"}:
        if control.get("state") == "pending_load":
            return "pending_load", "已提交发布版本，等待 Worker 加载确认"
        return "approved", "已批准发布，等待受控加载"
    if not status.get("expected_release_id") and control.get("validated_draft"):
        return "validated", "候选已通过对应草稿验证，等待人工批准"
    if not status.get("expected_release_id"):
        return "draft", "尚未形成可加载发布版本"
    if not runtime:
        if isinstance(control, dict) and control:
            return "pending_load", "已提交受控加载请求，等待 Worker 确认"
        return "approved", "已发布，尚未发现 Worker 运行记录"
    runtime_version_matches = bool(
        status.get("expected_release_id")
        and status.get("actual_release_id") == status.get("expected_release_id")
        and status.get("actual_config_hash") == status.get("expected_config_hash")
    )
    if runtime_version_matches and health.get("process_alive") is False:
        return "paused", "Worker 进程或心跳不可用"
    if runtime_version_matches and health.get("process_alive") is True and not health.get("heartbeat", {}).get("observed_at"):
        return "loaded", "Worker 已报告版本加载，等待首个有效心跳"
    if runtime_version_matches and not health.get("heartbeat", {}).get("fresh"):
        return "paused", "Worker 进程或心跳不可用"
    if not status.get("version_loaded"):
        if isinstance(control, dict) and control:
            return "pending_load", "等待 Worker 加载并确认发布版本"
        return "pending_load", "Worker 尚未加载当前发布版本"
    return "running", "版本已加载且心跳正常"


def _risk_reasons(status: dict[str, Any], health: dict[str, Any], reconciliation: dict[str, Any], runtime: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    if health.get("worker_status") == "error":
        reasons.append("worker_runtime_error")
    if status.get("expected_release_id") and (
        health.get("process_alive") is not True
        or not health.get("heartbeat", {}).get("fresh")
    ):
        reasons.append("worker_heartbeat_timeout")
    if status.get("expected_release_id") and not status.get("version_loaded"):
        reasons.append("config_version_mismatch")
    if reconciliation.get("status") in {"unreadable", "ownership_unconfirmable", "quantity_mismatch", "contract_mismatch"}:
        reasons.append(f"position_{reconciliation['status']}")
    if status.get("position_ownership") in {"foreign", "unverified"}:
        reasons.append("position_ownership_unconfirmable")
    if health.get("market_data", {}).get("status") in {"stale", "expired", "abnormal", "error"} or (health.get("market_data", {}).get("age_seconds") is not None and not health.get("market_data", {}).get("fresh")):
        reasons.append("market_data_stale")
    if health.get("option_flow", {}).get("status") in {"stale", "expired", "abnormal", "error"} or (health.get("option_flow", {}).get("age_seconds") is not None and not health.get("option_flow", {}).get("fresh")):
        reasons.append("option_flow_stale")
    if not health.get("broker", {}).get("healthy", True):
        reasons.append("broker_connection_abnormal")
    if health.get("manual_lock"):
        reasons.append("manual_review_locked")
    summary = runtime.get("intraday_safety_summary") if isinstance(runtime.get("intraday_safety_summary"), dict) else {}
    gate = summary.get("account_risk_gate") if isinstance(summary.get("account_risk_gate"), dict) else {}
    if gate.get("blocked"):
        reasons.extend(str(item) for item in gate.get("blocks") or ["daily_risk_limit"])
    for key in ("daily_trade_limit_reached", "daily_loss_limit_reached", "option_data_abnormal"):
        if runtime.get(key) is True or summary.get(key) is True:
            reasons.append(key)
    return list(dict.fromkeys(reasons))


def build_runtime_monitor_status(
    *,
    root: Path | None = None,
    instance: str = "0dte",
    owner_id: str | None = None,
    broker_positions: list[dict[str, Any]] | None = None,
    broker_error: str | None = None,
    broker_read_requested: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    base, owner, directory = _scope(root, instance, owner_id)
    inst = normalize_instance(instance)
    current = deployment_control_status(root=base, instance=inst, owner_id=owner)
    runtime = _runtime_status_row(current)
    runtime_path = Path(str(runtime.get("path") or "")) if runtime.get("path") else None
    runtime_raw = _read_json(runtime_path, {}) if runtime_path else {}
    runtime_raw = runtime_raw if isinstance(runtime_raw, dict) else {}
    current.update({"runtime": {**runtime, "raw": None}})
    stamp = now or datetime.now(timezone.utc)
    health = _health(current, runtime_raw, stamp)
    local_positions = current.get("positions") if isinstance(current.get("positions"), list) else []
    live_config = _read_json(directory / "live_worker_config.json", {})
    position_scope = _configured_position_scope(live_config if isinstance(live_config, dict) else {})
    reconciliation = reconcile_positions(
        local_positions,
        broker_positions if broker_read_requested else None,
        broker_error=broker_error,
        scope_symbols=position_scope,
    )
    if not broker_read_requested and local_positions:
        reconciliation["status"] = "not_checked"
    if broker_read_requested:
        reconciliation["checked_at"] = stamp.isoformat().replace("+00:00", "Z")
    else:
        previous = _read_json(monitor_path(base, inst, owner), {})
        previous_reconciliation = previous.get("position_reconciliation") if isinstance(previous, dict) else None
        if isinstance(previous_reconciliation, dict) and previous_reconciliation.get("status") not in {None, "not_checked"}:
            reconciliation = dict(previous_reconciliation)
    control = current.get("request") if isinstance(current.get("request"), dict) else {}
    approved_draft_path = _data_dir(base, inst, owner) / "agent_strategy_lab_approved_draft.json"
    approved_draft = _read_json(approved_draft_path, {})
    rollback = _read_json(_data_dir(base, inst, owner) / "agent_strategy_lab_rollback.json", {})
    rollback_at = _parse_time(rollback.get("rolled_back_at")) if isinstance(rollback, dict) else None
    approved_at = _parse_time(approved_draft.get("approved_at")) if isinstance(approved_draft, dict) else None
    rollback_supersedes_draft = bool(rollback_at and (approved_at is None or rollback_at >= approved_at))
    if not current.get("expected_release_id") and isinstance(approved_draft, dict):
        release = approved_draft.get("strategy_release") if isinstance(approved_draft.get("strategy_release"), dict) else {}
        approval_id = str(release.get("release_id") or approved_draft.get("approval_id") or "").strip()
        if approval_id and not rollback_supersedes_draft:
            control = {**control, "release_missing_from_config": True}
    if not current.get("expected_release_id"):
        draft = _read_json(base / "data" / "owners" / owner / "strategy_plans" / inst / "draft.json", {})
        submission = draft.get("submission") if isinstance(draft, dict) and isinstance(draft.get("submission"), dict) else {}
        run_id = str(submission.get("run_id") or "").strip()
        candidate_id = str(submission.get("candidate_id") or "").strip()
        if run_id and candidate_id:
            run_path = base / "data" / "owners" / owner / "agent_strategy_lab" / "plan_runs" / f"{run_id}.json"
            run = _read_json(run_path, {})
            candidates = run.get("candidates") if isinstance(run, dict) else []
            candidate = next((item for item in candidates if isinstance(item, dict) and item.get("candidate_id") == candidate_id), {}) if isinstance(candidates, list) else {}
            origin = candidate.get("plan_origin") if isinstance(candidate, dict) and isinstance(candidate.get("plan_origin"), dict) else {}
            validated = (
                str(run.get("owner_id") or "") == owner
                and str(run.get("instance") or "") == inst
                and bool((candidate.get("validation") or {}).get("passed"))
                and str(candidate.get("plan_validated_hash") or "") == str(origin.get("target_hash") or "")
                and str(origin.get("target_hash") or "") == str(draft.get("target_hash") or "")
            )
            if validated:
                control = {**control, "validated_draft": True}
    rollback_runtime_stamp = _parse_time(_first_timestamp(runtime_raw, ("last_loop_at", "updated_at", "heartbeat_at")))
    rollback_worker_confirmed = bool(
        rollback_supersedes_draft
        and rollback_at
        and rollback_runtime_stamp
        and rollback_runtime_stamp >= rollback_at
        and health.get("process_alive") is True
        and health.get("heartbeat", {}).get("fresh")
        and (not current.get("expected_release_id") or current.get("version_loaded"))
    )
    if rollback_supersedes_draft:
        control = {
            **control,
            "state": "rolled_back",
            "rollback_pending_confirmation": not rollback_worker_confirmed,
        }
    state, state_reason = _state(current, health, control)
    reasons = _risk_reasons(current, health, reconciliation, runtime_raw)
    if control.get("release_missing_from_config"):
        reasons.append("published_release_missing_from_config")
    if rollback_supersedes_draft and not rollback_worker_confirmed:
        reasons.append("rollback_pending_worker_confirmation")
    risk = _read_risk_control(base, inst, owner)
    if bool(risk.get("hard_block")):
        reasons.append(str(risk.get("hard_reason") or "manual_kill_switch"))
    if bool(risk.get("entry_block")) and str(risk.get("entry_reason") or ""):
        reasons.append(str(risk["entry_reason"]))
    reasons = list(dict.fromkeys(reasons))
    paper_test = _paper_test_decision(live_config if isinstance(live_config, dict) else {}, risk, reasons)
    effective_reasons = paper_test["blocked_reasons"]
    return {
        "ok": True,
        "schema": SCHEMA_VERSION,
        "generated_at": stamp.isoformat().replace("+00:00", "Z"),
        "owner_id": owner,
        "instance": inst,
        "state": state,
        "state_reason": state_reason,
        "identity": {
            "release_id": current.get("expected_release_id"),
            "config_hash": current.get("expected_config_hash"),
            "worker_id": runtime.get("instance_id"),
            "account_id": runtime_raw.get("account_id"),
            "broker_provider": runtime_raw.get("broker_provider"),
            "last_heartbeat": health["heartbeat"].get("observed_at"),
            "loaded_at": runtime_raw.get("strategy_release_loaded_at") or runtime_raw.get("updated_at"),
            "operator": runtime_raw.get("strategy_release_loaded_by") or runtime_raw.get("operator"),
        },
        "deployment": {key: current.get(key) for key in ("state", "version_loaded", "expected_release_id", "expected_config_hash", "actual_release_id", "actual_config_hash", "position_ownership", "switch_allowed", "request")},
        "health": health,
        "position_reconciliation": reconciliation,
        "risk": {
            "open_entries_allowed": not effective_reasons,
            "exit_management_allowed": True,
            "reasons": effective_reasons,
            "all_reasons": reasons,
            "override": {**risk, "paper_test": paper_test} if risk else {"paper_test": paper_test},
        },
        "audit": {"monitor_path": str(monitor_path(base, inst, owner)), "risk_control_path": str(risk_control_path(base, inst, owner))},
    }


def refresh_runtime_monitor(**kwargs: Any) -> dict[str, Any]:
    status = build_runtime_monitor_status(**kwargs)
    path = monitor_path(kwargs.get("root"), kwargs.get("instance", "0dte"), kwargs.get("owner_id"))
    previous = _read_json(path, {})
    previous_state = previous.get("state") if isinstance(previous, dict) else None
    if previous_state != status.get("state"):
        append_event("runtime_state_changed", {"from": previous_state, "to": status.get("state"), "reason": status.get("state_reason"), "identity": status.get("identity")}, owner_id=status["owner_id"], account_id=status["identity"].get("account_id"))
    _write_json_atomic(path, status)
    return status


def _monitor_age_seconds(row: dict[str, Any]) -> float | None:
    return _age(row.get("generated_at"), datetime.now(timezone.utc))


def refresh_all_runtime_monitors(*, root: Path | None = None) -> dict[str, int]:
    """Refresh configured owner/instance monitors without broker I/O."""
    base = (root or default_root()).resolve()
    owners_root = base / "data" / "owners"
    refreshed = 0
    failed = 0
    if not owners_root.is_dir():
        return {"refreshed": refreshed, "failed": failed}
    for owner_dir in owners_root.iterdir():
        if not owner_dir.is_dir():
            continue
        owner = _normalize_owner_id(owner_dir.name)
        if not owner or owner != owner_dir.name:
            continue
        for instance in ("0dte", "1dte"):
            config = owner_dir / f"qqq_{instance}" / "live_worker_config.json"
            if not config.is_file():
                continue
            try:
                refresh_runtime_monitor(root=base, instance=instance, owner_id=owner)
                refreshed += 1
            except Exception:
                failed += 1
    return {"refreshed": refreshed, "failed": failed}


def entry_risk_check(*, owner_id: str | None, instance: str = "0dte", root: Path | None = None) -> dict[str, Any]:
    """Read the last monitor result. Missing monitor evidence remains fail-open.

    Workers started before monitoring was enabled must keep their existing
    behavior. Once the monitor has written evidence, its entry decision is
    enforced at the order boundary.
    """
    try:
        path = monitor_path(root, instance, owner_id)
    except ValueError:
        return {"open_entries_allowed": True, "reasons": [], "monitor_present": False}
    row = _read_json(path, {})
    base, owner, directory = _scope(root, instance, owner_id)
    control = _read_risk_control(base, normalize_instance(instance), owner)
    config = _read_json(directory / "live_worker_config.json", {})
    config = config if isinstance(config, dict) else {}
    if not isinstance(row, dict) or not row:
        reasons: list[str] = []
        if path.exists():
            reasons.append("runtime_monitor_unreadable")
        release = config.get("strategy_release") if isinstance(config, dict) and isinstance(config.get("strategy_release"), dict) else {}
        if str(release.get("release_id") or release.get("approval_id") or "").strip():
            reasons.append("runtime_monitor_unavailable")
        if control.get("hard_block"):
            reasons.append(str(control.get("hard_reason") or "manual_kill_switch"))
        if control.get("entry_block"):
            reasons.append(str(control.get("entry_reason") or "manual_entry_lock"))
        reasons = list(dict.fromkeys(reasons))
        paper_test = _paper_test_decision(config, control, reasons)
        return {
            "open_entries_allowed": not paper_test["blocked_reasons"],
            "reasons": paper_test["blocked_reasons"],
            "all_reasons": reasons,
            "paper_test": paper_test,
            "monitor_present": bool(reasons),
            "state": None,
        }
    risk = row.get("risk") if isinstance(row.get("risk"), dict) else {}
    reasons = [str(x) for x in (risk.get("all_reasons") or risk.get("reasons") or [])]
    observed_age = _monitor_age_seconds(row)
    if observed_age is None or observed_age > MONITOR_EVIDENCE_MAX_AGE_SECONDS or observed_age < -2:
        reasons.append("runtime_monitor_stale")
    if control.get("hard_block"):
        reasons.append(str(control.get("hard_reason") or "manual_kill_switch"))
    if control.get("entry_block"):
        reasons.append(str(control.get("entry_reason") or "manual_entry_lock"))
    reasons = list(dict.fromkeys(reasons))
    paper_test = _paper_test_decision(config, control, reasons)
    return {
        "open_entries_allowed": not paper_test["blocked_reasons"],
        "exit_management_allowed": True,
        "reasons": paper_test["blocked_reasons"],
        "all_reasons": reasons,
        "paper_test": paper_test,
        "monitor_present": True,
        "state": row.get("state"),
    }


def set_entry_risk_control(*, owner_id: str, instance: str = "0dte", action: str, reason: str | None = None, confirmation: str | None = None, root: Path | None = None, operator: str | None = None) -> dict[str, Any]:
    base, owner, directory = _scope(root, instance, owner_id)
    action_name = str(action or "").strip().lower()
    if action_name not in {"lock_entries", "unlock_entries", "kill_switch", "clear_kill_switch", *PAPER_TEST_OVERRIDE_ACTIONS, "declare_paper_account", "undeclare_paper_account"}:
        raise ValueError("unsupported_runtime_risk_action")
    previous = _read_risk_control(base, normalize_instance(instance), owner)
    value = dict(previous)
    value.update({"schema": "runtime_risk_control.v1", "updated_at": _now(), "operator": _normalize_owner_id(operator) or owner})
    config = _read_json(directory / "live_worker_config.json", {})
    config = config if isinstance(config, dict) else {}
    if action_name == "declare_paper_account":
        if str(confirmation or "").strip() != "PAPER_ACCOUNT":
            raise ValueError("paper_account_confirmation_required")
        config = {**config, "paper_account": True, "paper_account_declared_at": _now(), "paper_account_declared_by": _normalize_owner_id(operator) or owner}
        _write_json_atomic(directory / "live_worker_config.json", config)
        value.update({"paper_account_declared": True})
    elif action_name == "undeclare_paper_account":
        if str(confirmation or "").strip() != "REMOVE_PAPER_ACCOUNT":
            raise ValueError("paper_account_removal_confirmation_required")
        value.update({"paper_test_entry_override": False, "paper_test_reason": None, "paper_account_declared": False})
        config = {key: item for key, item in config.items() if key not in {"paper_account", "paper_account_declared_at", "paper_account_declared_by"}}
        _write_json_atomic(directory / "live_worker_config.json", config)
    elif action_name == "enable_paper_test_entries":
        if not _paper_account_declared(config):
            raise ValueError("paper_test_requires_explicit_paper_account")
        value.update({"paper_test_entry_override": True, "paper_test_reason": str(reason or "paper_account_validation_bypass")[:240]})
    elif action_name == "disable_paper_test_entries":
        value.update({"paper_test_entry_override": False, "paper_test_reason": None})
    elif action_name == "lock_entries":
        value.update({"entry_block": True, "entry_reason": str(reason or "manual_entry_lock")[:240]})
    elif action_name == "unlock_entries":
        value.update({"entry_block": False, "entry_reason": None})
    elif action_name == "kill_switch":
        value.update({"hard_block": True, "hard_reason": str(reason or "manual_kill_switch")[:240]})
    else:
        value.update({"hard_block": False, "hard_reason": None})
    _write_risk_control(base, normalize_instance(instance), owner, value)
    config = _read_json(directory / "live_worker_config.json", {})
    account_id = str(config.get("account_id") or "").strip() or None if isinstance(config, dict) else None
    append_event("runtime_risk_control_changed", {"action": action_name, "reason": reason, "instance": normalize_instance(instance), "entry_block": value.get("entry_block", False), "hard_block": value.get("hard_block", False), "paper_test_entry_override": value.get("paper_test_entry_override", False), "paper_account_declared": _paper_account_declared(config)}, owner_id=owner, account_id=account_id)
    return {"ok": True, "action": action_name, "control": value}


def record_risk_block(*, owner_id: str | None, instance: str, reason: str, symbol: str | None = None) -> None:
    if not owner_id:
        return
    append_event("runtime_risk_blocked", {"instance": normalize_instance(instance), "reason": reason, "symbol": symbol}, owner_id=owner_id)
