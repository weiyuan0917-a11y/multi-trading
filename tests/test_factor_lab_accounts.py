import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.factor_lab_accounts import PAPER_CURRENCIES, paper_account
from api.factor_lab_handoff import FactorLabPaperHandoffStore
from api.factor_lab_paper import FactorLabPaperError, FactorLabPaperLedgerStore


SYMBOLS = {"us": "AAPL.US", "hk": "700.HK", "cn": "600000.SH"}


def handoff(market):
    return {"handoff_id": "same-id", "market": market, "mode": "paper", "status": "queued",
            "execution_allowed": False, "live_execution_allowed": False, "dry_run_required": True,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source": {"as_of": datetime.now(timezone.utc).date().isoformat()},
            "target_positions": [{"symbol": SYMBOLS[market], "target_quantity": 100, "reference_price": 10}],
            "signals": []}


def account(root, market):
    path, selected = paper_account(root, market)
    return FactorLabPaperLedgerStore(path, market=selected)


def consume(store, market, capital=100000):
    return store.consume(handoff(market), {"market": market, "initial_capital": capital,
                                          "lot_sizes": {SYMBOLS[market]: 1 if market == "us" else 100}})


def test_markets_have_independent_cash_positions_events_and_valuation(tmp_path):
    stores = {market: account(tmp_path, market) for market in SYMBOLS}
    originals = {}
    for index, (market, store) in enumerate(stores.items(), start=1):
        out = consume(store, market, capital=index * 100000)
        assert not out["duplicate"]  # Even an identical id belongs to its own account.
        state = store.snapshot()
        assert state["currency"] == PAPER_CURRENCIES[market]
        assert state["initial_capital"] == index * 100000
        assert set(state["positions"]) == {SYMBOLS[market]}
        assert len(store.events()) == 1
        originals[market] = store._state_path().read_bytes()
    state = stores["hk"].snapshot()
    now = datetime.now(timezone.utc) + timedelta(seconds=1)
    stores["hk"].mark_to_market(market="hk", quotes={"700.HK": {"price": 12, "timestamp": now.isoformat()}},
                                expected_updated_at=state["updated_at"], now=now)
    assert stores["hk"].snapshot()["equity"] > state["equity"]
    for market in ("us", "cn"):
        assert stores[market]._state_path().read_bytes() == originals[market]
    assert consume(account(tmp_path, "hk"), "hk")["duplicate"]
    assert not (tmp_path / "paper_ledger.json").exists()


@pytest.mark.parametrize("market", list(SYMBOLS))
def test_legacy_account_preserves_files_and_idempotency(tmp_path, market):
    legacy = FactorLabPaperLedgerStore(tmp_path)
    consume(legacy, market)
    original = legacy._state_path().read_bytes()
    event_bytes = legacy._events_path().read_bytes()
    assert paper_account(tmp_path) == (tmp_path, market)
    assert paper_account(tmp_path, market) == (tmp_path, market)
    bound = account(tmp_path, market)
    assert bound.snapshot()["positions"] == legacy.snapshot()["positions"]
    assert consume(bound, market)["duplicate"]
    other = next(value for value in SYMBOLS if value != market)
    consume(account(tmp_path, other), other)
    assert legacy._state_path().read_bytes() == original
    assert legacy._events_path().read_bytes() == event_bytes


def test_corrupt_or_conflicting_legacy_data_is_not_reset(tmp_path):
    path = tmp_path / "paper_ledger.json"
    path.write_text("invalid-json", encoding="utf-8")
    with pytest.raises(FactorLabPaperError, match="legacy_corrupt"):
        account(tmp_path, "us")
    assert path.read_text(encoding="utf-8") == "invalid-json"
    path.write_text(json.dumps({"mode": "paper", "market": "us", "positions": {"700.HK": {}}}), encoding="utf-8")
    with pytest.raises(FactorLabPaperError, match="legacy_market_conflict"):
        account(tmp_path, "hk")
    assert not (tmp_path / "paper_accounts").exists()


def test_rejects_cross_market_request_and_symbol_without_writing(tmp_path):
    store = account(tmp_path, "hk")
    with pytest.raises(FactorLabPaperError, match="market_mismatch"):
        consume(store, "us")
    wrong = handoff("hk")
    wrong["target_positions"][0]["symbol"] = "AAPL.US"
    with pytest.raises(FactorLabPaperError, match="target_market_mismatch"):
        store.consume(wrong, {"market": "hk"})
    assert not store._state_path().exists()


def test_market_filter_is_applied_before_handoff_limit(tmp_path):
    path = tmp_path / "worker_handoffs" / "paper_handoffs.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(json.dumps(row) for row in [handoff("hk")] + [handoff("us")] * 501), encoding="utf-8")
    store = FactorLabPaperHandoffStore(tmp_path)
    assert store.list(limit=1, market="hk")[0]["market"] == "hk"
    assert store.list(limit=500, market="cn") == []


@pytest.fixture
def isolated_runtime(tmp_path, monkeypatch):
    from api import main
    monkeypatch.setattr(main, "_factor_lab_store_for_owner", lambda owner: SimpleNamespace(root=tmp_path / owner))
    monkeypatch.setattr(main, "_FACTOR_PAPER_SCHEDULERS", {})
    yield main
    for scheduler in main._FACTOR_PAPER_SCHEDULERS.values():
        scheduler.stop_event.set()
        if scheduler.thread:
            scheduler.thread.join(timeout=3)


def test_runtime_accounts_and_schedulers_are_scoped_by_owner_and_market(isolated_runtime):
    main = isolated_runtime
    consume(main._factor_lab_paper_ledger_for_owner("alice", "hk"), "hk")
    summary = main.auto_trader_factor_lab_paper_accounts(owner_id="alice")["accounts"]
    assert [row["market"] for row in summary if row["initialized"]] == ["hk"]
    assert not any(row["initialized"] for row in main.auto_trader_factor_lab_paper_accounts(owner_id="bob")["accounts"])
    assert main.auto_trader_factor_lab_paper_events(owner_id="alice", market="us")["events"] == []
    assert len(main.auto_trader_factor_lab_paper_events(owner_id="alice", market="hk")["events"]) == 1
    schedulers = [main._factor_lab_scheduler(owner, market) for owner in ("alice", "bob") for market in SYMBOLS]
    assert len({scheduler.root for scheduler in schedulers}) == 6


def test_stopping_one_worker_does_not_stop_other_market(isolated_runtime, monkeypatch):
    main = isolated_runtime
    scanned = {market: threading.Event() for market in ("us", "hk")}
    def fake_run(*, body, owner_id):
        scanned[body["market"]].set()
        return {"ok": True}
    monkeypatch.setattr(main, "auto_trader_factor_lab_run_paper_worker", fake_run)
    for market in scanned:
        main.auto_trader_factor_lab_paper_worker_control("start", {"market": market}, owner_id="alice")
    assert all(event.wait(timeout=3) for event in scanned.values())
    main.auto_trader_factor_lab_paper_worker_control("stop", {"market": "hk"}, owner_id="alice")
    hk = main._factor_lab_scheduler("alice", "hk")
    hk.thread.join(timeout=3)
    assert not hk.status()["running"]
    assert main._factor_lab_scheduler("alice", "us").status()["running"]
    assert not main._factor_lab_scheduler("bob", "us").status()["running"]


def test_worker_scans_consume_and_record_only_requested_market(isolated_runtime, monkeypatch):
    main = isolated_runtime
    requested = []
    def rows(*, limit, market):
        requested.append(market)
        return [handoff(market)]
    monkeypatch.setattr(main, "_factor_lab_handoff_store_for_owner", lambda owner: SimpleNamespace(list=rows))
    for market in SYMBOLS:
        result = main.auto_trader_factor_lab_run_paper_worker(
            body={"market": market, "force": True, "price_source": "provided_open",
                  "prices": {SYMBOLS[market]: 10}, "lot_sizes": {SYMBOLS[market]: 100}}, owner_id="alice")
        assert result["consumed"] == 1
        assert result["session"]["market"] == market
        assert main._factor_lab_scheduler("alice", market).status()["report"]["session"]["market"] == market
        assert set(main.auto_trader_factor_lab_paper_ledger(owner_id="alice", market=market)["ledger"]["positions"]) == {SYMBOLS[market]}
    assert requested == list(SYMBOLS)


def test_legacy_worker_config_without_ledger_keeps_its_original_location(tmp_path):
    config = tmp_path / "paper_worker_config.json"
    config.write_text(json.dumps({"enabled": False, "market": "hk"}), encoding="utf-8")
    original = config.read_bytes()
    assert paper_account(tmp_path) == (tmp_path, "hk")
    assert paper_account(tmp_path, "us") == (tmp_path / "paper_accounts" / "us", "us")
    assert account(tmp_path, "hk").snapshot()["currency"] == "HKD"
    assert config.read_bytes() == original
    assert not (tmp_path / "paper_ledger.json").exists()


def test_read_routes_validate_market_and_use_local_owner(monkeypatch):
    from api.routers import auto_trader as module
    calls = []
    for name in ("paper_ledger", "paper_events", "paper_handoffs", "paper_accounts"):
        monkeypatch.setattr(module.rt, f"auto_trader_factor_lab_{name}", lambda **kwargs: calls.append(kwargs) or {"ok": True})
    monkeypatch.setattr(module.rt, "auto_trader_factor_lab_paper_worker_control", lambda action, body, **kwargs: calls.append({**kwargs, **body}) or {"ok": True})
    app = FastAPI()
    app.include_router(module.router)
    with TestClient(app) as client:
        root = "/auto-trader/research/factor-lab/"
        for path in ("paper-ledger", "paper-events", "paper-handoffs", "paper-worker/status"):
            assert client.get(root + path + "?market=invalid").status_code == 422
            assert client.get(root + path + "?market=hk").status_code == 200
        assert client.get(root + "paper-accounts").status_code == 200
    assert len(calls) == 5
    assert all(row["owner_id"] == "local" for row in calls)
    assert all(row["market"] == "hk" for row in calls[:4])
