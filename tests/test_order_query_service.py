from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import json
import subprocess
import sys
import threading
import time

import pytest

from api.services.order_query_service import (
    OrderQueryUnavailable, SharedOrderQueries, identity_keys,
    ORDER_QUERY_META, order_query_policy,
)
from api.brokers import service_layer
from api.brokers.base import BrokerCredentials


def test_cache_preserves_order_fields_and_isolates_account_owner_and_credentials(tmp_path):
    store = SharedOrderQueries(tmp_path / "orders.db", interval=0.01)
    stamp = datetime(2026, 10, 2, tzinfo=timezone.utc)
    source = Mock(return_value=[SimpleNamespace(order_id="one", status="OrderStatus.New", quantity=Decimal("2"),
                                                submitted_at=stamp, raw={"fee": Decimal("0.45")})])
    first = identity_keys("longbridge", "owner", "execution", "token1")
    rows, meta = store.query(*first, source)
    rows[0].order_id = "modified-by-caller"
    rows, meta = store.query(*first, source)
    assert source.call_count == 1 and meta["source"] == "cache"
    assert rows[0].order_id == "one" and rows[0].quantity == Decimal("2")
    assert rows[0].submitted_at == stamp and rows[0].raw["fee"] == Decimal("0.45")
    for owner, account, credential in [("owner", "market", "token1"), ("other", "execution", "token1"),
                                       ("owner", "execution", "rotated")]:
        store.query(*identity_keys("longbridge", owner, account, credential), source)
    assert source.call_count == 4


def test_concurrent_consumers_share_one_refresh(tmp_path):
    stores = [SharedOrderQueries(tmp_path / "orders.db", interval=0.01) for _ in range(2)]
    started = threading.Event()
    release = threading.Event()
    def load():
        started.set()
        assert release.wait(2)
        return [SimpleNamespace(order_id="one")]
    loader = Mock(side_effect=load)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(stores[0].query, "scope", "quota", loader)
        assert started.wait(2)
        second = pool.submit(stores[1].query, "scope", "quota", loader)
        release.set()
        assert first.result()[0][0].order_id == second.result()[0][0].order_id
    assert loader.call_count == 1


def test_snapshots_and_cooldowns_are_shared_between_processes(tmp_path):
    path = tmp_path / "orders.db"
    store = SharedOrderQueries(path, interval=0.01)
    store.query("scope", "quota", lambda: [SimpleNamespace(order_id="cross-process")])
    code = """
import sys
from api.services.order_query_service import SharedOrderQueries
def forbidden():
    raise AssertionError('unnecessary broker call')
rows,meta=SharedOrderQueries(sys.argv[1]).query('scope','quota',forbidden,purpose='display')
assert rows[0].order_id=='cross-process' and meta['source']=='cache'
"""
    subprocess.run([sys.executable, "-c", code, str(path)], check=True, capture_output=True, timeout=20)
    store.invalidate("quota")
    with pytest.raises(OrderQueryUnavailable):
        store.query("scope", "quota", Mock(side_effect=RuntimeError("429002 retry after: 6s")))
    code = """
import sys
from api.services.order_query_service import SharedOrderQueries,OrderQueryUnavailable
try:
    SharedOrderQueries(sys.argv[1]).query('scope','quota',lambda: (_ for _ in ()).throw(AssertionError('broker bypass')))
except OrderQueryUnavailable as e:
    assert e.status_code==429 and e.retry_after>0
else: raise AssertionError('cooldown not shared')
"""
    subprocess.run([sys.executable, "-c", code, str(path)], check=True, capture_output=True, timeout=20)


def test_rate_limit_honors_broker_delay_without_retry_or_empty_result(tmp_path):
    store = SharedOrderQueries(tmp_path / "orders.db", interval=0.01)
    loader = Mock(side_effect=RuntimeError("OpenApiException code=429002 retry after: 4.5s"))
    with pytest.raises(OrderQueryUnavailable) as first:
        store.query("scope", "quota", loader)
    assert first.value.retry_after >= 4.5 and first.value.status_code == 429
    with pytest.raises(OrderQueryUnavailable):
        store.query("scope", "quota", loader)
    assert loader.call_count == 1
    assert store.metrics("scope")["safety"] == {"broker_calls": 1, "cooldown_hits": 1, "rate_limited": 1, "requests": 2}


def test_mutation_invalidates_old_snapshot_and_blocks_reads_until_finished(tmp_path):
    store = SharedOrderQueries(tmp_path / "orders.db", interval=0.01)
    store.query("scope", "quota", lambda: [])
    one = store.begin_mutation("quota")
    two = store.begin_mutation("quota")
    store.end_mutation("quota", one)
    with pytest.raises(OrderQueryUnavailable, match="mutation_pending"):
        store.query("scope", "quota", lambda: [])
    store.end_mutation("quota", two)
    rows, meta = store.query("scope", "quota", lambda: [SimpleNamespace(order_id="new-order")])
    assert rows[0].order_id == "new-order" and meta["source"] == "broker"


def test_mutation_during_refresh_never_publishes_old_orders(tmp_path):
    store = SharedOrderQueries(tmp_path / "orders.db", interval=0.01)
    def load():
        store.invalidate("quota")
        return []
    with pytest.raises(OrderQueryUnavailable, match="changed_during_refresh"):
        store.query("scope", "quota", load)
    rows, meta = store.query("scope", "quota", lambda: [SimpleNamespace(order_id="new")])
    assert meta["source"] == "broker" and rows[0].order_id == "new"


def test_confirmation_requires_new_snapshot_and_budget_never_fails_open(tmp_path):
    store = SharedOrderQueries(tmp_path / "orders.db", interval=0.2, wait_seconds=0.05)
    loader = Mock(return_value=[])
    store.query("scope", "quota", loader)
    with pytest.raises(OrderQueryUnavailable, match="busy"):
        store.query("scope", "quota", loader, purpose="confirm")
    assert loader.call_count == 1
    store = SharedOrderQueries(tmp_path / "orders.db", interval=0.01)
    store.query("scope", "quota", loader, purpose="confirm")
    assert loader.call_count == 2


def test_store_failure_never_calls_broker(tmp_path):
    path = tmp_path / "orders.db"
    path.mkdir()
    with pytest.raises(OrderQueryUnavailable, match="store_unavailable"):
        SharedOrderQueries(path)


def test_bound_execution_context_ignores_market_account_and_mutations_invalidate(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTITRADING_ORDER_QUERY_DB", str(tmp_path / "orders.db"))
    monkeypatch.setenv("MULTITRADING_ORDER_QUERY_INTERVAL_SECONDS", "0.01")
    execution, market = object(), object()
    credential = BrokerCredentials("app", "secret", "execution-token")
    service_layer.bind_contexts_to_broker(None, execution, "longbridge", "execution", owner_id="alice", credentials=credential)
    service_layer.bind_contexts_to_broker(None, market, "longbridge", "market", owner_id="alice",
                                         credentials=BrokerCredentials("app2", "secret2", "market-token"))
    adapter = SimpleNamespace(get_today_orders=Mock(side_effect=lambda ctx: [SimpleNamespace(order_id="execution" if ctx is execution else "market")]),
                              submit_stock_order=Mock(return_value=SimpleNamespace(order_id="accepted")), cancel_order=Mock())
    monkeypatch.setattr(service_layer, "_adapter_for_context", lambda ctx: adapter)
    monkeypatch.setattr(service_layer, "guard_before_submit_order", lambda **kwargs: ("test-key", None))
    monkeypatch.setattr(service_layer, "record_submit_result", lambda *args: None)
    try:
        with order_query_policy("safety"):
            assert service_layer.get_today_orders(execution)[0].order_id == "execution"
            assert ORDER_QUERY_META.get()["account_id"] == "execution"
        assert service_layer.get_today_orders(market)[0].order_id == "market"
        service_layer.get_today_orders(execution)
        assert adapter.get_today_orders.call_count == 2
        service_layer.submit_order(execution, symbol="QQQ.US", order_type="limit", side="buy", submitted_quantity=1, time_in_force="day")
        service_layer.get_today_orders(execution)
        assert adapter.get_today_orders.call_count == 3
        service_layer.cancel_order(execution, "accepted")
        service_layer.get_today_orders(execution)
        assert adapter.get_today_orders.call_count == 4
        assert adapter.submit_stock_order.call_count == adapter.cancel_order.call_count == 1
    finally:
        service_layer.unbind_contexts(None, execution)
        service_layer.unbind_contexts(None, market)


def test_worker_order_confirmation_makes_one_query_and_preserves_unknown(monkeypatch):
    from api import qqq_0dte_live_worker as worker
    loader = Mock(return_value=[{"order_id": "a", "status": "Filled"}, {"order_id": "b", "status": "New"}])
    monkeypatch.setattr(worker, "_api_get_option_orders", loader)
    rows, detail = worker._api_get_option_orders_by_ids({"account_id": "execution"}, ["a", "b"])
    assert set(rows) == {"a", "b"} and detail["ok"]
    loader.assert_called_once_with({"account_id": "execution"}, status="all")
    loader.side_effect = RuntimeError("order_query_rate_limited")
    rows, detail = worker._api_get_option_orders_by_ids({"account_id": "execution"}, ["a"])
    assert rows == {} and not detail["ok"] and detail["missing"] == ["a"]


def test_worker_checks_returned_account_and_query_failure(monkeypatch):
    from api import qqq_0dte_live_worker as worker
    paths = []
    def wrong_account(path, **kwargs):
        paths.append(path)
        return {"orders": [], "order_query": {"account_id": "market", "owner_id": "alice"}}
    monkeypatch.setattr(worker, "_api_get_json", wrong_account)
    raw = {"account_id": "execution", "owner_id": "alice"}
    with pytest.raises(RuntimeError, match="account_mismatch"):
        worker._api_get_option_orders(raw)
    assert "account_id=execution" in paths[0] and "purpose=confirm" in paths[0]
    monkeypatch.setattr(worker, "_api_get_json", lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match="orders_api_unavailable"):
        worker._api_get_option_orders(raw)


def test_default_order_route_uses_execution_context_even_with_separate_market_account(monkeypatch):
    from api import main
    from api import runtime_bridge as rt
    registry = Mock()
    registry._normalize_owner_id.return_value = "alice"
    execution_context = object()
    registry.ensure_contexts.return_value = (object(), execution_context, "execution")
    monkeypatch.setattr(main, "ACCOUNT_REGISTRY", registry)
    monkeypatch.setattr(main, "refresh_active_account_refs", lambda: None)
    route = SimpleNamespace(execution_account_id="execution", market_data_account="market")
    monkeypatch.setattr("api.services.account_routing.resolve_account_routing", lambda *args, **kwargs: route)
    svc = Mock(return_value={"orders": []})
    monkeypatch.setattr(main, "svc_get_option_orders", svc)
    monkeypatch.setattr(rt, "_m", lambda: main)
    rt.options_orders(owner_id="alice")
    registry.ensure_contexts.assert_called_once_with("execution", owner_id="alice", allow_non_default=True)
    assert svc.call_args.args == (execution_context,)


def test_rate_limit_http_response_is_structured_not_empty_orders():
    import asyncio
    from api.main import order_query_unavailable_handler
    response = asyncio.run(order_query_unavailable_handler(None, OrderQueryUnavailable("order_query_rate_limited", 4.5, throttled=True)))
    body = json.loads(response.body)
    assert response.status_code == 429 and response.headers["Retry-After"] == "5"
    assert body["available"] is False and "orders" not in body


def test_stock_and_option_routes_include_pending_cancel_and_preserve_account(monkeypatch):
    from fastapi.testclient import TestClient
    from api import main
    from api.routers import options_trade
    from longbridge.openapi import OrderStatus
    orders = [SimpleNamespace(order_id=str(i), symbol="QQQ261002C00740000.US", side="Buy", quantity=1,
                              price=1, status=status) for i, status in enumerate([
                                  OrderStatus.New, OrderStatus.PendingCancel, OrderStatus.PartialFilled,
                                  OrderStatus.Filled, OrderStatus.Canceled])]
    ctx = object()
    ensure = Mock(return_value=(None, ctx))
    monkeypatch.setattr(main, "ensure_contexts", ensure)
    monkeypatch.setattr(main, "_gateway_get_json", lambda *args, **kwargs: None)
    monkeypatch.setattr(main, "broker_get_today_orders", lambda trade: orders)
    monkeypatch.setattr(service_layer, "get_today_orders", lambda trade: orders)
    monkeypatch.setattr(options_trade, "_require_feature", lambda *args: "alice")
    monkeypatch.setattr(options_trade, "_require_user", lambda *args: "alice")
    client = TestClient(main.app)
    for route in ("/trade/orders", "/options/orders"):
        response = client.get(route, params={"account_id": "execution", "status": "active"})
        assert response.status_code == 200
        assert {row["status"] for row in response.json()["orders"]} == {"New", "PendingCancel", "PartialFilled"}
        ensure.assert_called_with("execution", owner_id="alice")
    from api import qqq_0dte_live_worker as worker
    assert worker._order_status_kind({"status": "OrderStatus.PendingCancel"}) == "active"
    assert worker._order_status_kind({"status": "WaitToCancel"}) == "active"


def test_display_refresh_yields_to_waiting_confirmation(tmp_path):
    store = SharedOrderQueries(tmp_path / "orders.db", interval=0.01, wait_seconds=0.05)
    with store._db() as db:
        db.execute("INSERT INTO order_query_waiters VALUES (?,?,?)", ("worker", "quota", time.time() + 10))
    loader = Mock(return_value=[])
    with pytest.raises(OrderQueryUnavailable, match="busy"):
        store.query("scope", "quota", loader, purpose="display")
    loader.assert_not_called()
    store.query("scope", "quota", loader, purpose="confirm")
    loader.assert_called_once()
