from __future__ import annotations

import tempfile
import pytest

from api.factor_lab_paper import FactorLabPaperError, FactorLabPaperLedgerStore


def _handoff() -> dict:
    targets = [
        {
            "symbol": "AAPL.US",
            "rank": 1,
            "score": 0.9,
            "target_weight": 0.5,
            "reference_price": 100.0,
            "target_notional": 50000.0,
            "target_quantity": 100,
        },
        {
            "symbol": "MSFT.US",
            "rank": 2,
            "score": 0.8,
            "target_weight": 0.5,
            "reference_price": 200.0,
            "target_notional": 50000.0,
            "target_quantity": 50,
        },
    ]
    return {
        "handoff_id": "FLH-PAPER-001",
        "market": "us",
        "mode": "paper",
        "status": "queued",
        "execution_allowed": False,
        "live_execution_allowed": False,
        "dry_run_required": True,
        "source": {"rebalance_id": "shadow-2026-09-13-test"},
        "target_positions": targets,
        "signals": [
            {
                "symbol": row["symbol"],
                "signal_id": f"FL-{index}",
                "idempotency_key": f"idem-{index}",
            }
            for index, row in enumerate(targets, start=1)
        ],
    }


def _request() -> dict:
    return {
        "handoff_id": "FLH-PAPER-001",
        "market": "us",
        "price_source": "handoff_reference",
        "initial_capital": 100000.0,
        "commission_bps": 5.0,
        "slippage_bps": 5.0,
    }


def test_consume_reconciles_paper_positions_and_is_idempotent() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        store = FactorLabPaperLedgerStore(temp_dir)
        first = store.consume(_handoff(), _request())
        duplicate = store.consume(_handoff(), _request())

        assert first["duplicate"] is False
        assert first["result"]["status"] == "reconciled"
        assert first["result"]["fill_count"] == 2
        assert first["ledger"]["positions"]["AAPL.US"]["quantity"] == 100
        assert first["ledger"]["positions"]["MSFT.US"]["quantity"] == 50
        assert first["ledger"]["cash"] < 100000
        assert duplicate["duplicate"] is True
        assert duplicate["ledger"]["positions"] == first["ledger"]["positions"]
        assert len(store.events()) == 1


def test_consume_caps_buys_at_cash_and_exposure_limits() -> None:
    handoff = _handoff()
    handoff["target_positions"][0]["target_quantity"] = 2000
    handoff["target_positions"][0]["target_weight"] = 1.0
    handoff["target_positions"] = handoff["target_positions"][:1]
    handoff["signals"] = handoff["signals"][:1]
    request = _request()
    request.update({"initial_capital": 1000.0, "max_total_exposure": 0.5, "min_cash_ratio": 0.2})

    with tempfile.TemporaryDirectory() as temp_dir:
        result = FactorLabPaperLedgerStore(temp_dir).consume(handoff, request)

    assert result["result"]["status"] == "partial"
    assert result["result"]["partial_count"] == 1
    assert result["ledger"]["positions"]["AAPL.US"]["quantity"] > 0
    assert result["ledger"]["cash_ratio"] >= 0.19


def test_consume_rejects_live_or_non_paper_handoff() -> None:
    handoff = _handoff()
    handoff["execution_allowed"] = True
    with tempfile.TemporaryDirectory() as temp_dir:
        try:
            FactorLabPaperLedgerStore(temp_dir).consume(handoff, _request())
        except FactorLabPaperError as exc:
            assert str(exc) == "paper_handoff_must_be_non_executable"
        else:
            raise AssertionError("expected a non-executable handoff guard")


def test_full_rebalance_sells_omitted_holdings_before_buying(tmp_path):
    store = FactorLabPaperLedgerStore(tmp_path)
    store.consume(_handoff(), {**_request(), "initial_capital": 22000})
    handoff = _handoff()
    handoff["handoff_id"] = "FLH-NEXT"
    handoff["target_positions"] = [{"symbol": "NVDA.US", "target_quantity": 100, "reference_price": 200}]
    result = store.consume(handoff, {"market": "us", "price_source": "provided_open", "prices": {"AAPL.US": 100, "MSFT.US": 200, "NVDA.US": 200}})
    assert list(result["ledger"]["positions"]) == ["NVDA.US"]
    assert result["result"]["fills"][0]["direction"] == "sell"
    assert result["ledger"]["positions"]["NVDA.US"]["quantity"] == 100
    assert all(row["remaining_quantity"] == 0 for row in result["result"]["reconciliation"])


def test_missing_exit_quote_leaves_ledger_unchanged(tmp_path):
    store = FactorLabPaperLedgerStore(tmp_path)
    original = store.consume(_handoff(), _request())["ledger"]
    handoff = _handoff()
    handoff["handoff_id"] = "FLH-NEXT"
    handoff["target_positions"] = handoff["target_positions"][:1]
    with pytest.raises(FactorLabPaperError, match="paper_price_missing:MSFT.US"):
        store.consume(handoff, {"market": "us", "price_source": "provided_open", "prices": {"AAPL.US": 100}})
    assert store.snapshot() == original


def test_board_lots_apply_after_cash_cap(tmp_path):
    handoff = _handoff()
    handoff["market"] = "hk"
    handoff["target_positions"] = [{"symbol": "700.HK", "target_quantity": 350, "reference_price": 100}]
    store = FactorLabPaperLedgerStore(tmp_path)
    result = store.consume(handoff, {"market": "hk", "initial_capital": 26000, "lot_sizes": {"700.HK": 100}})
    assert result["ledger"]["positions"]["700.HK"]["quantity"] == 200
    report = result["result"]["reconciliation"][0]
    assert report["requested_target_quantity"] == 350
    assert report["target_quantity"] == 300
    assert report["remaining_quantity"] == 100
    assert result["result"]["status"] == "partial"


def test_restart_recovers_audit_from_committed_ledger(tmp_path, monkeypatch):
    store = FactorLabPaperLedgerStore(tmp_path)
    def crash(_):
        raise OSError("simulated crash before audit append")
    monkeypatch.setattr(store, "_append_event", crash)
    with pytest.raises(OSError):
        store.consume(_handoff(), _request())
    restored = FactorLabPaperLedgerStore(tmp_path)
    original = restored.snapshot()
    assert restored.consume(_handoff(), _request())["duplicate"]
    assert restored.snapshot() == original
    assert len(restored.events()) == 1


def test_corrupt_ledger_cannot_reset_cash(tmp_path):
    (tmp_path / "paper_ledger.json").write_text("{corrupt", encoding="utf-8")
    store = FactorLabPaperLedgerStore(tmp_path)
    with pytest.raises(FactorLabPaperError, match="paper_ledger_corrupt"):
        store.consume(_handoff(), _request())


def test_concurrent_consumers_fill_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: FactorLabPaperLedgerStore(tmp_path).consume(_handoff(), _request()), range(2)))
    assert sorted(row["duplicate"] for row in results) == [False, True]
    assert len(FactorLabPaperLedgerStore(tmp_path).events()) == 1


def _backfill_ready_store(tmp_path) -> FactorLabPaperLedgerStore:
    store = FactorLabPaperLedgerStore(tmp_path, market="us")
    state = store.consume(_handoff(), _request())["ledger"]
    state["equity_history"] = [{"date": "2026-09-17", "as_of": "2026-09-17T20:00:00+00:00", "equity": state["equity"], "nav": 1.0}]
    state["updated_at"] = "2026-09-17T20:00:00+00:00"
    for row in state["processed_handoffs"].values():
        row["processed_at"] = "2026-09-17T20:00:00+00:00"
    store._write_json(store._state_path(), state)
    return store


def test_daily_close_backfill_appends_nav_without_changing_paper_trades(tmp_path):
    store = _backfill_ready_store(tmp_path)
    before = store.snapshot()
    result = store.backfill_daily_closes(
        market="us",
        sessions=[{"date": "2026-09-18", "as_of": "2026-09-18T20:00:00+00:00"}],
        closes={"2026-09-18": {"AAPL.US": 101, "MSFT.US": 202}},
    )
    after = store.snapshot()
    assert result == {"status": "backfilled", "updated": True, "dates": ["2026-09-18"], "equity": after["equity"]}
    assert [row["date"] for row in after["equity_history"]] == ["2026-09-17", "2026-09-18"]
    assert after["cash"] == before["cash"]
    assert after["fees"] == before["fees"]
    assert after["processed_handoffs"] == before["processed_handoffs"]
    assert {key: row["quantity"] for key, row in after["positions"].items()} == {key: row["quantity"] for key, row in before["positions"].items()}
    assert after["valuation"]["price_source"] == "broker_daily_close"


def test_daily_close_backfill_skips_a_day_without_every_position_price(tmp_path):
    store = _backfill_ready_store(tmp_path)
    before = store.snapshot()
    result = store.backfill_daily_closes(
        market="us",
        sessions=[{"date": "2026-09-18", "as_of": "2026-09-18T20:00:00+00:00"}],
        closes={"2026-09-18": {"AAPL.US": 101}},
    )
    assert result == {"status": "no_complete_price_days", "updated": False, "dates": []}
    assert store.snapshot() == before


def test_daily_close_backfill_refuses_to_invent_holdings_across_a_rebalance(tmp_path):
    store = _backfill_ready_store(tmp_path)
    state = store.snapshot()
    next(iter(state["processed_handoffs"].values()))["processed_at"] = "2026-09-18T20:00:00+00:00"
    store._write_json(store._state_path(), state)
    result = store.backfill_daily_closes(
        market="us",
        sessions=[{"date": "2026-09-18", "as_of": "2026-09-18T20:00:00+00:00"}],
        closes={"2026-09-18": {"AAPL.US": 101, "MSFT.US": 202}},
    )
    assert result == {"status": "position_timeline_required", "updated": False, "dates": []}
