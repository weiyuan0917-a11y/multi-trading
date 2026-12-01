from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from mcp_server.strategies import get_strategy
from api.services.analog_forecast_service import forecast_analog

from .types import ExitDecision, PositionSnapshot, ScanContext


class ExitRule:
    name = "base_exit_rule"
    priority = 100

    def evaluate(self, ctx: ScanContext, position: PositionSnapshot, fetch_bars: Any) -> ExitDecision:
        raise NotImplementedError


class HardStopRule(ExitRule):
    name = "hard_stop"
    priority = 10

    def __init__(self, stop_loss_pct: float = 6.0):
        self.stop_loss_pct = float(stop_loss_pct)

    def evaluate(self, ctx: ScanContext, position: PositionSnapshot, fetch_bars: Any) -> ExitDecision:
        if position.pnl_pct <= -abs(self.stop_loss_pct):
            return ExitDecision(
                should_exit=True,
                reason=f"hard_stop({position.pnl_pct:.2f}%)",
                strategy=ctx.strategy_name,
                priority=self.priority,
                metadata={"exit_rule": self.name},
            )
        return ExitDecision(False, "hard_stop_not_hit", ctx.strategy_name, self.priority, {"exit_rule": self.name})


class TakeProfitRule(ExitRule):
    name = "take_profit"
    priority = 20

    def __init__(self, take_profit_pct: float = 12.0):
        self.take_profit_pct = float(take_profit_pct)

    def evaluate(self, ctx: ScanContext, position: PositionSnapshot, fetch_bars: Any) -> ExitDecision:
        if position.pnl_pct >= abs(self.take_profit_pct):
            return ExitDecision(
                should_exit=True,
                reason=f"take_profit({position.pnl_pct:.2f}%)",
                strategy=ctx.strategy_name,
                priority=self.priority,
                metadata={"exit_rule": self.name},
            )
        return ExitDecision(False, "take_profit_not_hit", ctx.strategy_name, self.priority, {"exit_rule": self.name})


class TimeStopRule(ExitRule):
    name = "time_stop"
    priority = 30

    def __init__(self, max_hold_hours: int = 72):
        self.max_hold_hours = int(max_hold_hours)

    def evaluate(self, ctx: ScanContext, position: PositionSnapshot, fetch_bars: Any) -> ExitDecision:
        if not position.opened_at:
            return ExitDecision(False, "time_stop_no_opened_at", ctx.strategy_name, self.priority, {"exit_rule": self.name})
        if datetime.now() - position.opened_at >= timedelta(hours=self.max_hold_hours):
            return ExitDecision(
                should_exit=True,
                reason=f"time_stop({self.max_hold_hours}h)",
                strategy=ctx.strategy_name,
                priority=self.priority,
                metadata={"exit_rule": self.name},
            )
        return ExitDecision(False, "time_stop_not_hit", ctx.strategy_name, self.priority, {"exit_rule": self.name})


class StrategySellRule(ExitRule):
    name = "strategy_sell"
    priority = 40

    def evaluate(self, ctx: ScanContext, position: PositionSnapshot, fetch_bars: Any) -> ExitDecision:
        bars = fetch_bars(ctx.symbol, ctx.bars_days, ctx.kline)
        if len(bars) < 25:
            return ExitDecision(False, "insufficient_bars", ctx.strategy_name, self.priority, {"exit_rule": self.name})
        sp = ctx.strategy_params if isinstance(ctx.strategy_params, dict) and ctx.strategy_params else None
        sfn = get_strategy(ctx.strategy_name, sp)
        now = sfn(bars, 0)
        if ctx.relaxed_mode:
            hit = now == "sell"
        else:
            prev = sfn(bars[:-1], 0)
            hit = prev != "sell" and now == "sell"
        return ExitDecision(
            should_exit=bool(hit),
            reason="strategy_sell_signal" if hit else "no_sell_signal",
            strategy=ctx.strategy_name,
            priority=self.priority,
            metadata={"exit_rule": self.name},
        )


class AnalogForecastInvalidationRule(ExitRule):
    """Exit when the analog distribution no longer supports the open long."""

    name = "analog_forecast_invalidated"
    priority = 25

    def __init__(
        self,
        *,
        history_days: int = 750,
        observation_minutes: int = 30,
        forecast_horizon_minutes: int = 30,
        top_k: int = 20,
        min_prob_up: float = 0.48,
        min_analog_agreement: float = 0.45,
    ):
        self.history_days = max(30, int(history_days))
        self.observation_minutes = max(5, int(observation_minutes))
        self.forecast_horizon_minutes = max(5, int(forecast_horizon_minutes))
        self.top_k = max(3, int(top_k))
        self.min_prob_up = min(0.99, max(0.01, float(min_prob_up)))
        self.min_analog_agreement = min(1.0, max(0.0, float(min_analog_agreement)))

    def evaluate(self, ctx: ScanContext, position: PositionSnapshot, fetch_bars: Any) -> ExitDecision:
        bars = fetch_bars(ctx.symbol, max(ctx.bars_days, self.history_days), ctx.kline)
        forecast = forecast_analog(
            bars,
            kline=ctx.kline,
            config={
                "history_days": self.history_days,
                "observation_minutes": self.observation_minutes,
                "forecast_horizons_minutes": [self.forecast_horizon_minutes],
                "top_k": self.top_k,
                "session_mode": "rth",
            },
        )
        if not forecast.get("ok"):
            return ExitDecision(False, "analog_forecast_unavailable", ctx.strategy_name, self.priority, {"exit_rule": self.name, "analog_forecast": forecast})
        horizon = forecast.get("forecast", {}).get(str(self.forecast_horizon_minutes), {})
        prob_up = float(horizon.get("prob_up", 0.0) or 0.0)
        agreement = float(forecast.get("analog_agreement", 0.0) or 0.0)
        hit = prob_up < self.min_prob_up or agreement < self.min_analog_agreement
        return ExitDecision(
            should_exit=hit,
            reason="analog_forecast_invalidated" if hit else "analog_forecast_still_valid",
            strategy=ctx.strategy_name,
            priority=self.priority,
            metadata={
                "exit_rule": self.name,
                "prob_up": round(prob_up, 6),
                "analog_agreement": round(agreement, 6),
                "min_prob_up": self.min_prob_up,
                "min_analog_agreement": self.min_analog_agreement,
                "analog_forecast": forecast,
            },
        )

