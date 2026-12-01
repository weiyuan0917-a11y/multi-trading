from datetime import datetime, timedelta, timezone
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.factor_lab_paper import FactorLabPaperLedgerStore
from api.factor_lab_worker import PaperWorkerScheduler


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    from api import main

    ledger = FactorLabPaperLedgerStore(tmp_path)
    handoff = {
        "handoff_id": "FLH-INTEGRATION", "market": "us", "mode": "paper", "status": "queued",
        "execution_allowed": False, "live_execution_allowed": False, "dry_run_required": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": {"as_of": (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()},
        "target_positions": [{"symbol": "AAPL.US", "target_quantity": 10, "reference_price": 99}],
        "signals": [],
    }
    scheduler = PaperWorkerScheduler(tmp_path, lambda _: {})
    monkeypatch.setattr(main, "_factor_lab_paper_ledger_for_owner", lambda owner, market=None: ledger)
    monkeypatch.setattr(main, "_factor_lab_handoff_store_for_owner", lambda owner: SimpleNamespace(list=lambda limit, market=None: [handoff]))
    monkeypatch.setattr(main, "_factor_lab_scheduler", lambda owner, market=None: scheduler)
    monkeypatch.setattr(main, "ensure_contexts", lambda **kwargs: (object(), None))
    monkeypatch.setattr(main, "broker_get_static_info", lambda ctx, symbols: [SimpleNamespace(symbol="AAPL.US", lot_size=1)])
    monkeypatch.setattr(main, "broker_get_quotes", lambda ctx, symbols: [SimpleNamespace(symbol="AAPL.US", last_done=100, timestamp=datetime.now(timezone.utc))])
    return main, ledger, scheduler


def test_runtime_uses_broker_prices_and_recovers_without_refilling(runtime, monkeypatch):
    main, ledger, scheduler = runtime
    out = main.auto_trader_factor_lab_run_paper_worker(body={"force": True}, owner_id="test-owner")
    assert out["consumed"] == 1
    assert out["results"][0]["result"]["price_source"] == "broker_quote"
    assert out["results"][0]["result"]["fills"][0]["reference_price"] == 100
    original = ledger.snapshot()
    monkeypatch.setattr(main, "_factor_lab_paper_ledger_for_owner", lambda owner, market=None: FactorLabPaperLedgerStore(ledger.root))
    monkeypatch.setattr(main, "broker_get_quotes", lambda *args: [SimpleNamespace(symbol="AAPL.US", last_done=110, timestamp=datetime.now(timezone.utc))])
    out = main.auto_trader_factor_lab_run_paper_worker(body={"force": True}, owner_id="test-owner")
    assert out["consumed"] == 0 and out["skipped"] == 1
    marked = ledger.snapshot()
    assert marked["equity"] == pytest.approx(original["equity"] + 100)
    assert marked["cash"] == original["cash"]
    assert marked["fees"] == original["fees"]
    assert marked["processed_handoffs"] == original["processed_handoffs"]
    assert marked["positions"]["AAPL.US"]["quantity"] == 10
    assert out["valuation"]["status"] == "marked"
    assert scheduler.status()["report"]["consumed"] == 0


def test_runtime_rejects_stale_quote_without_writing_ledger(runtime, monkeypatch):
    main, ledger, _ = runtime
    monkeypatch.setattr(main, "broker_get_quotes", lambda *args: [SimpleNamespace(symbol="AAPL.US", last_done=100, timestamp=datetime.now(timezone.utc) - timedelta(minutes=10))])
    out = main.auto_trader_factor_lab_run_paper_worker(body={"force": True}, owner_id="test-owner")
    assert out["status"] == "error" and not out["ok"]
    assert not ledger._state_path().exists()


def test_stale_valuation_preserves_existing_holdings_and_equity(runtime, monkeypatch):
    main, ledger, _ = runtime
    main.auto_trader_factor_lab_run_paper_worker(body={"force": True}, owner_id="test-owner")
    original = ledger.snapshot()
    monkeypatch.setattr(main, "broker_get_quotes", lambda *args: [SimpleNamespace(symbol="AAPL.US", last_done=120, timestamp=datetime.now(timezone.utc) - timedelta(minutes=10))])
    out = main.auto_trader_factor_lab_run_paper_worker(body={"force": True}, owner_id="test-owner")
    assert out["valuation"]["status"] == "error"
    assert out["consumed"] == 0 and not out["ok"]
    assert ledger.snapshot() == original


def test_outside_session_does_not_mark_positions(runtime, monkeypatch):
    main, ledger, _ = runtime
    main.auto_trader_factor_lab_run_paper_worker(body={"force": True}, owner_id="test-owner")
    original = ledger.snapshot()
    from api import factor_lab_worker
    monkeypatch.setattr(factor_lab_worker, "market_session_state", lambda *a, **k: {"in_session": False})
    def forbidden(*_):
        raise AssertionError("closed session must not fetch quotes")
    monkeypatch.setattr(main, "broker_get_quotes", forbidden)
    out = main.auto_trader_factor_lab_run_paper_worker(body={}, owner_id="test-owner")
    assert out["status"] == "outside_market_session"
    assert ledger.snapshot() == original


def test_empty_queue_still_marks_existing_portfolio(runtime, monkeypatch):
    main, ledger, _ = runtime
    main.auto_trader_factor_lab_run_paper_worker(body={"force": True}, owner_id="test-owner")
    monkeypatch.setattr(main, "_factor_lab_handoff_store_for_owner", lambda owner: SimpleNamespace(list=lambda limit, market=None: []))
    monkeypatch.setattr(main, "broker_get_quotes", lambda *args: [SimpleNamespace(symbol="AAPL.US", last_done=105, timestamp=datetime.now(timezone.utc))])
    out = main.auto_trader_factor_lab_run_paper_worker(body={"force": True}, owner_id="test-owner")
    assert out["scanned"] == 0 and out["consumed"] == 0
    assert out["valuation"]["status"] == "marked"
    assert ledger.snapshot()["positions"]["AAPL.US"]["market_price"] == 105


def test_worker_route_validates_body_and_scopes_identity(monkeypatch):
    from api.routers import auto_trader as router_module

    calls = []
    monkeypatch.setattr(router_module.rt, "auto_trader_factor_lab_run_paper_worker", lambda **kwargs: calls.append(kwargs) or {"ok": True})
    app = FastAPI()
    app.include_router(router_module.router)
    with TestClient(app) as client:
        path = "/auto-trader/research/factor-lab/paper-worker/run-once"
        assert client.post(path, json={"market": "invalid"}).status_code == 422
        assert client.post(path, json={"market": "us", "interval_seconds": 1}).status_code == 422
        assert client.post(path, json={"market": "us"}).status_code == 200
    assert len(calls) == 1 and calls[0]["owner_id"] == "local"
    assert calls[0]["body"]["price_source"] == "broker_quote"


def test_status_resumes_a_previously_enabled_worker_after_backend_restart(tmp_path, monkeypatch):
    from api import main

    called = threading.Event()
    worker = PaperWorkerScheduler(tmp_path, lambda _: called.set() or {"ok": True})
    FactorLabPaperLedgerStore._write_json(tmp_path / "paper_worker_config.json", {
        "enabled": True, "market": "us", "price_source": "broker_quote", "interval_seconds": 60,
        "initial_capital": 100000, "commission_bps": 5, "slippage_bps": 5,
        "max_total_exposure": 1, "min_cash_ratio": 0, "max_quote_age_seconds": 120,
        "max_handoff_age_days": 7, "force": False, "prices": {}, "lot_sizes": {},
    })
    monkeypatch.setattr(main, "_factor_lab_scheduler", lambda owner, market=None: worker)
    try:
        result = main.auto_trader_factor_lab_paper_worker_control("status", {"market": "us"}, owner_id="alice")
        assert result["running"]
        assert called.wait(3)
    finally:
        worker.stop()
        if worker.thread:
            worker.thread.join(3)


def test_missing_historical_close_blocks_current_mark_until_backfill_is_complete(runtime, monkeypatch):
    main, ledger, _ = runtime
    main.auto_trader_factor_lab_run_paper_worker(body={"force": True}, owner_id="test-owner")
    before = ledger.snapshot()
    monkeypatch.setattr(main, "_factor_lab_backfill_paper_valuation", lambda *args, **kwargs: {
        "status": "no_complete_price_days", "updated": False, "dates": []
    })
    monkeypatch.setattr(main, "broker_get_quotes", lambda *_: (_ for _ in ()).throw(AssertionError("must not mark past a missing day")))
    result = main.auto_trader_factor_lab_run_paper_worker(body={"market": "us", "force": True}, owner_id="test-owner")
    assert result["status"] == "backfill_pending"
    assert result["backfill"]["status"] == "no_complete_price_days"
    assert ledger.snapshot() == before
