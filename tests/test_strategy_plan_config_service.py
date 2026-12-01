import copy
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.services import agent_strategy_lab_service as lab
from api.services import strategy_plan_config_service as plans
from api.services.strategy_plan_service import build_strategy_plan_overview


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def config(tmp_path):
    value = {"owner_id": "alice", "account_id": "paper-test", "dry_run": True,
             "broker_provider": "test", "confirmation_token": "secret-kept-private",
             "strategy_config": {"strategy_variant": "opening_orb_retest_pro",
                                 "orb_retest_take_profit_return": 0.35,
                                 "symbol": "QQQ.US", "custom_legacy": {"preserve": 42},
                                 "option_flow_db_path": "private-db", "option_flow_rt_context": {"secret": True}}}
    write(tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json", value)
    return value


def state(root, instance="0dte", owner="alice"):
    return plans.editor_state(root=root, owner_id=owner, instance=instance)


def payload(root, **changes):
    current = state(root)
    return {"template_id": current["parameters"]["strategy_variant"], "base_revision": current["base_revision"],
            "revision": (current["draft"] or {}).get("revision", 0), "changes": changes}


def save_submit(root, **changes):
    draft = plans.save_draft(payload(root, **(changes or {"orb_retest_take_profit_return": 45})), root=root, owner_id="alice", instance="0dte")["draft"]
    submitted = plans.submit_draft({"revision": draft["revision"]}, root=root, owner_id="alice", instance="0dte")
    return submitted, lab.get_lab_run(submitted["run_id"], root=root, owner_id="alice")["run"]


def validated(root):
    submitted, _ = save_submit(root)
    with patch.object(lab, "build_data_quality_report", return_value={"ok": True}), patch.object(lab, "validate_candidate", return_value={"passed": True, "mode": "real_option_walk_forward", "summary": {"sample": 10}}):
        run = lab.revalidate_candidate_run(submitted["run_id"], submitted["candidate_id"], root=root, owner_id="alice")["run"]
    return run, run["candidates"][0]


def test_editor_catalog_is_read_only_and_excludes_private_values(tmp_path, config):
    before = {str(p): p.read_bytes() for p in tmp_path.rglob("*.json")}
    current = state(tmp_path)
    assert len(current["templates"]) == 13
    assert any(item["id"] == "oa_orb_credit_60m_0dte" for item in current["templates"])
    assert {item["id"] for item in current["templates"]} >= {"iron_butterfly", "iron_condor"}
    assert all(field["key"] in plans.DEFAULTS for template in current["templates"] for field in template["fields"])
    assert "secret" not in json.dumps(current)
    assert "private-db" not in json.dumps(current)
    assert before == {str(p): p.read_bytes() for p in tmp_path.rglob("*.json")}


def test_percent_conversion_and_noop_preserve_engine_parameters(tmp_path, config):
    no_change = plans.preview_config(payload(tmp_path, orb_retest_take_profit_return=35), root=tmp_path, owner_id="alice", instance="0dte")
    assert no_change["diff"] == []
    submitted, run = save_submit(tmp_path)
    target = run["candidates"][0]["strategy_config"]
    assert target == {**config["strategy_config"], "orb_retest_take_profit_return": .45}
    assert run["candidates"][0]["strategy_config_patch"] == {"orb_retest_take_profit_return": .45}
    assert json.loads((tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json").read_text()) == config
    assert not submitted["orders_sent"] and not submitted["worker_started"]


@pytest.mark.parametrize("variant, expected", [
    ("iron_butterfly", {"iron_butterfly_wing_width": 3.0, "iron_butterfly_min_net_credit": .4}),
    ("iron_condor", {"iron_condor_put_wing_width": 3.0, "iron_condor_call_wing_width": 2.5}),
])
def test_four_leg_templates_expose_and_validate_unique_parameters(tmp_path, config, variant, expected):
    body = payload(tmp_path, **{key: value for key, value in expected.items()})
    body["template_id"] = variant
    preview = plans.preview_config(body, root=tmp_path, owner_id="alice", instance="0dte")
    assert preview["parameters"]["strategy_variant"] == variant
    for key, value in expected.items():
        assert preview["parameters"][key] == value


def test_four_leg_templates_are_research_only_and_never_use_single_leg_validation(tmp_path, config):
    from api.services import agent_strategy_lab_service as lab

    draft = plans.save_draft({**payload(tmp_path), "template_id": "iron_condor", "changes": {}}, root=tmp_path, owner_id="alice", instance="0dte")["draft"]
    submitted = plans.submit_draft({"revision": draft["revision"]}, root=tmp_path, owner_id="alice", instance="0dte")
    run = lab.get_lab_run(submitted["run_id"], root=tmp_path, owner_id="alice")["run"]
    candidate = run["candidates"][0]
    result = lab.validate_candidate(candidate, instance="0dte", windows_days=[30], kline="1m", use_server_kline_cache=False, rth_only=True, root=tmp_path)
    assert result["passed"] is False
    assert result["mode"] == "four_leg_native_pending"
    assert "four_leg_native_validation_required" in result["blockers"]


@pytest.mark.parametrize("key,value", [
    ("option_flow_db_path", "override"), ("confirmation_token", "override"), ("symbol", "OTHER"),
    ("max_trades_per_day", True), ("max_trades_per_day", 1.5), ("max_trades_per_day", "3"),
    ("orb_retest_take_profit_return", float("nan")), ("orb_retest_take_profit_return", float("inf")),
    ("orb_retest_hard_stop_loss_pct", 101), ("option_flow_shadow_enabled", "false"),
    ("orb_retest_entry_start_hhmm_et", "25:00"), ("orb_retest_entry_start_hhmm_et", "16:00"),
])
def test_invalid_fields_are_rejected_without_writes(tmp_path, config, key, value):
    before = {str(p): p.read_bytes() for p in tmp_path.rglob("*.json")}
    with pytest.raises(plans.PlanConfigError):
        plans.preview_config(payload(tmp_path, **{key: value}), root=tmp_path, owner_id="alice", instance="0dte")
    assert before == {str(p): p.read_bytes() for p in tmp_path.rglob("*.json")}


def test_active_flow_filter_requires_both_observation_switches(tmp_path, config):
    for disabled in ("option_flow_shadow_enabled", "option_flow_signal_filter_shadow_enabled"):
        with pytest.raises(plans.PlanConfigError, match="必须同时记录"):
            plans.preview_config(payload(tmp_path, **{disabled: False, "option_flow_signal_filter_enabled": True}), root=tmp_path, owner_id="alice", instance="0dte")


@pytest.mark.parametrize("variant", list(plans.TEMPLATES))
def test_all_existing_templates_accept_default_effective_config(tmp_path, config, variant):
    body = payload(tmp_path)
    body["template_id"] = variant
    preview = plans.preview_config(body, root=tmp_path, owner_id="alice", instance="0dte")
    assert preview["parameters"]["strategy_variant"] == variant


def test_multi_overrides_preserve_siblings_during_preview_and_approval(tmp_path, config):
    strategy = config["strategy_config"]
    strategy.update(strategy_variant="multi_strategy", multi_strategy_variants="gamma_pro,reaction_zone_pro",
                    multi_strategy_strategy_configs={"gamma_pro": {"gamma_pro_take_profit_return": .3, "max_trades_per_day": 2, "unknown_future": 99},
                                                     "reaction_zone_pro": {"stop_loss_pct": .2}})
    write(tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json", config)
    submitted, run = save_submit(tmp_path, **{"multi_strategy_strategy_configs.gamma_pro.gamma_pro_take_profit_return": 40})
    candidate = run["candidates"][0]
    target = copy.deepcopy(strategy)
    target["multi_strategy_strategy_configs"]["gamma_pro"]["gamma_pro_take_profit_return"] = .4
    preview = lab.preview_candidate_diff(submitted["run_id"], submitted["candidate_id"], root=tmp_path, owner_id="alice")
    assert preview["candidate_strategy_config"] == target
    with patch.object(lab, "build_data_quality_report", return_value={"ok": True}), patch.object(lab, "validate_candidate", return_value={"passed": True}):
        run = lab.revalidate_candidate_run(run["run_id"], candidate["candidate_id"], root=tmp_path, owner_id="alice")["run"]
    approval = lab.approve_candidate(run["run_id"], run["candidates"][0]["candidate_id"], root=tmp_path, owner_id="alice")
    assert approval["config"]["strategy_config"] == target
    assert approval["config"]["confirmation_token"] == config["confirmation_token"]
    assert approval["approval"]["publish_state"] == "published_pending_worker_restart"
    assert approval["approval"]["worker_started"] is False


def test_nested_inherited_noop_does_not_create_empty_override(tmp_path, config):
    config["strategy_config"].update(strategy_variant="multi_strategy", multi_strategy_variants="gamma_pro")
    write(tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json", config)
    preview = plans.preview_config(payload(tmp_path, **{"multi_strategy_strategy_configs.gamma_pro.max_trades_per_day": plans.DEFAULTS["max_trades_per_day"]}), root=tmp_path, owner_id="alice", instance="0dte")
    assert preview["diff"] == []
    assert "multi_strategy_strategy_configs" not in preview["parameters"]


def test_shared_and_override_edits_are_independent_of_request_key_order(tmp_path, config):
    config["strategy_config"].update(strategy_variant="multi_strategy", multi_strategy_variants="gamma_pro", max_trades_per_day=2)
    write(tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json", config)
    edits = {"multi_strategy_strategy_configs.gamma_pro.max_trades_per_day": 2, "max_trades_per_day": 3}
    first = plans.preview_config(payload(tmp_path, **edits), root=tmp_path, owner_id="alice", instance="0dte")
    second = plans.preview_config(payload(tmp_path, **dict(reversed(list(edits.items())))), root=tmp_path, owner_id="alice", instance="0dte")
    assert first == second
    assert first["parameters"]["max_trades_per_day"] == 3
    assert first["parameters"]["multi_strategy_strategy_configs"]["gamma_pro"]["max_trades_per_day"] == 2


def test_draft_revision_conflicts_are_detected_under_concurrent_save(tmp_path, config):
    body = payload(tmp_path, max_trades_per_day=3)
    def save():
        try:
            return plans.save_draft(body, root=tmp_path, owner_id="alice", instance="0dte")["draft"]["revision"]
        except plans.PlanConfigError as exc:
            return exc.status
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: save(), range(2)))
    assert sorted(results) == [1, 409]


def test_submit_is_idempotent_and_separate_from_corrupt_legacy_history(tmp_path, config):
    for filename in ("runs.json", "approvals.json"):
        path = tmp_path / "data/owners/alice/agent_strategy_lab" / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
    submitted, run = save_submit(tmp_path)
    assert plans.submit_draft({"revision": 1}, root=tmp_path, owner_id="alice", instance="0dte") == submitted
    assert len(list((tmp_path / "data/owners/alice/agent_strategy_lab/plan_runs").glob("*.json"))) == 1
    overview = build_strategy_plan_overview(root=tmp_path, owner_id="alice", instance="0dte")
    assert overview["research"]["candidates"][0]["candidate_id"] == run["candidates"][0]["candidate_id"]
    for filename in ("runs.json", "approvals.json"):
        assert (tmp_path / "data/owners/alice/agent_strategy_lab" / filename).read_text() == "{broken"
    assert not lab._load_runs(tmp_path, "bob")
    assert not lab._load_runs(tmp_path, None)


@pytest.mark.parametrize("change", ["account", "parameters", "execution"])
def test_changed_base_blocks_preview_submit_and_force_approval(tmp_path, config, change):
    run, candidate = validated(tmp_path)
    old_body = payload(tmp_path, max_trades_per_day=3)
    if change == "account": config["account_id"] = "new-account"
    elif change == "execution": config["dry_run"] = False
    else: config["strategy_config"]["orb_retest_take_profit_return"] = .9
    write(tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json", config)
    with pytest.raises(plans.PlanConfigError, match="原配置已变化"):
        plans.preview_config(old_body, root=tmp_path, owner_id="alice", instance="0dte")
    with pytest.raises(plans.PlanConfigError, match="原配置已变化"):
        plans.submit_draft({"revision": 1}, root=tmp_path, owner_id="alice", instance="0dte")
    with pytest.raises(lab.AgentStrategyLabError, match="原配置已变化"):
        lab.approve_candidate(run["run_id"], candidate["candidate_id"], root=tmp_path, owner_id="alice", force=True)


def test_validation_cannot_be_skipped_or_replace_plan_parameters(tmp_path, config):
    submitted, run = save_submit(tmp_path)
    with pytest.raises(lab.AgentStrategyLabError, match="必须通过"):
        lab.approve_candidate(submitted["run_id"], submitted["candidate_id"], root=tmp_path, owner_id="alice", force=True)
    for body in ({"instance": "1dte"}, {"edited_strategy_config_patch": {"max_trades_per_day": 99}}, {"strategy_config_patch_override": {}}):
        with patch.object(lab, "build_data_quality_report") as report, pytest.raises(lab.AgentStrategyLabError, match="统一配置"):
            lab.revalidate_candidate_run(submitted["run_id"], submitted["candidate_id"], body, root=tmp_path, owner_id="alice")
        report.assert_not_called()


def test_old_revision_is_not_approvable_after_draft_edit(tmp_path, config):
    run, candidate = validated(tmp_path)
    plans.save_draft(payload(tmp_path, orb_retest_take_profit_return=55), root=tmp_path, owner_id="alice", instance="0dte")
    with pytest.raises(lab.AgentStrategyLabError, match="草稿已更新"):
        lab.approve_candidate(run["run_id"], candidate["candidate_id"], root=tmp_path, owner_id="alice", force=True)


def test_unreadable_approval_history_blocks_publish_before_live_write(tmp_path, config):
    run, candidate = validated(tmp_path)
    path = tmp_path / "data/owners/alice/agent_strategy_lab/approvals.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(lab.AgentStrategyLabError, match="approvals.json"):
        lab.approve_candidate(run["run_id"], candidate["candidate_id"], root=tmp_path, owner_id="alice")
    assert path.read_text() == "{broken"
    assert json.loads((tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json").read_text()) == config


def test_bom_config_preserves_account_and_unknown_values_on_publish(tmp_path, config):
    path = tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json"
    path.write_text(json.dumps(config), encoding="utf-8-sig")
    run, candidate = validated(tmp_path)
    preview = lab.preview_candidate_diff(run["run_id"], candidate["candidate_id"], root=tmp_path, owner_id="alice")
    assert preview["current_strategy_config"] == config["strategy_config"]
    published = lab.approve_candidate(run["run_id"], candidate["candidate_id"], root=tmp_path, owner_id="alice")["config"]
    assert published["account_id"] == config["account_id"]
    assert published["dry_run"] is True
    assert published["strategy_config"]["custom_legacy"] == {"preserve": 42}
    assert published["strategy_config"]["orb_retest_take_profit_return"] == .45


def test_failed_validation_and_mutated_candidate_cannot_be_forced(tmp_path, config):
    submitted, _ = save_submit(tmp_path)
    with patch.object(lab, "build_data_quality_report", return_value={"ok": True}), patch.object(lab, "validate_candidate", return_value={"passed": False, "blockers": ["insufficient_data"]}):
        run = lab.revalidate_candidate_run(submitted["run_id"], submitted["candidate_id"], root=tmp_path, owner_id="alice")["run"]
    candidate = run["candidates"][0]
    with pytest.raises(lab.AgentStrategyLabError, match="必须通过"):
        lab.approve_candidate(run["run_id"], candidate["candidate_id"], root=tmp_path, owner_id="alice", force=True)
    candidate["validation"]["passed"] = True
    candidate["plan_validated_hash"] = candidate["plan_origin"]["target_hash"]
    candidate["strategy_config_patch"]["max_trades_per_day"] = 99
    write(tmp_path / "data/owners/alice/agent_strategy_lab/plan_runs" / f"{run['run_id']}.json", run)
    with pytest.raises(lab.AgentStrategyLabError, match="不一致"):
        lab.approve_candidate(run["run_id"], candidate["candidate_id"], root=tmp_path, owner_id="alice", force=True)


def test_plan_candidates_cannot_start_automatic_parameter_mutations(tmp_path, config):
    submitted, _ = save_submit(tmp_path)
    for action in (lab.create_auto_tune_task, lab.auto_tune_candidate_run):
        with pytest.raises(lab.AgentStrategyLabError, match="统一配置"):
            action(submitted["run_id"], submitted["candidate_id"], root=tmp_path, owner_id="alice")


def test_instances_and_owners_do_not_share_drafts(tmp_path, config):
    save_submit(tmp_path)
    with pytest.raises(plans.PlanConfigError): state(tmp_path, owner="bob")
    write(tmp_path / "data/owners/alice/qqq_1dte/live_worker_config.json", config)
    current = state(tmp_path, instance="1dte")
    assert current["draft"] is None
    body = {"template_id": "opening_orb_retest_pro", "base_revision": current["base_revision"], "revision": 0, "changes": {"max_trades_per_day": 3}}
    plans.save_draft(body, root=tmp_path, owner_id="alice", instance="1dte")
    submitted = plans.submit_draft({"revision": 1}, root=tmp_path, owner_id="alice", instance="1dte")
    run = lab.get_lab_run(submitted["run_id"], root=tmp_path, owner_id="alice")["run"]
    assert run["instance"] == "1dte" and run["request"]["validation_mode"] == "real_option_walk_forward"
    assert state(tmp_path)["draft"]["changes"] == {"orb_retest_take_profit_return": 45}


def test_api_authentication_owner_scoping_and_conflict_status(tmp_path, config):
    from api.routers.agent_strategy_lab import router
    from api.routers.local_owner import LocalIdentity
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    with patch("api.routers.agent_strategy_lab.require_local_identity", side_effect=HTTPException(401, "unauthorized")):
        for method, path in (("get", ""), ("post", "/preview"), ("put", "/draft"), ("post", "/submit")):
            options = {} if method == "get" else {"json": {}}
            assert getattr(client, method)("/agent-strategy-lab/plan-config" + path, **options).status_code == 401
    with patch("api.routers.agent_strategy_lab.require_local_identity", return_value=LocalIdentity("alice", "premium", "user", False, "test")), patch.object(lab, "default_root", return_value=tmp_path):
        assert client.get("/agent-strategy-lab/plan-config?instance=invalid").status_code == 422
        body = payload(tmp_path, max_trades_per_day=3)
        body["owner_id"] = "bob"
        assert client.post("/agent-strategy-lab/plan-config/preview", json=body).status_code == 200
        assert client.put("/agent-strategy-lab/plan-config/draft", json=body).json()["draft"]["owner_id"] == "alice"
        assert client.put("/agent-strategy-lab/plan-config/draft", json=body).status_code == 409
        assert client.post("/agent-strategy-lab/plan-config/submit", json={"revision": 1}).status_code == 200
        assert not (tmp_path / "data/owners/bob").exists()
