from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api import factor_lab_paper
from api.factor_lab_paper import FactorLabPaperError, FactorLabPaperLedgerStore
from api.factor_lab_risk import measure_risk
from api.factor_lab_worker import run_paper_worker_once


START = datetime(2026, 9, 14, 14, 0, tzinfo=timezone.utc)
POLICY = {"enabled": True, "max_drawdown_pct": 10, "max_daily_loss_pct": 5}


def batch(key="first"):
    return {"handoff_id": key, "market": "us", "mode": "paper", "status": "queued",
            "dry_run_required": True, "execution_allowed": False, "live_execution_allowed": False,
            "target_positions": [{"symbol": "AAPL.US", "target_quantity": 100, "reference_price": 100}]}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    clock = [START]
    monkeypatch.setattr(factor_lab_paper, "_now", lambda: clock[0])
    store = FactorLabPaperLedgerStore(tmp_path, market="us")
    store.consume(batch(), {"initial_capital": 10000, "commission_bps": 0, "slippage_bps": 0})
    store.configure_risk(POLICY)
    return store, clock


def mark(store, clock, price):
    clock[0] += timedelta(seconds=1)
    return store.mark_to_market(market="us", quotes={"AAPL.US": {"price": price, "timestamp": clock[0].isoformat()}},
                                expected_updated_at=store.snapshot()["updated_at"], now=clock[0])


def consume(store, clock, price, key="second"):
    clock[0] += timedelta(seconds=1)
    return store.consume(batch(key), {"price_source": "broker_quote", "prices": {"AAPL.US": price},
                                     "quote_timestamps": {"AAPL.US": clock[0].isoformat()}})


def test_pretrade_drawdown_blocks_all_fills_and_keeps_batch_unconsumed(ledger):
    store, clock = ledger
    before = store.snapshot()
    result = consume(store, clock, 89)
    assert result["status"] == "risk_blocked"
    after = store.snapshot()
    for field in ("cash", "fees", "realized_pnl", "processed_handoffs"):
        assert after[field] == before[field]
    assert after["positions"]["AAPL.US"]["quantity"] == 100
    assert after["equity"] == 8900
    assert store.risk_status()["trigger"]["reasons"] == ["max_drawdown", "max_daily_loss"]
    assert len(store.events()) == 1
    assert consume(store, clock, 100)["status"] == "risk_blocked"
    assert "second" not in store.snapshot()["processed_handoffs"]


def test_marking_without_new_batch_trips_at_exact_daily_loss_threshold(ledger):
    store, clock = ledger
    assert mark(store, clock, 95)["updated"]
    risk = store.risk_status()
    assert risk["tripped"]
    assert risk["trigger"]["reasons"] == ["max_daily_loss"]
    assert risk["trigger"]["daily_loss_pct"] == 5


def test_latch_survives_recovery_restart_and_next_day(ledger):
    store, clock = ledger
    mark(store, clock, 90)
    restored = FactorLabPaperLedgerStore(store.root, market="us")
    clock[0] += timedelta(days=1)
    mark(restored, clock, 110)
    assert restored.snapshot()["equity"] == 11000
    assert restored.risk_status()["tripped"]
    assert len([row for row in restored.risk_status()["history"] if row["event"] == "tripped"]) == 1
    restored.resume_risk("已检查行情和持仓")
    assert not restored.risk_status()["tripped"]
    assert consume(restored, clock, 110)["ok"]
    assert len(restored.snapshot()["processed_handoffs"]) == 2


def test_resume_requires_fresh_quotes_and_no_remaining_breach(ledger):
    store, clock = ledger
    mark(store, clock, 90)
    with pytest.raises(FactorLabPaperError, match="still_breached"):
        store.resume_risk("检查后申请解除")
    mark(store, clock, 101)
    clock[0] += timedelta(minutes=3)
    with pytest.raises(FactorLabPaperError, match="fresh_valuation"):
        store.resume_risk("检查后申请解除")
    assert store.risk_status()["tripped"]
    mark(store, clock, 101)
    assert not store.resume_risk("检查后申请解除")["tripped"]


def test_disabling_monitor_does_not_clear_latch(ledger):
    store, clock = ledger
    mark(store, clock, 90)
    store.configure_risk({**POLICY, "enabled": False})
    assert consume(store, clock, 100)["status"] == "risk_blocked"
    store.resume_risk("确认关闭监控后恢复")
    assert not store.risk_status()["tripped"]
    assert store.risk_status()["history"][0]["reason"] == "确认关闭监控后恢复"


def test_policy_change_checks_unchanged_quotes(ledger):
    store, clock = ledger
    mark(store, clock, 96)
    assert not store.risk_status()["tripped"]
    store.configure_risk({**POLICY, "max_daily_loss_pct": 3})
    response = store.mark_to_market(market="us", quotes={"AAPL.US": {"price": 96, "timestamp": clock[0].isoformat()}},
                                   expected_updated_at=store.snapshot()["updated_at"], now=clock[0])
    assert response["status"] == "risk_blocked"
    assert store.risk_status()["tripped"]


def test_duplicate_consumption_stays_idempotent_during_pause(ledger):
    store, clock = ledger
    mark(store, clock, 90)
    before = store._state_path().read_bytes()
    assert store.consume(batch(), {})["duplicate"]
    assert store._state_path().read_bytes() == before


def test_enabled_policy_rejects_reference_prices_and_stale_broker_quotes(ledger):
    store, clock = ledger
    before = store._state_path().read_bytes()
    with pytest.raises(FactorLabPaperError, match="requires_broker_quotes"):
        store.consume(batch("next"), {})
    with pytest.raises(FactorLabPaperError, match="quote_missing_stale_or_invalid"):
        store.consume(batch("next"), {"price_source": "broker_quote", "prices": {"AAPL.US": 50},
                                     "quote_timestamps": {"AAPL.US": (START - timedelta(minutes=3)).isoformat()}})
    assert store._state_path().read_bytes() == before


def test_fees_can_latch_next_batch_after_successful_fill(tmp_path, monkeypatch):
    monkeypatch.setattr(factor_lab_paper, "_now", lambda: START)
    store = FactorLabPaperLedgerStore(tmp_path, market="us")
    store.configure_risk({**POLICY, "max_daily_loss_pct": 0.01})
    response = store.consume(batch(), {"initial_capital": 10000, "price_source": "broker_quote",
        "prices": {"AAPL.US": 100}, "quote_timestamps": {"AAPL.US": START.isoformat()}})
    assert response["result"]["fill_count"] == 1
    assert store.risk_status()["tripped"]
    assert "first" in store.snapshot()["processed_handoffs"]


def test_risk_settings_do_not_create_or_reset_ledger_and_corruption_fails_closed(tmp_path):
    store = FactorLabPaperLedgerStore(tmp_path, market="hk")
    assert not store.risk_status()["policy"]["enabled"]
    store.configure_risk(POLICY)
    assert not store._state_path().exists()
    (tmp_path / "paper_risk.json").write_text("broken", encoding="utf-8")
    with pytest.raises(FactorLabPaperError, match="config_corrupt"):
        store.configure_risk(POLICY)
    assert (tmp_path / "paper_risk.json").read_text(encoding="utf-8") == "broken"


def test_risk_measurements_use_market_date_and_previous_record_not_current_day():
    state = {"market": "us", "equity": 940, "initial_capital": 1000, "peak_equity": 1100,
             "equity_history": [{"date": "2026-09-11", "equity": 1000}, {"date": "2026-09-14", "equity": 980}]}
    measured = measure_risk(state, POLICY, datetime(2026, 9, 15, 0, 1, tzinfo=timezone.utc))
    assert measured["date"] == "2026-09-14"
    assert measured["daily_baseline"] == 1000
    assert measured["daily_loss_pct"] == 6
    measured = measure_risk(state, POLICY, datetime(2026, 9, 15, 15, 0, tzinfo=timezone.utc))
    assert measured["daily_baseline"] == 980
    assert measured["reasons"] == ["max_drawdown"]


def test_worker_counts_block_as_neither_consumption_nor_error():
    result = run_paper_worker_once(market="us", handoffs=[batch()], now=START,
        consume=lambda row: {"ok": True, "status": "risk_blocked"}, force=True)
    assert result["consumed"] == result["errors"] == 0
    assert result["blocked"] == 1 and result["status"] == "risk_blocked"


def test_risk_api_validates_inputs_and_uses_local_owner(monkeypatch):
    from api.routers import auto_trader as module
    calls = []
    monkeypatch.setattr(module.rt, "auto_trader_factor_lab_paper_risk", lambda action, market, body=None, **kw:
                        calls.append((action, market, body, kw)) or {"ok": True})
    app = FastAPI()
    app.include_router(module.router)
    root = "/auto-trader/research/factor-lab/paper-risk"
    with TestClient(app) as client:
        assert client.get(root + "?market=bad").status_code == 422
        assert client.get(root + "?market=hk").status_code == 200
        assert client.post(root + "/configure", json={**POLICY, "market": "hk", "max_daily_loss_pct": 0}).status_code == 422
        assert client.post(root + "/configure", json={**POLICY, "market": "hk"}).status_code == 200
        assert client.post(root + "/resume", json={"market": "hk", "reason": "已检查"}).status_code == 422
        assert client.post(root + "/resume", json={"market": "hk", "confirmation": "RESUME_PAPER_CONSUMPTION", "reason": "已检查持仓"}).status_code == 200
    assert [row[0] for row in calls] == ["status", "configure", "resume"]
    assert all(row[1] == "hk" and row[3]["owner_id"] == "local" for row in calls)


def test_runtime_risk_isolated_and_worker_keeps_valuing_while_blocked(tmp_path, monkeypatch):
    from api import main
    monkeypatch.setattr(main, "_factor_lab_store_for_owner", lambda owner: SimpleNamespace(root=tmp_path / owner))
    monkeypatch.setattr(main, "_FACTOR_PAPER_SCHEDULERS", {})
    store = main._factor_lab_paper_ledger_for_owner("alice", "us")
    store.consume(batch(), {"initial_capital": 10000, "commission_bps": 0, "slippage_bps": 0})
    main.auto_trader_factor_lab_paper_risk("configure", "us", {**POLICY, "market": "us"}, owner_id="alice")
    price = [90]
    monkeypatch.setattr(main, "_factor_lab_handoff_store_for_owner", lambda owner: SimpleNamespace(list=lambda **kw: [batch("new")]))
    monkeypatch.setattr(main, "_factor_lab_broker_quote_payload", lambda symbols, **kw: {
        symbol: {"price": price[0], "timestamp": datetime.now(timezone.utc).isoformat(), "lot_size": 1} for symbol in symbols})
    result = main.auto_trader_factor_lab_run_paper_worker(body={"market": "us", "force": True}, owner_id="alice")
    assert result["status"] == "risk_blocked"
    assert result["blocked"] == 1 and result["consumed"] == 0
    assert result["risk"]["tripped"]
    price[0] = 101
    result = main.auto_trader_factor_lab_run_paper_worker(body={"market": "us", "force": True}, owner_id="alice")
    assert result["valuation"]["status"] == "marked"
    assert store.snapshot()["equity"] == 10100
    assert result["risk"]["tripped"]
    for owner, market in (("alice", "hk"), ("bob", "us")):
        other = main.auto_trader_factor_lab_paper_risk("status", market, owner_id=owner)
        assert not other["policy"]["enabled"] and not other["tripped"]
    result = main.auto_trader_factor_lab_paper_risk("resume", "us", {
        "confirmation": "RESUME_PAPER_CONSUMPTION", "reason": "已核实新鲜行情"}, owner_id="alice")
    assert not result["tripped"]
    result = main.auto_trader_factor_lab_run_paper_worker(body={"market": "us", "force": True}, owner_id="alice")
    assert result["consumed"] == 1


def test_corrupt_policy_cannot_be_bypassed_by_consumption(ledger):
    store, clock = ledger
    before = store._state_path().read_bytes()
    (store.root / "paper_risk.json").write_text("{}", encoding="utf-8")
    with pytest.raises(FactorLabPaperError, match="config_corrupt"):
        consume(store, clock, 100)
    assert store._state_path().read_bytes() == before
