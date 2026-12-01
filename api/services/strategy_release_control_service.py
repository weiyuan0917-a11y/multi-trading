"""Controlled strategy release switching and position ownership evidence.

The strategy lab publishes a config file, while the worker owns the actual
runtime.  This module keeps the hand-off explicit: a switch request is written
only after the current worker/runtime and any saved position snapshots have
been checked.  The worker consumes the request on its next config reload or
restart and records the applied state in the same file.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from api.services.agent_strategy_lab_service import (
    _data_dir,
    _normalize_owner_id,
    _read_json,
    _strategy_config_fingerprint,
    _write_json_atomic,
    default_root,
    normalize_instance,
)
from api.services.strategy_version_service import (
    StrategyVersionError,
    append_deployment_request,
    append_deployment_request_event,
    append_operation_journal_event,
    append_runtime_activation,
    append_worker_session,
    load_strategy_workspace_records,
)
from api.services.strategy_workspace_repository import mapping_id


CONTROL_FILE_NAME = "strategy_release_control.json"
FRESHNESS_SECONDS = 180.0


class ReleaseControlError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def control_path(root: Path, instance: str, owner_id: str | None) -> Path:
    return _data_dir(root, normalize_instance(instance), _normalize_owner_id(owner_id) or None) / CONTROL_FILE_NAME


def _control_paths(root: Path, instance: str, owner_id: str | None) -> list[Path]:
    """Return the durable request path and any active Worker mirror paths.

    The API owns the release directory while a registered Worker gets an
    instance-scoped environment path. Keeping the request in both locations
    lets a running Worker consume it without weakening the owner boundary, and
    lets the API observe the Worker-written ``applied`` state afterwards.
    """
    base = control_path(root, instance, owner_id)
    paths = [base]
    owner = _normalize_owner_id(owner_id)
    if owner:
        registry_dir = root / "data" / "owners" / owner / "worker_instances"
        if registry_dir.is_dir():
            for manifest_path in registry_dir.glob("*/instance.json"):
                manifest = _read_json(manifest_path, {})
                if not isinstance(manifest, dict):
                    continue
                if str(manifest.get("worker_type") or "") != f"qqq_{normalize_instance(instance)}":
                    continue
                paths.append(manifest_path.parent / CONTROL_FILE_NAME)
    return list(dict.fromkeys(paths))


def _read_control(root: Path, instance: str, owner_id: str | None) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for path in _control_paths(root, instance, owner_id):
        row = _read_json(path, {})
        if isinstance(row, dict) and row:
            row = {**row, "control_path": str(path)}
            rows.append(row)
    rows.sort(key=lambda row: str(row.get("applied_at") or row.get("requested_at") or ""), reverse=True)
    return rows[0] if rows else {}


def _write_control(root: Path, instance: str, owner_id: str, payload: dict[str, Any]) -> None:
    for path in _control_paths(root, instance, owner_id):
        _write_json_atomic(path, payload)


def _switch_operation_journal(*, root: Path, owner_id: str, instance: str,
                              operation_id: str, status: str, stage: str,
                              details: dict[str, Any], error: str | None = None) -> None:
    try:
        append_operation_journal_event(
            owner_id=owner_id,
            instance=instance,
            operation_id=operation_id,
            operation="deployment_switch",
            status=status,
            stage=stage,
            details=details,
            error=error,
            idempotency_key=f"deployment_switch:{operation_id}:{stage}:{status}",
            root=root,
        )
    except StrategyVersionError as exc:
        raise ReleaseControlError(f"strategy_operation_journal_conflict:{exc}", 409) from exc


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_time(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _age_seconds(value: Any) -> float | None:
    stamp = _parse_time(value)
    return round((datetime.now(timezone.utc) - stamp).total_seconds(), 1) if stamp else None


def _release(raw: dict[str, Any]) -> dict[str, Any]:
    value = raw.get("strategy_release") if isinstance(raw.get("strategy_release"), dict) else {}
    return dict(value)


def _canonical_release(root: Path, owner: str | None, instance: str, legacy_release_id: str) -> dict[str, Any]:
    if not owner or not legacy_release_id:
        return {}
    try:
        records = load_strategy_workspace_records(owner_id=owner, instance=instance, root=root)
    except StrategyVersionError:
        return {}
    rows = records.get("releases") if isinstance(records.get("releases"), list) else []
    return next((row for row in rows if str(row.get("legacy_release_id") or row.get("release_id") or "") == legacy_release_id), {})


def _context(raw: dict[str, Any]) -> dict[str, str | None]:
    return {
        "owner_id": _normalize_owner_id(raw.get("owner_id")) or None,
        "account_id": str(raw.get("account_id") or "").strip() or None,
        "broker_provider": str(raw.get("broker_provider") or "").strip().lower() or None,
    }


def _matches_context(row: dict[str, Any], expected: dict[str, str | None]) -> bool:
    for key in ("owner_id", "account_id", "broker_provider"):
        actual = str(row.get(key) or "").strip().lower() if key != "account_id" else str(row.get(key) or "").strip()
        wanted = str(expected.get(key) or "").strip().lower() if key != "account_id" else str(expected.get(key) or "").strip()
        if wanted and actual and wanted != actual:
            return False
    return True


def _runtime_candidates(root: Path, instance: str, owner_id: str | None, config: dict[str, Any]) -> list[dict[str, Any]]:
    owner = _normalize_owner_id(owner_id)
    expected = _context({**config, "owner_id": owner})
    rows: list[dict[str, Any]] = []
    registry_dir = root / "data" / "owners" / owner / "worker_instances" if owner else root / "data" / "owners"
    if registry_dir.is_dir():
        for manifest_path in sorted(registry_dir.glob("*/instance.json")):
            manifest = _read_json(manifest_path, {})
            if not isinstance(manifest, dict) or str(manifest.get("worker_type") or "") != f"qqq_{instance}":
                continue
            if owner and _normalize_owner_id(manifest.get("owner_id")) != owner:
                continue
            runtime_path = manifest_path.parent / "runtime.json"
            runtime = _read_json(runtime_path, {})
            if not isinstance(runtime, dict):
                runtime = {}
            if not _matches_context({**manifest, **runtime}, expected):
                continue
            pid = manifest.get("pid")
            alive = False
            try:
                if pid:
                    from runtime_process_utils import is_pid_alive

                    alive = bool(is_pid_alive(int(pid)))
            except (TypeError, ValueError, OSError):
                alive = False
            observed_at = runtime.get("last_loop_at") or runtime.get("updated_at") or manifest.get("updated_at")
            age = _age_seconds(observed_at)
            rows.append({
                "manifest": manifest,
                "runtime": runtime,
                "runtime_path": str(runtime_path),
                "instance_id": manifest.get("instance_id"),
                "process_alive": alive,
                "heartbeat_age_seconds": age,
                "heartbeat_fresh": age is not None and -2 <= age <= FRESHNESS_SECONDS,
            })
    legacy_path = root / f".qqq_{instance}_live_worker.runtime.json"
    legacy = _read_json(legacy_path, {})
    if isinstance(legacy, dict) and legacy and _matches_context(legacy, expected):
        rows.append({
            "manifest": {},
            "runtime": legacy,
            "runtime_path": str(legacy_path),
            "instance_id": "legacy",
            "process_alive": bool(legacy.get("worker_running")),
            "heartbeat_age_seconds": _age_seconds(legacy.get("last_loop_at") or legacy.get("updated_at")),
            "heartbeat_fresh": True if legacy.get("worker_running") else False,
        })
    rows.sort(key=lambda row: str(row.get("runtime", {}).get("last_loop_at") or row.get("manifest", {}).get("updated_at") or ""), reverse=True)
    return rows


def _position_evidence(root: Path, runtime_row: dict[str, Any], expected: dict[str, str | None]) -> list[dict[str, Any]]:
    runtime = runtime_row.get("runtime") if isinstance(runtime_row.get("runtime"), dict) else {}
    paths: list[str] = []
    direct = runtime.get("open_state_snapshot_path")
    if direct:
        paths.append(str(direct))
    snapshots = runtime.get("open_state_snapshots") if isinstance(runtime.get("open_state_snapshots"), dict) else {}
    paths.extend(str(item.get("path") or "") for item in snapshots.values() if isinstance(item, dict))
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for row in runtime.get("native_credit_spread_positions") or []:
        if isinstance(row, dict) and _matches_context(row.get("owner") or {}, expected):
            result.append(row)
    for raw_path in paths:
        if not raw_path or raw_path in seen:
            continue
        seen.add(raw_path)
        path = Path(raw_path)
        try:
            path = path.resolve()
            if not path.is_relative_to(root.resolve()):
                continue
        except (OSError, RuntimeError):
            continue
        snapshot = _read_json(path, {})
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get("open_position"), dict):
            continue
        owner = {
            **_context(snapshot),
            "instance_id": str(snapshot.get("worker_instance_id") or snapshot.get("instance") or runtime_row.get("instance_id") or "").strip() or None,
        }
        ownership = "owned"
        if not _matches_context(snapshot, expected):
            ownership = "foreign"
        elif not all(str(owner.get(key) or "").strip() for key in ("owner_id", "account_id", "broker_provider")):
            ownership = "unverified"
        position = snapshot.get("open_position")
        required_symbols = snapshot.get("required_symbols")
        if not isinstance(required_symbols, list):
            required_symbols = position.get("required_symbols") if isinstance(position.get("required_symbols"), list) else []
        required_symbols = [str(item or "").strip().upper() for item in required_symbols if str(item or "").strip()]
        result.append({
            "path": str(path),
            "symbol": snapshot.get("symbol"),
            "session_date": snapshot.get("session_date"),
            "saved_at": snapshot.get("saved_at"),
            "ownership": ownership,
            "owner": owner,
            "release_id": position.get("entry_strategy_release_id") or snapshot.get("strategy_release_release_id"),
            "config_hash": position.get("entry_strategy_config_hash") or snapshot.get("strategy_release_config_hash"),
            "side": position.get("side"),
            "contracts": position.get("contracts"),
            "required_symbols": required_symbols,
        })
    return result


def deployment_control_status(*, root: Path | None = None, instance: str = "0dte", owner_id: str | None = None) -> dict[str, Any]:
    base = (root or default_root()).resolve()
    inst = normalize_instance(instance)
    owner = _normalize_owner_id(owner_id)
    cfg = _read_json(_data_dir(base, inst, owner or None) / "live_worker_config.json", {})
    if not isinstance(cfg, dict):
        cfg = {}
    release = _release(cfg)
    expected_id = str(release.get("release_id") or release.get("approval_id") or "").strip()
    expected_hash = str(release.get("config_hash") or _strategy_config_fingerprint(cfg.get("strategy_config") if isinstance(cfg.get("strategy_config"), dict) else {})).strip()
    rows = _runtime_candidates(base, inst, owner, cfg)
    current = next((row for row in rows if row.get("process_alive") and row.get("heartbeat_fresh")), rows[0] if rows else None)
    runtime = current.get("runtime") if current else {}
    actual_id = str(runtime.get("strategy_release_release_id") or runtime.get("strategy_release_approval_id") or "").strip()
    actual_hash = str(runtime.get("strategy_release_config_hash") or "").strip()
    positions = _position_evidence(base, current, _context({**cfg, "owner_id": owner})) if current else []
    ownership_states = {str(row.get("ownership") or "unverified") for row in positions}
    if not positions:
        ownership = "none"
    elif "foreign" in ownership_states:
        ownership = "foreign"
    elif "unverified" in ownership_states:
        ownership = "unverified"
    else:
        ownership = "owned"
    control = _read_control(base, inst, owner or None)
    control_request_id = str(control.get("request_id") or "").strip()
    control_state = str(control.get("state") or "").strip().lower()
    if control_request_id and control_state in {"applying", "rejected", "cancelled"} and owner:
        mapped_status = "accepted" if control_state == "applying" else control_state
        try:
            append_deployment_request_event(
                owner_id=owner, instance=inst, request_id=control_request_id,
                status=mapped_status, observed_at=control.get("applied_at") or control.get("updated_at") or control.get("requested_at"),
                source_ref=f"worker-control:{control_state}", reason=control.get("rejection_reason"),
                idempotency_key=f"deployment_request:{control_request_id}:{mapped_status}:{control.get('applied_at') or control.get('updated_at') or 'state'}",
                root=base,
            )
        except StrategyVersionError as exc:
            if "deployment_request_not_found" not in str(exc):
                raise ReleaseControlError(f"strategy_deployment_status_conflict:{exc}", 409) from exc
    runtime_live = bool(current and current.get("process_alive") and current.get("heartbeat_fresh"))
    loaded = bool(runtime_live and actual_id and expected_id and actual_id == expected_id and actual_hash == expected_hash)
    canonical_release = _canonical_release(base, owner, inst, expected_id)
    runtime_activation = None
    worker_session = None
    session_id = None
    if current and owner:
        context = _context({**cfg, "owner_id": owner})
        manifest = current.get("manifest") if isinstance(current.get("manifest"), dict) else {}
        process_marker = runtime.get("started_at") or runtime.get("worker_started_at") or manifest.get("started_at") or manifest.get("pid")
        session_id = mapping_id(
            "session", owner, inst, current.get("instance_id") if current else None,
            context.get("account_id"), context.get("broker_provider"), process_marker,
        )
        context = _context({**cfg, "owner_id": owner})
        try:
            worker_session = append_worker_session(
                owner_id=owner,
                instance=inst,
                session_id=session_id,
                account_id=context.get("account_id"),
                broker_provider=context.get("broker_provider"),
                worker_target_id=current.get("instance_id") if current else None,
                started_at=runtime.get("started_at") or runtime.get("worker_started_at") or manifest.get("started_at"),
                state="active" if current.get("process_alive") and current.get("heartbeat_fresh") else "stale",
                idempotency_key=f"worker_session:{session_id}",
                root=base,
            )
        except StrategyVersionError as exc:
            raise ReleaseControlError(f"strategy_worker_session_conflict:{exc}", 409) from exc
    if loaded and canonical_release.get("version_id") and owner:
        loaded_at = runtime.get("strategy_release_loaded_at")
        activation_key = f"activation:{session_id}:{expected_id}:{actual_hash}:{loaded_at or 'confirmed'}"
        try:
            runtime_activation = append_runtime_activation(
                owner_id=owner,
                instance=inst,
                version_id=str(canonical_release.get("version_id")),
                release_id=str(canonical_release.get("release_id") or expected_id),
                legacy_release_id=expected_id,
                session_id=session_id,
                worker_target_id=current.get("instance_id") if current else None,
                actual_config_hash=actual_hash,
                loaded_at=str(loaded_at or "") or None,
                heartbeat_at=runtime.get("last_loop_at") or runtime.get("updated_at"),
                state="loaded",
                idempotency_key=activation_key,
                root=base,
                request_id=str(control.get("request_id") or "") or None,
            )
        except StrategyVersionError as exc:
            raise ReleaseControlError(f"strategy_runtime_activation_conflict:{exc}", 409) from exc
        request_id = str(control.get("request_id") or "").strip()
        if request_id and str(control.get("state") or "").lower() in {"requested", "applying", "applied"}:
            try:
                append_deployment_request_event(
                    owner_id=owner, instance=inst, request_id=request_id,
                    status="applied", observed_at=loaded_at or runtime.get("last_loop_at") or runtime.get("updated_at"),
                    source_ref=f"worker:{current.get('instance_id') if current else 'unknown'}:runtime",
                    reason=None,
                    idempotency_key=f"deployment_request:{request_id}:applied:{loaded_at or actual_hash}",
                    root=base,
                )
            except StrategyVersionError as exc:
                raise ReleaseControlError(f"strategy_deployment_status_conflict:{exc}", 409) from exc
    if control_request_id and owner:
        try:
            records = load_strategy_workspace_records(owner_id=owner, instance=inst, root=base)
            materialized = next((row for row in records.get("deployment_requests", [])
                                 if str(row.get("request_id") or "") == control_request_id), None)
            if materialized:
                control = {**control, "status": materialized.get("status"),
                           "status_reason": materialized.get("status_reason"),
                           "status_changed_at": materialized.get("status_changed_at"),
                           "status_history_count": materialized.get("status_history_count")}
        except StrategyVersionError as exc:
            raise ReleaseControlError(f"strategy_deployment_status_read_conflict:{exc}", 409) from exc
    if not expected_id:
        state = "not_published"
    elif loaded:
        state = "loaded"
    elif current and current.get("process_alive"):
        state = "runtime_version_mismatch"
    else:
        state = "pending_worker_runtime"
    # `switch_allowed` describes whether the control request may be created.
    # The worker will apply it only after it reaches a safe reload point.
    switch_allowed = bool(expected_id) and ownership not in {"foreign", "unverified"}
    restore_state = "none" if ownership == "none" else "ready" if ownership == "owned" else "blocked"
    return {
        "state": state,
        "expected_release_id": expected_id or None,
        "expected_config_hash": expected_hash or None,
        "actual_release_id": actual_id or None,
        "actual_config_hash": actual_hash or None,
        "strategy_version_id": canonical_release.get("version_id") or None,
        "canonical_release_id": canonical_release.get("release_id") or None,
        "runtime_activation_id": runtime_activation.get("activation_id") if runtime_activation else None,
        "worker_session_id": worker_session.get("session_id") if worker_session else None,
        "version_loaded": loaded,
        "switch_allowed": switch_allowed,
        "switch_reason": "已有持仓归属已确认" if ownership == "owned" else "无待恢复持仓" if ownership == "none" else "已有持仓归属无法确认，禁止切换",
        "position_ownership": ownership,
        "positions": positions,
        "restore": {"state": restore_state, "positions": positions},
        "request": control or None,
        "runtime": {"instance_id": current.get("instance_id"), "path": current.get("runtime_path"), "process_alive": current.get("process_alive"), "heartbeat_age_seconds": current.get("heartbeat_age_seconds")} if current else None,
    }


def request_controlled_switch(*, root: Path | None = None, instance: str = "0dte", owner_id: str | None = None, requested_by: str | None = None, position_policy: str = "preserve_owned_positions") -> dict[str, Any]:
    base = (root or default_root()).resolve()
    inst = normalize_instance(instance)
    owner = _normalize_owner_id(owner_id)
    if not owner:
        raise ReleaseControlError("owner_required", 401)
    if position_policy not in {"preserve_owned_positions", "flatten_before_switch"}:
        raise ReleaseControlError("unsupported_position_policy")
    status = deployment_control_status(root=base, instance=inst, owner_id=owner)
    if not status.get("expected_release_id"):
        raise ReleaseControlError("strategy_release_not_published")
    if status.get("version_loaded"):
        raise ReleaseControlError("strategy_release_already_loaded", 409)
    if status.get("position_ownership") in {"foreign", "unverified"}:
        raise ReleaseControlError("position_ownership_unverified", 409)
    if status.get("positions") and position_policy != "preserve_owned_positions":
        raise ReleaseControlError("open_positions_require_explicit_preservation", 409)
    now = _now()
    request = {
        "schema": "strategy_release_control.v1",
        "request_id": f"aslc_{uuid4().hex[:16]}",
        "state": "requested",
        "instance": inst,
        "owner_id": owner,
        "requested_by": _normalize_owner_id(requested_by) or owner,
        "requested_at": now,
        "position_policy": position_policy,
        "expected_release_id": status.get("expected_release_id"),
        "expected_config_hash": status.get("expected_config_hash"),
        "previous_release_id": status.get("actual_release_id"),
        "positions": status.get("positions") or [],
    }
    journal_details = {
        "request_id": request["request_id"],
        "instance": inst,
        "owner_id": owner,
        "expected_release_id": request.get("expected_release_id"),
        "expected_config_hash": request.get("expected_config_hash"),
        "previous_release_id": request.get("previous_release_id"),
        "position_policy": position_policy,
        "control_paths": [str(path) for path in _control_paths(base, inst, owner)],
        "strategy_version_id": str(status.get("strategy_version_id") or "") or None,
        "canonical_release_id": str(status.get("canonical_release_id") or status.get("expected_release_id") or "") or None,
    }
    _switch_operation_journal(
        root=base, owner_id=owner, instance=inst, operation_id=str(request["request_id"]),
        status="applying", stage="started", details=journal_details,
    )
    _write_control(base, inst, owner, request)
    _switch_operation_journal(
        root=base, owner_id=owner, instance=inst, operation_id=str(request["request_id"]),
        status="stage_completed", stage="control_file_requested", details=journal_details,
    )
    version_id = str(status.get("strategy_version_id") or "")
    if version_id:
        try:
            deployment_request = append_deployment_request(
                owner_id=owner,
                instance=inst,
                version_id=version_id,
                release_id=str(status.get("canonical_release_id") or status.get("expected_release_id") or ""),
                request_id=str(request["request_id"]),
                operation="switch",
                requested_at=now,
                requested_by=request.get("requested_by"),
                expected_config_hash=status.get("expected_config_hash"),
                previous_release_id=status.get("actual_release_id"),
                worker_target_id=(status.get("runtime") or {}).get("instance_id") if isinstance(status.get("runtime"), dict) else None,
                position_policy=position_policy,
                idempotency_key=f"deployment_request:{request['request_id']}",
                root=base,
            )
            request["deployment_request_id"] = deployment_request.get("request_id")
            request["strategy_version_id"] = version_id
            request["status"] = deployment_request.get("status") or "requested"
            request["status_changed_at"] = deployment_request.get("status_changed_at") or now
            _switch_operation_journal(
                root=base, owner_id=owner, instance=inst, operation_id=str(request["request_id"]),
                status="stage_completed", stage="canonical_request", details={**journal_details, "deployment_request_id": deployment_request.get("request_id")},
            )
            _write_control(base, inst, owner, request)
            _switch_operation_journal(
                root=base, owner_id=owner, instance=inst, operation_id=str(request["request_id"]),
                status="committed", stage="control_file_synced", details={**journal_details, "deployment_request_id": deployment_request.get("request_id")},
            )
        except StrategyVersionError as exc:
            raise ReleaseControlError(f"strategy_deployment_request_conflict:{exc}", 409) from exc
    else:
        _switch_operation_journal(
            root=base, owner_id=owner, instance=inst, operation_id=str(request["request_id"]),
            status="committed", stage="control_file_synced", details=journal_details,
        )
    return {"ok": True, "request": request, "status": deployment_control_status(root=base, instance=inst, owner_id=owner)}
