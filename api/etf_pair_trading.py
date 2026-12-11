from __future__ import annotations

"""Intraday one-leg ETF pair trading primitives.

This module intentionally contains no broker or data-source code.  It provides a
small, deterministic state machine that the AutoTrader service can feed with
scores, quotes, positions and fills.
"""

from dataclasses import asdict, dataclass, field
from datetime import datetime, time, timedelta, timezone
from enum import Enum
import math
from typing import Any, Optional
from zoneinfo import ZoneInfo


_MARKET_ZONES = {"us": ZoneInfo("America/New_York"), "hk": ZoneInfo("Asia/Hong_Kong"), "cn": ZoneInfo("Asia/Shanghai")}


MTF_ENTRY = "soxx_15m_etf_5m_v1"
ENTRY_STRATEGIES = {"score_lead", "trend_confirmed", "strong_lead", MTF_ENTRY}
MTF_SUPPORTED_PAIRS = {
    ("us", "SOXL.US", "SOXS.US"): "SOXX.US",
    ("us", "TQQQ.US", "SQQQ.US"): "QQQ.US",
}


def mtf_proxy_for_pair(market: str | None, long_symbol: str | None, short_symbol: str | None) -> str | None:
    market_name = str(market or "").strip().lower()

    def normalize_symbol(symbol: str | None) -> str:
        value = str(symbol or "").strip().upper()
        if market_name == "us" and value and "." not in value:
            return f"{value}.US"
        return value

    key = (
        market_name,
        normalize_symbol(long_symbol),
        normalize_symbol(short_symbol),
    )
    return MTF_SUPPORTED_PAIRS.get(key)


DEFAULT_PAIR_TRADING_CONFIG: dict[str, Any] = {
    "enabled": False,
    "one_leg_only": True,
    "no_overnight": True,
    "resume_after_restart": False,
    "broker_stop_enabled": False,
    "session_start": "09:35",
    "stop_new_entries": "15:30",
    "force_flat": "15:55",
    "min_score": 0.65,
    "min_score_gap": 0.10,
    "neutral_band": 0.05,
    "confirmation_bars": 1,
    "cooldown_minutes": 10,
    "max_trades_per_day": 4,
    "max_spread_bps": 20.0,
    "max_quote_age_seconds": 3.0,
    "hard_stop_pct": 1.2,
    "take_profit_pct": 1.8,
    "time_stop_minutes": 90,
    "entry_strategy": "score_lead",
    "exit_strategy": "risk_or_reversal",
    "execution_mode": "shadow",
    "max_position_value": 1000.0,
    "max_daily_loss": 100.0,
    "paper_slippage_bps": 5.0,
    "pairs": {},
}


class PairState(str, Enum):
    FLAT = "flat"
    LONG = "long_leg"
    SHORT = "short_leg"
    KILL_SWITCH = "kill_switch"
    ERROR = "error"


@dataclass(frozen=True)
class PairConfig:
    pair_id: str
    market: str
    long_symbol: str
    short_symbol: str
    enabled: bool = True
    one_leg_only: bool = True
    session_start: str = "09:35"
    stop_new_entries: str = "15:30"
    force_flat: str = "15:55"
    no_overnight: bool = True
    min_score: float = 0.65
    min_score_gap: float = 0.10
    neutral_band: float = 0.05
    confirmation_bars: int = 1
    cooldown_minutes: int = 10
    max_trades_per_day: int = 4
    max_spread_bps: float = 20.0
    max_quote_age_seconds: float = 3.0
    hard_stop_pct: float = 1.2
    take_profit_pct: float = 1.8
    time_stop_minutes: int = 90
    max_daily_loss: float = 100.0
    entry_strategy: str = "score_lead"
    exit_strategy: str = "risk_or_reversal"
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def entry_gap_threshold(self) -> float:
        return min(1.0, self.min_score_gap * 1.5) if self.entry_strategy == "strong_lead" else self.min_score_gap

    @property
    def entry_confirmation_count(self) -> int:
        return max(self.confirmation_bars, 2 if self.entry_strategy == "trend_confirmed" else 1)

    @classmethod
    def from_dict(cls, pair_id: str, market: str, raw: dict[str, Any]) -> "PairConfig":
        def _float(name: str, default: float) -> float:
            try:
                return float(raw.get(name, default))
            except (TypeError, ValueError):
                return default

        def _int(name: str, default: int) -> int:
            try:
                return int(raw.get(name, default))
            except (TypeError, ValueError):
                return default

        long_symbol = str(raw.get("long_symbol") or raw.get("long") or "").strip().upper()
        short_symbol = str(raw.get("short_symbol") or raw.get("short") or "").strip().upper()
        if not long_symbol or not short_symbol:
            raise ValueError(f"pair {pair_id!r} requires long_symbol and short_symbol")
        known = set(cls.__dataclass_fields__) - {"pair_id", "market", "long_symbol", "short_symbol", "metadata"}
        metadata = {k: v for k, v in raw.items() if k not in known and k not in {"long_symbol", "short_symbol", "long", "short"}}
        return cls(
            pair_id=str(pair_id),
            market=str(raw.get("market") or market).lower(),
            long_symbol=long_symbol,
            short_symbol=short_symbol,
            enabled=bool(raw.get("enabled", True)),
            one_leg_only=bool(raw.get("one_leg_only", DEFAULT_PAIR_TRADING_CONFIG["one_leg_only"])),
            session_start=str(raw.get("session_start") or DEFAULT_PAIR_TRADING_CONFIG["session_start"]),
            stop_new_entries=str(raw.get("stop_new_entries") or DEFAULT_PAIR_TRADING_CONFIG["stop_new_entries"]),
            force_flat=str(raw.get("force_flat") or DEFAULT_PAIR_TRADING_CONFIG["force_flat"]),
            no_overnight=bool(raw.get("no_overnight", DEFAULT_PAIR_TRADING_CONFIG["no_overnight"])),
            min_score=max(0.0, min(1.0, _float("min_score", 0.65))),
            min_score_gap=max(0.0, min(1.0, _float("min_score_gap", 0.10))),
            neutral_band=max(0.0, min(1.0, _float("neutral_band", 0.05))),
            confirmation_bars=max(1, min(20, _int("confirmation_bars", 1))),
            cooldown_minutes=max(0, min(1440, _int("cooldown_minutes", 10))),
            max_trades_per_day=max(1, min(100, _int("max_trades_per_day", 4))),
            max_spread_bps=max(0.0, min(5000.0, _float("max_spread_bps", 20.0))),
            max_quote_age_seconds=max(0.0, min(3600.0, _float("max_quote_age_seconds", 3.0))),
            hard_stop_pct=max(0.0, min(100.0, _float("hard_stop_pct", 1.2))),
            take_profit_pct=max(0.0, min(1000.0, _float("take_profit_pct", 1.8))),
            time_stop_minutes=max(0, min(24 * 60, _int("time_stop_minutes", 90))),
            max_daily_loss=max(0.0, min(1_000_000.0, _float("max_daily_loss", 100.0))),
            entry_strategy=_choice(raw.get("entry_strategy"), ENTRY_STRATEGIES, "score_lead"),
            exit_strategy=_choice(raw.get("exit_strategy"), {"risk_only", "risk_or_reversal", "signal_reversal"}, "risk_or_reversal"),
            metadata=metadata,
        )


@dataclass(frozen=True)
class PairDecision:
    pair_id: str
    action: str
    reason: str
    state: str
    target_symbol: Optional[str] = None
    target_side: Optional[str] = None
    held_symbol: Optional[str] = None
    score_long: float = 0.0
    score_short: float = 0.0
    score_gap: float = 0.0
    guards: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _PairRuntime:
    state: PairState = PairState.FLAT
    opened_at: Optional[datetime] = None
    entry_price: Optional[float] = None
    cooldown_until: Optional[datetime] = None
    day_key: str = ""
    trades_today: int = 0
    last_score_long: float = 0.0
    last_score_short: float = 0.0
    pending_side: Optional[str] = None
    pending_bars: int = 0
    mtf_last_bar: Optional[str] = None
    mtf_side: Optional[str] = None
    mtf_count: int = 0
    realized_pnl_today: float = 0.0


def _choice(value: Any, allowed: set[str], default: str) -> str:
    candidate = str(value or default).strip().lower()
    return candidate if candidate in allowed else default


def _parse_time(value: str, fallback: str) -> time:
    try:
        return time.fromisoformat(str(value or fallback).strip())
    except ValueError:
        return time.fromisoformat(fallback)


def _coerce_datetime(value: Any, fallback: Optional[datetime] = None) -> datetime:
    """UTC instant. Legacy naive service/snapshot timestamps were written in host local time."""
    if not isinstance(value, datetime) and value:
        try:
            value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            value = None
    stamp = value if isinstance(value, datetime) else (fallback or datetime.now(timezone.utc))
    return stamp.astimezone(timezone.utc)


def _quote_price(quote: Optional[dict[str, Any]]) -> Optional[float]:
    if not isinstance(quote, dict):
        return None
    for key in ("last", "price", "close"):
        try:
            value = float(quote.get(key))
            if value > 0 and math.isfinite(value):
                return value
        except (TypeError, ValueError):
            continue
    return None


def _quote_age_seconds(quote: Optional[dict[str, Any]], now: datetime) -> Optional[float]:
    if not isinstance(quote, dict):
        return None
    raw = quote.get("timestamp") or quote.get("updated_at") or quote.get("quote_time")
    if raw is None:
        return 0.0
    stamp = _coerce_datetime(raw, now)
    return max(0.0, (now - stamp).total_seconds())


def _quote_spread_bps(quote: Optional[dict[str, Any]]) -> Optional[float]:
    if not isinstance(quote, dict):
        return None
    try:
        bid = float(quote.get("bid"))
        ask = float(quote.get("ask"))
        mid = (bid + ask) / 2.0
        if bid <= 0 or ask <= 0 or mid <= 0 or ask < bid:
            return None
        return (ask - bid) / mid * 10000.0
    except (TypeError, ValueError):
        return None


def normalize_pair_trading_config(raw: Optional[dict[str, Any]]) -> dict[str, Any]:
    out = dict(DEFAULT_PAIR_TRADING_CONFIG)
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if k != "pairs"})
        out["pairs"] = dict(raw.get("pairs") or {}) if isinstance(raw.get("pairs"), dict) else {}
    out["enabled"] = bool(out.get("enabled", False))
    out["one_leg_only"] = bool(out.get("one_leg_only", True))
    out["broker_stop_enabled"] = out.get("broker_stop_enabled") is True
    out["resume_after_restart"] = out.get("resume_after_restart") is True
    out["no_overnight"] = bool(out.get("no_overnight", True))
    out["strategy_kline"] = _choice(out.get("strategy_kline"), {"inherit", "1m", "5m", "15m", "30m", "1h", "1d"}, "inherit")
    out["entry_strategy"] = _choice(out.get("entry_strategy"), ENTRY_STRATEGIES, "score_lead")
    out["exit_strategy"] = _choice(out.get("exit_strategy"), {"risk_only", "risk_or_reversal", "signal_reversal"}, "risk_or_reversal")
    out["execution_mode"] = _choice(out.get("execution_mode"), {"shadow", "paper", "manual", "small_auto"}, "shadow")
    for key in ("max_position_value", "max_daily_loss", "paper_slippage_bps"):
        try:
            out[key] = max(0.0, min(1_000_000.0, float(out.get(key, DEFAULT_PAIR_TRADING_CONFIG[key]))))
        except (TypeError, ValueError):
            out[key] = DEFAULT_PAIR_TRADING_CONFIG[key]
    for key in ("session_start", "stop_new_entries", "force_flat"):
        out[key] = str(out.get(key) or DEFAULT_PAIR_TRADING_CONFIG[key])
    for key, default in (("min_score", 0.65), ("min_score_gap", 0.10), ("neutral_band", 0.05), ("max_spread_bps", 20.0), ("max_quote_age_seconds", 3.0), ("hard_stop_pct", 1.2), ("take_profit_pct", 1.8)):
        try:
            out[key] = float(out.get(key, default))
        except (TypeError, ValueError):
            out[key] = default
    for key, default in (("confirmation_bars", 1), ("cooldown_minutes", 10), ("max_trades_per_day", 4), ("time_stop_minutes", 90)):
        try:
            out[key] = int(out.get(key, default))
        except (TypeError, ValueError):
            out[key] = default
    out["min_score"] = max(0.0, min(1.0, out["min_score"]))
    out["min_score_gap"] = max(0.0, min(1.0, out["min_score_gap"]))
    out["neutral_band"] = max(0.0, min(1.0, out["neutral_band"]))
    out["confirmation_bars"] = max(1, min(20, out["confirmation_bars"]))
    out["cooldown_minutes"] = max(0, min(1440, out["cooldown_minutes"]))
    out["max_trades_per_day"] = max(1, min(100, out["max_trades_per_day"]))
    out["max_spread_bps"] = max(0.0, min(5000.0, out["max_spread_bps"]))
    out["max_quote_age_seconds"] = max(0.0, min(3600.0, out["max_quote_age_seconds"]))
    out["hard_stop_pct"] = max(0.0, min(100.0, out["hard_stop_pct"]))
    out["take_profit_pct"] = max(0.0, min(1000.0, out["take_profit_pct"]))
    out["time_stop_minutes"] = max(0, min(24 * 60, out["time_stop_minutes"]))
    try:
        out["max_daily_loss"] = max(0.0, min(1_000_000.0, float(out.get("max_daily_loss", 100.0))))
    except (TypeError, ValueError):
        out["max_daily_loss"] = 100.0
    return out


def pair_configs_from_pool(
    pair_pool: Optional[dict[str, Any]],
    market: str,
    raw: Optional[dict[str, Any]] = None,
) -> list[PairConfig]:
    cfg = normalize_pair_trading_config(raw)
    market_name = str(market or "us").lower()
    explicit = cfg.get("pairs") if isinstance(cfg.get("pairs"), dict) else {}
    rows: list[tuple[str, dict[str, Any]]] = []
    for pair_id, item in explicit.items():
        if not isinstance(item, dict):
            continue
        if item.get("market") and str(item.get("market")).lower() != market_name:
            continue
        rows.append((str(pair_id), dict(item)))
    if not rows:
        pool = pair_pool.get(market_name, {}) if isinstance(pair_pool, dict) else {}
        if isinstance(pool, dict):
            for long_symbol, short_symbol in pool.items():
                pair_id = f"{market_name}:{str(long_symbol).upper()}/{str(short_symbol).upper()}"
                rows.append((pair_id, {"long_symbol": long_symbol, "short_symbol": short_symbol}))
    result: list[PairConfig] = []
    for pair_id, item in rows:
        merged = {k: v for k, v in cfg.items() if k != "pairs"}
        merged.update(item)
        try:
            result.append(PairConfig.from_dict(pair_id, market_name, merged))
        except ValueError:
            continue
    return result


class PairTradingController:
    """Deterministic one-leg-only intraday pair state machine."""

    def __init__(self) -> None:
        self._runtime: dict[str, _PairRuntime] = {}

    def state(self, pair_id: str) -> str:
        return self._runtime.get(pair_id, _PairRuntime()).state.value

    def states(self) -> dict[str, str]:
        return {pair_id: row.state.value for pair_id, row in self._runtime.items()}

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {key: {**asdict(value), "state": value.state.value, "opened_at": value.opened_at.isoformat() if value.opened_at else None, "cooldown_until": value.cooldown_until.isoformat() if value.cooldown_until else None} for key, value in self._runtime.items()}

    def restore(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        for pair_id, raw in payload.items():
            if not isinstance(raw, dict):
                continue
            try:
                state = PairState(str(raw.get("state", "flat")))
                self._runtime[str(pair_id)] = _PairRuntime(
                    state=state, opened_at=_coerce_datetime(raw.get("opened_at")) if raw.get("opened_at") else None,
                    entry_price=float(raw["entry_price"]) if raw.get("entry_price") is not None else None,
                    cooldown_until=_coerce_datetime(raw.get("cooldown_until")) if raw.get("cooldown_until") else None,
                    day_key=str(raw.get("day_key") or ""), trades_today=max(0, int(raw.get("trades_today") or 0)),
                    last_score_long=self._score(raw.get("last_score_long")), last_score_short=self._score(raw.get("last_score_short")),
                    pending_side=raw.get("pending_side") if raw.get("pending_side") in {None, "long", "short"} else None,
                    pending_bars=max(0, int(raw.get("pending_bars") or 0)), realized_pnl_today=float(raw.get("realized_pnl_today") or 0.0),
                )
            except (ValueError, TypeError):
                continue

    def apply_fill(
        self,
        pair_id: str,
        action: str,
        side: Optional[str] = None,
        price: Optional[float] = None,
        timestamp: Any = None,
        status: str = "filled",
        config: Optional[PairConfig] = None,
        quantity: int = 1,
    ) -> None:
        if str(status).lower() not in {"filled", "executed", "simulated"}:
            return
        now = _coerce_datetime(timestamp)
        rt = self._runtime.setdefault(pair_id, _PairRuntime())
        self._roll_day(rt, now.astimezone(_MARKET_ZONES[config.market if config else "us"]))
        action_name = str(action or "").lower()
        side_name = str(side or "").lower()
        if action_name in {"buy", "open", "open_long", "open_short"}:
            if side_name not in {"long", "short"}:
                side_name = "long" if action_name != "open_short" else "short"
            rt.state = PairState.LONG if side_name == "long" else PairState.SHORT
            rt.opened_at = now
            rt.entry_price = float(price) if price and float(price) > 0 else None
            rt.trades_today += 1
        elif action_name in {"sell", "close", "close_long", "close_short"}:
            exit_price = float(price) if price and float(price) > 0 else None
            if exit_price and rt.entry_price:
                rt.realized_pnl_today += (exit_price - float(rt.entry_price)) * max(1, int(quantity or 1))
            rt.state = PairState.FLAT
            rt.opened_at = None
            rt.entry_price = None
            minutes = config.cooldown_minutes if config else 10
            rt.cooldown_until = now + timedelta(minutes=max(0, int(minutes)))

    def evaluate(
        self,
        config: PairConfig,
        now: Any = None,
        score_long: float = 0.0,
        score_short: float = 0.0,
        long_quote: Optional[dict[str, Any]] = None,
        short_quote: Optional[dict[str, Any]] = None,
        held_side: Optional[str] = None,
        entry_price: Optional[float] = None,
        current_price: Optional[float] = None,
        opened_at: Any = None,
        mtf_sample: Optional[dict[str, Any]] = None,
    ) -> PairDecision:
        moment = _coerce_datetime(now)
        rt = self._runtime.setdefault(config.pair_id, _PairRuntime())
        market_now = moment.astimezone(_MARKET_ZONES[config.market])
        self._roll_day(rt, market_now)
        score_long = self._score(score_long)
        score_short = self._score(score_short)
        rt.last_score_long = score_long
        rt.last_score_short = score_short

        held_side = str(held_side or "").lower() or None
        if held_side not in {None, "long", "short"}:
            held_side = None
        if config.entry_strategy != MTF_ENTRY or held_side:
            rt.mtf_last_bar, rt.mtf_side, rt.mtf_count = None, None, 0
        if held_side:
            rt.state = PairState.LONG if held_side == "long" else PairState.SHORT
            rt.opened_at = _coerce_datetime(opened_at, rt.opened_at or moment)
            if entry_price:
                try:
                    parsed_entry = float(entry_price)
                    if parsed_entry > 0 and math.isfinite(parsed_entry):
                        rt.entry_price = parsed_entry
                except (TypeError, ValueError):
                    pass
        else:
            rt.state = PairState.FLAT
            rt.opened_at = None
            rt.entry_price = None

        gap = abs(score_long - score_short)
        guards: dict[str, Any] = {"one_leg_only": bool(config.one_leg_only), "market_time": market_now.isoformat(), "market_timezone": _MARKET_ZONES[config.market].key}
        if not config.enabled:
            return self._decision(config, "hold", "pair_disabled", rt, score_long, score_short, gap, guards)

        if config.max_daily_loss > 0 and rt.realized_pnl_today <= -config.max_daily_loss and not held_side:
            return self._decision(config, "kill", "pair_daily_loss_limit", rt, score_long, score_short, gap, guards)

        if held_side:
            held_quote = long_quote if held_side == "long" else short_quote
            if self._must_force_flat(config, market_now):
                return self._decision(config, "close", "force_flat_session_end", rt, score_long, score_short, gap, guards, held_side=held_side, held_symbol=self._symbol(config, held_side))
            risk_reason = self._risk_exit_reason(config, moment, rt, current_price)
            if risk_reason:
                return self._decision(config, "close", risk_reason, rt, score_long, score_short, gap, guards, held_side=held_side, held_symbol=self._symbol(config, held_side))
            quote_guard = self._quote_guard(config, held_quote, moment)
            if quote_guard:
                guards["quote"] = quote_guard
                return self._decision(config, "hold", f"quote_guard:{quote_guard}", rt, score_long, score_short, gap, guards, held_side=held_side, held_symbol=self._symbol(config, held_side))
            opposite_score = score_short if held_side == "long" else score_long
            reversal = opposite_score >= config.min_score and opposite_score - (score_long if held_side == "long" else score_short) >= config.min_score_gap
            if reversal and config.exit_strategy != "risk_only":
                target = "short" if held_side == "long" else "long"
                if config.exit_strategy == "signal_reversal":
                    if rt.pending_side == target:
                        rt.pending_bars += 1
                    else:
                        rt.pending_side = target
                        rt.pending_bars = 1
                    guards["exit_confirmation"] = {"side": target, "bars": rt.pending_bars, "required": config.confirmation_bars}
                    if rt.pending_bars < config.confirmation_bars:
                        return self._decision(config, "hold", "exit_confirmation_pending", rt, score_long, score_short, gap, guards, held_side=held_side, held_symbol=self._symbol(config, held_side))
                rt.pending_side = None
                rt.pending_bars = 0
                return self._decision(config, "close", f"opposite_signal_switch_pending:{target}", rt, score_long, score_short, gap, guards, held_side=held_side, held_symbol=self._symbol(config, held_side), target_side=target, target_symbol=self._symbol(config, target))
            rt.pending_side = None
            rt.pending_bars = 0
            return self._decision(config, "hold", "holding_leg", rt, score_long, score_short, gap, guards, held_side=held_side, held_symbol=self._symbol(config, held_side))

        if self._must_force_flat(config, market_now) and config.no_overnight:
            return self._decision(config, "hold", "session_end_no_new_entry", rt, score_long, score_short, gap, guards)
        if market_now.time() < _parse_time(config.session_start, "09:35"):
            return self._decision(config, "hold", "before_session_start", rt, score_long, score_short, gap, guards)
        if market_now.time() >= _parse_time(config.stop_new_entries, "15:30"):
            return self._decision(config, "hold", "new_entries_stopped", rt, score_long, score_short, gap, guards)
        if rt.cooldown_until and moment < rt.cooldown_until:
            guards["cooldown_until"] = rt.cooldown_until.isoformat()
            return self._decision(config, "hold", "cooldown", rt, score_long, score_short, gap, guards)
        if rt.trades_today >= config.max_trades_per_day:
            return self._decision(config, "kill", "max_trades_per_day", rt, score_long, score_short, gap, guards)
        quote_guard = self._entry_quote_guard(config, long_quote, short_quote, moment)
        if quote_guard:
            guards["quote"] = quote_guard
            return self._decision(config, "hold", f"quote_guard:{quote_guard}", rt, score_long, score_short, gap, guards)
        if config.entry_strategy == MTF_ENTRY:
            action, reason, side = self._mtf_entry(config, rt, moment, mtf_sample or {}, guards)
            return self._decision(config, action, reason, rt, score_long, score_short, gap, guards,
                                  target_side=side, target_symbol=self._symbol(config, side) if side else None)
        if gap <= config.neutral_band:
            rt.pending_side = None
            rt.pending_bars = 0
            return self._decision(config, "hold", "neutral_band", rt, score_long, score_short, gap, guards)
        candidate_side: Optional[str] = None
        if score_long >= config.min_score and score_long - score_short >= config.min_score_gap:
            candidate_side = "long"
        elif score_short >= config.min_score and score_short - score_long >= config.min_score_gap:
            candidate_side = "short"
        if not candidate_side:
            rt.pending_side = None
            rt.pending_bars = 0
            return self._decision(config, "hold", "score_threshold_not_met", rt, score_long, score_short, gap, guards)
        required_bars = config.entry_confirmation_count
        if config.entry_strategy == "strong_lead" and gap < config.entry_gap_threshold:
            rt.pending_side = None
            rt.pending_bars = 0
            return self._decision(config, "hold", "strong_lead_gap_not_met", rt, score_long, score_short, gap, guards)
        if required_bars > 1:
            if rt.pending_side == candidate_side:
                rt.pending_bars += 1
            else:
                rt.pending_side = candidate_side
                rt.pending_bars = 1
            guards["confirmation"] = {
                "side": candidate_side,
                "bars": rt.pending_bars,
                "required": required_bars,
            }
            if rt.pending_bars < required_bars:
                return self._decision(config, "hold", "confirmation_pending", rt, score_long, score_short, gap, guards)
        rt.pending_side = None
        rt.pending_bars = 0
        if candidate_side == "long":
            return self._decision(config, "open_long", "long_score_leads", rt, score_long, score_short, gap, guards, target_side="long", target_symbol=config.long_symbol)
        return self._decision(config, "open_short", "short_score_leads", rt, score_long, score_short, gap, guards, target_side="short", target_symbol=config.short_symbol)

    @staticmethod
    def _mtf_entry(config, rt, now, sample, guards):
        # Count contiguous, distinct closed bars, not worker polls. Keep this state
        # separate from legacy confirmation/exit counts; a restart re-warms it.
        if mtf_proxy_for_pair(config.market, config.long_symbol, config.short_symbol) is None:
            return 'hold', 'mtf_unsupported', None
        side = sample.get('direction')
        end = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
        status = sample.get('status')
        if status != 'triggered' or side not in {'long', 'short'}:
            rt.mtf_last_bar, rt.mtf_side, rt.mtf_count = None, None, 0
            return 'hold', 'mtf_no_entry', None
        if (sample.get('rule') != MTF_ENTRY or sample.get('entry_end') != end.isoformat()
                or sample.get('symbol') != PairTradingController._symbol(config, side)):
            return 'hold', 'mtf_stale', None
        if rt.mtf_last_bar != end.isoformat() or side != rt.mtf_side:
            consecutive = rt.mtf_last_bar == (end - timedelta(minutes=5)).isoformat() and rt.mtf_side == side
            rt.mtf_count = rt.mtf_count + 1 if consecutive else 1
            rt.mtf_last_bar, rt.mtf_side = end.isoformat(), side
        guards['confirmation'] = {'side': side, 'bars': min(rt.mtf_count, config.confirmation_bars), 'required': config.confirmation_bars}
        if rt.mtf_count < config.confirmation_bars:
            return 'hold', 'mtf_confirmation', None
        return 'open_' + side, 'mtf_breakout', side

    def _roll_day(self, rt: _PairRuntime, now: datetime) -> None:
        day = now.date().isoformat()
        if rt.day_key != day:
            rt.day_key = day
            rt.trades_today = 0
            rt.realized_pnl_today = 0.0
            rt.cooldown_until = None
            rt.pending_side = None
            rt.pending_bars = 0

    @staticmethod
    def _score(value: Any) -> float:
        try:
            value = float(value)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(1.0, value)) if math.isfinite(value) else 0.0

    @staticmethod
    def _symbol(config: PairConfig, side: str) -> str:
        return config.long_symbol if side == "long" else config.short_symbol

    @staticmethod
    def _must_force_flat(config: PairConfig, now: datetime) -> bool:
        return config.no_overnight and now.time() >= _parse_time(config.force_flat, "15:55")

    @staticmethod
    def _risk_exit_reason(config: PairConfig, now: datetime, rt: _PairRuntime, current_price: Optional[float]) -> Optional[str]:
        parsed_price: Optional[float] = None
        try:
            candidate = float(current_price) if current_price is not None else 0.0
            if candidate > 0 and math.isfinite(candidate):
                parsed_price = candidate
        except (TypeError, ValueError):
            parsed_price = None
        if rt.entry_price and parsed_price:
            pnl_pct = (parsed_price / float(rt.entry_price) - 1.0) * 100.0
            if config.hard_stop_pct > 0 and pnl_pct <= -config.hard_stop_pct:
                return "hard_stop"
            if config.take_profit_pct > 0 and pnl_pct >= config.take_profit_pct:
                return "take_profit"
        if config.time_stop_minutes > 0 and rt.opened_at and now - rt.opened_at >= timedelta(minutes=config.time_stop_minutes):
            return "time_stop"
        return None

    @staticmethod
    def _quote_guard(config: PairConfig, quote: Optional[dict[str, Any]], now: datetime) -> Optional[str]:
        if _quote_price(quote) is None:
            return "missing_price"
        age = _quote_age_seconds(quote, now)
        if age is not None and age > config.max_quote_age_seconds:
            return "stale"
        spread = _quote_spread_bps(quote)
        if spread is not None and spread > config.max_spread_bps:
            return "wide_spread"
        return None

    @classmethod
    def _entry_quote_guard(cls, config: PairConfig, long_quote: Optional[dict[str, Any]], short_quote: Optional[dict[str, Any]], now: datetime) -> Optional[str]:
        left = cls._quote_guard(config, long_quote, now)
        if left:
            return f"long_{left}"
        right = cls._quote_guard(config, short_quote, now)
        if right:
            return f"short_{right}"
        return None

    @staticmethod
    def _decision(config: PairConfig, action: str, reason: str, rt: _PairRuntime, score_long: float, score_short: float, gap: float, guards: dict[str, Any], held_side: Optional[str] = None, held_symbol: Optional[str] = None, target_side: Optional[str] = None, target_symbol: Optional[str] = None) -> PairDecision:
        return PairDecision(
            pair_id=config.pair_id,
            action=action,
            reason=reason,
            state=rt.state.value,
            target_symbol=target_symbol,
            target_side=target_side,
            held_symbol=held_symbol,
            score_long=score_long,
            score_short=score_short,
            score_gap=gap,
            guards=guards,
        )
