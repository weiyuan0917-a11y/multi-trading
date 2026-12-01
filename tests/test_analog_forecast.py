from datetime import datetime, timedelta

from api.engine.rules_entry import AnalogForecastRule
from api.engine.rules_exit import AnalogForecastInvalidationRule
from api import runtime_bridge
from api.engine.types import ScanContext
from api.services.analog_forecast_service import AnalogForecastRunner, analog_signal_score, forecast_analog, run_analog_backtest
from mcp_server.backtest_engine import Bar


def _session(day: int, closes: list[float], *, start: float = 100.0, volume: float = 1000.0) -> list[Bar]:
    base = datetime(2026, 1, 1) + timedelta(days=day)
    out: list[Bar] = []
    previous = start
    for index, close in enumerate(closes):
        stamp = base.replace(hour=9, minute=30) + timedelta(minutes=index * 5)
        out.append(
            Bar(
                date=stamp,
                open=previous,
                high=max(previous, close) + 0.1,
                low=min(previous, close) - 0.1,
                close=close,
                volume=volume,
            )
        )
        previous = close
    return out


def _bars_with_current_prefix() -> list[Bar]:
    bars: list[Bar] = []
    for day in range(30):
        # The first six bars are the observed path; the next twelve provide
        # non-overlapping 30m/60m forward outcomes for the analog sessions.
        path = [100.0, 100.2, 100.1, 100.35, 100.5, 100.7]
        future = [101.0, 101.1, 101.2, 101.3, 101.4, 101.5, 101.6, 101.7, 101.8, 101.9, 102.0, 102.1]
        bars.extend(_session(day, path + future))
    bars.extend(_session(31, [100.0, 100.2, 100.1, 100.35, 100.5, 100.7]))
    return bars


def test_forecast_analog_returns_conditional_distribution():
    result = forecast_analog(
        _bars_with_current_prefix(),
        kline="5m",
        config={
            "observation_minutes": 30,
            "forecast_horizons_minutes": [30, 60],
            "top_k": 10,
            "min_candidate_days": 20,
        },
    )

    assert result["ok"] is True
    assert result["candidate_count"] == 30
    assert result["forecast"]["30"]["prob_up"] == 1.0
    assert result["forecast"]["60"]["expected_return"] > 0
    assert result["analog_agreement"] == 1.0
    assert "weighted_analog_agreement" in result
    assert len(result["analogs"]) == 10


def test_forecast_reports_quality_metrics_and_can_gate_weak_matches():
    bars = _bars_with_current_prefix()
    result = forecast_analog(
        bars,
        kline="5m",
        config={"observation_minutes": 30, "top_k": 10, "min_candidate_days": 20},
    )
    assert result["quality_ok"] is True
    assert result["effective_sample_size"] > 0
    assert 0 < result["distance_score"] <= 1
    gated = forecast_analog(
        bars,
        kline="5m",
        config={"observation_minutes": 30, "top_k": 10, "min_candidate_days": 20, "min_effective_sample_size": 11},
    )
    assert gated["quality_ok"] is False
    assert gated["quality_reason"] == "effective_sample_size_below_threshold"


def test_analog_signal_score_is_bounded_and_rewards_quality():
    low = analog_signal_score(prob_up=0.55, agreement=0.55, expected_bps=10, distance_score=0.2, expected_floor_bps=25)
    high = analog_signal_score(prob_up=0.80, agreement=0.80, expected_bps=50, distance_score=0.8, expected_floor_bps=25)
    assert 0 <= low <= 1
    assert 0 <= high <= 1
    assert high > low


def test_forecast_analog_rejects_insufficient_history():
    result = forecast_analog(
        _bars_with_current_prefix()[-7:],
        kline="5m",
        config={"min_candidate_days": 20},
    )
    assert result["ok"] is False
    assert result["reason"] == "insufficient_sessions"


def test_analog_rth_mode_excludes_extended_hours_bars():
    # API backtest bars are normalized to naive UTC.  14:30 UTC is 09:30 ET
    # in winter; the preceding 04:00 UTC bar is extended-hours and excluded.
    bars = []
    for day in range(31):
        base = datetime(2026, 1, 5) + timedelta(days=day)
        session = []
        for index in range(19):
            stamp = base.replace(hour=14, minute=25) + timedelta(minutes=index * 5)
            session.append(Bar(date=stamp, open=100, high=101, low=99, close=100.1 + index * 0.01, volume=1000))
        session.insert(0, Bar(date=base.replace(hour=4, minute=0), open=100, high=101, low=99, close=99.0, volume=1000))
        bars.extend(session)
    result = forecast_analog(
        bars,
        kline="5m",
        config={"session_mode": "rth", "observation_minutes": 30, "min_candidate_days": 20},
    )
    assert result["session_mode"] == "rth"
    assert result["ok"] is True
    assert result["observation_bars"] == 6


def test_analog_entry_rule_applies_probability_cost_and_vwap_filters(monkeypatch):
    bars = _bars_with_current_prefix()
    monkeypatch.setattr("api.engine.rules_entry._entry_bars", lambda *_args: (bars, {}))
    ctx = ScanContext(symbol="QQQ.US", strategy_name="analog", bars_days=90, kline="5m", relaxed_mode=True)
    decision = AnalogForecastRule(
        min_candidate_days=20,
        top_k=10,
        min_prob_up=0.62,
        min_analog_agreement=0.60,
        min_expected_return_bps=25,
        commission_bps=3,
        slippage_bps=5,
        edge_buffer_bps=5,
    ).evaluate(ctx, lambda *_args: bars)

    assert decision.should_enter is True
    assert decision.reason == "analog_forecast_signal"
    assert decision.metadata["entry_rule"] == "analog_forecast"
    assert decision.metadata["expected_return_bps"] > 25


def test_analog_invalidation_exit_triggers_when_distribution_turns_negative(monkeypatch):
    bars = _bars_with_current_prefix()
    monkeypatch.setattr("api.engine.rules_exit.forecast_analog", lambda *_args, **_kwargs: {
        "ok": True,
        "forecast": {"30": {"prob_up": 0.40}},
        "analog_agreement": 0.35,
    })
    ctx = ScanContext(symbol="QQQ.US", strategy_name="analog", bars_days=90, kline="5m", relaxed_mode=True)
    position = type("Position", (), {})()
    decision = AnalogForecastInvalidationRule().evaluate(ctx, position, lambda *_args: bars)
    assert decision.should_exit is True
    assert decision.reason == "analog_forecast_invalidated"


def test_analog_backtest_uses_shared_engine_without_future_data():
    result = run_analog_backtest(
        _bars_with_current_prefix(),
        symbol="QQQ.US",
        kline="5m",
        config={"observation_minutes": 30, "forecast_horizons_minutes": [30, 60], "top_k": 10, "min_candidate_days": 20},
    )
    assert result["ok"] is True
    assert result["strategy"] == "analog_forecast"
    assert "summary" in result
    assert result["summary"]["策略名称"] == "analog_forecast"


def test_backtest_catalog_exposes_analog_strategy(monkeypatch):
    class _CatalogSource:
        @staticmethod
        def list_strategy_metadata():
            return [{"name": "ma_cross", "label": "双均线", "default_params": {}}]

    monkeypatch.setattr(runtime_bridge, "_m", lambda: _CatalogSource())
    result = runtime_bridge.backtest_strategies_catalog()
    analog = next(item for item in result["items"] if item["name"] == "analog_forecast")
    assert analog["label"] == "Analog Forecast 历史相似日"
