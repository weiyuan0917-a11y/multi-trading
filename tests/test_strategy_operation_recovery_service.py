import json
from pathlib import Path

from api.services.strategy_operation_recovery_service import reconcile_strategy_operation_journal
from api.services.strategy_version_service import (
    append_operation_journal_event,
    append_release,
    create_strategy_version,
    load_strategy_workspace_records,
)


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def test_deployment_recovery_rebuilds_missing_canonical_request_from_control_file(tmp_path):
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-a", config={"strategy_variant": "gamma_pro"},
        origin="test", operation="approval_release", source_ref="approval:rel-1", idempotency_key="version:rel-1", root=tmp_path,
    )
    control_path = tmp_path / "data/owners/alice/qqq_0dte/strategy_release_control.json"
    _write(control_path, {
        "request_id": "req-recover", "state": "requested", "requested_at": "2026-10-14T10:00:00+00:00",
        "requested_by": "alice", "expected_release_id": "rel-1", "expected_config_hash": "hash",
        "previous_release_id": "rel-0", "position_policy": "preserve_owned_positions",
    })
    append_operation_journal_event(
        owner_id="alice", instance="0dte", operation_id="req-recover", operation="deployment_switch",
        status="applying", stage="control_file_requested", details={
            "request_id": "req-recover", "control_paths": [str(control_path)], "strategy_version_id": version["version_id"],
            "canonical_release_id": "rel-1", "expected_config_hash": "hash", "previous_release_id": "rel-0",
            "position_policy": "preserve_owned_positions",
        }, idempotency_key="deployment_switch:req-recover:control_file_requested:applying", root=tmp_path,
    )

    inspection = reconcile_strategy_operation_journal(owner_id="alice", instance="0dte", root=tmp_path, persist=False)
    assert inspection["unresolved_count"] == 1
    assert not load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["deployment_requests"]
    result = reconcile_strategy_operation_journal(owner_id="alice", instance="0dte", root=tmp_path)

    assert result["recovered_count"] == 1
    assert result["unresolved_count"] == 0
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert records["deployment_requests"][0]["request_id"] == "req-recover"
    assert records["operation_journals"][0]["status"] == "recovered"


def test_approval_recovery_marks_missing_compatibility_file_without_guessing(tmp_path):
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-a", config={"strategy_variant": "gamma_pro"},
        origin="approval_release", operation="approval_release", source_ref="approval:rel-2", idempotency_key="version:rel-2", root=tmp_path,
    )
    release = append_release(
        owner_id="alice", instance="0dte", version_id=version["version_id"], legacy_release_id="rel-2",
        plan_id="plan-a", approval_id="rel-2", candidate_id="candidate-a", account_id="paper",
        broker_provider="test", execution_environment="paper", evidence_ids=[], config_hash="hash",
        source_ref="approval:rel-2", idempotency_key="release:rel-2", root=tmp_path,
    )
    base = tmp_path / "data/owners/alice/qqq_0dte"
    config_path = base / "live_worker_config.json"
    draft_path = base / "agent_strategy_lab_approved_draft.json"
    approvals_path = tmp_path / "data/owners/alice/agent_strategy_lab/approvals.json"
    _write(config_path, {"strategy_release": {"release_id": "rel-2"}})
    _write(draft_path, {"approval_id": "rel-2"})
    _write(approvals_path, {"approvals": [{"approval_id": "rel-2"}]})
    append_operation_journal_event(
        owner_id="alice", instance="0dte", operation_id="rel-2", operation="approval_publish",
        status="applying", stage="approved_draft", details={
            "approval_id": "rel-2", "run_id": "run-a", "operation_owner": "alice",
            "strategy_version_id": version["version_id"], "canonical_release_id": release["release_id"],
            "live_config_path": str(config_path), "approved_draft_path": str(draft_path), "approvals_path": str(approvals_path),
        }, idempotency_key="approval_publish:rel-2:approved_draft:applying", root=tmp_path,
    )

    result = reconcile_strategy_operation_journal(owner_id="alice", instance="0dte", root=tmp_path)

    assert result["recovered_count"] == 0
    assert result["unresolved_count"] == 1
    assert "run_history" in result["operations"][0]["missing"]
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert records["operation_journals"][0]["status"] == "recovery_required"


def test_recovery_inspection_is_read_only(tmp_path):
    append_operation_journal_event(
        owner_id="alice", instance="0dte", operation_id="unknown-1", operation="unknown",
        status="applying", stage="started", details={}, idempotency_key="unknown-1:start", root=tmp_path,
    )
    before = len(load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["operation_journal_events"])
    result = reconcile_strategy_operation_journal(owner_id="alice", instance="0dte", root=tmp_path, persist=False)
    after = len(load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["operation_journal_events"])
    assert result["unresolved_count"] == 1
    assert before == after


def test_recovery_route_is_owner_scoped_and_read_only(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from unittest.mock import patch

    from api.routers.agent_strategy_lab import router
    from api.routers.local_owner import LocalIdentity

    app = FastAPI()
    app.include_router(router)
    identity = LocalIdentity("alice", "premium", "user", False, "test")
    with patch("api.routers.agent_strategy_lab.require_local_identity", return_value=identity), \
         patch("api.services.agent_strategy_lab_service.default_root", return_value=tmp_path):
        response = TestClient(app).get("/agent-strategy-lab/workspace-recovery?instance=0dte")
    assert response.status_code == 200
    assert response.json()["owner_id"] == "alice"


def test_evidence_policy_config_routes_read_and_write_with_entitlement(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from unittest.mock import patch

    from api.routers.agent_strategy_lab import router
    from api.routers.local_owner import LocalIdentity

    app = FastAPI()
    app.include_router(router)
    identity = LocalIdentity("alice", "premium", "user", False, "test")
    with patch("api.routers.agent_strategy_lab.require_local_identity", return_value=identity), \
         patch("api.routers.agent_strategy_lab.require_entitlement", return_value=identity), \
         patch("api.services.agent_strategy_lab_service.default_root", return_value=tmp_path):
        client = TestClient(app)
        response = client.get("/agent-strategy-lab/workspace-evidence-policy/config?instance=0dte")
        assert response.status_code == 200
        assert response.json()["default"]["max_age_days"] == 30
        response = client.put("/agent-strategy-lab/workspace-evidence-policy/config", json={
            "instance": "0dte",
            "expected_revision": response.json()["revision"],
            "policy": {"default": {"max_age_days": 14, "minimum_evidence_count": 1,
                                     "require_passed": True, "accepted_kinds": ["paper_fill"]}},
        })
        assert response.status_code == 200
        assert response.json()["config"]["default"]["max_age_days"] == 14

