"""Phase-two, owner-scoped read-only projection of legacy strategy records."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api.services.agent_strategy_lab_service import default_root, normalize_instance
from api.services.strategy_plan_service import _safe_parameters, _strategy_config_fingerprint, build_strategy_plan_overview
from api.services.strategy_workspace_repository import StrategyWorkspaceError, StrategyWorkspaceRepository, mapping_id
from api.services.strategy_version_service import StrategyVersionError, _fingerprint as version_fingerprint, load_strategy_workspace_records


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _pick(value: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    source = _dict(value)
    return {key: source[key] for key in keys if key in source}


def _safe_config(value: Any) -> dict[str, Any]:
    return _safe_parameters(value if isinstance(value, dict) else {})


def _iso(now: datetime | None) -> str:
    stamp = now or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).isoformat()


def _fingerprint(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _evidence_kind(value: Any) -> str:
    """Map legacy validation labels onto the phase-two evidence vocabulary."""
    label = str(value or "").lower()
    if label in {"synthetic_proxy", "real_option_replay", "shadow_signal", "paper_fill", "live_fill"}:
        return label
    if "real_option" in label or "replay" in label:
        return "real_option_replay"
    if "shadow" in label:
        return "shadow_signal"
    if "paper" in label:
        return "paper_fill"
    if "live" in label:
        return "live_fill"
    return "synthetic_proxy"


def _version_row(plan_id: str, config: dict[str, Any], origin: str, source: str, created_at: Any, parent: str | None) -> dict[str, Any]:
    safe = _safe_config(config)
    config_hash = _strategy_config_fingerprint(safe) if safe else ""
    return {
        "version_id": mapping_id("version", plan_id, config_hash, origin, source),
        "plan_id": plan_id,
        "parent_version_id": parent,
        "config_hash": config_hash or None,
        "schema_version": "legacy_projection.v1",
        "engine_version": None,
        "config_snapshot": safe,
        "origin": origin,
        "source_ref": source,
        "created_at": created_at,
        "immutable": True,
    }


def _ensure_version(versions: dict[str, dict[str, Any]], **kwargs: Any) -> str | None:
    config = kwargs.get("config")
    if not isinstance(config, dict) or not config:
        return None
    row = _version_row(**kwargs)
    versions.setdefault(row["version_id"], row)
    return row["version_id"]


def _evidence(candidate_stable_id: str, candidate: dict[str, Any], version: dict[str, Any] | None) -> list[dict[str, Any]]:
    validation = _dict(candidate.get("validation"))
    if not validation:
        return []
    rows = _rows(validation.get("rows")) or [validation]
    output: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        kind = _evidence_kind(row.get("kind") or validation.get("mode"))
        evidence_key = _fingerprint({"candidate": candidate_stable_id, "kind": kind, "index": index, "row": row})
        metrics = _dict(row.get("metrics"))
        output.append({
            "evidence_id": mapping_id("evidence", candidate_stable_id, kind, index, evidence_key),
            "candidate_id": candidate_stable_id,
            "version_id": version.get("version_id") if version else None,
            "config_hash": version.get("config_hash") if version else None,
            "kind": kind,
            "dataset_id": row.get("dataset_id") or validation.get("dataset_id"),
            "engine_version": row.get("engine_version") or validation.get("engine_version"),
            "execution_model": validation.get("mode"),
            "windows": _pick(row, ("days", "train_days", "validation_days", "holdout_days")),
            "result": {
                **_pick(row, ("ok", "error")),
                **_pick(validation, ("passed", "selection_passed", "holdout_passed")),
                **_pick(metrics, ("closed_trades", "capital_return_pct", "avg_return_pct", "max_drawdown_usd", "max_consecutive_losses")),
            },
            "source_ref": f"legacy:candidate:{candidate.get('candidate_id')}:validation:{index}",
            "append_only": True,
        })
    return output


def _deployment(overview: dict[str, Any], release: dict[str, Any]) -> dict[str, Any]:
    activations: list[dict[str, Any]] = []
    for worker in _rows(overview.get("workers")):
        if not worker.get("instance_id") and not worker.get("observed_at"):
            continue
        session_id = mapping_id("session", worker.get("instance_id"), worker.get("account_id"), worker.get("observed_at"))
        actual_id = worker.get("release_id")
        activations.append({
            "activation_id": mapping_id("activation", session_id, actual_id, worker.get("config_hash"), worker.get("observed_at")),
            "session_id": session_id,
            "worker_target_id": worker.get("instance_id"),
            "release_id": actual_id,
            "actual_config_hash": worker.get("config_hash"),
            "loaded_at": worker.get("loaded_at"),
            "heartbeat_at": worker.get("observed_at"),
            "state": worker.get("state"),
            "version_comparison": worker.get("version_comparison"),
            "confirmed": worker.get("version_current") is True,
        })
    current = next((row for row in activations if row.get("state") == "recent"), activations[0] if activations else None)
    expected_id = release.get("release_id") or release.get("approval_id")
    if not expected_id:
        state = "not_published"
    elif current is None:
        state = "pending_worker_confirmation"
    elif current.get("confirmed"):
        state = "loaded"
    elif current.get("version_comparison") == "mismatch":
        state = "version_mismatch"
    else:
        state = "pending_worker_confirmation"
    return {"expected_release_id": expected_id, "actual_release_id": current.get("release_id") if current else None,
            "actual_config_hash": current.get("actual_config_hash") if current else None, "state": state,
            "activations": activations}


def _canonical_read_model(*, plan_id: str, current_version_id: str | None,
                          versions: dict[str, dict[str, Any]], evidence: list[dict[str, Any]],
                          releases: list[dict[str, Any]], deployment_requests: list[dict[str, Any]],
                          sessions: list[dict[str, Any]], activations: list[dict[str, Any]], deployment: dict[str, Any],
                          unresolved: list[Any], preferred_release: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the small, stable read model consumed by all strategy-center views.

    The legacy projection is intentionally kept beside this model while the UI is
    migrated.  A consumer can therefore use canonical IDs for relationships and
    still render the operational health fields that only the legacy monitor knows.
    """
    release = preferred_release or (releases[-1] if releases else None)
    version_id = str((release or {}).get("version_id") or current_version_id or "") or None
    version = versions.get(version_id or "")
    release_evidence_ids = {str(item) for item in ((release or {}).get("evidence_ids") or [])}
    version_evidence = [dict(row) for row in evidence
                        if (version_id and str(row.get("version_id") or "") == version_id)
                        or str(row.get("evidence_id") or "") in release_evidence_ids]
    activation = activations[-1] if activations else None
    session = next((row for row in reversed(sessions)
                    if activation and str(row.get("session_id") or "") == str(activation.get("session_id") or "")),
                   sessions[-1] if sessions else None)
    request = deployment_requests[-1] if deployment_requests else None
    expected_release_id = str((release or {}).get("release_id") or "") or None
    # A legacy worker heartbeat is kept in `deployment` for compatibility, but
    # it is not a canonical activation until the Worker has supplied a loaded
    # timestamp and the release linkage has been recorded.
    actual_release_id = str((activation or {}).get("release_id") or "") or None
    if not request and deployment.get("request"):
        request = dict(deployment["request"])
    request_status = str((request or {}).get("status") or (request or {}).get("state") or "") or None
    activation_loaded = bool(activation and activation.get("state") == "loaded" and activation.get("loaded_at"))
    # Runtime workers still report the legacy release fingerprint.  Prefer it
    # for the operational match while the immutable full version fingerprint
    # remains available as `current_release.version_config_hash`.
    expected_hash = str((release or {}).get("config_hash") or (release or {}).get("version_config_hash") or "") or None
    actual_hash = str((activation or {}).get("actual_config_hash") or "") or None
    if not release:
        lifecycle = "unpublished"
    elif request_status in {"requested", "accepted", "pending_load"} and not activation_loaded:
        lifecycle = "deployment_pending"
    elif activation_loaded and actual_release_id == expected_release_id and (not expected_hash or actual_hash == expected_hash):
        lifecycle = "running_current"
    elif actual_release_id:
        lifecycle = "running_previous_or_mismatch"
    else:
        lifecycle = "published_pending_activation"
    validation = "unknown"
    passed = [row for row in version_evidence if _dict(row.get("result")).get("passed") is True]
    failed = [row for row in version_evidence if _dict(row.get("result")).get("passed") is False]
    if passed:
        validation = "passed"
    elif failed:
        validation = "failed"
    elif version_evidence:
        validation = "recorded"
    return {
        "plan_id": plan_id,
        "current_version": dict(version) if version else None,
        "current_release": dict(release) if release else None,
        "current_activation": dict(activation) if activation else None,
        "current_session": dict(session) if session else None,
        "pending_deployment_request": dict(request) if request else None,
        "evidence": version_evidence,
        "validation_status": validation,
        "deployment_status": lifecycle,
        "expected_release_id": expected_release_id,
        "actual_release_id": actual_release_id,
        "expected_config_hash": expected_hash,
        "actual_config_hash": actual_hash,
        "unresolved_count": len(unresolved),
    }


def build_strategy_workspace_snapshot(*, owner_id: str, instance: str = "0dte", run_id: str | None = None,
                                      candidate_id: str | None = None, root: Path | None = None,
                                      now: datetime | None = None) -> dict[str, Any]:
    if candidate_id and not run_id:
        raise StrategyWorkspaceError("candidate_requires_run_id")
    try:
        inst = normalize_instance(instance)
    except Exception as exc:
        raise StrategyWorkspaceError("unsupported_instance") from exc
    base = (root or default_root()).resolve()
    if inst in {"0dte", "1dte"}:
        try:
            overview = build_strategy_plan_overview(owner_id=owner_id, instance=inst, root=base, now=now)
        except ValueError as exc:
            raise StrategyWorkspaceError(str(exc)) from exc
    else:
        overview = {"instance": inst, "owner_id": owner_id, "configuration": {"present": False, "parameters": {}, "release": {}},
                    "approval": {}, "workers": [], "notes": ["当前实例尚无统一计划配置投影。"]}
    repo = StrategyWorkspaceRepository(base, owner_id, inst if inst in {"0dte", "1dte"} else "0dte")
    # Swing research remains visible through this read-only graph, but its plan
    # configuration is explicitly unresolved until its native config is modeled.
    if inst == "stock_options_swing":
        repo.instance = inst
        repo.plan_id = mapping_id("plan", owner_id, inst, "default")
    plan_id = repo.plan_id
    configuration = _dict(overview.get("configuration"))
    parameters = _safe_config(configuration.get("parameters"))
    versions: dict[str, dict[str, Any]] = {}
    current_version_id = _ensure_version(versions, plan_id=plan_id, config=parameters, origin="legacy_live_worker_config",
                                          source=f"data/owners/{owner_id}/qqq_{inst}/live_worker_config.json",
                                          created_at=overview.get("generated_at"), parent=None)
    draft_raw = repo.scoped(f"strategy_plans/{inst}/draft.json", legacy_fallback=False) if inst in {"0dte", "1dte"} else {}
    draft = {"draft_id": mapping_id("draft", plan_id), "plan_id": plan_id, "revision": draft_raw.get("revision", 0),
             "base_revision": draft_raw.get("base_revision"), "base_version_id": current_version_id,
             "changes": _safe_config(draft_raw.get("changes")), "mutable": True}
    runs = repo.runs() if inst in {"0dte", "1dte"} else []
    if run_id:
        selected = next((row for row in runs if str(row.get("run_id")) == str(run_id)), None)
        if selected is None:
            raise StrategyWorkspaceError("run_not_found", 404)
        runs = [selected]
    experiments: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []
    selected_candidate: str | None = None
    unresolved = list(repo.issues)
    canonical_versions: dict[str, dict[str, Any]] = {}
    canonical_evidence: dict[str, dict[str, Any]] = {}
    canonical_releases: list[dict[str, Any]] = []
    canonical_deployment_requests: list[dict[str, Any]] = []
    canonical_activations: list[dict[str, Any]] = []
    canonical_sessions: list[dict[str, Any]] = []
    canonical_feedback: list[dict[str, Any]] = []
    canonical_migration_reports: list[dict[str, Any]] = []
    canonical_operation_journals: list[dict[str, Any]] = []
    try:
        canonical = load_strategy_workspace_records(owner_id=owner_id, instance=inst, root=base)
        canonical_versions = {str(row.get("version_id")): row for row in canonical.get("versions", []) if row.get("version_id")}
        canonical_evidence = {str(row.get("evidence_id")): row for row in canonical.get("evidence", []) if row.get("evidence_id")}
        canonical_releases = _rows(canonical.get("releases"))
        canonical_deployment_requests = _rows(canonical.get("deployment_requests"))
        canonical_sessions = _rows(canonical.get("sessions"))
        canonical_activations = _rows(canonical.get("activations"))
        canonical_feedback = _rows(canonical.get("feedback"))
        canonical_migration_reports = _rows(canonical.get("migration_reports"))
        canonical_operation_journals = _rows(canonical.get("operation_journals"))
        versions.update(canonical_versions)
        if current_version_id and canonical_versions:
            source = f"data/owners/{owner_id}/qqq_{inst}/live_worker_config.json"
            saved = repo.scoped(f"qqq_{inst}/live_worker_config.json", legacy_fallback=True)
            saved_config = _dict(saved.get("strategy_config"))
            # A migrated config keeps its ledger identity. Matching the full
            # config prevents evidence from following a changed legacy file.
            matching = [row for row in canonical_versions.values()
                        if row.get("plan_id") == plan_id and row.get("source_ref") == source
                        and saved_config and row.get("config_hash") == version_fingerprint(saved_config)
                        and parameters == _safe_config(saved_config)]
            if len(matching) == 1:
                current_version_id = str(matching[0]["version_id"])
                draft["base_version_id"] = current_version_id
            elif len(matching) > 1:
                unresolved.append({"code": "current_version_ambiguous", "source": source})
    except StrategyVersionError as exc:
        unresolved.append({"code": "strategy_record_store_unreadable", "source": str(exc)})
    for run in runs:
        legacy_run_id = str(run.get("run_id") or "")
        request = _dict(run.get("request"))
        experiment_id = mapping_id("experiment", owner_id, inst, legacy_run_id)
        input_config = _dict(_dict(run.get("data_quality")).get("current_config")).get("strategy_config")
        input_version_id = _ensure_version(versions, plan_id=plan_id, config=input_config, origin="legacy_experiment_input",
                                           source=f"run:{legacy_run_id}:data_quality.current_config", created_at=run.get("created_at"), parent=current_version_id) or current_version_id
        experiments.append({"experiment_id": experiment_id, "plan_id": plan_id, "input_version_id": input_version_id,
                            "kind": request.get("validation_mode") or "synthetic_proxy",
                            "request_snapshot": _pick(request, ("strategy_variant", "candidate_generator", "research_dimension", "validation_windows_days", "kline", "rth_only")),
                            "dataset_id": request.get("dataset_id"), "engine_version": run.get("engine_version"),
                            "legacy_run_id": legacy_run_id, "created_at": run.get("created_at")})
        for raw in _rows(run.get("candidates")):
            legacy_candidate_id = str(raw.get("candidate_id") or "")
            if not legacy_candidate_id:
                unresolved.append(f"研究记录 {legacy_run_id} 存在缺少 candidate_id 的候选。")
                continue
            stable_candidate_id = mapping_id("candidate", owner_id, inst, legacy_run_id, legacy_candidate_id)
            candidate_config = _safe_config(raw.get("strategy_config"))
            explicit_version_id = str(raw.get("strategy_version_id") or raw.get("version_id") or "")
            if explicit_version_id and explicit_version_id in canonical_versions:
                version_id = explicit_version_id
            else:
                version_id = _ensure_version(versions, plan_id=plan_id, config=candidate_config, origin="legacy_candidate_snapshot",
                                             source=f"run:{legacy_run_id}:candidate:{legacy_candidate_id}", created_at=raw.get("created_at") or run.get("created_at"), parent=input_version_id) or input_version_id
            version = versions.get(version_id or "")
            candidates.append({"candidate_id": stable_candidate_id, "experiment_id": experiment_id, "version_id": version_id,
                               "legacy_run_id": legacy_run_id, "legacy_candidate_id": legacy_candidate_id,
                               "title": raw.get("title"), "generator": request.get("candidate_generator"),
                               "created_at": raw.get("created_at") or run.get("created_at"),
                               "validation": _pick(_dict(raw.get("validation")), ("passed", "mode", "selection_passed", "holdout_passed"))})
            linked_evidence_ids = raw.get("evidence_ids") if isinstance(raw.get("evidence_ids"), list) else []
            linked_evidence = [canonical_evidence[str(item)] for item in linked_evidence_ids if str(item) in canonical_evidence]
            evidence.extend(linked_evidence if linked_evidence else _evidence(stable_candidate_id, raw, version))
            if run_id and candidate_id and legacy_candidate_id == str(candidate_id):
                selected_candidate = stable_candidate_id
    if run_id and candidate_id and selected_candidate is None:
        raise StrategyWorkspaceError("candidate_not_found", 404)
    projected_evidence_ids = {row["evidence_id"] for row in evidence}
    evidence.extend(dict(row) for key, row in canonical_evidence.items() if key not in projected_evidence_ids)
    release = _dict(configuration.get("release"))
    approval = _dict(overview.get("approval"))
    releases: list[dict[str, Any]] = [dict(row) for row in canonical_releases]
    legacy_release_id = str(release.get("release_id") or release.get("approval_id") or "")
    canonical_legacy_ids = {str(row.get("legacy_release_id") or row.get("release_id") or "") for row in releases}
    if legacy_release_id and legacy_release_id not in canonical_legacy_ids:
        approved_legacy = str(release.get("candidate_id") or approval.get("candidate_id") or "")
        approval_run = str(release.get("run_id") or approval.get("run_id") or "")
        matching_candidates = [
            row for row in candidates
            if row.get("legacy_candidate_id") == approved_legacy
            and (not approval_run or row.get("legacy_run_id") == approval_run)
        ]
        approved = matching_candidates[0] if len(matching_candidates) == 1 else None
        if not approved_legacy:
            unresolved.append({"code": "release_candidate_unresolved", "source": legacy_release_id})
        elif not matching_candidates:
            unresolved.append({"code": "release_candidate_unresolved", "source": legacy_release_id})
        elif len(matching_candidates) > 1:
            unresolved.append({"code": "release_candidate_ambiguous", "source": legacy_release_id})
        if not configuration.get("account_id"):
            unresolved.append({"code": "release_account_unresolved", "source": legacy_release_id})
        release_evidence = [row["evidence_id"] for row in evidence if approved and row.get("candidate_id") == approved.get("candidate_id")]
        releases.append({"release_id": mapping_id("release", owner_id, inst, legacy_release_id), "legacy_release_id": legacy_release_id,
                         "plan_id": plan_id, "version_id": approved.get("version_id") if approved else None,
                         "owner_id": owner_id, "account_id": configuration.get("account_id"),
                         "execution_environment": "paper" if configuration.get("dry_run") is True else "live" if configuration.get("dry_run") is False else None,
                         "approval_id": approval.get("approval_id") or release.get("approval_id"), "evidence_ids": release_evidence,
                         "created_at": release.get("published_at") or approval.get("approved_at"), "immutable": True})
    unresolved.extend(repo.issues)
    unique_unresolved: list[Any] = []
    seen_unresolved: set[str] = set()
    for item in unresolved:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
        if key not in seen_unresolved:
            seen_unresolved.add(key)
            unique_unresolved.append(item)
    deployment = _deployment(overview, release)
    if canonical_activations:
        deployment["activations"] = [dict(row) for row in canonical_activations]
        current_activation = canonical_activations[-1]
        deployment["actual_release_id"] = current_activation.get("release_id")
        deployment["actual_config_hash"] = current_activation.get("actual_config_hash")
        if current_activation.get("state") == "loaded":
            deployment["state"] = "loaded"
    preferred_release = next(
        (row for row in releases if legacy_release_id and str(row.get("legacy_release_id") or "") == legacy_release_id),
        (canonical_releases[-1] if canonical_releases else (releases[-1] if releases else None)),
    )
    if preferred_release:
        deployment["expected_release_id"] = preferred_release.get("legacy_release_id") or preferred_release.get("release_id")
    canonical_read_model = _canonical_read_model(
        plan_id=plan_id, current_version_id=current_version_id, versions=versions,
        evidence=evidence, releases=releases,
        deployment_requests=canonical_deployment_requests,
        sessions=canonical_sessions, activations=canonical_activations, deployment=deployment,
        unresolved=unique_unresolved, preferred_release=preferred_release,
    )
    return {"ok": True, "schema": "strategy_workspace.snapshot.v1", "read_only": True, "generated_at": _iso(now),
            "owner_id": owner_id, "instance": inst,
            "selection": {"run_id": run_id, "candidate_id": selected_candidate},
            "plan": {"plan_id": plan_id, "owner_id": owner_id, "instance": inst, "name": f"{inst} legacy strategy plan",
                     "strategy_family": parameters.get("strategy_variant"), "symbol_or_universe": parameters.get("symbol"),
                     "current_version_id": current_version_id},
            "draft": draft, "versions": list(versions.values()), "experiments": experiments, "candidates": candidates,
            "evidence": evidence, "releases": releases, "deployment": deployment,
            "deployment_requests": canonical_deployment_requests,
            "runtime_activations": canonical_activations,
            "worker_sessions": canonical_sessions,
            "execution_feedback": canonical_feedback,
            "migration_reports": canonical_migration_reports,
            "operation_journals": canonical_operation_journals,
            "canonical": canonical_read_model,
            "migration": {"read_only": True,
                          "source_files": [f"data/owners/{owner_id}/qqq_{inst}/live_worker_config.json",
                                           f"data/owners/{owner_id}/agent_strategy_lab/runs.json",
                                           f"data/owners/{owner_id}/agent_strategy_lab/plan_runs/*.json",
                                           f"data/owners/{owner_id}/agent_strategy_lab/approvals.json"],
                          "legacy_counts": {"experiments": len(experiments), "candidates": len(candidates), "evidence": len(evidence), "releases": len(releases), "deployment_requests": len(canonical_deployment_requests), "runtime_activations": len(canonical_activations), "execution_feedback": len(canonical_feedback), "migration_reports": len(canonical_migration_reports), "operation_journals": len(canonical_operation_journals)},
                          "unresolved": unique_unresolved},
            "legacy_projection": {"plan_overview": overview,
                                  "configuration": _pick(configuration, ("present", "account_id", "dry_run", "config_hash", "modified_since_release")),
                                  "notes": [str(item) for item in (overview.get("notes") or []) if isinstance(item, str)]}}


def build_strategy_workspace_overview(*, owner_id: str, root: Path | None = None,
                                      now: datetime | None = None) -> dict[str, Any]:
    """Build the owner-scoped cross-instance strategy-center read model.

    Each row is derived from the same immutable snapshot used by the plan and
    lab pages.  A broken or unavailable instance is represented as an attention
    row so one data source cannot hide another strategy's failure.
    """
    base = (root or default_root()).resolve()
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for inst in ("0dte", "1dte"):
        try:
            snapshot = build_strategy_workspace_snapshot(owner_id=owner_id, instance=inst, root=base, now=now)
            canonical = _dict(snapshot.get("canonical"))
            plan = _dict(snapshot.get("plan"))
            release = _dict(canonical.get("current_release"))
            version = _dict(canonical.get("current_version"))
            version_config = _dict(version.get("config_snapshot"))
            activation = _dict(canonical.get("current_activation"))
            unresolved = int(canonical.get("unresolved_count") or len(snapshot.get("migration", {}).get("unresolved") or []))
            policy = _dict(release.get("evidence_policy"))
            blockers: list[str] = []
            if unresolved:
                blockers.append(f"unresolved:{unresolved}")
            if canonical.get("deployment_status") in {"running_previous_or_mismatch", "deployment_pending"}:
                blockers.append(str(canonical.get("deployment_status")))
            if canonical.get("validation_status") == "failed":
                blockers.append("validation_failed")
            if policy.get("status") == "failed":
                blockers.append("evidence_policy_failed")
            rows.append({
                "instance": inst,
                "plan_id": plan.get("plan_id"),
                "strategy_family": plan.get("strategy_family") or version_config.get("strategy_variant"),
                "symbol_or_universe": plan.get("symbol_or_universe") or version_config.get("symbol"),
                "account_id": release.get("account_id") or _dict(_dict(snapshot.get("legacy_projection")).get("configuration")).get("account_id"),
                "execution_environment": release.get("execution_environment"),
                "version_id": version.get("version_id"),
                "release_id": release.get("legacy_release_id") or release.get("release_id"),
                "actual_release_id": canonical.get("actual_release_id"),
                "activation_id": activation.get("activation_id"),
                "validation_status": canonical.get("validation_status") or "unknown",
                "deployment_status": canonical.get("deployment_status") or "unpublished",
                "evidence_policy_status": policy.get("status") or "not_checked",
                "unresolved_count": unresolved,
                "attention_reasons": blockers,
                "generated_at": snapshot.get("generated_at"),
            })
        except Exception as exc:
            errors.append({"instance": inst, "code": "workspace_snapshot_unavailable", "detail": str(exc)})
            rows.append({
                "instance": inst,
                "plan_id": None,
                "strategy_family": None,
                "symbol_or_universe": None,
                "account_id": None,
                "execution_environment": None,
                "version_id": None,
                "release_id": None,
                "actual_release_id": None,
                "activation_id": None,
                "validation_status": "unknown",
                "deployment_status": "unavailable",
                "evidence_policy_status": "unknown",
                "unresolved_count": 1,
                "attention_reasons": ["workspace_snapshot_unavailable"],
                "generated_at": _iso(now),
            })
    attention = sum(1 for row in rows if row.get("attention_reasons"))
    running = sum(1 for row in rows if row.get("deployment_status") == "running_current")
    published = sum(1 for row in rows if row.get("release_id"))
    return {
        "ok": not errors,
        "schema": "strategy_workspace.overview.v1",
        "read_only": True,
        "owner_id": owner_id,
        "generated_at": _iso(now),
        "summary": {
            "instances": len(rows),
            "published": published,
            "running_current": running,
            "attention": attention,
            "unresolved": sum(int(row.get("unresolved_count") or 0) for row in rows),
        },
        "strategies": rows,
        "errors": errors,
    }
