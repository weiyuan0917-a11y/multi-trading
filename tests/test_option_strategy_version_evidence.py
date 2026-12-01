import hashlib
import json

import pytest

from api.services.strategy_workspace_migration_service import reconcile_strategy_workspace
from api.services.strategy_version_service import load_strategy_workspace_records
from scripts import option_strategy_version_evidence as validation


def seed(root, instance="0dte"):
    path = root / f"data/owners/alice/qqq_{instance}/live_worker_config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"owner_id": "alice", "account_id": "paper-test",
                               "strategy_config": {"strategy_variant": "reaction_zone_pro", "symbol": "QQQ.US"}}),
                    encoding="utf-8")
    reconcile_strategy_workspace(owner_id="alice", instance=instance, root=root, dry_run=False)
    return load_strategy_workspace_records(owner_id="alice", instance=instance, root=root)["versions"][0]


def test_failed_validation_is_appended_to_exact_saved_version_without_legacy_writes(tmp_path, monkeypatch):
    version = seed(tmp_path)
    source = tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json"
    before = source.read_bytes()

    def failing(candidate, **kwargs):
        assert candidate["strategy_config"] == version["config_snapshot"]
        assert kwargs["validation_mode"] == "real_option_walk_forward"
        return {"passed": False, "mode": "real_option_walk_forward", "blockers": ["insufficient_history"]}

    monkeypatch.setattr(validation.lab, "validate_candidate", failing)
    result = validation.validate_saved_version(root=tmp_path, owner_id="alice", instance="0dte",
        version_id=version["version_id"], output=tmp_path / "output/validation.json", commit=True)
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert len(records["versions"]) == 1
    assert records["releases"] == []
    assert source.read_bytes() == before
    evidence = records["evidence"][0]
    assert evidence["version_id"] == version["version_id"]
    assert evidence["config_hash"] == version["config_hash"]
    assert evidence["result"]["passed"] is False
    assert evidence["source_ref"] == "output/validation.json"
    assert evidence["result"]["artifact_sha256"] == hashlib.sha256(
        (tmp_path / evidence["source_ref"]).read_bytes()).hexdigest()
    assert result["evidence_id"] == evidence["evidence_id"]
    assert result["end_to_end_accepted"] is False
    with pytest.raises(ValueError, match="validation_artifact_already_exists"):
        validation.validate_saved_version(root=tmp_path, owner_id="alice", instance="0dte",
            version_id=version["version_id"], output=tmp_path / "output/validation.json", commit=True)
    assert len(load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["evidence"]) == 1


def test_dry_run_and_expiry_aware_one_dte_validation_never_append_without_recordable_inputs(tmp_path, monkeypatch):
    zero, one = seed(tmp_path), seed(tmp_path, "1dte")
    calls = []
    monkeypatch.setattr(validation.lab, "validate_candidate", lambda *args, **kwargs:
                       calls.append((kwargs["instance"], kwargs["expiry_offset_days"])) or {"passed": True, "mode": "real_option_walk_forward"})
    results = {}
    for instance, version in (("0dte", zero), ("1dte", one)):
        result = validation.validate_saved_version(root=tmp_path, owner_id="alice", instance=instance,
            version_id=version["version_id"], output=tmp_path / f"output/{instance}.json", commit=instance == "1dte")
        results[instance] = result
    assert results["0dte"]["evidence_id"] is None
    assert load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["evidence"] == []
    assert results["1dte"]["evidence_id"] is not None
    assert len(load_strategy_workspace_records(owner_id="alice", instance="1dte", root=tmp_path)["evidence"]) == 1
    assert calls == [("0dte", 0), ("1dte", 1)]
    assert results["1dte"]["recordable"] is True


def test_concurrent_input_change_prevents_evidence_commit(tmp_path, monkeypatch):
    version = seed(tmp_path)

    def changed(candidate, **kwargs):
        source = tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json"
        source.write_text(source.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        return {"passed": True, "mode": "real_option_walk_forward"}

    monkeypatch.setattr(validation.lab, "validate_candidate", changed)
    result = validation.validate_saved_version(root=tmp_path, owner_id="alice", instance="0dte",
        version_id=version["version_id"], output=tmp_path / "output/validation.json", commit=True)
    assert result["recordable"] is False
    assert "validation_inputs_changed" in result["blockers"]
    assert load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["evidence"] == []


def test_owner_configuration_and_output_scope_must_match(tmp_path):
    version = seed(tmp_path)
    kwargs = {"root": tmp_path, "owner_id": "alice", "instance": "0dte", "version_id": version["version_id"],
              "output": tmp_path / "output/validation.json"}
    with pytest.raises(ValueError, match="version_not_found"):
        validation.validate_saved_version(**{**kwargs, "owner_id": "bob"})
    with pytest.raises(ValueError, match="output_outside_repository_output"):
        validation.validate_saved_version(**{**kwargs, "output": tmp_path / "private.json"})
    source = tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json"
    value = json.loads(source.read_text(encoding="utf-8"))
    value["strategy_config"]["max_trades_per_day"] = 10
    source.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ValueError, match="version_is_not_current|saved_configuration_differs_from_version"):
        validation.validate_saved_version(**kwargs)
