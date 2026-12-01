from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from api.services.credit_spread_execution import native_payload, readiness
from api.services.credit_spread_store import SpreadStore, reconcile
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from mcp_server.strategy_qqq_0dte.credit_spread import MODEL, VARIANT, orb_signal, replay, select_spread, spread_meta
from mcp_server.strategy_qqq_0dte.credit_spread import fees


NOW = datetime(2026, 10, 7, 14, 32, tzinfo=timezone.utc)
SHORT, LONG = "QQQ261007C600000.US", "QQQ261007C602000.US"


def quotes(stamp=NOW):
    return {SHORT: {"bid": 1.2, "ask": 1.3, "timestamp": stamp.isoformat()}, LONG: {"bid": .5, "ask": .6, "timestamp": stamp.isoformat()}}


def signal():
    return {"spot": 599, "right": "call", "expiry": "2026-10-07", "at": NOW.isoformat(), "range_high": 602, "range_low": 600}


def test_spread_selection_uses_credit_risk_and_protection():
    cfg = Qqq0dteConfig(strategy_variant=VARIANT)
    chosen = select_spread(quotes(), signal(), cfg, NOW)
    assert chosen["net_credit"] == .56
    assert 144 < chosen["max_risk_usd"] < 160
    assert chosen["execution_model"] == MODEL
    assert select_spread(quotes(), signal(), cfg, NOW, contracts=2) is None
    assert select_spread(quotes(NOW - timedelta(seconds=31)), signal(), cfg, NOW) is None
    crossed = quotes()
    crossed[SHORT]["ask"] = 1
    assert select_spread(crossed, signal(), cfg, NOW) is None
    skew = quotes()
    skew[LONG]["timestamp"] = (NOW - timedelta(seconds=6)).isoformat()
    assert select_spread(skew, signal(), cfg, NOW) is None
    with pytest.raises(ValueError):
        spread_meta(SHORT, "QQQ261008C602000.US")


def test_put_credit_selects_lower_protection():
    q = {"QQQ261007P598000.US": quotes()[SHORT], "QQQ261007P596000.US": quotes()[LONG]}
    chosen = select_spread(q, {**signal(), "spot": 599, "right": "put"}, Qqq0dteConfig(), NOW)
    assert chosen["protection_strike"] < chosen["short_strike"]
    order = native_payload({**chosen, "id": "a" * 40})
    assert order["side"] == "Sell"
    assert order["strategy"] == "VerticalPutSpread"
    assert all(leg["ratio_quantity"] == "1" for leg in order["legs"])


def bars():
    opening = NOW.replace(hour=13, minute=30)
    return [{"date": (opening + timedelta(minutes=i)).isoformat(), "high": 602 if i < 60 else 599, "low": 600 if i < 60 else 598, "close": 601 if i < 60 else 599} for i in range(65)]


def test_orb_requires_complete_range_and_confirmed_breakout():
    data = bars()
    assert orb_signal(data[:61], Qqq0dteConfig()) is None
    assert orb_signal(data[:62], Qqq0dteConfig())["right"] == "call"
    assert orb_signal(data[1:62], Qqq0dteConfig()) is None


def test_real_spread_replay_uses_next_minute_both_legs_and_fees():
    cfg = Qqq0dteConfig(strategy_variant=VARIANT)
    enter = quotes()
    exit_quotes = {SHORT: {"bid": .2, "ask": .25}, LONG: {"bid": .1, "ask": .15}}
    history = {"2026-10-07": {symbol: [{"date": NOW.isoformat(), **enter[symbol]}, {"date": (NOW + timedelta(minutes=1)).isoformat(), **exit_quotes[symbol]}] for symbol in (SHORT, LONG)}}
    result = replay(bars(), history, cfg, {"2026-10-07"})
    assert len(result["trades"]) == 1
    trade = result["trades"][0]
    assert trade["entry_at"] == NOW.isoformat()
    assert trade["exit_reason"] == "spread_take_profit"
    assert trade["net_pnl"] < trade["gross_pnl"]
    assert result["execution_quality"]["fallback_open_fills"] == 0
    history["2026-10-07"][LONG] = [{"date": NOW.isoformat(), "open": .6}]
    assert not replay(bars(), history, cfg, {"2026-10-07"})["trades"]


def test_partial_fills_restart_cancel_and_whole_combo_exit(tmp_path):
    store = SpreadStore(tmp_path / "spreads.sqlite")
    row, created = store.reserve("owner/account", "req", {"short_symbol": SHORT, "protection_symbol": LONG, "contracts": 3})
    assert created
    assert not store.reserve("owner/account", "req", {"short_symbol": SHORT, "protection_symbol": LONG, "contracts": 3})[1]
    store.update("owner/account", row["id"], {"entry_order_id": "123"}, "submitted")
    row = store.apply_order("owner/account", row["id"], {"order_id": "123", "status": "PartialFilledStatus", "executed_quantity": "1", "executed_price": ".5"})
    assert row["entry_filled"] == 1 and not row["entry_terminal"]
    store = SpreadStore(tmp_path / "spreads.sqlite")
    store.update("owner/account", row["id"], {"state": "cancel_requested"}, "cancel")
    with pytest.raises(ValueError, match="terminal_entry"):
        store.reserve_exit("owner/account", row["id"], .3)
    row = store.apply_order("owner/account", row["id"], {"order_id": "123", "status": "PartialWithdrawalStatus", "executed_quantity": "1", "executed_price": ".5"})
    assert row["state"] == "open" and row["entry_terminal"]
    check = reconcile(row, [{"symbol": SHORT, "quantity": -1}, {"symbol": LONG, "quantity": 1}])
    assert check["confirmed"]
    assert not reconcile(row, [{"symbol": SHORT, "quantity": -1}])["confirmed"]
    store.update("owner/account", row["id"], {"reconciliation": "confirmed"}, "reconciled")
    row, _ = store.reserve_exit("owner/account", row["id"], .3)
    assert row["exit_quantity"] == 1
    assert not store.reserve_exit("owner/account", row["id"], .3)[1]
    with pytest.raises(ValueError, match="active_or_unresolved"):
        store.reserve("owner/account", "req2", {"contracts": 1})
    store.update("owner/account", row["id"], {"exit_order_id": "124"}, "submitted_exit")
    row = store.apply_order("owner/account", row["id"], {"order_id": "124", "status": "FilledStatus", "executed_quantity": "1", "executed_price": ".3"}, closing=True)
    assert row["state"] == "closed" and row["exit_filled"] == 1


def test_readiness_cannot_claim_permission_or_margin_from_theoretical_risk():
    with pytest.raises(ValueError, match="permission"):
        readiness({}, "account", "call", NOW)
    evidence = {"account_id": "account", "permission_confirmed": True, "native_leg_directions_confirmed": True, "verified_by": "operator", "broker_evidence": "broker-reviewed test", "verified_rights": ["call"], "verified_at": (NOW - timedelta(days=1)).isoformat(), "expires_at": (NOW + timedelta(days=1)).isoformat(), "margin_reservation_usd": 300}
    assert readiness({"credit_spread_account_readiness": evidence}, "account", "call", NOW)
    with pytest.raises(ValueError, match="not_verified_for_right"):
        readiness({"credit_spread_account_readiness": evidence}, "account", "put", NOW)


def test_exit_partial_cancellation_accumulates_order_minimum_fees(tmp_path):
    store = SpreadStore(tmp_path / "fees.sqlite")
    row, _ = store.reserve("s", "req", {"short_symbol": SHORT, "protection_symbol": LONG, "contracts": 2})
    store.update("s", row["id"], {"entry_order_id": "1"}, "submitted")
    detail = {"order_id": "1", "status": "FilledStatus", "executed_quantity": "2", "executed_price": ".5"}
    store.apply_order("s", row["id"], detail)
    older = store.apply_order("s", row["id"], {**detail, "status": "PartialFilledStatus"})
    assert older["entry_terminal"]
    for order_id, status in (("2", "PartialWithdrawalStatus"), ("3", "FilledStatus")):
        store.update("s", row["id"], {"reconciliation": "confirmed"}, "positions")
        store.reserve_exit("s", row["id"], .3)
        store.update("s", row["id"], {"exit_order_id": order_id}, "exit")
        row = store.apply_order("s", row["id"], {"order_id": order_id, "status": status, "executed_quantity": "1", "executed_price": ".3"}, closing=True)
    assert row["state"] == "closed"
    assert row["exit_fee_estimate"] == 2 * fees(1, 0, 0, closing=True)
    assert row["net_pnl"] == pytest.approx(40 - fees(2, 0, 0) - 2 * fees(1, 0, 0, closing=True))


@pytest.fixture
def execution_env(tmp_path, monkeypatch):
    from api.services import credit_spread_execution as execution
    from api.services import runtime_monitor_service as monitor
    from api.services import audit_service
    from api.services.agent_strategy_lab_service import _strategy_config_fingerprint

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(execution, "datetime", Clock)
    cfg = Qqq0dteConfig(strategy_variant=VARIANT)
    raw = {"strategy_config": cfg.to_dict(), "strategy_release": {"release_id": "release", "config_hash": _strategy_config_fingerprint(cfg.to_dict())}, "broker_provider": "longbridge", "account_id": "account", "dry_run": False}
    raw["credit_spread_account_readiness"] = {"account_id": "account", "permission_confirmed": True, "native_leg_directions_confirmed": True, "verified_by": "operator", "broker_evidence": "broker verified", "verified_rights": ["call", "put"], "verified_at": (NOW - timedelta(days=1)).isoformat(), "expires_at": (NOW + timedelta(days=1)).isoformat(), "margin_reservation_usd": 300}
    monkeypatch.setattr(execution, "read_config", lambda *_: (raw, cfg))
    monkeypatch.setattr(execution, "fresh_quotes", lambda *_: quotes())
    monkeypatch.setattr(execution, "signed_positions", lambda *_: [])
    monkeypatch.setattr(execution.broker, "get_account_balance", lambda *_: [SimpleNamespace(currency="USD", buy_power=1000)])
    monkeypatch.setattr(monitor, "entry_risk_check", lambda **_: {"monitor_present": True, "open_entries_allowed": True})
    monkeypatch.setattr(audit_service, "append_event", Mock())
    body = {"request_id": "same-request", "release_id": "release", "config_hash": raw["strategy_release"]["config_hash"], "signal": {**signal(), "at": (NOW - timedelta(minutes=1)).isoformat()}, "short_symbol": SHORT, "protection_symbol": LONG}
    return execution, raw, body


def test_unknown_submit_restart_never_resubmits_and_scope_isolated(tmp_path, monkeypatch, execution_env):
    execution, raw, body = execution_env
    submit = Mock(side_effect=TimeoutError("broker response lost"))
    monkeypatch.setattr(execution.broker, "submit_native_vertical", submit)
    with pytest.raises(TimeoutError):
        execution.enter(tmp_path, "alice", "account", body, object(), object())
    _, scope, store = execution.scope_paths(tmp_path, "alice", "account")
    row = store.rows(scope)[0]
    assert row["state"] == "submission_unknown"
    assert execution.enter(tmp_path, "alice", "account", body, object(), object())["id"] == row["id"]
    assert submit.call_count == 1
    with pytest.raises(ValueError, match="different_intent"):
        execution.enter(tmp_path, "alice", "account", {**body, "protection_symbol": "QQQ261007C603000.US"}, object(), object())
    with pytest.raises(ValueError, match="not_found_in_account"):
        store.get("different-account", row["id"])
    with pytest.raises(ValueError, match="broker_review"):
        execution.cancel(tmp_path, "alice", "account", row["id"], object())


def test_entry_permissions_margin_monitor_and_simulation_fail_closed(tmp_path, monkeypatch, execution_env):
    from api.services import runtime_monitor_service as monitor
    execution, raw, body = execution_env
    submit = Mock()
    monkeypatch.setattr(execution.broker, "submit_native_vertical", submit)
    raw["dry_run"] = True
    with pytest.raises(ValueError, match="simulation"):
        execution.enter(tmp_path, "alice", "account", body, None, None)
    raw["dry_run"] = False
    monkeypatch.setattr(monitor, "entry_risk_check", lambda **_: {"monitor_present": False})
    with pytest.raises(ValueError, match="runtime_entry"):
        execution.enter(tmp_path, "alice", "account", body, None, None)
    monkeypatch.setattr(monitor, "entry_risk_check", lambda **_: {"monitor_present": True, "open_entries_allowed": True})
    raw["credit_spread_account_readiness"]["margin_reservation_usd"] = 150
    with pytest.raises(ValueError, match="margin_reservation"):
        execution.enter(tmp_path, "alice", "account", body, None, None)
    raw["credit_spread_account_readiness"]["permission_confirmed"] = False
    with pytest.raises(ValueError, match="permission"):
        execution.enter(tmp_path, "alice", "account", body, None, None)
    assert not submit.called


def test_dry_exit_preserves_real_position_and_wrong_native_sides_lock(tmp_path, monkeypatch, execution_env):
    execution, raw, body = execution_env
    submit = Mock(return_value={"order_id": "1"})
    monkeypatch.setattr(execution.broker, "submit_native_vertical", submit)
    row = execution.enter(tmp_path, "alice", "account", body, None, None)
    detail = {"order_id": "1", "status": "FilledStatus", "executed_quantity": "1", "executed_price": ".56", "multi_leg": {"legs": [{"symbol": SHORT, "side": "Buy", "ratio_quantity": "1"}, {"symbol": LONG, "side": "Sell", "ratio_quantity": "1"}]}}
    monkeypatch.setattr(execution.broker, "native_combo_detail", lambda *_: detail)
    assert execution.observe(tmp_path, "alice", "account", row["id"], None)["state"] == "broker_leg_mapping_unconfirmed"
    for leg in detail["multi_leg"]["legs"]:
        leg["side"] = "Sell" if leg["symbol"] == SHORT else "Buy"
    monkeypatch.setattr(execution, "signed_positions", lambda *_: [{"symbol": SHORT, "quantity": -1}, {"symbol": LONG, "quantity": 1}])
    submit.return_value = {"order_id": "dry", "dry_run": True}
    row = execution.close(tmp_path, "alice", "account", row["id"], None, None)
    assert row["state"] == "open" and row["exit_terminal"]
    assert row["exit_filled"] == 0 and row["exit_order_id"] is None
    with pytest.raises(ValueError, match="already_terminal"):
        execution.cancel(tmp_path, "alice", "account", row["id"], None)


def test_native_broker_uses_one_signed_combo_request(monkeypatch):
    from api.brokers import service_layer as broker
    ctx = object()
    http = SimpleNamespace(request=Mock(return_value={"data": {"order_id": "12"}}))
    monkeypatch.setitem(broker._CONTEXT_NATIVE_HTTP, id(ctx), http)
    monkeypatch.setitem(broker._CONTEXT_TRADE_IDENTITIES, id(ctx), {"scope": "scoped-account"})
    monkeypatch.setattr(broker, "guard_before_submit_order", lambda **_: ("guard", None))
    monkeypatch.setattr(broker, "record_submit_result", Mock())
    monkeypatch.setattr(broker, "_begin_order_mutation", lambda *_: None)
    monkeypatch.setattr(broker, "_invalidate_orders_after_mutation", Mock())
    payload = native_payload({**select_spread(quotes(), signal(), Qqq0dteConfig(), NOW), "id": "a" * 40})
    assert broker.submit_native_vertical(ctx, payload=payload)["order_id"] == "12"
    http.request.assert_called_once_with("post", "/v1/trade/order/multileg", body=payload)
    with pytest.raises(ValueError, match="scoped_longbridge"):
        broker.submit_native_vertical(object(), payload=payload)


def test_cost_stress_missing_exit_and_forced_dry_mode(monkeypatch):
    from api.credit_spread_worker import dry_mode
    history = {"2026-10-07": {symbol: [{"date": NOW.isoformat(), **quotes()[symbol]}] for symbol in (SHORT, LONG)}}
    result = replay(bars(), history, Qqq0dteConfig(strategy_variant=VARIANT), {"2026-10-07"})
    assert result["unresolved_positions"] == 1
    stressed = replay(bars(), history, Qqq0dteConfig(strategy_variant=VARIANT), {"2026-10-07"}, cost_model={"commission_per_contract": 200})
    assert stressed["unresolved_positions"] == 0
    assert not stressed["trades"]
    monkeypatch.setenv("QQQ_0DTE_LIVE_DRY_RUN", "1")
    assert dry_mode({"dry_run": False})


def test_shadow_outbox_survives_restart_without_second_entry(tmp_path, monkeypatch, execution_env):
    import json
    from api import credit_spread_worker as worker
    execution, raw, _ = execution_env
    monkeypatch.setattr(worker, "datetime", execution.datetime)
    cfg = Qqq0dteConfig(strategy_variant=VARIANT)
    spec = {"trial_id": "trial", "config_hash": "hash", "strategy_config": cfg.to_dict()}
    tail = tmp_path / "shadow.jsonl"
    w = SimpleNamespace(_shadow_spec=lambda _: spec, _apply_auto_kline_time_basis=lambda cfg, **_: cfg, _shadow_tail_path=lambda: str(tail), _worker_account_context=lambda _: {}, _SHADOW_EVENT_COUNT=0, _SHADOW_LAST_EVENT=None)
    selection = Mock(return_value={"spread": select_spread(quotes(), signal(), cfg, NOW)})
    monkeypatch.setattr(worker, "command", selection)
    original_flush = worker._flush_shadow_event
    calls = 0

    def crash_after_reservation(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("crash before tail append")
        return original_flush(*args)

    monkeypatch.setattr(worker, "_flush_shadow_event", crash_after_reservation)
    with pytest.raises(OSError):
        worker.shadow_step(w, raw, bars())
    assert not tail.exists()
    monkeypatch.setattr(worker, "_flush_shadow_event", original_flush)
    monkeypatch.setattr(worker, "quotes", lambda *_: quotes())
    result = worker.shadow_step(w, raw, bars())
    assert result["open_position"] and selection.call_count == 1
    assert json.loads(tail.read_text())["orders_sent"] is False
    assert w._SHADOW_EVENT_COUNT == 1


def test_worker_rejected_config_keeps_original_combo_exits(monkeypatch, tmp_path, execution_env):
    from api import credit_spread_worker as worker
    from api.services import runtime_monitor_service as monitor
    execution, raw, _ = execution_env
    monkeypatch.setattr(worker, "datetime", execution.datetime)
    monkeypatch.delenv("QQQ_0DTE_LIVE_DRY_RUN", raising=False)
    monkeypatch.setattr(worker.time, "sleep", Mock())
    monkeypatch.setattr(monitor, "refresh_runtime_monitor", Mock())
    cfg = Qqq0dteConfig(strategy_variant=VARIANT)
    owned = Qqq0dteConfig(strategy_variant=VARIANT, oa_credit_max_hold_minutes=1)
    row = {**select_spread(quotes(), signal(), cfg, NOW), "id": "a" * 40, "entry_filled": 1, "exit_filled": 0, "entry_terminal": True, "exit_terminal": True, "state": "open", "strategy_config": owned.to_dict(), "entry_at": (NOW - timedelta(minutes=2)).isoformat(), "entry_price": .56, "release_id": "original", "config_hash": "original-hash", "account_id": "account", "broker_provider": "longbridge", "updated_at": NOW.isoformat(), "reconciliation": "confirmed"}
    w = SimpleNamespace(_write_pid=Mock(), _remove_pid=Mock(), _should_stop=Mock(side_effect=[False, True]), _api_get_json=lambda _: {"ok": True, "combos": [row]}, _effective_account_id=lambda _: "account", _apply_worker_account_context=lambda value: value, _load_worker_config=Mock(side_effect=ValueError("invalid replacement")), _fetch_bars=lambda *_: ([], "test"), _apply_auto_kline_time_basis=lambda cfg, **_: cfg, _write_runtime=Mock(), _api_get_option_positions_checked=lambda _: ([], None), _effective_owner_id=lambda _: "alice", ROOT=str(tmp_path))
    action = Mock(return_value={"ok": True})
    monkeypatch.setattr(worker, "command", action)
    monkeypatch.setattr(worker, "quotes", lambda *_: quotes())
    monkeypatch.setattr(worker, "shadow_step", Mock())
    worker.run(w, "fake-config", raw, cfg)
    action.assert_called_once_with(w, raw, "close", combo_id=row["id"])
    assert w._write_runtime.call_args_list[0].args[0]["status"] == "credit_spread_config_reload_rejected"


def test_native_approval_requires_independent_validation_and_shadow(tmp_path, monkeypatch):
    from api.services import agent_strategy_lab_service as lab
    import json
    cfg = Qqq0dteConfig(strategy_variant=VARIANT).to_dict()
    candidate = {"candidate_id": "candidate", "strategy_config": cfg, "strategy_config_patch": cfg, "validation": {"passed": True, "execution_model": "synthetic_single_leg", "config_hash": lab._strategy_config_fingerprint(cfg)}}
    run = {"run_id": "run", "instance": "0dte", "candidates": [candidate]}
    monkeypatch.setattr(lab, "_load_runs", lambda *_: [run])
    with pytest.raises(lab.AgentStrategyLabError, match="validation_required"):
        lab.approve_candidate("run", "candidate", root=tmp_path, force=True)
    candidate["validation"]["execution_model"] = MODEL
    with pytest.raises(lab.AgentStrategyLabError, match="shadow_observation_required"):
        lab.approve_candidate("run", "candidate", root=tmp_path, force=True)
    directory = tmp_path / "data/qqq_0dte"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "live_worker_config.json").write_text(json.dumps({"strategy_config": cfg, "shadow_candidate": {"enabled": True, "candidate_id": "candidate", "config_hash": lab._strategy_config_fingerprint(cfg)}}))
    monkeypatch.setattr(lab, "_shadow_observation_report", lambda *_, **__: {"eligible_for_manual_review": False})
    with pytest.raises(lab.AgentStrategyLabError, match="observation_not_ready"):
        lab.approve_candidate("run", "candidate", root=tmp_path, force=True)


def test_readiness_save_is_account_scoped_expires_and_keeps_live_config(tmp_path, monkeypatch):
    import json
    from api.services import credit_spread_execution as execution
    from api.services import audit_service
    audit = Mock()
    monkeypatch.setattr(audit_service, "append_event", audit)
    directory, _, _ = execution.scope_paths(tmp_path, "alice", "account")
    path = directory / "live_worker_config.json"
    original = {"owner_id": "alice", "account_id": "account", "broker_provider": "longbridge", "strategy_config": Qqq0dteConfig().to_dict()}
    path.write_text(json.dumps(original), encoding="utf-8")
    before = path.read_bytes()
    now = datetime.now(timezone.utc)
    evidence = {"permission_confirmed": True, "native_leg_directions_confirmed": True, "verified_rights": ["call"], "broker_evidence": "broker-confirmed directions and margin", "margin_reservation_usd": 300, "expires_at": (now + timedelta(hours=24)).isoformat()}
    saved = execution.save_readiness(tmp_path, "alice", "account", evidence)
    assert saved["verified_by"] == "alice" and saved["account_id"] == "account"
    assert execution.read_config(directory, "account")[0]["credit_spread_account_readiness"] == saved
    assert path.read_bytes() == before
    assert audit.call_args.kwargs == {"owner_id": "alice", "account_id": "account"}
    with pytest.raises(ValueError, match="mismatch"):
        execution.save_readiness(tmp_path, "alice", "different", evidence)
    with pytest.raises(ValueError, match="seven_days"):
        execution.save_readiness(tmp_path, "alice", "account", {**evidence, "expires_at": (now + timedelta(days=8)).isoformat()})
