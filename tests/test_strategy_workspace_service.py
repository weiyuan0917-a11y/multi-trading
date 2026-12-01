import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from api.services.strategy_workspace_service import StrategyWorkspaceError, build_strategy_workspace_overview, build_strategy_workspace_snapshot
from api.services.strategy_version_service import append_evidence, append_release, append_runtime_activation, create_strategy_version


NOW = datetime(2026, 10, 13, 8, 0, tzinfo=timezone.utc)


def write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def seed(root: Path, owner: str = "alice") -> None:
    config = {"owner_id": owner, "account_id": "paper-1", "dry_run": True,
              "strategy_config": {"symbol": "QQQ.US", "strategy_variant": "morning_strangle",
                                  "max_trades_per_day": 2, "option_flow_db_path": "private"},
              "strategy_release": {"release_id": "release-1", "candidate_id": "plan_2", "config_hash": "release-hash"}}
    write(root / f"data/owners/{owner}/qqq_0dte/live_worker_config.json", config)
    run = {"owner_id": owner, "instance": "0dte", "run_id": "run-a", "created_at": "2026-10-12T10:00:00Z",
           "request": {"owner_id": owner, "instance": "0dte", "strategy_variant": "morning_strangle", "validation_mode": "real_option_walk_forward", "validation_windows_days": [60]},
           "data_quality": {"current_config": {"strategy_config": config["strategy_config"]}},
           "candidates": [{"candidate_id": "plan_2", "title": "候选 A", "strategy_config": {**config["strategy_config"], "max_trades_per_day": 3},
                           "validation": {"passed": True, "mode": "real_option_walk_forward", "rows": [{"days": 60, "ok": True, "metrics": {"closed_trades": 10, "capital_return_pct": 2.5}}]}}]}
    write(root / f"data/owners/{owner}/agent_strategy_lab/runs.json", {"runs": [run]})
    write(root / f"data/owners/{owner}/agent_strategy_lab/approvals.json", {"approvals": [{"owner_id": owner, "instance": "0dte", "approval_id": "release-1", "candidate_id": "plan_2", "run_id": "run-a", "approved_at": "2026-10-12T11:00:00Z"}]})
    write(root / f".qqq_0dte_live_worker.runtime.json", {"owner_id": owner, "account_id": "paper-1", "broker_provider": "test", "strategy_release_release_id": "release-1", "strategy_release_config_hash": "release-hash", "last_loop_at": "2026-10-13T07:59:00Z"})


def test_snapshot_is_stable_read_only_and_relates_candidate_to_evidence(tmp_path):
    seed(tmp_path)
    before = {str(path.relative_to(tmp_path)): path.read_bytes() for path in tmp_path.rglob("*.json")}
    first = build_strategy_workspace_snapshot(owner_id="alice", instance="0dte", root=tmp_path, now=NOW, run_id="run-a", candidate_id="plan_2")
    second = build_strategy_workspace_snapshot(owner_id="alice", instance="0dte", root=tmp_path, now=NOW, run_id="run-a", candidate_id="plan_2")
    assert first["schema"] == "strategy_workspace.snapshot.v1"
    assert first["read_only"] is True
    assert first["plan"]["plan_id"] == second["plan"]["plan_id"]
    assert first["selection"]["candidate_id"] == first["candidates"][0]["candidate_id"]
    assert first["candidates"][0]["version_id"] in {row["version_id"] for row in first["versions"]}
    assert first["evidence"][0]["candidate_id"] == first["candidates"][0]["candidate_id"]
    assert first["evidence"][0]["kind"] == "real_option_replay"
    assert first["releases"][0]["version_id"] == first["candidates"][0]["version_id"]
    assert first["canonical"]["current_release"]["release_id"] == first["releases"][0]["release_id"]
    assert first["canonical"]["current_version"]["version_id"] == first["releases"][0]["version_id"]
    assert first["legacy_projection"]["plan_overview"]["schema"] == "strategy_plan.overview.v1"
    assert first["canonical"]["deployment_status"] == "published_pending_activation"
    assert first["deployment"]["state"] == "pending_worker_confirmation"
    assert "private" not in json.dumps(first)
    assert before == {str(path.relative_to(tmp_path)): path.read_bytes() for path in tmp_path.rglob("*.json")}


def test_candidate_identity_is_scoped_to_run_and_owner(tmp_path):
    seed(tmp_path)
    with pytest.raises(StrategyWorkspaceError, match="candidate_requires_run_id"):
        build_strategy_workspace_snapshot(owner_id="alice", instance="0dte", candidate_id="plan_2", root=tmp_path)
    with pytest.raises(StrategyWorkspaceError, match="candidate_not_found"):
        build_strategy_workspace_snapshot(owner_id="alice", instance="0dte", run_id="run-a", candidate_id="same-name", root=tmp_path)
    with pytest.raises(StrategyWorkspaceError, match="run_not_found"):
        build_strategy_workspace_snapshot(owner_id="bob", instance="0dte", run_id="run-a", root=tmp_path)


def test_canonical_activation_uses_legacy_runtime_hash_for_loaded_status(tmp_path):
    seed(tmp_path)
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-alice-0dte",
        config={"symbol": "QQQ.US", "strategy_variant": "morning_strangle"},
        origin="test", source_ref="test", operation="submit", idempotency_key="version-1", root=tmp_path,
    )
    evidence = append_evidence(
        owner_id="alice", instance="0dte", version_id=version["version_id"], candidate_id="candidate-a",
        kind="paper_fill", result={"passed": True}, source_ref="test", idempotency_key="evidence-1", root=tmp_path,
    )
    release = append_release(
        owner_id="alice", instance="0dte", version_id=version["version_id"], legacy_release_id="release-1",
        plan_id=version["plan_id"], approval_id="release-1", candidate_id="candidate-a", account_id="paper-1",
        broker_provider="test", execution_environment="paper", evidence_ids=[evidence["evidence_id"]],
        config_hash="release-hash", source_ref="test", idempotency_key="release-1", root=tmp_path,
    )
    append_runtime_activation(
        owner_id="alice", instance="0dte", version_id=version["version_id"], release_id=release["release_id"],
        legacy_release_id="release-1", session_id="session-1", worker_target_id="worker-1",
        actual_config_hash="release-hash", loaded_at="2026-10-13T07:59:00Z", heartbeat_at="2026-10-13T07:59:30Z",
        idempotency_key="activation-1", root=tmp_path,
    )
    result = build_strategy_workspace_snapshot(owner_id="alice", instance="0dte", root=tmp_path, now=NOW)
    assert result["canonical"]["deployment_status"] == "running_current"
    assert result["canonical"]["current_activation"]["release_id"] == release["release_id"]


def test_unreadable_legacy_record_is_reported_without_fallback_or_repair(tmp_path):
    seed(tmp_path)
    path = tmp_path / "data/owners/alice/agent_strategy_lab/runs.json"
    path.write_text("{broken", encoding="utf-8")
    result = build_strategy_workspace_snapshot(owner_id="alice", instance="0dte", root=tmp_path, now=NOW)
    assert result["experiments"] == []
    assert any(item["code"] == "source_unreadable" for item in result["migration"]["unresolved"] if isinstance(item, dict))
    assert path.read_text(encoding="utf-8") == "{broken"


def test_migrated_unpublished_config_uses_ledger_identity_and_its_evidence(tmp_path):
    from api.services.strategy_workspace_migration_service import reconcile_strategy_workspace

    path = tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json"
    config = {"symbol": "QQQ.US", "strategy_variant": "morning_strangle", "max_trades_per_day": 2}
    write(path, {"owner_id": "alice", "account_id": "paper-1", "strategy_config": config})
    migrated = reconcile_strategy_workspace(owner_id="alice", instance="0dte", root=tmp_path, dry_run=False, now=NOW)
    version_id = next(row["target_id"] for row in migrated["actions"] if row["kind"] == "version")
    evidence = append_evidence(owner_id="alice", instance="0dte", version_id=version_id, candidate_id=None,
                               kind="paper_fill", result={"passed": True}, source_ref="test",
                               idempotency_key="current-evidence", root=tmp_path)
    before = {str(p): p.read_bytes() for p in tmp_path.rglob("*.json")}
    result = build_strategy_workspace_snapshot(owner_id="alice", instance="0dte", root=tmp_path, now=NOW)
    assert result["plan"]["current_version_id"] == version_id
    assert result["draft"]["base_version_id"] == version_id
    assert result["canonical"]["current_version"]["version_id"] == version_id
    assert result["canonical"]["evidence"][0]["evidence_id"] == evidence["evidence_id"]
    assert result["canonical"]["validation_status"] == "passed"
    assert result["canonical"]["deployment_status"] == "unpublished"
    assert before == {str(p): p.read_bytes() for p in tmp_path.rglob("*.json")}

    write(path, {"owner_id": "alice", "account_id": "paper-1",
                 "strategy_config": {**config, "max_trades_per_day": 3}})
    changed = build_strategy_workspace_snapshot(owner_id="alice", instance="0dte", root=tmp_path, now=NOW)
    assert changed["canonical"]["current_version"]["version_id"] != version_id
    assert changed["canonical"]["validation_status"] == "unknown"
    assert changed["canonical"]["evidence"] == []


def test_workspace_overview_aggregates_instances_and_surfaces_attention(monkeypatch, tmp_path):
    def fake_snapshot(*, owner_id, instance, root, now):
        if instance == "1dte":
            raise StrategyWorkspaceError("workspace_snapshot_unavailable")
        return {
            "generated_at": "2026-10-13T08:00:00+00:00",
            "plan": {"plan_id": "plan-0dte", "strategy_family": "morning_strangle", "symbol_or_universe": "QQQ.US"},
            "legacy_projection": {"configuration": {"account_id": "paper-1"}},
            "canonical": {
                "current_version": {"version_id": "version-1"},
                "current_release": {"release_id": "release-1", "account_id": "paper-1", "execution_environment": "paper", "evidence_policy": {"status": "passed"}},
                "current_activation": {"activation_id": "activation-1"},
                "validation_status": "passed", "deployment_status": "running_current",
                "actual_release_id": "release-1", "unresolved_count": 0,
            },
            "migration": {"unresolved": []},
        }

    monkeypatch.setattr("api.services.strategy_workspace_service.build_strategy_workspace_snapshot", fake_snapshot)
    result = build_strategy_workspace_overview(owner_id="alice", root=tmp_path, now=NOW)
    assert result["schema"] == "strategy_workspace.overview.v1"
    assert result["ok"] is False
    assert result["summary"] == {"instances": 2, "published": 1, "running_current": 1, "attention": 1, "unresolved": 1}
    assert result["strategies"][0]["deployment_status"] == "running_current"
    assert result["strategies"][1]["attention_reasons"] == ["workspace_snapshot_unavailable"]


def test_workspace_snapshot_route_is_owner_scoped_and_read_only(tmp_path):
    if importlib.util.find_spec("exchange_calendars") is None:
        pytest.skip("optional exchange_calendars dependency is not installed")

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from unittest.mock import patch

    from api.routers.agent_strategy_lab import router
    from api.routers.local_owner import LocalIdentity

    seed(tmp_path)
    app = FastAPI()
    app.include_router(router)
    identity = LocalIdentity("alice", "premium", "user", False, "test")
    with patch("api.routers.agent_strategy_lab.require_local_identity", return_value=identity), \
         patch("api.services.strategy_workspace_service.default_root", return_value=tmp_path):
        client = TestClient(app)
        response = client.get("/agent-strategy-lab/workspace-snapshot?instance=0dte&run_id=run-a&candidate_id=plan_2")
        assert response.status_code == 200
        assert response.json()["owner_id"] == "alice"
        overview = client.get("/agent-strategy-lab/workspace-overview")
        assert overview.status_code == 200
        assert overview.json()["schema"] == "strategy_workspace.overview.v1"
        assert client.post("/agent-strategy-lab/workspace-snapshot", json={}).status_code == 405
