"""Append-only StrategyVersion and Evidence records for phase two.

The legacy Lab JSON files remain the compatibility projection.  This module
owns the new immutable records and deliberately never edits an existing row;
the idempotency key is the only way a caller can retrieve an already-created
record.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from api.services.strategy_workspace_repository import mapping_id


class StrategyVersionError(ValueError):
    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


_STORE_LOCK = threading.RLock()
_VERSION_SCHEMA = "strategy_workspace.strategy_versions.v1"
_EVIDENCE_SCHEMA = "strategy_workspace.evidence.v1"
_RELEASE_SCHEMA = "strategy_workspace.releases.v1"
_DEPLOYMENT_REQUEST_SCHEMA = "strategy_workspace.deployment_requests.v1"
_DEPLOYMENT_REQUEST_EVENT_SCHEMA = "strategy_workspace.deployment_request_events.v1"
_SESSION_SCHEMA = "strategy_workspace.worker_sessions.v1"
_ACTIVATION_SCHEMA = "strategy_workspace.runtime_activations.v1"
_FEEDBACK_SCHEMA = "strategy_workspace.execution_feedback.v1"
_MIGRATION_REPORT_SCHEMA = "strategy_workspace.migration_reports.v1"
_OPERATION_JOURNAL_SCHEMA = "strategy_workspace.operation_journal.v1"
_EVIDENCE_POLICY_SCHEMA = "strategy_workspace.evidence_policy.v1"
_EVIDENCE_KINDS = {"synthetic_proxy", "real_option_replay", "shadow_signal", "paper_fill", "live_fill", "market_data_quality"}
_FEEDBACK_EVENT_TYPES = {
    "execution_fill", "order_submitted", "order_cancelled", "position_opened", "position_closed",
    "management_action", "fee_adjustment", "execution_reconciliation", "unknown_execution",
}


def _owner(owner_id: str) -> str:
    value = str(owner_id or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{2,79}", value):
        raise StrategyVersionError("owner_required", 400)
    return value


def _instance(instance: str) -> str:
    value = str(instance or "").strip().lower()
    if value not in {"0dte", "1dte", "stock_options_swing"}:
        raise StrategyVersionError("unsupported_instance", 400)
    return value


def _safe_json(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False, default=str))
    except (TypeError, ValueError, OverflowError) as exc:
        raise StrategyVersionError("record_not_json_safe", 400) from exc


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _root(root: Path | None) -> Path:
    return (root or Path(os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[2])).resolve()


def _directory(root: Path, owner_id: str, instance: str) -> Path:
    base = _root(root)
    owner = _owner(owner_id)
    inst = _instance(instance)
    directory = base / "data" / "owners" / owner / "strategy_workspace" / inst
    if not directory.resolve().is_relative_to(base):
        raise StrategyVersionError("invalid_storage_path", 400)
    return directory


def _path(root: Path, owner_id: str, instance: str, kind: str) -> Path:
    if kind not in {"versions", "evidence", "releases", "deployment_requests", "deployment_request_events", "sessions", "activations", "feedback", "migration_reports", "operation_journal"}:
        raise StrategyVersionError("invalid_strategy_record_kind", 400)
    return _directory(root, owner_id, instance) / f"{kind}.json"


_DEFAULT_EVIDENCE_POLICY: dict[str, Any] = {
    "schema": _EVIDENCE_POLICY_SCHEMA,
    "policy_version": "evidence_gate.v1",
    "default": {
        "max_age_days": 30,
        "minimum_evidence_count": 1,
        "require_passed": True,
        "accepted_kinds": sorted(_EVIDENCE_KINDS),
        "required_execution_models": [],
    },
    "environment_defaults": {
        "live": {"accepted_kinds": ["real_option_replay", "paper_fill", "live_fill"]},
        "paper": {"accepted_kinds": sorted(_EVIDENCE_KINDS)},
        "unknown": {"accepted_kinds": sorted(_EVIDENCE_KINDS)},
    },
    "overrides": [
        {
            "strategy_family": "oa_orb_credit_60m_0dte",
            "execution_environment": "*",
            "required_execution_models": ["orb_native_vertical_credit.v1"],
        },
    ],
}


def _policy_config_path(root: Path | None, owner_id: str, instance: str) -> Path:
    return _directory(root, owner_id, instance) / "evidence_policy.json"


def _copy_policy(value: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise StrategyVersionError("evidence_policy_config_invalid", 400) from exc


def _policy_int(value: Any, *, field: str) -> int:
    if type(value) is not int or value < 1 or value > 365:
        raise StrategyVersionError(f"evidence_policy_{field}_out_of_range", 409)
    return value


def _policy_kinds(value: Any, *, field: str) -> list[str]:
    if not isinstance(value, list) or not value or any(not isinstance(item, str) for item in value):
        raise StrategyVersionError(f"evidence_policy_{field}_invalid", 409)
    kinds = sorted({str(item).strip().lower() for item in value if str(item).strip()})
    if not kinds or any(item not in _EVIDENCE_KINDS for item in kinds):
        raise StrategyVersionError(f"evidence_policy_{field}_invalid", 409)
    return kinds


def _policy_fields(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise StrategyVersionError("evidence_policy_rule_invalid", 400)
    allowed = {"max_age_days", "minimum_evidence_count", "require_passed", "accepted_kinds", "required_execution_models"}
    if set(entry) - allowed:
        raise StrategyVersionError("evidence_policy_rule_field_unknown", 400)
    normalized: dict[str, Any] = {}
    for field in ("max_age_days", "minimum_evidence_count"):
        if field in entry:
            normalized[field] = _policy_int(entry[field], field=field)
    if "require_passed" in entry:
        if type(entry["require_passed"]) is not bool:
            raise StrategyVersionError("evidence_policy_require_passed_invalid", 400)
        normalized["require_passed"] = entry["require_passed"]
    if "accepted_kinds" in entry:
        normalized["accepted_kinds"] = _policy_kinds(entry["accepted_kinds"], field="accepted_kinds")
    if "required_execution_models" in entry:
        models = entry["required_execution_models"]
        if not isinstance(models, list) or any(not isinstance(item, str) or not item.strip() for item in models):
            raise StrategyVersionError("evidence_policy_execution_models_invalid", 400)
        normalized["required_execution_models"] = sorted({item.strip() for item in models})
    return normalized


def _normalize_evidence_policy(value: dict[str, Any]) -> dict[str, Any]:
    if value.get("schema") not in (None, _EVIDENCE_POLICY_SCHEMA):
        raise StrategyVersionError("evidence_policy_schema_invalid", 409)
    if value.get("policy_version", "evidence_gate.v1") != "evidence_gate.v1":
        raise StrategyVersionError("evidence_policy_version_invalid", 400)
    merged = _copy_policy(_DEFAULT_EVIDENCE_POLICY)
    if "default" in value:
        merged["default"].update(_policy_fields(value["default"]))
    environments = value.get("environment_defaults", {})
    if not isinstance(environments, dict):
        raise StrategyVersionError("evidence_policy_environment_invalid", 400)
    for environment, entry in environments.items():
        env = str(environment or "").strip().lower()
        if env not in {"live", "paper", "unknown"}:
            raise StrategyVersionError("evidence_policy_environment_invalid", 409)
        merged["environment_defaults"].setdefault(env, {}).update(_policy_fields(entry))
    overrides = value.get("overrides", merged["overrides"])
    if not isinstance(overrides, list) or len(overrides) > 100:
        raise StrategyVersionError("evidence_policy_overrides_invalid", 400)
    normalized_overrides: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in overrides:
        if not isinstance(entry, dict):
            raise StrategyVersionError("evidence_policy_override_invalid", 409)
        family = str(entry.get("strategy_family") or "*").strip().lower() or "*"
        environment = str(entry.get("execution_environment") or "*").strip().lower() or "*"
        if family != "*" and not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,99}", family):
            raise StrategyVersionError("evidence_policy_strategy_family_invalid", 400)
        if environment not in {"live", "paper", "unknown", "*"}:
            raise StrategyVersionError("evidence_policy_override_environment_invalid", 409)
        if (family, environment) in seen:
            raise StrategyVersionError("evidence_policy_override_scope_duplicate", 400)
        seen.add((family, environment))
        normalized = {"strategy_family": family, "execution_environment": environment,
                      **_policy_fields({key: item for key, item in entry.items()
                                        if key not in {"strategy_family", "execution_environment"}})}
        normalized_overrides.append(normalized)
    merged["overrides"] = normalized_overrides
    return merged


def load_evidence_policy_config(*, owner_id: str, instance: str = "0dte",
                                root: Path | None = None) -> dict[str, Any]:
    """Load and validate the owner/instance policy without mutating storage."""
    owner, inst = _owner(owner_id), _instance(instance)
    path = _policy_config_path(root, owner, inst)
    source = "default"
    value: dict[str, Any] = {}
    if path.exists():
        source = path.relative_to(_root(root)).as_posix()
        try:
            value = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(value, dict):
                raise ValueError("object_required")
            _copy_policy(value)
        except (OSError, ValueError, TypeError) as exc:
            raise StrategyVersionError("evidence_policy_config_invalid", 409) from exc
    if value.get("owner_id", owner) != owner or value.get("instance", inst) != inst:
        raise StrategyVersionError("evidence_policy_scope_mismatch", 409)
    merged = _normalize_evidence_policy(value)
    revision = value.get("revision", 0)
    history = value.get("history", [])
    if type(revision) is not int or revision < 0 or not isinstance(history, list):
        raise StrategyVersionError("evidence_policy_revision_invalid", 409)
    merged.update({"revision": revision, "history": history,
                   "updated_at": value.get("updated_at"), "updated_by": value.get("updated_by")})
    merged.update({"owner_id": owner, "instance": inst, "source": source})
    return merged


def save_evidence_policy_config(*, owner_id: str, instance: str = "0dte",
                                config: dict[str, Any], expected_revision: int,
                                updated_by: str | None = None,
                                root: Path | None = None) -> dict[str, Any]:
    """Validate and atomically persist the mutable policy configuration.

    Releases keep a copy of the resolved policy, so changing this file never
    changes the meaning of an existing release.
    """
    owner = _owner(owner_id)
    inst = _instance(instance)
    if not isinstance(config, dict):
        raise StrategyVersionError("evidence_policy_config_required", 400)
    if type(expected_revision) is not int or expected_revision < 0:
        raise StrategyVersionError("evidence_policy_expected_revision_required", 400)
    normalized = _normalize_evidence_policy(_copy_policy(config))
    path = _policy_config_path(root, owner, inst)
    with _STORE_LOCK, _file_lock(path):
        current = load_evidence_policy_config(owner_id=owner, instance=inst, root=root)
        if current["revision"] != expected_revision:
            raise StrategyVersionError("evidence_policy_revision_conflict", 409)
        stamp, actor = _now(), str(updated_by or owner).strip() or owner
        history = copy.deepcopy(current["history"])
        # Preserve the previous snapshot and install the next one in one atomic file write.
        history.append({"revision": current["revision"], "config": {
            key: current[key] for key in ("schema", "policy_version", "default", "environment_defaults", "overrides")
        }, "updated_at": current["updated_at"], "updated_by": current["updated_by"]})
        persisted = {**normalized, "owner_id": owner, "instance": inst,
                     "revision": expected_revision + 1, "updated_at": stamp,
                     "updated_by": actor, "history": history}
        temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(persisted, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return load_evidence_policy_config(owner_id=owner, instance=inst, root=root)


def resolve_evidence_policy(*, owner_id: str, instance: str, strategy_family: str | None,
                            execution_environment: str | None, root: Path | None = None,
                            max_age_days: int | None = None) -> dict[str, Any]:
    """Resolve the effective immutable gate inputs for one release attempt."""
    config = load_evidence_policy_config(owner_id=owner_id, instance=instance, root=root)
    family = str(strategy_family or "unknown").strip().lower() or "unknown"
    environment = str(execution_environment or "unknown").strip().lower() or "unknown"
    if environment not in {"live", "paper", "unknown"}:
        environment = "unknown"
    effective = dict(config["default"])
    env_defaults = config.get("environment_defaults", {}).get(environment, {})
    effective.update(env_defaults if isinstance(env_defaults, dict) else {})
    matching = [row for row in config.get("overrides", [])
                if isinstance(row, dict)
                and row.get("strategy_family") in {"*", family}
                and row.get("execution_environment") in {"*", environment}]
    matching.sort(key=lambda row: (row.get("strategy_family") != "*", row.get("execution_environment") != "*"))
    for row in matching:
        effective.update({key: value for key, value in row.items() if key not in {"strategy_family", "execution_environment"}})
    if max_age_days is not None:
        effective["max_age_days"] = _policy_int(max_age_days, field="max_age_days")
    return {
        **effective,
        "policy_version": str(config.get("policy_version") or "evidence_gate.v1"),
        "strategy_family": family,
        "execution_environment": environment,
        "policy_key": f"{config['owner_id']}:{config['instance']}:{family}:{environment}",
        "config_source": config.get("source"),
        "config_revision": config["revision"],
    }


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Use a small sidecar lock so separate API processes append safely."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_rows(path: Path, schema: str, owner_id: str, instance: str) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict) or payload.get("schema") != schema:
            raise ValueError("schema_mismatch")
        rows = payload.get("rows")
        if not isinstance(rows, list):
            raise ValueError("rows_required")
        result: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict) or row.get("owner_id") != owner_id or row.get("instance") != instance:
                raise ValueError("record_scope_mismatch")
            result.append(row)
        return result
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise StrategyVersionError(f"strategy_record_store_unreadable:{path.name}", 409) from exc


def _write(path: Path, schema: str, owner_id: str, instance: str, rows: list[dict[str, Any]]) -> None:
    payload = {"schema": schema, "owner_id": owner_id, "instance": instance, "rows": rows}
    temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _fingerprint(config: dict[str, Any]) -> str:
    safe = _safe_config(config)
    raw = json.dumps(safe, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_PRIVATE_CONFIG_KEYS = {"option_flow_db_path", "option_flow_rt_context", "confirmation_token", "api_key", "secret", "token"}


def _safe_config(value: Any) -> dict[str, Any]:
    def clean(item: Any) -> Any:
        if isinstance(item, dict):
            return {str(key): clean(child) for key, child in item.items() if str(key) not in _PRIVATE_CONFIG_KEYS}
        if item is None or isinstance(item, (str, bool, int, float)):
            return item
        return None

    cleaned = clean(value)
    return cleaned if isinstance(cleaned, dict) else {}


def _find_by_idempotency(rows: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    return next((row for row in rows if row.get("idempotency_key") == key), None)


def _version_for(*, root: Path | None, owner: str, instance: str, version_id: str) -> dict[str, Any]:
    version = str(version_id or "").strip()
    if not version:
        raise StrategyVersionError("version_id_required", 400)
    rows = _read_rows(_path(root, owner, instance, "versions"), _VERSION_SCHEMA, owner, instance)
    row = next((item for item in rows if item.get("version_id") == version), None)
    if row is None:
        raise StrategyVersionError("version_not_found", 409)
    return row


def _evidence_set_hash(evidence_ids: list[str]) -> str:
    values = sorted({str(item).strip() for item in evidence_ids if str(item).strip()})
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _append(path: Path, schema: str, owner_id: str, instance: str, row: dict[str, Any], idempotency_key: str,
            *, observation_fields: tuple[str, ...] = ()) -> dict[str, Any]:
    with _STORE_LOCK, _file_lock(path):
        rows = _read_rows(path, schema, owner_id, instance)
        existing = _find_by_idempotency(rows, idempotency_key)
        if existing is not None:
            # Repeated health observations do not replace the first immutable
            # snapshot. All event identity and version binding fields stay strict.
            ignored = {"created_at", *observation_fields}
            comparable = {key: value for key, value in row.items() if key not in ignored}
            previous = {key: value for key, value in existing.items() if key not in ignored}
            if comparable != previous:
                raise StrategyVersionError("idempotency_key_conflict", 409)
            return copy.deepcopy(existing)
        rows.append(row)
        _write(path, schema, owner_id, instance, rows)
        return copy.deepcopy(row)


def create_strategy_version(*, owner_id: str, instance: str, plan_id: str, config: dict[str, Any],
                            origin: str, source_ref: str, operation: str,
                            idempotency_key: str, parent_version_id: str | None = None,
                            experiment_id: str | None = None, candidate_id: str | None = None,
                            metadata: dict[str, Any] | None = None, root: Path | None = None,
                            created_at: str | None = None) -> dict[str, Any]:
    owner = _owner(owner_id)
    inst = _instance(instance)
    key = str(idempotency_key or "").strip()
    if not key:
        raise StrategyVersionError("idempotency_key_required", 400)
    if not isinstance(config, dict) or not config:
        raise StrategyVersionError("strategy_config_required", 400)
    safe = _safe_config(config)
    config_hash = _fingerprint(safe)
    plan = str(plan_id or "").strip()
    if not plan:
        raise StrategyVersionError("plan_id_required", 400)
    version_id = mapping_id("version", owner, inst, plan, config_hash, key)
    row = {
        "version_id": version_id,
        "owner_id": owner,
        "instance": inst,
        "plan_id": plan,
        "parent_version_id": parent_version_id,
        "config_hash": config_hash,
        "config_snapshot": safe,
        "schema_version": "strategy_version.v1",
        "engine_version": (metadata or {}).get("engine_version") if isinstance(metadata, dict) else None,
        "origin": str(origin or "unknown"),
        "operation": str(operation or "unknown"),
        "source_ref": str(source_ref or ""),
        "experiment_id": experiment_id,
        "candidate_id": candidate_id,
        "idempotency_key": key,
        "created_at": created_at or _now(),
        "metadata": _safe_json(metadata or {}),
        "immutable": True,
    }
    return _append(_path(root, owner, inst, "versions"), _VERSION_SCHEMA, owner, inst, row, key)


def append_evidence(*, owner_id: str, instance: str, version_id: str, candidate_id: str | None,
                    kind: str, result: dict[str, Any], source_ref: str,
                    idempotency_key: str, dataset_id: str | None = None,
                    engine_version: str | None = None, execution_model: str | None = None,
                    windows: dict[str, Any] | None = None, root: Path | None = None,
                    created_at: str | None = None) -> dict[str, Any]:
    owner = _owner(owner_id)
    inst = _instance(instance)
    evidence_kind = str(kind or "").strip()
    if evidence_kind not in _EVIDENCE_KINDS:
        raise StrategyVersionError("invalid_evidence_kind", 400)
    key = str(idempotency_key or "").strip()
    if not key:
        raise StrategyVersionError("idempotency_key_required", 400)
    version = str(version_id or "").strip()
    if not version:
        raise StrategyVersionError("version_id_required", 400)
    version_row = _version_for(root=root, owner=owner, instance=inst, version_id=version)
    evidence_id = mapping_id("evidence", owner, inst, version, key)
    row = {
        "evidence_id": evidence_id,
        "owner_id": owner,
        "instance": inst,
        "candidate_id": candidate_id,
        "version_id": version,
        "config_hash": version_row.get("config_hash"),
        "kind": evidence_kind,
        "dataset_id": dataset_id,
        "engine_version": engine_version,
        "execution_model": execution_model,
        "windows": _safe_json(windows or {}),
        "result": _safe_json(result if isinstance(result, dict) else {"value": result}),
        "source_ref": str(source_ref or ""),
        "idempotency_key": key,
        "created_at": created_at or _now(),
        "append_only": True,
    }
    return _append(_path(root, owner, inst, "evidence"), _EVIDENCE_SCHEMA, owner, inst, row, key)


def evaluate_evidence_policy(*, version: dict[str, Any], evidence_rows: list[dict[str, Any]],
                             evidence_ids: list[str], strategy_family: str | None,
                             execution_environment: str | None, now: datetime | None = None,
                             max_age_days: int = 30, minimum_evidence_count: int = 1,
                             require_passed: bool = True, accepted_kinds: list[str] | None = None,
                             required_execution_models: list[str] | None = None,
                             policy_context: dict[str, Any] | None = None) -> dict[str, Any]:
    """Evaluate the release evidence gate without changing any records."""
    environment = str(execution_environment or "unknown").strip().lower() or "unknown"
    family = str(strategy_family or "unknown").strip().lower() or "unknown"
    selected_ids = sorted({str(item).strip() for item in evidence_ids if str(item).strip()})
    by_id = {str(row.get("evidence_id")): row for row in evidence_rows if row.get("evidence_id")}
    selected = [by_id[item] for item in selected_ids if item in by_id]
    blockers: list[str] = []
    allowed_kinds = set(accepted_kinds or ({"real_option_replay", "paper_fill", "live_fill"} if environment == "live" else _EVIDENCE_KINDS))
    invalid_kinds = sorted({str(row.get("kind") or "unknown") for row in selected if row.get("kind") not in allowed_kinds})
    if invalid_kinds:
        blockers.append("evidence_kind_not_allowed:" + ",".join(invalid_kinds))
    if len(selected) < minimum_evidence_count:
        blockers.append(f"evidence_count_required:{minimum_evidence_count}")
    passed = [row for row in selected if isinstance(row.get("result"), dict) and row["result"].get("passed") is True]
    if require_passed and not passed:
        blockers.append("passed_evidence_required")
    required_models = sorted({str(item).strip() for item in (required_execution_models or []) if str(item).strip()})
    observed_models = {str(row.get("execution_model") or "") for row in selected}
    for model in required_models:
        if model not in observed_models:
            blockers.append(f"execution_model_required:{model}")
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    stale_ids: list[str] = []
    for row in selected:
        created = str(row.get("created_at") or "").strip()
        try:
            stamp = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            if (reference - stamp.astimezone(timezone.utc)).total_seconds() > max_age_days * 86400:
                stale_ids.append(str(row.get("evidence_id")))
        except (TypeError, ValueError):
            # Legacy evidence without a parseable timestamp remains visible but
            # cannot be promoted into a time-sensitive live release.
            if environment == "live":
                stale_ids.append(str(row.get("evidence_id")))
    if stale_ids:
        blockers.append("evidence_stale_or_unparseable:" + ",".join(sorted(stale_ids)))
    counts: dict[str, int] = {}
    for row in selected:
        kind = str(row.get("kind") or "unknown")
        counts[kind] = counts.get(kind, 0) + 1
    result = {
        "policy_version": "evidence_gate.v1",
        "status": "passed" if not blockers else "failed",
        "strategy_family": family,
        "execution_environment": environment,
        "minimum_evidence_count": minimum_evidence_count,
        "require_passed": require_passed,
        "selected_evidence_count": len(selected),
        "passed_evidence_count": len(passed),
        "kind_counts": counts,
        "max_age_days": max_age_days,
        "blockers": blockers,
        "checked_at": reference.astimezone(timezone.utc).isoformat(),
    }
    if policy_context:
        result.update({key: value for key, value in policy_context.items()
                       if key in {"policy_key", "config_source", "config_revision"}})
    return result


def audit_release_evidence_policies(*, owner_id: str, instance: str = "0dte",
                                    root: Path | None = None, now: datetime | None = None,
                                    max_age_days: int | None = None) -> dict[str, Any]:
    """Evaluate every immutable release without changing its frozen policy.

    This read model makes historical ``not_checked`` releases visible to the
    product UI while preserving the original release and evidence records.
    """
    if max_age_days is not None and (max_age_days < 1 or max_age_days > 365):
        raise StrategyVersionError("evidence_policy_max_age_days_out_of_range", 400)
    policy_config = load_evidence_policy_config(owner_id=owner_id, instance=instance, root=root)
    records = load_strategy_workspace_records(owner_id=owner_id, instance=instance, root=root)
    versions = {str(row.get("version_id")): row for row in records.get("versions", [])
                if isinstance(row, dict) and row.get("version_id")}
    evidence = [row for row in records.get("evidence", []) if isinstance(row, dict)]
    releases = [row for row in records.get("releases", []) if isinstance(row, dict)]
    rows: list[dict[str, Any]] = []
    for release in releases:
        release_id = str(release.get("release_id") or "")
        version_id = str(release.get("version_id") or "")
        version = versions.get(version_id)
        if not version:
            policy = {
                "policy_version": "evidence_gate.v1",
                "status": "failed",
                "strategy_family": "unknown",
                "execution_environment": str(release.get("execution_environment") or "unknown"),
                "max_age_days": max_age_days,
                "blockers": ["version_not_found"],
            }
        else:
            config = version.get("config_snapshot") if isinstance(version.get("config_snapshot"), dict) else {}
            resolved = resolve_evidence_policy(
                owner_id=owner_id, instance=instance,
                strategy_family=str(config.get("strategy_variant") or ""),
                execution_environment=release.get("execution_environment"), root=root,
            )
            policy = evaluate_evidence_policy(
                version=version,
                evidence_rows=evidence,
                evidence_ids=release.get("evidence_ids") if isinstance(release.get("evidence_ids"), list) else [],
                strategy_family=str(config.get("strategy_variant") or ""),
                execution_environment=release.get("execution_environment"),
                now=now,
                max_age_days=int(resolved["max_age_days"]),
                minimum_evidence_count=int(resolved["minimum_evidence_count"]),
                require_passed=bool(resolved["require_passed"]),
                accepted_kinds=list(resolved["accepted_kinds"]),
                required_execution_models=list(resolved["required_execution_models"]),
                policy_context=resolved,
            )
        frozen = release.get("evidence_policy") if isinstance(release.get("evidence_policy"), dict) else {}
        rows.append({
            "release_id": release_id,
            "legacy_release_id": release.get("legacy_release_id"),
            "version_id": version_id or None,
            "candidate_id": release.get("candidate_id"),
            "execution_environment": release.get("execution_environment"),
            "frozen_status": frozen.get("status") or "not_checked",
            "policy": policy,
        })
    failed = sum(1 for row in rows if row["policy"].get("status") == "failed")
    passed = sum(1 for row in rows if row["policy"].get("status") == "passed")
    not_checked = sum(1 for row in rows if row["frozen_status"] == "not_checked")
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return {
        "ok": failed == 0,
        "schema": "strategy_workspace.evidence_policy_audit.v1",
        "owner_id": str(owner_id or "").strip().lower(),
        "instance": str(instance or "").strip().lower(),
        "generated_at": reference.astimezone(timezone.utc).isoformat(),
        "policy_version": "evidence_gate.v1",
        "max_age_days": max_age_days,
        "config_source": policy_config.get("source"),
        "config_revision": policy_config.get("revision", 0),
        "summary": {"releases": len(rows), "passed": passed, "failed": failed, "not_checked": not_checked},
        "releases": rows,
    }


def append_release(*, owner_id: str, instance: str, version_id: str, legacy_release_id: str,
                   plan_id: str, approval_id: str | None, candidate_id: str | None,
                   account_id: str | None, broker_provider: str | None,
                   execution_environment: str | None, evidence_ids: list[str] | None,
                   config_hash: str | None, source_ref: str, idempotency_key: str,
                   root: Path | None = None, created_at: str | None = None,
                   strategy_family: str | None = None, enforce_evidence_policy: bool = False,
                   evidence_policy_max_age_days: int | None = None) -> dict[str, Any]:
    owner = _owner(owner_id)
    inst = _instance(instance)
    version = _version_for(root=root, owner=owner, instance=inst, version_id=version_id)
    key = str(idempotency_key or "").strip()
    if not key:
        raise StrategyVersionError("idempotency_key_required", 400)
    release_legacy = str(legacy_release_id or "").strip()
    if not release_legacy:
        raise StrategyVersionError("legacy_release_id_required", 400)
    ids = sorted({str(item).strip() for item in (evidence_ids or []) if str(item).strip()})
    evidence_rows = _read_rows(_path(root, owner, inst, "evidence"), _EVIDENCE_SCHEMA, owner, inst)
    evidence_by_id = {str(row.get("evidence_id")): row for row in evidence_rows if row.get("evidence_id")}
    unknown = [item for item in ids if item not in evidence_by_id]
    if unknown:
        raise StrategyVersionError("evidence_not_found", 409)
    mismatched = [item for item in ids if str(evidence_by_id[item].get("version_id") or "") != str(version.get("version_id"))]
    if mismatched:
        raise StrategyVersionError("evidence_version_mismatch", 409)
    evidence_policy = {"policy_version": "evidence_gate.v1", "status": "not_checked"}
    if enforce_evidence_policy:
        resolved_policy = resolve_evidence_policy(
            owner_id=owner,
            instance=inst,
            strategy_family=strategy_family or str((version.get("config_snapshot") or {}).get("strategy_variant") or ""),
            execution_environment=execution_environment,
            root=root,
            max_age_days=evidence_policy_max_age_days,
        )
        evidence_policy = evaluate_evidence_policy(
            version=version, evidence_rows=evidence_rows, evidence_ids=ids,
            strategy_family=strategy_family or str((version.get("config_snapshot") or {}).get("strategy_variant") or ""),
            execution_environment=execution_environment,
            max_age_days=int(resolved_policy["max_age_days"]),
            minimum_evidence_count=int(resolved_policy["minimum_evidence_count"]),
            require_passed=bool(resolved_policy["require_passed"]),
            accepted_kinds=list(resolved_policy["accepted_kinds"]),
            required_execution_models=list(resolved_policy["required_execution_models"]),
            policy_context=resolved_policy,
        )
        if evidence_policy.get("status") != "passed":
            blockers = ",".join(str(item) for item in evidence_policy.get("blockers") or [])
            raise StrategyVersionError(f"evidence_policy_failed:{blockers}", 409)
    row = {
        "release_id": mapping_id("release", owner, inst, release_legacy),
        "owner_id": owner,
        "instance": inst,
        "legacy_release_id": release_legacy,
        "version_id": version.get("version_id"),
        "plan_id": str(plan_id or version.get("plan_id") or ""),
        "approval_id": str(approval_id or "") or None,
        "candidate_id": candidate_id,
        "account_id": str(account_id or "") or None,
        "broker_provider": str(broker_provider or "").strip().lower() or None,
        "execution_environment": execution_environment,
        "evidence_ids": ids,
        "evidence_set_hash": _evidence_set_hash(ids),
        "evidence_policy": evidence_policy,
        # Preserve the legacy release fingerprint while exposing the full
        # immutable version fingerprint for audit consumers.
        "config_hash": str(config_hash or "") or None,
        "version_config_hash": version.get("config_hash"),
        "source_ref": str(source_ref or ""),
        "idempotency_key": key,
        "created_at": created_at or _now(),
        "immutable": True,
    }
    return _append(_path(root, owner, inst, "releases"), _RELEASE_SCHEMA, owner, inst, row, key)


def append_deployment_request(*, owner_id: str, instance: str, version_id: str,
                              release_id: str, request_id: str, operation: str,
                              requested_at: str, requested_by: str | None,
                              expected_config_hash: str | None, previous_release_id: str | None,
                              worker_target_id: str | None, position_policy: str | None,
                              idempotency_key: str, root: Path | None = None) -> dict[str, Any]:
    owner = _owner(owner_id)
    inst = _instance(instance)
    _version_for(root=root, owner=owner, instance=inst, version_id=version_id)
    key = str(idempotency_key or "").strip()
    if not key:
        raise StrategyVersionError("idempotency_key_required", 400)
    row = {
        "request_id": str(request_id or "").strip() or mapping_id("deployment_request", owner, inst, key),
        "owner_id": owner,
        "instance": inst,
        "version_id": str(version_id),
        "release_id": str(release_id or "") or None,
        "operation": str(operation or "switch"),
        "requested_at": str(requested_at or _now()),
        "requested_by": str(requested_by or "") or None,
        "expected_config_hash": str(expected_config_hash or "") or None,
        "previous_release_id": str(previous_release_id or "") or None,
        "worker_target_id": str(worker_target_id or "") or None,
        "position_policy": str(position_policy or "") or None,
        "status": "requested",
        "status_changed_at": str(requested_at or _now()),
        "idempotency_key": key,
        "created_at": _now(),
        "immutable": True,
    }
    return _append(_path(root, owner, inst, "deployment_requests"), _DEPLOYMENT_REQUEST_SCHEMA, owner, inst, row, key)


def append_deployment_request_event(*, owner_id: str, instance: str, request_id: str,
                                    status: str, observed_at: str | None, source_ref: str,
                                    reason: str | None, idempotency_key: str,
                                    root: Path | None = None) -> dict[str, Any]:
    """Append a lifecycle transition without mutating the original request."""
    owner = _owner(owner_id)
    inst = _instance(instance)
    request = str(request_id or "").strip()
    if not request:
        raise StrategyVersionError("request_id_required", 400)
    requests = _read_rows(_path(root, owner, inst, "deployment_requests"), _DEPLOYMENT_REQUEST_SCHEMA, owner, inst)
    if not any(str(row.get("request_id") or "") == request for row in requests):
        raise StrategyVersionError("deployment_request_not_found", 409)
    state = str(status or "").strip().lower()
    if state not in {"requested", "accepted", "applied", "rejected", "cancelled"}:
        raise StrategyVersionError("invalid_deployment_request_status", 400)
    key = str(idempotency_key or "").strip()
    if not key:
        raise StrategyVersionError("idempotency_key_required", 400)
    row = {
        "event_id": mapping_id("deployment_request_event", owner, inst, request, key),
        "owner_id": owner,
        "instance": inst,
        "request_id": request,
        "status": state,
        "reason": str(reason or "") or None,
        "observed_at": str(observed_at or _now()),
        "source_ref": str(source_ref or ""),
        "idempotency_key": key,
        "created_at": _now(),
        "append_only": True,
    }
    return _append(_path(root, owner, inst, "deployment_request_events"), _DEPLOYMENT_REQUEST_EVENT_SCHEMA, owner, inst, row, key)


def append_worker_session(*, owner_id: str, instance: str, session_id: str,
                          account_id: str | None, broker_provider: str | None,
                          worker_target_id: str | None, started_at: str | None,
                          state: str = "active", stopped_at: str | None = None,
                          idempotency_key: str | None = None,
                          root: Path | None = None) -> dict[str, Any]:
    owner = _owner(owner_id)
    inst = _instance(instance)
    session = str(session_id or "").strip()
    if not session:
        raise StrategyVersionError("session_id_required", 400)
    key = str(idempotency_key or f"worker_session:{session}").strip()
    if not key:
        raise StrategyVersionError("idempotency_key_required", 400)
    row = {
        "session_id": session,
        "owner_id": owner,
        "instance": inst,
        "account_id": str(account_id or "") or None,
        "broker_provider": str(broker_provider or "").strip().lower() or None,
        "worker_target_id": str(worker_target_id or "") or None,
        "started_at": str(started_at or "") or None,
        "stopped_at": str(stopped_at or "") or None,
        "state": str(state or "active"),
        "idempotency_key": key,
        "created_at": _now(),
        "immutable": True,
    }
    # Session identity follows the process lifetime; current health belongs to
    # runtime-monitor. Keep the originally recorded state when health changes.
    return _append(_path(root, owner, inst, "sessions"), _SESSION_SCHEMA, owner, inst, row, key,
                   observation_fields=("state",))


def append_migration_report(*, owner_id: str, instance: str, report_id: str,
                            mode: str, summary: dict[str, Any], actions: list[dict[str, Any]],
                            source_snapshot: str, idempotency_key: str,
                            root: Path | None = None, created_at: str | None = None,
                            unresolved: list[Any] | None = None, ok: bool | None = None) -> dict[str, Any]:
    owner = _owner(owner_id)
    inst = _instance(instance)
    key = str(idempotency_key or "").strip()
    if not key:
        raise StrategyVersionError("idempotency_key_required", 400)
    row = {
        "report_id": str(report_id or mapping_id("migration_report", owner, inst, key)),
        "owner_id": owner,
        "instance": inst,
        "mode": str(mode or "dry_run"),
        "summary": _safe_json(summary if isinstance(summary, dict) else {}),
        "actions": _safe_json(actions if isinstance(actions, list) else []),
        "unresolved": _safe_json(unresolved if isinstance(unresolved, list) else []),
        "ok": bool(ok) if ok is not None else not bool(unresolved),
        "legacy_source_untouched": True,
        "source_snapshot": str(source_snapshot or ""),
        "idempotency_key": key,
        "created_at": created_at or _now(),
        "append_only": True,
    }
    return _append(_path(root, owner, inst, "migration_reports"), _MIGRATION_REPORT_SCHEMA, owner, inst, row, key)


def append_operation_journal_event(*, owner_id: str, instance: str, operation_id: str,
                                   operation: str, status: str, stage: str,
                                   details: dict[str, Any] | None, idempotency_key: str,
                                   root: Path | None = None, error: str | None = None,
                                   created_at: str | None = None) -> dict[str, Any]:
    """Append one durable stage marker for a multi-file publish operation."""
    owner = _owner(owner_id)
    inst = _instance(instance)
    key = str(idempotency_key or "").strip()
    if not key:
        raise StrategyVersionError("idempotency_key_required", 400)
    normalized_status = str(status or "applying").strip().lower()
    if normalized_status not in {"applying", "stage_completed", "committed", "recovery_required", "recovered"}:
        raise StrategyVersionError("unsupported_operation_status", 400)
    row = {
        "event_id": mapping_id("operation_event", owner, inst, operation_id, key),
        "operation_id": str(operation_id or "").strip(),
        "operation": str(operation or "").strip(),
        "owner_id": owner,
        "instance": inst,
        "status": normalized_status,
        "stage": str(stage or "").strip(),
        "details": _safe_json(details if isinstance(details, dict) else {}),
        "error": str(error or "") or None,
        "idempotency_key": key,
        "created_at": created_at or _now(),
        "append_only": True,
    }
    return _append(_path(root, owner, inst, "operation_journal"), _OPERATION_JOURNAL_SCHEMA, owner, inst, row, key)


def append_runtime_activation(*, owner_id: str, instance: str, version_id: str,
                              release_id: str, session_id: str, worker_target_id: str | None,
                              actual_config_hash: str | None, loaded_at: str | None,
                              heartbeat_at: str | None, state: str = "loaded",
                              idempotency_key: str, root: Path | None = None,
                              legacy_release_id: str | None = None,
                              request_id: str | None = None) -> dict[str, Any]:
    owner = _owner(owner_id)
    inst = _instance(instance)
    _version_for(root=root, owner=owner, instance=inst, version_id=version_id)
    key = str(idempotency_key or "").strip()
    if not key:
        raise StrategyVersionError("idempotency_key_required", 400)
    row = {
        "activation_id": mapping_id("activation", owner, inst, session_id, release_id, actual_config_hash, key),
        "owner_id": owner,
        "instance": inst,
        "version_id": str(version_id),
        "release_id": str(release_id or ""),
        "legacy_release_id": str(legacy_release_id or "") or None,
        "request_id": str(request_id or "") or None,
        "session_id": str(session_id or ""),
        "worker_target_id": str(worker_target_id or "") or None,
        "actual_config_hash": str(actual_config_hash or "") or None,
        "loaded_at": str(loaded_at or "") or None,
        "heartbeat_at": str(heartbeat_at or "") or None,
        "state": str(state or "loaded"),
        "idempotency_key": key,
        "created_at": _now(),
        "immutable": True,
    }
    # A later heartbeat confirms the same activation, not a new version load.
    return _append(_path(root, owner, inst, "activations"), _ACTIVATION_SCHEMA, owner, inst, row, key,
                   observation_fields=("heartbeat_at",))


def _feedback_value(payload: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return value
    return None


def _feedback_event_type(value: Any) -> str:
    raw = str(value or "").strip().lower()
    aliases = {
        "fill": "execution_fill", "filled": "execution_fill", "execution": "execution_fill",
        "order": "order_submitted", "submitted": "order_submitted",
        "open": "position_opened", "position_open": "position_opened",
        "close": "position_closed", "position_close": "position_closed",
        "management": "management_action", "manage": "management_action",
        "fee": "fee_adjustment", "reconcile": "execution_reconciliation",
    }
    canonical = aliases.get(raw, raw)
    return canonical if canonical in _FEEDBACK_EVENT_TYPES else "unknown_execution"


def _feedback_metrics(payload: dict[str, Any], explicit: Any) -> dict[str, Any]:
    if isinstance(explicit, dict):
        return _safe_json(explicit)
    if isinstance(payload.get("metrics"), dict):
        return _safe_json(payload["metrics"])
    keys = (
        "quantity", "filled_quantity", "price", "avg_fill_price", "fee", "fee_usd",
        "pnl", "gross_pnl_usd", "net_pnl_usd", "fees_usd", "capital_at_risk_usd",
    )
    return {key: _safe_json(payload[key]) for key in keys if key in payload and payload[key] is not None}


def normalize_execution_feedback(*, event_type: str, payload: dict[str, Any] | None,
                                 release_id: str | None, activation_id: str | None,
                                 account_id: str | None = None, broker_provider: str | None = None,
                                 position_id: str | None = None, order_id: str | None = None,
                                 fill_id: str | None = None, entry_activation_id: str | None = None,
                                 entry_release_id: str | None = None,
                                 management_activation_id: str | None = None,
                                 management_release_id: str | None = None,
                                 evidence_kind: str | None = None, metrics: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize execution attribution while retaining the raw event payload."""
    raw = payload if isinstance(payload, dict) else {"value": payload}
    canonical_event_type = _feedback_event_type(event_type)
    canonical_evidence = str(evidence_kind or _feedback_value(raw, "evidence_kind") or "").strip().lower()
    if canonical_evidence not in _EVIDENCE_KINDS:
        canonical_evidence = "live_fill" if canonical_event_type in {"execution_fill", "position_opened", "position_closed"} else None
    entry_release = str(entry_release_id or _feedback_value(
        raw, "entry_release_id", "entry_strategy_release_release_id", "strategy_release_release_id", "release_id",
    ) or release_id or "").strip() or None
    entry_activation = str(entry_activation_id or _feedback_value(
        raw, "entry_activation_id", "activation_id",
    ) or activation_id or "").strip() or None
    management_release = str(management_release_id or _feedback_value(
        raw, "management_release_id", "management_strategy_release_release_id",
    ) or "").strip() or None
    management_activation = str(management_activation_id or _feedback_value(
        raw, "management_activation_id",
    ) or "").strip() or None
    return {
        "event_type": canonical_event_type,
        "event_type_raw": str(event_type or ""),
        "evidence_kind": canonical_evidence,
        "account_id": str(account_id or _feedback_value(raw, "account_id", "account") or "").strip() or None,
        "broker_provider": str(broker_provider or _feedback_value(raw, "broker_provider", "broker") or "").strip().lower() or None,
        "position_id": str(position_id or _feedback_value(raw, "position_id", "position_key") or "").strip() or None,
        "order_id": str(order_id or _feedback_value(raw, "order_id", "orderId") or "").strip() or None,
        "fill_id": str(fill_id or _feedback_value(raw, "fill_id", "execution_id", "executionId") or "").strip() or None,
        "entry_activation_id": entry_activation,
        "entry_release_id": entry_release,
        "management_activation_id": management_activation,
        "management_release_id": management_release,
        "metrics": _feedback_metrics(raw, metrics),
        "payload": _safe_json(raw),
    }


def append_execution_feedback(*, owner_id: str, instance: str, version_id: str,
                              event_id: str, event_type: str, occurred_at: str | None,
                              payload: dict[str, Any], release_id: str | None,
                              activation_id: str | None, source_ref: str,
                              idempotency_key: str, root: Path | None = None,
                              account_id: str | None = None, broker_provider: str | None = None,
                              position_id: str | None = None, order_id: str | None = None,
                              fill_id: str | None = None, entry_activation_id: str | None = None,
                              entry_release_id: str | None = None,
                              management_activation_id: str | None = None,
                              management_release_id: str | None = None,
                              evidence_kind: str | None = None,
                              metrics: dict[str, Any] | None = None) -> dict[str, Any]:
    owner = _owner(owner_id)
    inst = _instance(instance)
    _version_for(root=root, owner=owner, instance=inst, version_id=version_id)
    key = str(idempotency_key or "").strip()
    if not key:
        raise StrategyVersionError("idempotency_key_required", 400)
    normalized = normalize_execution_feedback(
        event_type=event_type, payload=payload, release_id=release_id, activation_id=activation_id,
        account_id=account_id, broker_provider=broker_provider, position_id=position_id, order_id=order_id,
        fill_id=fill_id, entry_activation_id=entry_activation_id, entry_release_id=entry_release_id,
        management_activation_id=management_activation_id, management_release_id=management_release_id,
        evidence_kind=evidence_kind, metrics=metrics,
    )
    row = {
        "feedback_id": mapping_id("feedback", owner, inst, event_id, key),
        "owner_id": owner,
        "instance": inst,
        "version_id": str(version_id),
        "release_id": str(release_id or "") or None,
        "activation_id": normalized["entry_activation_id"],
        "account_id": normalized["account_id"],
        "broker_provider": normalized["broker_provider"],
        "position_id": normalized["position_id"],
        "order_id": normalized["order_id"],
        "fill_id": normalized["fill_id"],
        "entry_activation_id": normalized["entry_activation_id"],
        "entry_release_id": normalized["entry_release_id"],
        "management_activation_id": normalized["management_activation_id"],
        "management_release_id": normalized["management_release_id"],
        "event_id": str(event_id or ""),
        "event_type": normalized["event_type"],
        "event_type_raw": normalized["event_type_raw"],
        "evidence_kind": normalized["evidence_kind"],
        "occurred_at": str(occurred_at or "") or None,
        "metrics": normalized["metrics"],
        "payload": normalized["payload"],
        "source_ref": str(source_ref or ""),
        "idempotency_key": key,
        "created_at": _now(),
        "append_only": True,
    }
    return _append(_path(root, owner, inst, "feedback"), _FEEDBACK_SCHEMA, owner, inst, row, key)


def load_strategy_workspace_records(*, owner_id: str, instance: str, root: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    owner = _owner(owner_id)
    inst = _instance(instance)
    version_path = _path(root, owner, inst, "versions")
    evidence_path = _path(root, owner, inst, "evidence")
    release_path = _path(root, owner, inst, "releases")
    request_path = _path(root, owner, inst, "deployment_requests")
    request_event_path = _path(root, owner, inst, "deployment_request_events")
    session_path = _path(root, owner, inst, "sessions")
    activation_path = _path(root, owner, inst, "activations")
    feedback_path = _path(root, owner, inst, "feedback")
    migration_report_path = _path(root, owner, inst, "migration_reports")
    operation_journal_path = _path(root, owner, inst, "operation_journal")
    with _STORE_LOCK:
        versions = _read_rows(version_path, _VERSION_SCHEMA, owner, inst)
        evidence = _read_rows(evidence_path, _EVIDENCE_SCHEMA, owner, inst)
        releases = _read_rows(release_path, _RELEASE_SCHEMA, owner, inst)
        deployment_requests = _read_rows(request_path, _DEPLOYMENT_REQUEST_SCHEMA, owner, inst)
        deployment_request_events = _read_rows(request_event_path, _DEPLOYMENT_REQUEST_EVENT_SCHEMA, owner, inst)
        sessions = _read_rows(session_path, _SESSION_SCHEMA, owner, inst)
        activations = _read_rows(activation_path, _ACTIVATION_SCHEMA, owner, inst)
        feedback = _read_rows(feedback_path, _FEEDBACK_SCHEMA, owner, inst)
        migration_reports = _read_rows(migration_report_path, _MIGRATION_REPORT_SCHEMA, owner, inst)
        operation_journal_events = _read_rows(operation_journal_path, _OPERATION_JOURNAL_SCHEMA, owner, inst)
    events_by_request: dict[str, list[dict[str, Any]]] = {}
    for event in deployment_request_events:
        events_by_request.setdefault(str(event.get("request_id") or ""), []).append(event)
    materialized_requests: list[dict[str, Any]] = []
    for request in deployment_requests:
        item = copy.deepcopy(request)
        request_events = sorted(events_by_request.get(str(request.get("request_id") or ""), []), key=lambda row: str(row.get("created_at") or ""))
        if request_events:
            latest = request_events[-1]
            item.update({"status": latest.get("status"), "status_changed_at": latest.get("observed_at"),
                         "status_reason": latest.get("reason"), "status_event_id": latest.get("event_id")})
        item["status_history_count"] = len(request_events) + 1
        materialized_requests.append(item)
    operations_by_id: dict[str, list[dict[str, Any]]] = {}
    for event in operation_journal_events:
        operations_by_id.setdefault(str(event.get("operation_id") or ""), []).append(event)
    operation_journals: list[dict[str, Any]] = []
    for operation_id, events in operations_by_id.items():
        ordered = sorted(events, key=lambda row: str(row.get("created_at") or ""))
        latest = ordered[-1]
        operation_journals.append({
            "operation_id": operation_id,
            "operation": latest.get("operation"),
            "owner_id": owner,
            "instance": inst,
            "status": latest.get("status"),
            "stage": latest.get("stage"),
            "details": copy.deepcopy(latest.get("details") or {}),
            "error": latest.get("error"),
            "event_count": len(ordered),
            "events": copy.deepcopy(ordered),
        })
    operation_journals.sort(key=lambda row: str(row.get("operation_id") or ""))
    return {"versions": copy.deepcopy(versions), "evidence": copy.deepcopy(evidence),
            "releases": copy.deepcopy(releases), "deployment_requests": materialized_requests,
            "deployment_request_events": copy.deepcopy(deployment_request_events), "sessions": copy.deepcopy(sessions),
            "activations": copy.deepcopy(activations), "feedback": copy.deepcopy(feedback),
            "migration_reports": copy.deepcopy(migration_reports),
            "operation_journal_events": copy.deepcopy(operation_journal_events),
            "operation_journals": operation_journals}


def latest_strategy_version(*, owner_id: str, instance: str, root: Path | None = None) -> dict[str, Any] | None:
    """Return the version currently best suited to receive new evidence.

    A released version is preferred because a collector snapshot should explain
    the data used by the deployed strategy. Before the first release, the most
    recently created immutable version is the only valid binding target.
    """
    records = load_strategy_workspace_records(owner_id=owner_id, instance=instance, root=root)
    versions = [row for row in records.get("versions", []) if isinstance(row, dict) and row.get("version_id")]
    if not versions:
        return None
    by_id = {str(row.get("version_id")): row for row in versions}
    releases = [row for row in records.get("releases", []) if isinstance(row, dict)]
    released = [row for row in releases if str(row.get("version_id") or "") in by_id]
    if released:
        released.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
        return copy.deepcopy(by_id[str(released[0].get("version_id"))])
    versions.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    return copy.deepcopy(versions[0])
