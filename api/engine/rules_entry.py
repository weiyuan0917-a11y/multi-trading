from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from mcp_server.strategies import get_strategy
from api.services.analog_forecast_service import AnalogForecastConfig, AnalogForecastRunner, analog_signal_score, forecast_analog

from .types import EntryDecision, ScanContext


_US_EASTERN = ZoneInfo("America/New_York")
_INTRADAY_BAR_SECONDS = {
    "1m": 60,
    "5m": 5 * 60,
    "10m": 10 * 60,
    "30m": 30 * 60,
    "1h": 60 * 60,
    "2h": 2 * 60 * 60,
    "4h": 4 * 60 * 60,
}


def _entry_bars(ctx: ScanContext, raw_bars: list[Any], session_mode: str = "rth") -> tuple[list[Any], dict[str, Any]]:
    """Keep intraday US entry decisions on completed regular-session bars."""
    bars = list(raw_bars or [])
    meta: dict[str, Any] = {"raw_bar_count": len(bars), "session_filter_applied": False}
    if str(session_mode or "rth").strip().lower() == "all":
        meta["entry_bar_count"] = len(bars)
        meta["session_mode"] = "all"
        return bars, meta
    interval_seconds = _INTRADAY_BAR_SECONDS.get(str(ctx.kline or "").strip().lower())
    if not interval_seconds or not str(ctx.symbol or "").upper().endswith(".US"):
        meta["entry_bar_count"] = len(bars)
        return bars, meta

    now_et = datetime.now(timezone.utc).astimezone(_US_EASTERN)
    retained: list[Any] = []
    excluded_extended = 0
    excluded_incomplete = 0
    for bar in bars:
        try:
            stamp = getattr(bar, "date")
            if not isinstance(stamp, datetime):
                stamp = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            local = stamp.astimezone(_US_EASTERN)
            local_time = local.timetz().replace(tzinfo=None)
        except Exception:
            # A malformed timestamp must not silently discard otherwise usable history.
            retained.append(bar)
            continue

        if local_time < dt_time(9, 30) or local_time >= dt_time(16, 0):
            excluded_extended += 1
            continue

        nominal_end = local + timedelta(seconds=interval_seconds)
        session_close = local.replace(hour=16, minute=0, second=0, microsecond=0)
        completed_at = min(nominal_end, session_close)
        if now_et < completed_at:
            excluded_incomplete += 1
            continue
        retained.append(bar)

    meta.update(
        {
            "session_filter_applied": True,
            "entry_bar_count": len(retained),
            "excluded_extended_bars": excluded_extended,
            "excluded_incomplete_bars": excluded_incomplete,
            "session_mode": "rth",
        }
    )
    return retained, meta


def _bar_meta(
    ctx: ScanContext,
    bars: list[Any],
    required_bars: int = 0,
    session_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    last = bars[-1] if bars else None
    meta: dict[str, Any] = {
        "bar_count": len(bars),
        "required_bars": int(required_bars or 0),
        "kline": ctx.kline,
        "bars_days": ctx.bars_days,
    }
    if isinstance(session_meta, dict):
        meta.update(session_meta)
    if last is not None:
        try:
            meta["last_close"] = round(float(last.close), 6)
        except Exception:
            pass
        try:
            meta["last_bar_time"] = str(last.date)
        except Exception:
            pass
    return meta


class EntryRule:
    name = "base_entry_rule"

    def evaluate(self, ctx: ScanContext, fetch_bars: Any) -> EntryDecision:
        raise NotImplementedError


class StrategyCrossRule(EntryRule):
    """Use strategy buy signal as entry trigger."""

    name = "strategy_cross"

    def evaluate(self, ctx: ScanContext, fetch_bars: Any) -> EntryDecision:
        bars, session_meta = _entry_bars(ctx, fetch_bars(ctx.symbol, ctx.bars_days, ctx.kline))
        if len(bars) < 25:
            return EntryDecision(
                should_enter=False,
                reason="insufficient_bars",
                strategy=ctx.strategy_name,
                metadata={"entry_rule": self.name, **_bar_meta(ctx, bars, 25, session_meta)},
            )
        sp = ctx.strategy_params if isinstance(ctx.strategy_params, dict) and ctx.strategy_params else None
        sfn = get_strategy(ctx.strategy_name, sp)
        now = sfn(bars, 0)
        prev = None
        if ctx.relaxed_mode:
            hit = now == "buy"
        else:
            prev = sfn(bars[:-1], 0)
            hit = prev != "buy" and now == "buy"
        return EntryDecision(
            should_enter=bool(hit),
            reason="strategy_buy_signal" if hit else "no_buy_signal",
            strategy=ctx.strategy_name,
            metadata={
                "entry_rule": self.name,
                **_bar_meta(ctx, bars, 25, session_meta),
                "current_signal": now,
                "previous_signal": prev,
                "relaxed_mode": bool(ctx.relaxed_mode),
                "strict_cross_waiting": bool((not ctx.relaxed_mode) and now == "buy" and prev == "buy"),
            },
        )


class BreakoutRule(EntryRule):
    """Breakout entry: new high + optional volume confirmation."""

    name = "breakout"

    def __init__(self, lookback_bars: int = 20, min_volume_ratio: float = 1.2):
        self.lookback_bars = max(5, int(lookback_bars))
        self.min_volume_ratio = max(0.0, float(min_volume_ratio))

    def evaluate(self, ctx: ScanContext, fetch_bars: Any) -> EntryDecision:
        bars, session_meta = _entry_bars(ctx, fetch_bars(ctx.symbol, ctx.bars_days, ctx.kline))
        need = self.lookback_bars + 1
        if len(bars) < need:
            return EntryDecision(
                False,
                "insufficient_bars",
                ctx.strategy_name,
                metadata={"entry_rule": self.name, **_bar_meta(ctx, bars, need, session_meta), "lookback_bars": self.lookback_bars},
            )
        last = bars[-1]
        prev = bars[-(self.lookback_bars + 1):-1]
        last_close = float(last.close)
        prev_high = max(float(x.high) for x in prev) if prev else float(last.high)
        breakout_hit = last_close > prev_high

        avg_vol = 0.0
        vol_ratio = 0.0
        if prev:
            vols = [float(x.volume) for x in prev]
            avg_vol = sum(vols) / len(vols) if vols else 0.0
            if avg_vol > 0:
                vol_ratio = float(last.volume) / avg_vol
        vol_ok = vol_ratio >= self.min_volume_ratio if self.min_volume_ratio > 0 else True
        hit = breakout_hit and vol_ok
        reason = "breakout_confirmed" if hit else ("breakout_no_volume" if breakout_hit else "no_breakout")
        return EntryDecision(
            should_enter=bool(hit),
            reason=reason,
            strategy=ctx.strategy_name,
            metadata={
                "entry_rule": self.name,
                **_bar_meta(ctx, bars, need, session_meta),
                "lookback_bars": self.lookback_bars,
                "prev_high": round(prev_high, 6),
                "last_close": round(last_close, 6),
                "volume_ratio": round(vol_ratio, 3),
                "volume_ratio_threshold": self.min_volume_ratio,
                "breakout_hit": bool(breakout_hit),
                "volume_ok": bool(vol_ok),
            },
        )


class MeanReversionRule(EntryRule):
    """Mean reversion entry: RSI oversold + MA deviation."""

    name = "mean_reversion"

    def __init__(self, rsi_threshold: float = 35.0, ma_period: int = 20, deviation_pct: float = 2.0):
        self.rsi_threshold = float(rsi_threshold)
        self.ma_period = max(5, int(ma_period))
        self.deviation_pct = max(0.0, float(deviation_pct))

    def _rsi14(self, closes: list[float]) -> float:
        if len(closes) < 15:
            return 50.0
        diffs = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        recent = diffs[-14:]
        gains = [d for d in recent if d > 0]
        losses = [-d for d in recent if d < 0]
        avg_gain = sum(gains) / 14 if gains else 0.0
        avg_loss = sum(losses) / 14 if losses else 0.0001
        rs = avg_gain / avg_loss if avg_loss > 0 else 0.0
        return 100 - 100 / (1 + rs) if rs >= 0 else 50.0

    def evaluate(self, ctx: ScanContext, fetch_bars: Any) -> EntryDecision:
        bars, session_meta = _entry_bars(ctx, fetch_bars(ctx.symbol, ctx.bars_days, ctx.kline))
        need = max(25, self.ma_period + 1)
        if len(bars) < need:
            return EntryDecision(False, "insufficient_bars", ctx.strategy_name, metadata={"entry_rule": self.name, **_bar_meta(ctx, bars, need, session_meta)})
        closes = [float(x.close) for x in bars]
        ma = sum(closes[-self.ma_period:]) / self.ma_period
        last = closes[-1]
        dev_pct = ((ma - last) / ma * 100.0) if ma > 0 else 0.0
        rsi = self._rsi14(closes)
        hit = (rsi <= self.rsi_threshold) and (dev_pct >= self.deviation_pct)
        reason = "mean_reversion_signal" if hit else "no_mean_reversion_signal"
        return EntryDecision(
            should_enter=bool(hit),
            reason=reason,
            strategy=ctx.strategy_name,
            metadata={
                "entry_rule": self.name,
                **_bar_meta(ctx, bars, need, session_meta),
                "rsi14": round(rsi, 3),
                "rsi_threshold": self.rsi_threshold,
                "ma_period": self.ma_period,
                "deviation_pct": round(dev_pct, 3),
                "deviation_threshold": self.deviation_pct,
            },
        )


class AnalogForecastRule(EntryRule):
    """Enter long only when historical analogs imply a positive, tradable edge."""

    name = "analog_forecast"

    def __init__(
        self,
        *,
        history_days: int = 750,
        observation_minutes: int = 30,
        forecast_horizons_minutes: list[int] | tuple[int, ...] = (30, 60),
        top_k: int = 20,
        min_candidate_days: int = 20,
        min_prob_up: float = 0.62,
        min_analog_agreement: float = 0.60,
        min_expected_return_bps: float = 25.0,
        commission_bps: float = 3.0,
        slippage_bps: float = 5.0,
        edge_buffer_bps: float = 5.0,
        use_vwap_filter: bool = True,
        session_mode: str = "rth",
        min_distance_score: float = 0.0,
        min_effective_sample_size: float = 0.0,
        require_horizon_agreement: bool = False,
        signal_mode: str = "strict",
        min_signal_score: float = 0.65,
    ):
        self.history_days = max(30, int(history_days))
        self.observation_minutes = max(5, int(observation_minutes))
        self.forecast_horizons_minutes = tuple(sorted({max(5, int(x)) for x in forecast_horizons_minutes})) or (30, 60)
        self.top_k = max(3, int(top_k))
        self.min_candidate_days = max(3, int(min_candidate_days))
        self.min_prob_up = min(0.99, max(0.5, float(min_prob_up)))
        self.min_analog_agreement = min(1.0, max(0.5, float(min_analog_agreement)))
        self.min_expected_return_bps = max(0.0, float(min_expected_return_bps))
        self.cost_bps = max(0.0, float(commission_bps) + float(slippage_bps) + float(edge_buffer_bps))
        self.use_vwap_filter = bool(use_vwap_filter)
        self.session_mode = str(session_mode or "rth").strip().lower()
        if self.session_mode not in {"rth", "all"}:
            self.session_mode = "rth"
        self.min_distance_score = min(1.0, max(0.0, float(min_distance_score)))
        self.min_effective_sample_size = max(0.0, float(min_effective_sample_size))
        self.require_horizon_agreement = bool(require_horizon_agreement)
        self.signal_mode = str(signal_mode or "strict").strip().lower()
        if self.signal_mode not in {"strict", "score"}:
            self.signal_mode = "strict"
        self.min_signal_score = min(1.0, max(0.0, float(min_signal_score)))
        self._forecast_runner = AnalogForecastRunner(
            kline="5m",
            config=AnalogForecastConfig.from_mapping({
                "history_days": self.history_days,
                "observation_minutes": self.observation_minutes,
                "forecast_horizons_minutes": list(self.forecast_horizons_minutes),
                "top_k": self.top_k,
                "min_candidate_days": self.min_candidate_days,
                "session_mode": self.session_mode,
                "calculation_mode": "lightweight",
                "min_distance_score": self.min_distance_score,
                "min_effective_sample_size": self.min_effective_sample_size,
                "require_horizon_agreement": self.require_horizon_agreement,
                "signal_mode": self.signal_mode,
                "min_signal_score": self.min_signal_score,
            }),
        )

    @staticmethod
    def _vwap(bars: list[Any]) -> float:
        total_volume = 0.0
        total_value = 0.0
        for bar in bars:
            volume = max(0.0, float(getattr(bar, "volume", 0.0) or 0.0))
            typical = (float(bar.high) + float(bar.low) + float(bar.close)) / 3.0
            total_volume += volume
            total_value += typical * volume
        return total_value / total_volume if total_volume > 0 else 0.0

    def evaluate(self, ctx: ScanContext, fetch_bars: Any) -> EntryDecision:
        bars, session_meta = _entry_bars(
            ctx,
            fetch_bars(ctx.symbol, max(ctx.bars_days, self.history_days), ctx.kline),
            self.session_mode,
        )
        base_meta = {"entry_rule": self.name, **_bar_meta(ctx, bars, 0, session_meta)}
        if str(ctx.kline or "").strip().lower() in {"1d", "day", "d"}:
            return EntryDecision(False, "analog_requires_intraday_bars", ctx.strategy_name, metadata=base_meta)
        forecast_config = AnalogForecastConfig.from_mapping({
            "history_days": self.history_days,
            "observation_minutes": self.observation_minutes,
            "forecast_horizons_minutes": list(self.forecast_horizons_minutes),
            "top_k": self.top_k,
            "min_candidate_days": self.min_candidate_days,
            # _entry_bars already applies the requested session filter. Keep
            # the runner on the raw post-filter stream to avoid double
            # interpreting naive timestamps from legacy data providers.
            "session_mode": "all",
            "calculation_mode": "lightweight",
            "min_distance_score": self.min_distance_score,
            "min_effective_sample_size": self.min_effective_sample_size,
            "require_horizon_agreement": self.require_horizon_agreement,
            "signal_mode": self.signal_mode,
            "min_signal_score": self.min_signal_score,
        })
        if self._forecast_runner.kline != str(ctx.kline) or self._forecast_runner.symbol != str(ctx.symbol).strip().upper():
            self._forecast_runner = AnalogForecastRunner(kline=ctx.kline, config=forecast_config, symbol=ctx.symbol)
        else:
            self._forecast_runner.config = forecast_config
        forecast = self._forecast_runner.forecast(bars)
        metadata = {**base_meta, "analog_forecast": forecast}
        if not forecast.get("ok"):
            return EntryDecision(False, str(forecast.get("reason") or "analog_forecast_unavailable"), ctx.strategy_name, metadata=metadata)
        forecast_map = forecast.get("forecast") if isinstance(forecast.get("forecast"), dict) else {}
        short = forecast_map.get(str(self.forecast_horizons_minutes[0]), {})
        long_horizon = str(self.forecast_horizons_minutes[-1])
        long = forecast_map.get(long_horizon, short)
        prob_up = float(short.get("prob_up", 0.0) or 0.0)
        expected_return = float(long.get("expected_return", 0.0) or 0.0)
        agreement = float(forecast.get("analog_agreement", 0.0) or 0.0)
        quality_ok = bool(forecast.get("quality_ok", True))
        expected_bps = expected_return * 10000.0
        signal_score = analog_signal_score(
            prob_up=prob_up,
            agreement=agreement,
            expected_bps=expected_bps,
            distance_score=float(forecast.get("distance_score", 0.0) or 0.0),
            expected_floor_bps=max(self.min_expected_return_bps, self.cost_bps),
        )
        # VWAP is a session-local execution filter; using the entire history
        # would compare today's price with a multi-day average and suppress
        # valid signals for trending symbols.
        current_session = bars
        if bars:
            try:
                last_day = getattr(bars[-1], "date").date()
                current_session = [bar for bar in bars if getattr(bar, "date").date() == last_day]
            except Exception:
                current_session = bars
        vwap = self._vwap(current_session)
        last_close = float(getattr(bars[-1], "close", 0.0) or 0.0) if bars else 0.0
        vwap_ok = (not self.use_vwap_filter) or (vwap <= 0.0 or last_close >= vwap)
        strict_signal = (
            prob_up >= self.min_prob_up
            and agreement >= self.min_analog_agreement
            and expected_bps >= self.min_expected_return_bps
            and expected_bps >= self.cost_bps
        )
        score_signal = (
            prob_up >= 0.55
            and agreement >= 0.50
            and expected_bps >= self.cost_bps
            and signal_score >= self.min_signal_score
        )
        passed = quality_ok and vwap_ok and (score_signal if self.signal_mode == "score" else strict_signal)
        reason = "analog_forecast_signal" if passed else "analog_forecast_filters_not_met"
        metadata.update(
            {
                "prob_up": round(prob_up, 6),
                "expected_return": round(expected_return, 8),
                "expected_return_bps": round(expected_bps, 3),
                "analog_agreement": round(agreement, 6),
                "weighted_analog_agreement": forecast.get("weighted_analog_agreement"),
                "vwap": round(vwap, 6),
                "last_close": round(last_close, 6),
                "vwap_ok": vwap_ok,
                "min_prob_up": self.min_prob_up,
                "min_analog_agreement": self.min_analog_agreement,
                "min_expected_return_bps": self.min_expected_return_bps,
                "estimated_cost_bps": self.cost_bps,
                "distance_score": forecast.get("distance_score"),
                "effective_sample_size": forecast.get("effective_sample_size"),
                "horizon_agreement": forecast.get("horizon_agreement"),
                "quality_ok": quality_ok,
                "quality_reason": forecast.get("quality_reason", "ok"),
                "signal_mode": self.signal_mode,
                "signal_score": signal_score,
                "min_signal_score": self.min_signal_score,
            }
        )
        return EntryDecision(bool(passed), reason, ctx.strategy_name, score=expected_bps, metadata=metadata)

