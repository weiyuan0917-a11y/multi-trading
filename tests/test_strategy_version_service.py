import json
from pathlib import Path
from unittest.mock import patch

import pytest

from api.services import agent_strategy_lab_service as lab
from api.services import strategy_plan_config_service as plans
from api.services import qqq_daily_research_service as daily_research
from api.services.strategy_version_service import (
    StrategyVersionError,
    append_evidence,
    append_execution_feedback,
    append_release,
    append_deployment_request,
    append_deployment_request_event,
    append_runtime_activation,
    append_worker_session,
    audit_release_evidence_policies,
    create_strategy_version,
    evaluate_evidence_policy,
    load_evidence_policy_config,
    load_strategy_workspace_records,
    normalize_execution_feedback,
    resolve_evidence_policy,
    save_evidence_policy_config,
)
from api.services.strategy_workspace_service import build_strategy_workspace_snapshot


def write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def seed_config(root: Path) -> None:
    write(root / "data/owners/alice/qqq_0dte/live_worker_config.json", {
        "owner_id": "alice",
        "account_id": "paper-test",
        "dry_run": True,
        "broker_provider": "test",
        "strategy_config": {
            "strategy_variant": "opening_orb_retest_pro",
            "symbol": "QQQ.US",
            "orb_retest_take_profit_return": 0.35,
            "option_flow_db_path": "private",
        },
    })


def test_strategy_version_and_evidence_are_idempotent_and_immutable(tmp_path):
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-a",
        config={"strategy_variant": "morning_strangle", "max_trades_per_day": 2},
        origin="test", operation="draft_submit", source_ref="test:run:candidate",
        idempotency_key="submit:test", root=tmp_path,
    )
    assert version["immutable"] is True
    assert create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-a",
        config={"strategy_variant": "morning_strangle", "max_trades_per_day": 2},
        origin="test", operation="draft_submit", source_ref="test:run:candidate",
        idempotency_key="submit:test", root=tmp_path,
    )["version_id"] == version["version_id"]
    with pytest.raises(StrategyVersionError, match="idempotency_key_conflict"):
        create_strategy_version(
            owner_id="alice", instance="0dte", plan_id="plan-a",
            config={"strategy_variant": "morning_strangle", "max_trades_per_day": 3},
            origin="test", operation="draft_submit", source_ref="test:run:candidate",
            idempotency_key="submit:test", root=tmp_path,
        )

    evidence = append_evidence(
        owner_id="alice", instance="0dte", version_id=version["version_id"], candidate_id="candidate-a",
        kind="synthetic_proxy", result={"passed": False, "blockers": ["sample"]},
        source_ref="test:validation", idempotency_key="validation:test", root=tmp_path,
    )
    assert evidence["config_hash"] == version["config_hash"]
    assert append_evidence(
        owner_id="alice", instance="0dte", version_id=version["version_id"], candidate_id="candidate-a",
        kind="synthetic_proxy", result={"passed": False, "blockers": ["sample"]},
        source_ref="test:validation", idempotency_key="validation:test", root=tmp_path,
    )["evidence_id"] == evidence["evidence_id"]
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert len(records["versions"]) == 1
    assert len(records["evidence"]) == 1


def test_draft_submit_and_revalidation_link_version_and_evidence(tmp_path):
    seed_config(tmp_path)
    state = plans.editor_state(owner_id="alice", instance="0dte", root=tmp_path)
    draft = plans.save_draft({
        "template_id": "opening_orb_retest_pro",
        "base_revision": state["base_revision"],
        "revision": 0,
        "changes": {"orb_retest_take_profit_return": 45},
    }, owner_id="alice", instance="0dte", root=tmp_path)["draft"]
    submitted = plans.submit_draft({"revision": draft["revision"]}, owner_id="alice", instance="0dte", root=tmp_path)
    submitted_run = lab.get_lab_run(submitted["run_id"], root=tmp_path, owner_id="alice")["run"]
    candidate = submitted_run["candidates"][0]
    assert candidate["strategy_version_id"] == submitted_run["strategy_version_id"]

    with patch.object(lab, "build_data_quality_report", return_value={"ok": True}), \
         patch.object(lab, "validate_candidate", return_value={"passed": True, "mode": "real_option_walk_forward", "summary": {"sample": 10}}):
        revalidated = lab.revalidate_candidate_run(
            submitted["run_id"], candidate["candidate_id"], root=tmp_path, owner_id="alice"
        )["run"]
    new_candidate = revalidated["candidates"][0]
    assert new_candidate["strategy_version_id"]
    assert new_candidate["evidence_ids"]
    assert revalidated["strategy_version_id"] == new_candidate["strategy_version_id"]

    approved = lab.approve_candidate(
        revalidated["run_id"], new_candidate["candidate_id"], root=tmp_path, owner_id="alice"
    )["approval"]
    assert approved["strategy_version_id"]
    assert approved["strategy_release"]["strategy_version_id"] == approved["strategy_version_id"]
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert any(row["version_id"] == approved["strategy_version_id"] for row in records["versions"])
    assert any(row["legacy_release_id"] == approved["approval_id"] for row in records["releases"])

    snapshot = build_strategy_workspace_snapshot(owner_id="alice", instance="0dte", root=tmp_path)
    assert any(row["version_id"] == new_candidate["strategy_version_id"] for row in snapshot["versions"])


def test_matrix_rank_is_promoted_to_version_and_evidence(tmp_path):
    result = lab._attach_matrix_version_links(
        {"top": [{"grid_params": {"max_trades_per_day": 2}, "strategy_config": {"strategy_variant": "morning_strangle", "max_trades_per_day": 2}, "realized_pnl": 12.5}]},
        {"instance": "0dte", "screen_days": 60, "full_days": 180, "validation_mode": "synthetic_proxy"},
        root=tmp_path,
        owner_id="alice",
        cache_key="matrix-test",
    )
    row = result["top"][0]
    assert row["strategy_version_id"]
    assert row["evidence_ids"]
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert records["versions"][0]["operation"] == "matrix_promotion"
    assert records["evidence"][0]["version_id"] == row["strategy_version_id"]


def test_release_deployment_activation_and_feedback_share_version(tmp_path):
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-a",
        config={"strategy_variant": "morning_strangle"}, origin="approval_release",
        operation="approval_release", source_ref="approval:ap-1",
        idempotency_key="approval:ap-1", root=tmp_path,
    )
    evidence = append_evidence(
        owner_id="alice", instance="0dte", version_id=version["version_id"], candidate_id="candidate-a",
        kind="paper_fill", result={"passed": True}, source_ref="validation:ap-1",
        idempotency_key="validation:ap-1", root=tmp_path,
    )
    release = append_release(
        owner_id="alice", instance="0dte", version_id=version["version_id"],
        legacy_release_id="ap-1", plan_id="plan-a", approval_id="ap-1", candidate_id="candidate-a",
        account_id="paper", broker_provider="test", execution_environment="paper",
        evidence_ids=[evidence["evidence_id"]], config_hash="legacy-hash", source_ref="approval:ap-1",
        idempotency_key="approval_release:ap-1", root=tmp_path,
    )
    request = append_deployment_request(
        owner_id="alice", instance="0dte", version_id=version["version_id"], release_id=release["release_id"],
        request_id="req-1", operation="switch", requested_at="2026-10-13T10:00:00+00:00",
        requested_by="alice", expected_config_hash="legacy-hash", previous_release_id="old",
        worker_target_id="worker-1", position_policy="preserve_owned_positions",
        idempotency_key="deployment_request:req-1", root=tmp_path,
    )
    activation = append_runtime_activation(
        owner_id="alice", instance="0dte", version_id=version["version_id"], release_id="ap-1",
        session_id="session-1", worker_target_id="worker-1", actual_config_hash="legacy-hash",
        loaded_at="2026-10-13T10:01:00+00:00", heartbeat_at="2026-10-13T10:01:01+00:00",
        idempotency_key="activation:session-1:ap-1", root=tmp_path,
    )
    feedback = append_execution_feedback(
        owner_id="alice", instance="0dte", version_id=version["version_id"], event_id="fill-1",
        event_type="execution_fill", occurred_at="2026-10-13T10:02:00+00:00",
        payload={"fill_id": "fill-1", "price": 1.2, "account_id": "paper", "broker_provider": "test", "order_id": "order-1"}, release_id=release["release_id"],
        activation_id=activation["activation_id"], source_ref="ledger:fill-1",
        idempotency_key="execution_fill:fill-1", root=tmp_path,
    )
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert request["version_id"] == version["version_id"]
    assert activation["version_id"] == version["version_id"]
    assert feedback["version_id"] == version["version_id"]
    assert feedback["event_type"] == "execution_fill"
    assert feedback["evidence_kind"] == "live_fill"
    assert feedback["entry_release_id"] == release["release_id"]
    assert feedback["entry_activation_id"] == activation["activation_id"]
    assert feedback["account_id"] == "paper"
    assert feedback["order_id"] == "order-1"
    assert feedback["metrics"]["price"] == 1.2
    assert records["releases"][0]["release_id"] == release["release_id"]
    assert records["deployment_requests"][0]["request_id"] == "req-1"
    assert records["activations"][0]["activation_id"] == activation["activation_id"]
    assert records["feedback"][0]["feedback_id"] == feedback["feedback_id"]


def test_deployment_request_status_and_worker_session_are_materialized(tmp_path):
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-a", config={"strategy_variant": "morning_strangle"},
        origin="test", operation="submit", source_ref="test", idempotency_key="version-status", root=tmp_path,
    )
    request = append_deployment_request(
        owner_id="alice", instance="0dte", version_id=version["version_id"], release_id="release-a",
        request_id="request-a", operation="switch", requested_at="2026-10-14T10:00:00+00:00",
        requested_by="alice", expected_config_hash="hash", previous_release_id="old", worker_target_id="worker-a",
        position_policy="preserve_owned_positions", idempotency_key="deployment:request-a", root=tmp_path,
    )
    event = append_deployment_request_event(
        owner_id="alice", instance="0dte", request_id=request["request_id"], status="applied",
        observed_at="2026-10-14T10:01:00+00:00", source_ref="worker:worker-a", reason=None,
        idempotency_key="deployment:request-a:applied", root=tmp_path,
    )
    session = append_worker_session(
        owner_id="alice", instance="0dte", session_id="session-a", account_id="acct-a",
        broker_provider="test", worker_target_id="worker-a", started_at="2026-10-14T09:00:00+00:00",
        root=tmp_path,
    )
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    materialized = records["deployment_requests"][0]
    assert materialized["status"] == "applied"
    assert materialized["status_event_id"] == event["event_id"]
    assert materialized["status_history_count"] == 2
    assert records["sessions"][0]["session_id"] == session["session_id"]


@pytest.mark.parametrize("field,value", [
    ("session_id", "other-session"), ("account_id", "other-account"),
    ("broker_provider", "other-broker"), ("worker_target_id", "other-worker"),
    ("started_at", "2026-10-15T09:00:00+00:00"), ("stopped_at", "2026-10-15T10:00:00+00:00"),
])
def test_worker_session_health_retry_preserves_identity_conflicts(tmp_path, field, value):
    args = dict(owner_id="alice", instance="0dte", session_id="session-a",
                account_id="acct-a", broker_provider="test", worker_target_id="worker-a",
                started_at="2026-10-14T09:00:00+00:00", state="stale",
                idempotency_key="worker_session:session-a", root=tmp_path)
    original = append_worker_session(**args)
    assert append_worker_session(**{**args, "state": "active"}) == original
    with pytest.raises(StrategyVersionError, match="idempotency_key_conflict"):
        append_worker_session(**{**args, field: value})
    assert load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["sessions"] == [original]


def test_activation_heartbeat_retry_preserves_version_binding(tmp_path):
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-a", config={"strategy_variant": "gamma_pro"},
        origin="test", operation="submit", source_ref="test", idempotency_key="activation-version", root=tmp_path,
    )
    args = dict(owner_id="alice", instance="0dte", version_id=version["version_id"],
                release_id="release-a", session_id="session-a", worker_target_id="worker-a",
                actual_config_hash="hash-a", loaded_at="2026-10-14T09:00:00+00:00",
                heartbeat_at="2026-10-14T09:01:00+00:00", idempotency_key="activation-a", root=tmp_path)
    original = append_runtime_activation(**args)
    assert append_runtime_activation(**{**args, "heartbeat_at": "2026-10-14T09:02:00+00:00"}) == original
    for field, value in (("actual_config_hash", "other-hash"), ("release_id", "other-release"),
                         ("session_id", "other-session"), ("worker_target_id", "other-worker"),
                         ("loaded_at", "2026-10-14T09:03:00+00:00")):
        with pytest.raises(StrategyVersionError, match="idempotency_key_conflict"):
            append_runtime_activation(**{**args, field: value})
    assert load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["activations"] == [original]


def test_daily_research_only_links_explicit_release_feedback(tmp_path):
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-a",
        config={"strategy_variant": "morning_strangle"}, origin="approval_release",
        operation="approval_release", source_ref="approval:ap-2",
        idempotency_key="approval:ap-2", root=tmp_path,
    )
    release = append_release(
        owner_id="alice", instance="0dte", version_id=version["version_id"], legacy_release_id="ap-2",
        plan_id="plan-a", approval_id="ap-2", candidate_id="candidate-a", account_id="paper",
        broker_provider="test", execution_environment="paper", evidence_ids=[], config_hash="hash",
        source_ref="approval:ap-2", idempotency_key="release:ap-2", root=tmp_path,
    )
    outcome = daily_research._record_strategy_execution_feedback(
        tmp_path,
        "alice",
        "2026-10-13",
        [{"fill_id": "fill-2", "strategy_release_release_id": "ap-2", "filled_at": "2026-10-13T15:00:00+00:00", "price": 1.1},
         {"fill_id": "fill-unknown", "strategy_release_release_id": "legacy"}],
    )
    assert outcome["recorded_count"] == 1
    assert outcome["unlinked_count"] == 1
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert records["feedback"][0]["release_id"] == release["release_id"]
    assert records["feedback"][0]["version_id"] == version["version_id"]


def test_feedback_normalization_keeps_management_and_legacy_aliases():
    normalized = normalize_execution_feedback(
        event_type="fill", payload={
            "executionId": "exec-1", "position_key": "position-1", "management_release_id": "release-management",
            "management_activation_id": "activation-management", "metrics": {"net_pnl_usd": 2.5},
        }, release_id="release-entry", activation_id="activation-entry",
    )
    assert normalized["event_type"] == "execution_fill"
    assert normalized["fill_id"] == "exec-1"
    assert normalized["position_id"] == "position-1"
    assert normalized["entry_release_id"] == "release-entry"
    assert normalized["entry_activation_id"] == "activation-entry"
    assert normalized["management_release_id"] == "release-management"
    assert normalized["management_activation_id"] == "activation-management"
    assert normalized["metrics"] == {"net_pnl_usd": 2.5}


def test_evidence_policy_requires_executable_evidence_for_live_release(tmp_path):
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-policy",
        config={"strategy_variant": "gamma_pro"}, origin="test", operation="submit",
        source_ref="policy:test", idempotency_key="policy:version", root=tmp_path,
    )
    evidence = append_evidence(
        owner_id="alice", instance="0dte", version_id=version["version_id"], candidate_id="candidate-policy",
        kind="synthetic_proxy", result={"passed": True}, source_ref="policy:evidence",
        idempotency_key="policy:evidence", root=tmp_path,
    )
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    policy = evaluate_evidence_policy(
        version=version, evidence_rows=records["evidence"], evidence_ids=[evidence["evidence_id"]],
        strategy_family="gamma_pro", execution_environment="live",
    )
    assert policy["status"] == "failed"
    assert any(item.startswith("evidence_kind_not_allowed") for item in policy["blockers"])
    with pytest.raises(StrategyVersionError, match="evidence_policy_failed"):
        append_release(
            owner_id="alice", instance="0dte", version_id=version["version_id"], legacy_release_id="policy-live",
            plan_id="plan-policy", approval_id="policy-live", candidate_id="candidate-policy", account_id="acct",
            broker_provider="test", execution_environment="live", evidence_ids=[evidence["evidence_id"]],
            config_hash=version["config_hash"], source_ref="policy:release", idempotency_key="policy:release",
            strategy_family="gamma_pro", enforce_evidence_policy=True, root=tmp_path,
        )


def test_evidence_policy_audit_is_read_only_and_exposes_historical_release_status(tmp_path):
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-audit",
        config={"strategy_variant": "gamma_pro"}, origin="test", operation="submit",
        source_ref="audit:test", idempotency_key="audit:version", root=tmp_path,
    )
    evidence = append_evidence(
        owner_id="alice", instance="0dte", version_id=version["version_id"], candidate_id="candidate-audit",
        kind="synthetic_proxy", result={"passed": True}, source_ref="audit:evidence",
        idempotency_key="audit:evidence", root=tmp_path,
    )
    append_release(
        owner_id="alice", instance="0dte", version_id=version["version_id"], legacy_release_id="audit-release",
        plan_id="plan-audit", approval_id="audit-release", candidate_id="candidate-audit", account_id="acct",
        broker_provider="test", execution_environment="paper", evidence_ids=[evidence["evidence_id"]],
        config_hash=version["config_hash"], source_ref="audit:release", idempotency_key="audit:release", root=tmp_path,
    )
    before = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    audit = audit_release_evidence_policies(owner_id="alice", instance="0dte", root=tmp_path)
    after = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert audit["ok"] is True
    assert audit["summary"] == {"releases": 1, "passed": 1, "failed": 0, "not_checked": 1}
    assert audit["releases"][0]["frozen_status"] == "not_checked"
    assert audit["releases"][0]["policy"]["status"] == "passed"
    assert before == after


def test_evidence_policy_config_resolves_overrides_and_keeps_release_policy_immutable(tmp_path):
    default = load_evidence_policy_config(owner_id="alice", instance="0dte", root=tmp_path)
    assert default["source"] == "default"
    assert resolve_evidence_policy(owner_id="alice", instance="0dte", strategy_family="oa_orb_credit_60m_0dte",
                                   execution_environment="live", root=tmp_path)["required_execution_models"] == ["orb_native_vertical_credit.v1"]
    saved = save_evidence_policy_config(
        owner_id="alice", instance="0dte", root=tmp_path, expected_revision=default["revision"], updated_by="alice",
        config={
            "default": {"max_age_days": 14, "minimum_evidence_count": 2, "require_passed": True,
                        "accepted_kinds": ["paper_fill", "real_option_replay"]},
            "environment_defaults": {
                "paper": {"accepted_kinds": ["paper_fill"]},
                "live": {"accepted_kinds": ["real_option_replay"]},
                "unknown": {"accepted_kinds": ["paper_fill"]},
            },
            "overrides": [{"strategy_family": "gamma_pro", "execution_environment": "live",
                           "minimum_evidence_count": 3}],
        },
    )
    assert saved["default"]["max_age_days"] == 14
    assert saved["source"].endswith("evidence_policy.json")
    resolved = resolve_evidence_policy(
        owner_id="alice", instance="0dte", strategy_family="gamma_pro",
        execution_environment="live", root=tmp_path,
    )
    assert resolved["max_age_days"] == 14
    assert resolved["minimum_evidence_count"] == 3
    assert resolved["accepted_kinds"] == ["real_option_replay"]
    assert resolved["config_source"].endswith("evidence_policy.json")
