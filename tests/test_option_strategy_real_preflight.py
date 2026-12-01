import json
from datetime import datetime, timezone

import pytest

from api.services.strategy_workspace_migration_service import reconcile_strategy_workspace
from scripts.option_strategy_real_preflight import build_preflight


NOW = datetime(2026, 10, 14, 8, 0, tzinfo=timezone.utc)


def seed(root, *, migrate_1dte=True):
    for instance in ("0dte", "1dte"):
        path = root / f"data/owners/alice/qqq_{instance}/live_worker_config.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"owner_id": "alice", "account_id": "paper-1", "broker_provider": "test",
                                    "dry_run": True, "paper_account": instance == "0dte", "api_key": "private-key",
                                    "strategy_config": {"symbol": "QQQ.US", "strategy_variant": "morning_strangle"}}), encoding="utf-8")
        if instance == "0dte" or migrate_1dte:
            reconcile_strategy_workspace(owner_id="alice", instance=instance, root=root, dry_run=False, now=NOW)


def test_preflight_is_read_only_and_does_not_equate_migration_with_paper_readiness(tmp_path):
    seed(tmp_path)
    before = {str(path): path.read_bytes() for path in tmp_path.rglob("*.json")}
    report = build_preflight(root=tmp_path, owner_id="alice", now=NOW)
    assert before == {str(path): path.read_bytes() for path in tmp_path.rglob("*.json")}
    assert report["input_stability"]["unchanged"] is True
    assert report["data_integrity_passed"] is True
    assert report["end_to_end_accepted"] is False
    assert "private-key" not in json.dumps(report)
    zero, one = report["instances"]
    assert zero["account"]["paper_declared"] is True
    assert zero["paper_release_preparation"]["status"] == "blocked"
    assert "passed_evidence_required" in zero["paper_release_preparation"]["blockers"]
    assert one["account"]["dry_run"] is True
    assert "paper_account_not_declared" in one["paper_release_preparation"]["blockers"]
    assert all(row["deployment"]["worker_current_confirmed"] is False for row in report["instances"])


def test_preflight_ignores_refreshing_worker_telemetry(tmp_path):
    seed(tmp_path)
    runtime = tmp_path / "data" / "owners" / "alice" / "worker_instances" / "active" / "runtime.json"
    runtime.parent.mkdir(parents=True)
    runtime.write_text(json.dumps({"heartbeat": "first"}), encoding="utf-8")
    first = build_preflight(root=tmp_path, owner_id="alice", now=NOW)
    runtime.write_text(json.dumps({"heartbeat": "second"}), encoding="utf-8")
    second = build_preflight(root=tmp_path, owner_id="alice", now=NOW)
    assert first["input_stability"]["unchanged"] is True
    assert second["input_stability"]["unchanged"] is True


def test_pending_migration_blocks_acceptance_even_without_unresolved_records(tmp_path):
    seed(tmp_path, migrate_1dte=False)
    report = build_preflight(root=tmp_path, owner_id="alice", now=NOW)
    one = report["instances"][1]
    assert one["migration"]["summary"]["unresolved"] == 0
    assert one["migration"]["summary"]["planned"] == 1
    assert one["current_version"]["persisted"] is False
    assert "migration_pending" in one["data_integrity"]["blockers"]
    assert report["data_integrity_passed"] is False


def test_preflight_rejects_cross_owner_sources_and_invalid_owner_paths(tmp_path):
    seed(tmp_path)
    path = tmp_path / "data/owners/alice/qqq_1dte/live_worker_config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["owner_id"] = "bob"
    config["account_id"] = "other-owner-account"
    path.write_text(json.dumps(config), encoding="utf-8")
    report = build_preflight(root=tmp_path, owner_id="alice", now=NOW)
    assert report["data_integrity_passed"] is False
    assert "other-owner-account" not in json.dumps(report)
    with pytest.raises(ValueError, match="owner_required"):
        build_preflight(root=tmp_path, owner_id="../bob", now=NOW)


def test_concurrent_source_change_invalidates_report(tmp_path, monkeypatch):
    from scripts import option_strategy_real_preflight as preflight

    seed(tmp_path)
    original = preflight._instance_report

    def changing_report(root, owner, instance, now):
        result = original(root, owner, instance, now)
        path = root / f"data/owners/{owner}/qqq_{instance}/live_worker_config.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        value["changed_during_check"] = True
        path.write_text(json.dumps(value), encoding="utf-8")
        return result

    monkeypatch.setattr(preflight, "_instance_report", changing_report)
    report = build_preflight(root=tmp_path, owner_id="alice", now=NOW)
    assert report["input_stability"]["unchanged"] is False
    assert len(report["input_stability"]["changed_files"]) == 2
    assert report["data_integrity_passed"] is False


def test_old_activation_does_not_confirm_a_current_worker(tmp_path):
    from api.services.agent_strategy_lab_service import _strategy_config_fingerprint
    from api.services.strategy_version_service import append_evidence, append_release, append_runtime_activation, load_strategy_workspace_records

    seed(tmp_path)
    version = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["versions"][0]
    evidence = append_evidence(owner_id="alice", instance="0dte", version_id=version["version_id"], candidate_id=None,
                               kind="paper_fill", result={"passed": True}, source_ref="test",
                               idempotency_key="evidence", root=tmp_path, created_at=NOW.isoformat())
    config_hash = _strategy_config_fingerprint(version["config_snapshot"])
    release = append_release(owner_id="alice", instance="0dte", version_id=version["version_id"],
                             legacy_release_id="release-1", plan_id=version["plan_id"], approval_id=None,
                             candidate_id=None, account_id="paper-1", broker_provider="test", execution_environment="paper",
                             evidence_ids=[evidence["evidence_id"]], config_hash=config_hash, source_ref="test",
                             idempotency_key="release", root=tmp_path)
    append_runtime_activation(owner_id="alice", instance="0dte", version_id=version["version_id"],
                              release_id=release["release_id"], session_id="old-session", worker_target_id="old-worker",
                              actual_config_hash=config_hash, loaded_at="2026-10-13T08:00:00Z", heartbeat_at="2026-10-13T08:00:00Z",
                              idempotency_key="activation", root=tmp_path)
    report = build_preflight(root=tmp_path, owner_id="alice", now=NOW)
    assert report["instances"][0]["deployment"]["recorded_status"] == "running_current"
    assert report["instances"][0]["deployment"]["worker_current_confirmed"] is False
    assert report["end_to_end_accepted"] is False
