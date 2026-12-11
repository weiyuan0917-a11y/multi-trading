from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.factor_lab_live import FactorLiveStore, LiveError, build_plan
from api.factor_lab_live_runtime import order_dict


NOW = datetime(2026, 9, 16, 14, tzinfo=timezone.utc)
STRATEGY = "FLSV-" + "a" * 24


def source():
    return {"shadow_plan": {"as_of": "2026-09-15", "target_positions": [
        {"symbol": "A.US", "target_weight": .5}, {"symbol": "B.US", "target_weight": .5}]}}


def account():
    return {"positions": {}, "open_orders": [], "in_session": True, "available_cash": 20000, "currency": "USD",
            "quotes": {"A.US": {"price": 100, "lot_size": 1}, "B.US": {"price": 200, "lot_size": 1}}}


def request():
    return {"account_id": "alice-main", "market": "us", "strategy_id": STRATEGY, "snapshot_id": "snapshot", "artifact_hash": "b" * 64}


@pytest.fixture
def store(tmp_path):
    store = FactorLiveStore(tmp_path, "alice-main", "us")
    store.configure({"enabled": True, "strategy_id": STRATEGY, "capital": 10000, "max_order_notional": 5000,
                     "max_batch_notional": 10000, "max_position_weight": .6, "fee_reserve_bps": 100, "confirmation_token": "secret"})
    return store


def prepare(store, acc=None):
    acc = acc or account()
    preview = store.preview(source(), request(), lambda _: deepcopy(acc), now=NOW)["batch"]
    req = {"batch_id": preview["batch_id"], "preview_hash": preview["preview_hash"]}
    return req, preview


def confirm(store, req, submit, acc=None, now=NOW, preflight=lambda *args: None):
    return store.confirm(req, lambda _: source(), lambda _: deepcopy(acc or account()), submit, preflight, now=now)


def fill(row, quantity=None, status="filled"):
    return {"order_id": row.get("order_id", "recovered"), "symbol": row["symbol"], "side": row["side"],
            "quantity": row["quantity"], "filled_quantity": row["quantity"] if quantity is None else quantity,
            "remark": row["remark"], "status": status, "price": row["price"], "avg_fill_price": row["price"]}


def test_preview_does_not_submit_or_change_owned_and_secrets_not_saved(store):
    _, preview = prepare(store)
    assert preview["status"] == "preview"
    assert len(preview["plan"]["orders"]) == 2
    assert store.snapshot()["owned"] == {}
    assert store.snapshot()["orders"] == []
    assert "secret" not in store.policy_path.read_text()


def test_positive_weight_below_one_lot_is_blocked():
    policy = {"enabled": True, "strategy_id": STRATEGY, "capital": 10,
              "max_order_notional": 5000, "max_batch_notional": 10000,
              "max_position_weight": 1, "fee_reserve_bps": 100}
    acc = {**account(), "quotes": {"A.US": {"price": 100, "lot_size": 100},
                                    "B.US": {"price": 200, "lot_size": 1}}}
    plan = build_plan(source(), policy, {}, acc)
    assert "below_one_lot:A.US" in plan["blocks"]


def test_submit_is_once_across_threads_and_restart(store):
    req, _ = prepare(store)
    calls = []
    def submit(row):
        calls.append(row["remark"])
        return {"order_id": str(len(calls))}
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: confirm(store, req, submit), range(2)))
    assert sorted(row["duplicate"] for row in results) == [False, True]
    restarted = FactorLiveStore(store.root.parent.parent, "alice-main", "us")
    assert confirm(restarted, req, submit)["duplicate"]
    assert len(calls) == 2 and len(set(calls)) == 2
    assert store.snapshot()["owned"] == {}


def test_timeout_is_unknown_no_retry_and_recovered_by_lookup(store):
    req, _ = prepare(store)
    calls = []
    def timeout(row):
        calls.append(deepcopy(row))
        raise TimeoutError("accepted but reply lost")
    first = confirm(store, req, timeout)
    assert first["batch"]["status"] == "unknown"
    assert confirm(store, req, timeout)["duplicate"]
    assert len(calls) == 1  # Remaining orders were not submitted.
    assert store.reconcile(lambda row: None)["orders"][0]["status"] == "unknown"
    assert prepare(store)[1]["status"] == "blocked"
    out = store.reconcile(lambda row: fill(row))
    assert out["owned"] == {"A.US": 50}
    assert any(b["status"] == "closed_with_shortfall" for b in out["batches"])
    store.reconcile(lambda row: fill(row))
    assert store.snapshot()["owned"] == {"A.US": 50}


def test_partial_fill_accounting_is_incremental_and_terminal_rejection_does_not_fake_fill(store):
    req, _ = prepare(store)
    confirm(store, req, lambda row: {"order_id": row["symbol"]})
    store.reconcile(lambda row: fill(row, 10, "partialfilled"))
    store.reconcile(lambda row: fill(row, 10, "partialfilled"))
    assert store.snapshot()["owned"] == {"A.US": 10, "B.US": 10}
    store.reconcile(lambda row: fill(row, 15 if row["symbol"] == "A.US" else 10, "partialwithdrawal"))
    assert store.snapshot()["owned"] == {"A.US": 15, "B.US": 10}


@pytest.mark.parametrize("change,code", [
    (lambda a: a["positions"].update({"A.US": {"quantity": 1, "available_quantity": 1}}), "unmanaged_or_changed_position"),
    (lambda a: a.update(open_orders=[{"order_id": "external"}]), "account_has_open_orders"),
    (lambda a: a.update(available_cash=9999), "insufficient_cash"),
    (lambda a: a.update(in_session=False), "outside_market_session"),
    (lambda a: a["quotes"]["A.US"].update(lot_size=100), "below_one_lot"),
    (lambda a: a.update(blocks=["global_kill_switch"]), "global_kill_switch"),
])
def test_preview_guards(store, change, code):
    acc = account()
    change(acc)
    # 10k allocation includes two round lots (50 + 25), with a 1% fee reserve.
    _, preview = prepare(store, acc)
    assert preview["status"] == "blocked"
    assert any(code in block for block in preview["plan"]["blocks"])


def test_sell_only_owned_positions_never_unrelated_manual_holdings(store):
    acc = account()
    acc["positions"] = {"C.US": {"quantity": 10, "available_quantity": 5}, "MANUAL.US": {"quantity": 99, "available_quantity": 99}}
    acc["quotes"]["C.US"] = {"price": 10, "lot_size": 1}
    plan = build_plan(source(), store.policy(), {"C.US": 10}, acc)
    assert "sell_quantity_unavailable:C.US" in plan["blocks"]
    assert "MANUAL.US" not in [row["symbol"] for row in plan["rows"]]
    assert plan["required_cash"] == 10100  # No credit for the proposed sale.


@pytest.mark.parametrize("case", ["expired", "cash", "position", "price", "lot", "policy", "pause", "superseded"])
def test_confirm_rechecks_before_any_submission(store, case):
    req, _ = prepare(store)
    acc, now = account(), NOW
    if case == "expired": now += timedelta(seconds=61)
    if case == "cash": acc["available_cash"] = 1
    if case == "position": acc["positions"]["UNRELATED.US"] = {"quantity": 1, "available_quantity": 1}
    if case == "price": acc["quotes"]["A.US"]["price"] = 101
    if case == "lot": acc["quotes"]["A.US"]["lot_size"] = 2
    if case == "policy": store.configure({**store.policy(), "enabled": False})
    if case == "pause": store.pause()
    if case == "superseded": prepare(store)
    with pytest.raises(LiveError):
        confirm(store, req, lambda _: pytest.fail("must not submit"), acc, now=now)
    assert store.snapshot()["orders"] == []


def test_emergency_pause_between_orders_stops_remaining_submissions(store):
    req, _ = prepare(store)
    def submit(row):
        store.pause()
        return {"order_id": "first"}
    out = confirm(store, req, submit)
    assert out["batch"]["status"] == "stopped"
    assert len(store.snapshot()["orders"]) == 1


def test_cancel_not_assumed_filled_or_canceled_until_broker_reply(store):
    req, _ = prepare(store)
    confirm(store, req, lambda row: {"order_id": row["symbol"]})
    order = store.snapshot()["orders"][0]
    calls = []
    store.cancel(order["order_key"], calls.append)
    store.cancel(order["order_key"], calls.append)
    assert calls == ["A.US"]
    assert store.snapshot()["orders"][0]["status"] == "cancel_pending"
    store.reconcile(lambda row: fill(row, 0, "canceled"))
    assert store.snapshot()["owned"] == {}


def test_drift_and_corrupt_journal_block(store):
    req, _ = prepare(store)
    confirm(store, req, lambda row: {"order_id": row["symbol"]})
    with pytest.raises(LiveError, match="mismatch"):
        store.reconcile(lambda row: {**fill(row), "remark": "another-strategy"})
    store.state_path.write_text("{}")
    with pytest.raises(LiveError, match="corrupt"):
        store.snapshot()


def test_cross_account_and_market_preview_cannot_be_confirmed(store, tmp_path):
    req, _ = prepare(store)
    for other in [FactorLiveStore(tmp_path, "bob", "us"), FactorLiveStore(tmp_path, "alice-main", "hk")]:
        with pytest.raises(LiveError):
            confirm(other, req, lambda _: pytest.fail("wrong account"))


def test_rebind_updates_all_bound_markets_after_account_wide_position_check(store):
    root = store.root.parent.parent
    old = "old-credential-fingerprint"
    store.configure({**store.policy(), "broker_identity": old})
    hk = FactorLiveStore(root, "alice-main", "hk")
    hk.configure({**store.policy(), "enabled": True, "broker_identity": old})
    hk.pause()
    state = store.read()
    state["owned"] = {"A.US": 50, "700.HK": 200}
    state["latest_preview"] = {"us": "old-us", "hk": "old-hk"}
    store.write(state)
    result = store.rebind_identity("current-credential-fingerprint", lambda: {
        "broker_identity": "current-credential-fingerprint", "open_orders": [],
        "positions": {"A.US": {"quantity": 50, "available_quantity": 50},
                      "700.HK": {"quantity": 200, "available_quantity": 200},
                      "MANUAL.US": {"quantity": 3, "available_quantity": 3}}}, owner_id="alice", now=NOW)
    assert not result["duplicate"]
    assert result["verification"]["unmanaged_positions"] == {"MANUAL.US": 3}
    assert store.policy()["broker_identity"] == "current-credential-fingerprint"
    assert hk.policy()["broker_identity"] == "current-credential-fingerprint"
    assert not store.policy()["enabled"] and not hk.policy()["enabled"]
    assert hk.paused()  # Rebinding never resumes a market that was paused.
    assert store.read()["latest_preview"] == {}
    event = store.read()["credential_rebinds"][-1]
    assert event["actor_owner_id"] == "alice" and event["submission_disabled"]


@pytest.mark.parametrize("case", ["local_order", "broker_order", "position_mismatch"])
def test_rebind_blocks_unresolved_orders_or_owned_position_mismatch(store, case):
    store.configure({**store.policy(), "broker_identity": "old"})
    state = store.read()
    if case == "local_order":
        state["orders"]["FLO-local"] = {"market": "hk", "status": "unknown"}
    if case == "position_mismatch":
        state["owned"] = {"A.US": 5}
    store.write(state)
    called = []
    def inventory():
        called.append(True)
        return {"broker_identity": "new", "open_orders": [{}] if case == "broker_order" else [],
                "positions": {"A.US": {"quantity": 4, "available_quantity": 4}} if case == "position_mismatch" else {}}
    with pytest.raises(LiveError, match={"local_order": "unresolved", "broker_order": "open_orders", "position_mismatch": "position_mismatch"}[case]):
        store.rebind_identity("new", inventory, owner_id="alice", now=NOW)
    assert called == ([] if case == "local_order" else [True])


def test_reconcile_all_updates_another_market_before_rebind(store):
    state = store.read()
    state["orders"]["FLO-hk"] = {"market": "hk", "status": "submitted", "symbol": "700.HK", "side": "buy",
                                  "quantity": 200, "price": 10, "remark": "FLO-hk", "order_id": "hk-1",
                                  "accounted_fill": 0}
    store.write(state)
    result = store.reconcile_all(lambda row: {"order_id": "hk-1", "symbol": "700.HK", "side": "buy",
        "quantity": 200, "filled_quantity": 200, "status": "filled", "remark": "FLO-hk", "price": 10, "avg_fill_price": 10})
    assert result["owned"] == {"700.HK": 200}
    assert store.read()["orders"]["FLO-hk"]["status"] == "filled"


def test_rebind_pending_fail_closed_until_a_fresh_l3_recovery_check(store):
    store.configure({**store.policy(), "broker_identity": "old"})
    state = store.read()
    state["rebind_pending"] = {"at": NOW.isoformat(), "current_identity_prefix": "new"}
    store.write(state)
    assert store.snapshot()["rebind_pending"]
    with pytest.raises(LiveError, match="rebind_recovery_required"):
        store.preview(source(), request(), lambda _: account(), now=NOW)
    outcome = store.rebind_identity("new", lambda: {"broker_identity": "new", "open_orders": [], "positions": {}}, owner_id="alice", now=NOW)
    assert outcome["ok"] and not store.snapshot()["rebind_pending"]
    assert store.policy()["broker_identity"] == "new"


def test_rebind_blocks_inconsistent_old_market_bindings_without_recovery_marker(store):
    root = store.root.parent.parent
    store.configure({**store.policy(), "broker_identity": "old-us"})
    hk = FactorLiveStore(root, "alice-main", "hk")
    hk.configure({**store.policy(), "broker_identity": "old-hk"})
    with pytest.raises(LiveError, match="binding_inconsistent"):
        store.rebind_identity("new", lambda: pytest.fail("must not read broker on inconsistent local state"), owner_id="alice", now=NOW)


def test_routes_validate_confirmation_and_scope_owner(monkeypatch):
    from api.routers import auto_trader as routes
    calls = []
    monkeypatch.setattr(routes, "require_entitlement", lambda *args: SimpleNamespace(owner_id="alice", role="owner"))
    monkeypatch.setattr(routes.rt, "auto_trader_factor_lab_live", lambda action, body, **kw: calls.append((action, body, kw)) or {"ok": True})
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app) as client:
        prefix = "/auto-trader/research/factor-lab/live/"
        assert client.post(prefix + "confirm", json={"account_id": "alice-main", "market": "us"}).status_code == 422
        assert client.post(prefix + "preview", json=request()).status_code == 200
        assert calls[0][2] == {"owner_id": "alice"}
        assert client.post(prefix + "rebind", json={"account_id": "alice-main", "market": "us"}).status_code == 422
        assert client.post(prefix + "rebind", json={"account_id": "alice-main", "market": "us",
            "confirmation": "REBIND_LIVE_FACTOR_CREDENTIALS", "confirmation_token": "test-token"}).status_code == 200
        assert calls[-1][0] == "rebind" and calls[-1][2] == {"owner_id": "alice"}
        monkeypatch.setattr(routes, "require_entitlement", lambda *args: SimpleNamespace(owner_id="alice", role="viewer"))
        assert client.post(prefix + "pause", json={"account_id": "alice-main", "market": "us"}).status_code == 403


def test_order_status_normalization():
    value = order_dict(SimpleNamespace(order_id="1", symbol="A.US", side="OrderSide.Buy", quantity=10,
        executed_quantity=3, status="OrderStatus.PartialFilled", remark="FLO-test", executed_price=100))
    assert value["side"] == "buy" and value["status"] == "partialfilled" and value["filled_quantity"] == 3


def test_process_crash_after_submit_never_resubmits(store):
    req, _ = prepare(store)
    def crash(row):
        raise KeyboardInterrupt("process exit after broker accepted")
    with pytest.raises(KeyboardInterrupt):
        confirm(store, req, crash)
    assert confirm(store, req, lambda _: pytest.fail("never retry"))["duplicate"]
    assert store.snapshot()["orders"][0]["status"] == "submitting"
    store.reconcile(lambda row: fill(row))
    assert store.snapshot()["owned"] == {"A.US": 50}


def test_risk_failure_prevents_entire_batch(store):
    req, _ = prepare(store)
    def blocked(order, account):
        if order["symbol"] == "B.US":
            raise LiveError("risk block")
    with pytest.raises(LiveError, match="risk block"):
        confirm(store, req, lambda _: pytest.fail("no first order before all checks"), preflight=blocked)
    assert store.snapshot()["orders"] == []


def test_l3_failure_cannot_enter_store_confirmation(store, monkeypatch):
    from api import main, factor_lab_live_runtime as runtime
    monkeypatch.setattr(main, "_factor_lab_store_for_owner", lambda _: SimpleNamespace(root=store.root.parent.parent))
    monkeypatch.setattr(main, "ACCOUNT_REGISTRY", SimpleNamespace(get_account_record=lambda *a, **k: object()))
    policy = store.policy()
    store.configure({**policy, "broker_identity": "test-identity"})
    monkeypatch.setattr(runtime, "LiveBroker", lambda *args: SimpleNamespace(identity="test-identity"))
    def no_l3(*args, **kwargs):
        raise HTTPException(403, "L3 disabled")
    monkeypatch.setattr(main, "_ensure_l3_confirmation", no_l3)
    req, _ = prepare(store)
    with pytest.raises(HTTPException) as error:
        runtime.factor_live_action("confirm", {**req, "account_id": "alice-main", "market": "us",
            "confirmation": "SUBMIT_LIVE_FACTOR_BATCH", "confirmation_token": "incorrect"}, owner_id="alice")
    assert error.value.status_code == 403
    assert not store.snapshot()["orders"]


def test_rebind_l3_failure_does_not_create_a_broker_context(store, monkeypatch):
    from api import main, factor_lab_live_runtime as runtime
    store.configure({**store.policy(), "broker_identity": "old"})
    monkeypatch.setattr(main, "_factor_lab_store_for_owner", lambda _: SimpleNamespace(root=store.root.parent.parent))
    monkeypatch.setattr(main, "ACCOUNT_REGISTRY", SimpleNamespace(get_account_record=lambda *a, **k: object()))
    created = []
    class NeverBroker:
        def __init__(self, *args):
            created.append(args)
    monkeypatch.setattr(runtime, "LiveBroker", NeverBroker)
    monkeypatch.setattr(main, "_ensure_l3_confirmation", lambda *args, **kwargs: (_ for _ in ()).throw(HTTPException(403, "L3 disabled")))
    with pytest.raises(HTTPException) as error:
        runtime.factor_live_action("rebind", {"account_id": "alice-main", "market": "us",
            "confirmation": "REBIND_LIVE_FACTOR_CREDENTIALS", "confirmation_token": "wrong"}, owner_id="alice")
    assert error.value.status_code == 403 and not created


def test_rebind_runtime_reconciles_then_rotates_without_a_broker_write(store, monkeypatch):
    from api import main, factor_lab_live_runtime as runtime
    store.configure({**store.policy(), "broker_identity": "old"})
    monkeypatch.setattr(main, "_factor_lab_store_for_owner", lambda _: SimpleNamespace(root=store.root.parent.parent))
    monkeypatch.setattr(main, "ACCOUNT_REGISTRY", SimpleNamespace(get_account_record=lambda *a, **k: object()))
    l3 = []
    monkeypatch.setattr(main, "_ensure_l3_confirmation", lambda token, **kw: l3.append((token, kw)))
    class ReadOnlyBroker:
        identity = "new"
        def __init__(self, *args): pass
        def lookup(self, row): pytest.fail("no order should be looked up")
        def audit_inventory(self): return {"broker_identity": "new", "open_orders": [], "positions": {}}
    monkeypatch.setattr(runtime, "LiveBroker", ReadOnlyBroker)
    result = runtime.factor_live_action("rebind", {"account_id": "alice-main", "market": "us",
        "confirmation": "REBIND_LIVE_FACTOR_CREDENTIALS", "confirmation_token": "l3"}, owner_id="alice")
    assert result["ok"] and not result["duplicate"] and result["reconciled_order_count"] == 0
    assert l3 == [("l3", {"owner_id": "alice"})]
    assert store.policy()["broker_identity"] == "new" and not store.policy()["enabled"]


def test_longbridge_remark_survives_guarded_service_layer(monkeypatch):
    from api.brokers import service_layer
    from api.brokers.longbridge_adapter import LongBridgeAdapter
    calls = []
    adapter = LongBridgeAdapter()
    ctx = SimpleNamespace(submit_order=lambda **kw: calls.append(kw) or SimpleNamespace(order_id="123"))
    monkeypatch.setattr(service_layer, "_adapter_for_context", lambda _: adapter)
    monkeypatch.setattr(service_layer, "guard_before_submit_order", lambda **kw: ("test-key", None))
    monkeypatch.setattr(service_layer, "record_submit_result", lambda *args: None)
    service_layer.submit_order(ctx, symbol="A.US", order_type="limit", side="buy", submitted_quantity=10,
                               time_in_force="day", submitted_price=100, remark="FLO-" + "1" * 24)
    assert calls[0]["remark"] == "FLO-" + "1" * 24


@pytest.fixture
def mocked_broker(monkeypatch):
    from api import factor_lab_live_runtime as runtime
    now = datetime.now(timezone.utc)
    calls = {"submitted": [], "history": [], "scope": []}
    position = SimpleNamespace(symbol="A.US", quantity=20, available_quantity=20)
    quote = SimpleNamespace(symbol="A.US", last_done=100, timestamp=now)
    def history(**kw):
        calls["history"].append(kw)
        return []
    tctx = SimpleNamespace(history_orders=history,
        estimate_max_purchase_quantity=lambda **kw: SimpleNamespace(cash_max_qty=100))
    def scoped(account_id, *, owner_id):
        calls["scope"].append((account_id, owner_id))
        return SimpleNamespace(), tctx
    main = SimpleNamespace(
        ACCOUNT_REGISTRY=SimpleNamespace(get_account_record=lambda *a, **kw: SimpleNamespace(
            broker_provider="longbridge", account_id="explicit-account", credentials=SimpleNamespace(app_key="test", access_token="test-only"))),
        _gateway_enabled=lambda: False, ensure_contexts=scoped,
        broker_get_today_orders=lambda _: [],
        broker_get_stock_positions=lambda _: SimpleNamespace(channels=[SimpleNamespace(positions=[position])]),
        broker_get_account_balance=lambda _: [SimpleNamespace(cash_infos=[SimpleNamespace(currency="USD", available_cash=20000)])],
        broker_get_quotes=lambda *a: [quote], broker_get_static_info=lambda *a: [SimpleNamespace(symbol="A.US", lot_size=1)],
        _extract_quote_timestamp=lambda row: row.timestamp,
        broker_service=SimpleNamespace(submit_order=lambda ctx, **kw: calls["submitted"].append((ctx, kw)) or SimpleNamespace(order_id="mock-order")),
        get_manager=lambda: SimpleNamespace(full_check_before_order=lambda **kw: {"passed": True}))
    monkeypatch.setattr(runtime, "live_trading_kill_switch_enabled", lambda: False)
    monkeypatch.setattr(runtime, "live_trading_dry_run_enabled", lambda: False)
    monkeypatch.setattr(runtime, "market_session_state", lambda _: {"in_session": True})
    return runtime.LiveBroker(main, "alice", "explicit-account", "us"), calls, position, quote


def test_live_broker_reads_explicit_account_currency_and_pending_history(mocked_broker):
    broker, calls, _, _ = mocked_broker
    result = broker.account(["A.US"])
    assert calls["scope"] == [("explicit-account", "alice")]
    assert calls["history"][0]["start_at"].year == 2000
    assert calls["history"][0]["status"]
    from longbridge.openapi import OrderStatus
    assert OrderStatus.New in calls["history"][0]["status"]
    # ``Unknown`` is an SDK sentinel, not a broker queryable order status;
    # Longbridge rejects the history request with error 13 when it is included.
    assert OrderStatus.Unknown not in calls["history"][0]["status"]
    assert OrderStatus.Filled not in calls["history"][0]["status"]
    assert OrderStatus.Canceled not in calls["history"][0]["status"]
    assert result["available_cash"] == 20000 and result["currency"] == "USD"
    assert result["positions"]["A.US"] == {"quantity": 20, "available_quantity": 20}
    assert result["quotes"]["A.US"] == {"price": 100, "lot_size": 1}


def test_live_broker_audit_inventory_needs_no_quote_or_cash_reads(mocked_broker, monkeypatch):
    broker, calls, _, _ = mocked_broker
    monkeypatch.setattr(broker.m, "broker_get_quotes", lambda *args: pytest.fail("audit must not read quotes"))
    monkeypatch.setattr(broker.m, "broker_get_account_balance", lambda *args: pytest.fail("audit must not read cash"))
    result = broker.audit_inventory()
    assert result["broker_identity"] == broker.identity
    assert result["positions"]["A.US"]["quantity"] == 20
    assert not result["open_orders"] and calls["history"][0]["start_at"].year == 2000


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_live_broker_submit_preserves_reviewed_values_and_context(mocked_broker, side):
    broker, calls, _, _ = mocked_broker
    result = broker.submit({"symbol": "A.US", "side": side, "quantity": 10, "price": 100, "remark": "FLO-test"})
    assert result == {"order_id": "mock-order", "dry_run": False}
    ctx, order = calls["submitted"][0]
    assert ctx is broker.tctx
    assert order["submitted_quantity"] == 10 and order["submitted_price"] == 100
    assert order["remark"] == "FLO-test" and order["time_in_force"] == "day" and order["order_type"] == "limit"


@pytest.mark.parametrize("change", ["cash", "sell_available", "quote", "kill"])
def test_live_broker_per_order_recheck_never_submits_on_changed_state(mocked_broker, monkeypatch, change):
    from api import factor_lab_live_runtime as runtime
    broker, calls, position, quote = mocked_broker
    side = "buy"
    if change == "cash":
        broker.tctx.estimate_max_purchase_quantity = lambda **kw: SimpleNamespace(cash_max_qty=1)
    elif change == "sell_available":
        side, position.available_quantity = "sell", 1
    elif change == "quote":
        quote.timestamp -= timedelta(seconds=60)
    else:
        monkeypatch.setattr(runtime, "live_trading_kill_switch_enabled", lambda: True)
    with pytest.raises(LiveError):
        broker.submit({"symbol": "A.US", "side": side, "quantity": 10, "price": 100, "remark": "FLO-test"})
    assert not calls["submitted"]


@pytest.mark.parametrize("failed_stage", ["today_orders", "history_orders", "positions"])
def test_live_broker_inventory_failure_identifies_safe_query_stage(failed_stage):
    from api.factor_lab_live_runtime import LiveBroker, BrokerInventoryQueryError

    def fail(_ctx):
        raise RuntimeError("provider detail is intentionally not exposed")

    main = SimpleNamespace(
        broker_get_today_orders=(fail if failed_stage == "today_orders" else lambda _: []),
        broker_get_stock_positions=(fail if failed_stage == "positions" else lambda _: SimpleNamespace(channels=[])),
    )
    def history(**_kwargs):
        if failed_stage == "history_orders":
            raise RuntimeError("provider detail is intentionally not exposed")
        return []
    broker = object.__new__(LiveBroker)
    broker.m = main
    broker.tctx = SimpleNamespace(history_orders=history)

    with pytest.raises(BrokerInventoryQueryError) as error:
        broker.inventory()
    assert error.value.stage == failed_stage
    assert error.value.code == "RuntimeError"
    assert "provider detail" not in str(error.value)
