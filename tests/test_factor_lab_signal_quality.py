from copy import deepcopy
from datetime import datetime, timezone

import pandas as pd
import pytest

from api.factor_lab import _select_liquidity_candidates, _shadow_plan, fetch_factor_lab_bars, run_factor_lab
from api.factor_lab_handoff import FactorLabHandoffError, FactorLabPaperHandoffStore
from api.factor_lab_sessions import calendar_for, completed_session
from api.factor_lab_strategy import FactorLabError, FactorStrategyStore
from test_factor_lab_handoff import _snapshot, _request as handoff_request


NOON = datetime(2026, 9, 16, 4, tzinfo=timezone.utc)


def research_data():
    days = calendar_for("cn").sessions_in_range("2025-09-01", "2026-09-16")
    bars = {f"30000{i}.SZ": [{"date": day.date().isoformat(), "open": 100 * (1 + i * .0005) ** index,
                              "close": 100 * (1 + i * .0005) ** index, "volume": 100000 + index}
                             for index, day in enumerate(days) if day < pd.Timestamp("2026-09-16") or i == 3]
            for i in range(1, 4)}
    request = {"market": "cn", "symbols": list(bars), "top_k": 2, "min_ic_periods": 3,
               "include_default_factors": False, "proposals": [{"id": "momentum_5", "family": "momentum", "params": {"window": 5}}]}
    return bars, request


def test_scan_universe_can_exceed_research_candidate_cap():
    symbols = [f"T{i:03d}.US" for i in range(65)]
    fetched = fetch_factor_lab_bars(
        fetch_bars=lambda symbol, _days, _kline: [{"date": "2026-09-15", "open": 10, "close": 10, "volume": 100}],
        request={"symbols": symbols, "scan_symbols": 65, "max_symbols": 60, "lookback_days": 120},
    )
    assert len(fetched.symbols) == 65


def test_liquidity_selection_excludes_missing_symbol_and_refills_candidate_cap():
    day = pd.Timestamp("2026-09-15")
    days = pd.date_range(end=day, periods=20, freq="D")
    close = pd.DataFrame(10.0, index=days, columns=["A", "B", "C", "D"])
    volume = pd.DataFrame({"A": 1000.0, "B": 400.0, "C": 300.0, "D": 200.0}, index=days)
    close.loc[day, "A"] = float("nan")
    selected, diagnostics = _select_liquidity_candidates(
        close_prices=close,
        volume_prices=volume,
        as_of=day,
        universe=list(close.columns),
        limit=3,
    )
    assert selected == ["B", "C", "D"]
    assert diagnostics["unavailable_reasons"]["A"] == "signal_price_missing"


def test_only_one_intraday_bar_cannot_create_single_stock_full_weight():
    bars, request = research_data()
    result = run_factor_lab(bars_by_symbol=bars, request=request, now=NOON)
    shadow = result["shadow_plan"]
    assert shadow["as_of"] == "2026-09-15"
    assert shadow["data_check"]["available_count"] == 3
    assert len(shadow["target_positions"]) == 2
    assert [row["target_weight"] for row in shadow["target_positions"]] == [.5, .5]
    assert result["data_manifest"]["excluded_unclosed_or_non_session_rows"]["300003.SZ"] == 1
    assert result["split"]["test"]["end"] == "2026-09-15"
    # Changing the intraday candle cannot contaminate selection, labels or NAV.
    bars["300003.SZ"][-1]["close"] *= 20
    second = run_factor_lab(bars_by_symbol=bars, request=request, now=NOON)
    assert second["factor_evaluations"] == result["factor_evaluations"]
    assert second["portfolio_backtest"] == result["portfolio_backtest"]
    assert second["shadow_plan"] == shadow


@pytest.mark.parametrize("gap", ["last_session", "window", "fetch_failure", "too_short"])
def test_incomplete_universe_replenishes_from_valid_candidates(gap):
    bars, request = research_data()
    if gap == "last_session":
        bars["300002.SZ"] = bars["300002.SZ"][:-1]
    elif gap == "window":
        bars["300002.SZ"].pop(-3)
    elif gap == "too_short":
        bars["300002.SZ"] = bars["300002.SZ"][-10:]
        # Retain three research members while a requested member is dropped.
        bars["300004.SZ"] = deepcopy(bars["300001.SZ"])
        request["symbols"].append("300004.SZ")
    else:
        request["symbols"].append("300004.SZ")
    result = run_factor_lab(bars_by_symbol=bars, request=request, now=NOON)
    plan = result["shadow_plan"]
    assert plan["status"] == "shadow_only"
    assert len(plan["target_positions"]) == 2
    assert plan["data_check"]["available_count"] >= request["top_k"]
    assert plan["data_check"]["candidate_count"] <= plan["data_check"]["candidate_limit"]
    if gap in {"last_session", "fetch_failure", "too_short"}:
        assert ("300004.SZ" if gap == "fetch_failure" else "300002.SZ") in plan["data_check"]["missing_symbols"]


def test_top_k_larger_than_universe_is_not_silently_capped():
    bars, request = research_data()
    request["top_k"] = 4
    result = run_factor_lab(bars_by_symbol=bars, request=request, now=NOON)
    assert result["shadow_plan"]["reason"] == "shadow_top_k_not_met"
    assert result["shadow_plan"]["data_check"]["requested_top_k"] == 4
    assert result["portfolio_backtest"]["rebalances"] == []


def test_all_active_factors_required_and_zero_weight_ignored():
    day = pd.Timestamp("2026-09-15")
    prices = pd.DataFrame([[10., 20., 30.]], index=[day], columns=["A", "B", "C"])
    incomplete = prices.copy()
    incomplete.loc[day, "B"] = float("nan")
    args = dict(close_prices=prices, factor_frames={"one": prices, "two": incomplete}, top_k=2, capital=100000, artifact_hash="a" * 64)
    blocked = _shadow_plan(**args, factor_weights={"one": .5, "two": .5})
    assert blocked["data_check"]["invalid_factor_symbols"] == ["B"]
    assert blocked["status"] == "shadow_only"
    assert {row["symbol"] for row in blocked["target_positions"]} == {"A", "C"}
    assert _shadow_plan(**args, factor_weights={"one": 1, "two": 0})["status"] == "shadow_only"


@pytest.mark.parametrize("market,stamp,expected", [
    ("cn", "2026-09-16T04:00:00+00:00", "2026-09-15"),
    ("cn", "2026-09-16T07:14:00+00:00", "2026-09-15"),
    ("cn", "2026-09-16T07:15:00+00:00", "2026-09-16"),
    ("hk", "2026-09-16T04:00:00+00:00", "2026-09-15"),
    ("us", "2026-07-03T22:00:00+00:00", "2026-07-02"),
    ("us", "2026-09-13T12:00:00+00:00", "2026-09-11"),
])
def test_completed_session_respects_market_close_holidays_and_weekends(market, stamp, expected):
    assert completed_session(market, datetime.fromisoformat(stamp)).date().isoformat() == expected


@pytest.mark.parametrize("failure,code", [("legacy", "shadow_data_check_required"), ("short", "shadow_top_k_not_met"),
                                        ("intraday", "shadow_session_not_closed"), ("missing", "shadow_cross_section_incomplete")])
def test_publish_rejects_unsafe_snapshots_without_writing(tmp_path, failure, code):
    snapshot = _snapshot()
    if failure == "legacy":
        snapshot["shadow_plan"].pop("data_check")
    elif failure == "short":
        snapshot["shadow_plan"]["target_positions"].pop()
    elif failure == "intraday":
        snapshot["generated_at"] = "2026-09-11T16:00:00+00:00"
    else:
        snapshot["shadow_plan"]["data_check"]["missing_symbols"] = ["OTHER.US"]
    with pytest.raises(FactorLabHandoffError, match=code):
        FactorLabPaperHandoffStore(tmp_path).publish(snapshot, handoff_request(), now=datetime(2026, 9, 13, 1, tzinfo=timezone.utc))
    assert not list(tmp_path.rglob("*.json"))


def test_unsafe_research_cannot_be_frozen(tmp_path):
    snapshot = _snapshot()
    snapshot["shadow_plan"].pop("data_check")
    with pytest.raises(FactorLabError, match="shadow_data_check_required"):
        FactorStrategyStore(tmp_path, "us").freeze(snapshot, snapshot)
    assert not list(tmp_path.rglob("*.json"))


def test_newly_closed_session_missing_members_does_not_fall_back_to_old_signal():
    bars, request = research_data()
    result = run_factor_lab(bars_by_symbol=bars, request=request, now=datetime(2026, 9, 16, 7, 15, tzinfo=timezone.utc))
    assert result["shadow_plan"]["status"] == "blocked"
    assert result["shadow_plan"]["as_of"] == "2026-09-16"
    assert result["shadow_plan"]["data_check"]["available_count"] == 1
