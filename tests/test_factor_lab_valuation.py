from datetime import datetime, timedelta, timezone

import pytest

from api import factor_lab_paper
from api.factor_lab_paper import FactorLabPaperError, FactorLabPaperLedgerStore


START = datetime(2026, 9, 14, 14, 0, tzinfo=timezone.utc)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(factor_lab_paper, "_now", lambda: START)
    store = FactorLabPaperLedgerStore(tmp_path)
    store.consume({
        "handoff_id": "FLH-VALUATION", "market": "us", "mode": "paper", "dry_run_required": True,
        "execution_allowed": False, "live_execution_allowed": False,
        "target_positions": [{"symbol": "AAPL.US", "target_quantity": 10, "reference_price": 100}],
    }, {"initial_capital": 10000, "commission_bps": 0, "slippage_bps": 0})
    return store


def mark(store, price=110, now=START + timedelta(minutes=1), **kwargs):
    return store.mark_to_market(market="us", quotes={"AAPL.US": {"price": price, "timestamp": now.isoformat()}},
                                expected_updated_at=store.snapshot()["updated_at"], now=now, **kwargs)


def test_valuation_updates_only_prices_pnl_and_daily_history(ledger):
    before = ledger.snapshot()
    assert mark(ledger)["updated"]
    state = ledger.snapshot()
    assert state["equity"] == 10100
    assert state["unrealized_pnl"] == 100
    assert state["cash"] == before["cash"]
    assert state["fees"] == before["fees"]
    assert state["processed_handoffs"] == before["processed_handoffs"]
    assert len(ledger.events()) == 1
    assert len(state["equity_history"]) == 1
    assert state["equity_history"][0]["nav"] == 1.01
    assert state["positions"]["AAPL.US"]["quantity"] == 10
    assert state["positions"]["AAPL.US"]["average_price"] == 100


def test_daily_observations_survive_restart_and_track_intraday_peak(ledger):
    mark(ledger, price=120)
    mark(ledger, price=110, now=START + timedelta(minutes=2))
    restored = FactorLabPaperLedgerStore(ledger.root)
    mark(restored, price=90, now=START + timedelta(days=1))
    state = restored.snapshot()
    assert len(state["equity_history"]) == 2
    assert state["peak_equity"] == 10200
    assert state["max_drawdown_pct"] == pytest.approx((1 - 9900 / 10200) * 100, abs=1e-6)
    assert state["day_pnl"] == -200
    assert state["equity_history"][0]["equity"] == 10100


def test_duplicate_quote_is_noop(ledger):
    mark(ledger)
    before = ledger.snapshot()
    assert mark(ledger)["status"] == "unchanged_quotes"
    assert ledger.snapshot() == before


@pytest.mark.parametrize("quotes", [
    {}, {"AAPL.US": {"price": 110, "timestamp": (START - timedelta(hours=1)).isoformat()}},
    {"AAPL.US": {"price": float("inf"), "timestamp": START.isoformat()}},
])
def test_bad_valuation_leaves_ledger_untouched(ledger, quotes):
    before = ledger.snapshot()
    with pytest.raises(FactorLabPaperError):
        ledger.mark_to_market(market="us", quotes=quotes, expected_updated_at=before["updated_at"], now=START)
    assert ledger.snapshot() == before


def test_quote_fetch_race_does_not_overwrite_newer_ledger(ledger):
    version = ledger.snapshot()["updated_at"]
    mark(ledger)
    before = ledger.snapshot()
    out = ledger.mark_to_market(market="us", quotes={"AAPL.US": {"price": 130, "timestamp": START.isoformat()}},
                                expected_updated_at=version, now=START + timedelta(minutes=2))
    assert out["status"] == "ledger_changed"
    assert ledger.snapshot() == before


def test_recent_but_regressing_quote_rejected(ledger):
    mark(ledger, now=START + timedelta(seconds=30))
    before = ledger.snapshot()
    with pytest.raises(FactorLabPaperError, match="quote_time_regression"):
        ledger.mark_to_market(market="us", quotes={"AAPL.US": {"price": 90, "timestamp": START.isoformat()}},
                              expected_updated_at=before["updated_at"], now=START + timedelta(minutes=1))
    assert ledger.snapshot() == before


def test_market_isolation(ledger):
    before = ledger.snapshot()
    with pytest.raises(FactorLabPaperError, match="market_mismatch"):
        ledger.mark_to_market(market="hk", quotes={}, expected_updated_at=before["updated_at"], now=START)
    assert ledger.snapshot() == before


def test_daily_bucket_uses_market_timezone(ledger):
    # UTC is already the next day, but New York is still September 14.
    mark(ledger, now=datetime(2026, 9, 15, 0, 30, tzinfo=timezone.utc))
    assert len(ledger.snapshot()["equity_history"]) == 1
    assert ledger.snapshot()["equity_history"][0]["date"] == "2026-09-14"
