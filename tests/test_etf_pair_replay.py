from datetime import datetime, timedelta

from mcp_server.backtest_engine import Bar
from api.etf_pair_replay import run_intraday_pair_replay


def bars(prices):
    start = datetime(2026, 11, 20, 10, 0)
    return [Bar(start + timedelta(minutes=i), p, p, p, p, 1000) for i, p in enumerate(prices)]


def test_replay_uses_next_open_and_charges_friction_once():
    long = bars([100, 100, 110, 110])
    short = bars([20, 20, 19, 19])
    seen = []

    def signal(stamp, long_prefix, short_prefix):
        seen.append((stamp, len(long_prefix)))
        return "long" if len(long_prefix) == 1 else "flat"

    result = run_intraday_pair_replay("UP", "DOWN", long, short, signal,
                                      initial_capital=10_000, allocation_ratio=0.5,
                                      slippage_bps=0, fee_bps_per_side=0)
    assert result["ok"]
    trade = result["trades"][0]
    assert trade["entry_time"] == long[1].date.isoformat()
    assert trade["entry_price"] == 100
    assert trade["exit_time"] == long[2].date.isoformat()
    assert trade["exit_price"] == 110
    assert trade["net_pnl"] == 500
    assert seen[0][1] == 1


def test_replay_applies_costs_and_forces_session_flat():
    long = bars([100, 100, 101, 101])
    short = bars([20, 20, 20, 20])
    result = run_intraday_pair_replay("UP", "DOWN", long, short,
                                      lambda *_: "long", initial_capital=10_000,
                                      allocation_ratio=0.5, slippage_bps=10,
                                      fee_bps_per_side=5)
    assert result["trades"]
    trade = result["trades"][0]
    assert trade["reason"] == "end_of_data"
    assert trade["fees"] > 0
    assert trade["net_pnl"] < trade["gross_pnl"]
    assert result["final_capital"] == round(10_000 + trade["net_pnl"], 2)


def test_replay_requires_synchronized_intraday_bars():
    long = bars([100, 101])
    short = bars([20, 21])
    short[1] = Bar(short[1].date + timedelta(minutes=1), 21, 21, 21, 21, 1000)
    result = run_intraday_pair_replay("UP", "DOWN", long, short, lambda *_: "flat")
    assert result["ok"] is False
    assert result["error"] == "at_least_two_synchronized_bars_required"



def test_no_overnight_does_not_carry_entry_signal_into_next_session():
    long = [
        Bar(datetime(2026, 11, 20, 15, 58), 100, 100, 100, 100, 1000),
        Bar(datetime(2026, 11, 23, 9, 30), 101, 101, 101, 101, 1000),
        Bar(datetime(2026, 11, 23, 9, 31), 102, 102, 102, 102, 1000),
    ]
    short = [
        Bar(datetime(2026, 11, 20, 15, 58), 20, 20, 20, 20, 1000),
        Bar(datetime(2026, 11, 23, 9, 30), 20, 20, 20, 20, 1000),
        Bar(datetime(2026, 11, 23, 9, 31), 20, 20, 20, 20, 1000),
    ]
    result = run_intraday_pair_replay("UP", "DOWN", long, short,
                                      lambda *_: "long", initial_capital=10_000,
                                      allocation_ratio=0.5, slippage_bps=0,
                                      fee_bps_per_side=0, no_overnight=True)
    assert result["trade_count"] == 1
    assert result["trades"][0]["entry_time"] == long[2].date.isoformat()
