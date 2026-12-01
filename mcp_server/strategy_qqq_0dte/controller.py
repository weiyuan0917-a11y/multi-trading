"""汇总闸门、关键位、信号，生成开平仓意图与日志。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Sequence

try:
    from mcp_server.backtest_engine import Bar
except ImportError:
    from backtest_engine import Bar

from .config import Qqq0dteConfig
from .confirmation import breakout_confirmed, reversal_after_zone_touch
from .contract_select import select_strike
from .exit_rules import (
    DOUBLE_STRANGLE_LEG_KEYS,
    evaluate_exit,
    evaluate_double_strangle_exit,
    evaluate_gamma_exit,
    evaluate_gamma_pro_exit,
    evaluate_orb_retest_exit,
    evaluate_morning_directional_exit,
    evaluate_strangle_exit,
)
from .levels import (
    build_key_levels,
    collect_level_prices,
    prior_trading_date_with_data,
)
from .pricer import synthetic_option_price_at_bar
from .regime import opening_regime
from .session_us import (
    is_at_or_after_et_hhmm,
    is_no_trade_opening_window,
    is_past_new_trade_cutoff,
    is_within_et_hhmm_interval,
    is_within_rth,
    minutes_since_rth_open,
    new_trades_cutoff_datetime,
    ny_date,
    rth_bounds,
    to_ny,
)
from .state import DecisionLogEntry, OpenPosition, TradeIntent, TradeIntentKind
from .volume_signal import volume_spike_at
from .zones import build_zones_from_levels, find_active_zone


_SINGLE_STRATEGY_VARIANTS = {
    "reaction_zone",
    "reaction_zone_pro",
    "morning_strangle",
    "morning_strangle_pro",
    "morning_double_strangle",
    "morning_directional",
    "gamma_scalping",
    "gamma_pro",
    "opening_orb_retest_pro",
    "oa_orb_60m_0dte",
}

_DEFAULT_MULTI_STRATEGY_VARIANTS = ("morning_strangle_pro", "reaction_zone_pro", "gamma_pro")

_SHADOW_POSITIVE_CHECK_KEYS = {
    "confirmed", "valid", "aligned", "breakout_confirmed", "leader_confirmed",
    "volume_confirmed", "pullback_confirmed", "vwap_direction_ok", "market_regime_ok",
    "volume_ok", "vwap_ok", "signal_confirmed", "ok",
}
_SHADOW_NEGATIVE_CHECK_KEYS = {
    "blocked", "overheat", "chase", "reversal", "invalidation", "false_breakout",
}


@dataclass
class BarProcessResult:
    intents: list[TradeIntent] = field(default_factory=list)
    close_position: bool = False
    close_reason: str = ""
    entry_snapshot: dict[str, Any] | None = None
    exit_snapshot: dict[str, Any] | None = None
    logs: list[DecisionLogEntry] = field(default_factory=list)


def _option_flow_candidate_direction(result: BarProcessResult) -> str:
    snapshot = result.entry_snapshot if isinstance(result.entry_snapshot, dict) else {}
    for key in ("strangle_pro_direction", "direction", "side", "signal"):
        value = str(snapshot.get(key) or "").strip().lower()
        if value in {"bullish", "call", "long_call"} or "bullish" in value or value.endswith("_call"):
            return "bullish"
        if value in {"bearish", "put", "long_put"} or "bearish" in value or value.endswith("_put"):
            return "bearish"
    rights = {str(getattr(intent, "right", "") or "").strip().lower() for intent in result.intents}
    if rights and rights <= {"c", "call"}:
        return "bullish"
    if rights and rights <= {"p", "put"}:
        return "bearish"
    return "neutral"


def _option_flow_score_adjustment(
    result: BarProcessResult,
    cfg: Qqq0dteConfig | None,
) -> tuple[float, dict[str, Any]]:
    context = getattr(cfg, "option_flow_rt_context", {}) if cfg is not None else {}
    public_context = {k: v for k, v in context.items() if k != "db_path"} if isinstance(context, dict) else {}
    candidate_direction = _option_flow_candidate_direction(result)
    detail: dict[str, Any] = {
        "candidate_direction": candidate_direction,
        "available": bool(public_context.get("available")),
        "reason": str(public_context.get("reason") or "not_collected"),
        "metrics": public_context,
        "components": {},
    }
    if not bool(getattr(cfg, "option_flow_shadow_enabled", True)) or not detail["available"]:
        return 0.0, detail

    try:
        direction_score = max(-1.0, min(1.0, float(public_context.get("direction_score") or 0.0)))
    except Exception:
        direction_score = 0.0
    try:
        top_share = max(0.0, min(1.0, float(public_context.get("top_strike_share") or 0.0)))
    except Exception:
        top_share = 0.0
    top_right = str(public_context.get("top_strike_right") or "").strip().lower()
    components: dict[str, float] = {}
    if candidate_direction in {"bullish", "bearish"}:
        sign = 1.0 if candidate_direction == "bullish" else -1.0
        desired_right = "call" if sign > 0 else "put"
        components["direction_alignment"] = sign * direction_score * 0.08
        velocity_key = "call_velocity_ratio" if sign > 0 else "put_velocity_ratio"
        try:
            velocity_ratio = float(public_context.get(velocity_key))
        except Exception:
            velocity_ratio = 1.0
        components["side_velocity"] = max(-0.03, min(0.03, (velocity_ratio - 1.0) * 0.025))
        if top_right:
            components["strike_concentration"] = top_share * (0.04 if top_right == desired_right else -0.03)
    else:
        try:
            balance = max(0.0, min(1.0, float(public_context.get("two_sided_balance") or 0.0)))
        except Exception:
            balance = 0.0
        try:
            velocity_ratio = float(public_context.get("volume_velocity_ratio"))
        except Exception:
            velocity_ratio = 1.0
        components["two_sided_balance"] = (balance - 0.5) * 0.04
        components["total_velocity"] = max(-0.02, min(0.02, (velocity_ratio - 1.0) * 0.02))

    # Chain-level IV/OI context is intentionally a small soft adjustment. It
    # improves candidate ranking without turning sparse chain metadata into a
    # hard trade veto.
    chain = public_context.get("chain_metrics") if isinstance(public_context.get("chain_metrics"), dict) else {}
    try:
        skew = max(-2.0, min(2.0, float(chain.get("put_call_iv_skew") or 0.0)))
    except Exception:
        skew = 0.0
    try:
        oi_ratio = max(0.0, min(10.0, float(chain.get("put_call_open_interest_ratio") or 1.0)))
    except Exception:
        oi_ratio = 1.0
    if candidate_direction == "bullish":
        components["chain_iv_skew"] = max(-0.025, min(0.025, -skew * 0.02))
        components["chain_oi_balance"] = max(-0.015, min(0.015, (1.0 - oi_ratio) * 0.01))
    elif candidate_direction == "bearish":
        components["chain_iv_skew"] = max(-0.025, min(0.025, skew * 0.02))
        components["chain_oi_balance"] = max(-0.015, min(0.015, (oi_ratio - 1.0) * 0.01))
    else:
        components["chain_balance"] = max(-0.015, min(0.015, -abs(oi_ratio - 1.0) * 0.01))

    max_adjustment = max(0.0, min(0.25, float(getattr(cfg, "option_flow_score_max_adjustment", 0.12) or 0.12)))
    adjustment = max(-max_adjustment, min(max_adjustment, sum(components.values())))
    detail["components"] = {key: round(value, 4) for key, value in components.items()}
    return round(adjustment, 4), detail


def _attach_option_flow_shadow(result: BarProcessResult, cfg: Qqq0dteConfig | None) -> None:
    if result.entry_snapshot is None or not bool(getattr(cfg, "option_flow_shadow_enabled", True)):
        return
    context = getattr(cfg, "option_flow_rt_context", {}) if cfg is not None else {}
    if isinstance(context, dict) and context:
        result.entry_snapshot.setdefault("option_flow_shadow", {k: v for k, v in context.items() if k != "db_path"})


def _option_flow_signal_filter_shadow(
    result: BarProcessResult,
    variant: str,
    cfg: Qqq0dteConfig | None,
) -> dict[str, Any] | None:
    """Evaluate the flow gate and report whether an entry should be blocked."""
    if (
        cfg is None
        or result.close_position
        or not (result.intents or result.entry_snapshot)
        or not bool(getattr(cfg, "option_flow_shadow_enabled", True))
        or not bool(getattr(cfg, "option_flow_signal_filter_shadow_enabled", True))
    ):
        return None

    _, flow_detail = _option_flow_score_adjustment(result, cfg)
    candidate_direction = str(flow_detail.get("candidate_direction") or "neutral")
    available = bool(flow_detail.get("available"))
    metrics = flow_detail.get("metrics") if isinstance(flow_detail.get("metrics"), dict) else {}

    def number(key: str) -> float | None:
        try:
            value = metrics.get(key)
            return None if value is None else float(value)
        except Exception:
            return None

    min_evidence = max(1, min(3, int(getattr(cfg, "option_flow_signal_filter_min_evidence", 2) or 2)))
    direction_threshold = max(
        0.0,
        min(1.0, float(getattr(cfg, "option_flow_signal_filter_direction_threshold", 0.35) or 0.35)),
    )
    neutral_direction_threshold = max(
        direction_threshold,
        min(1.0, float(getattr(cfg, "option_flow_signal_filter_neutral_direction_threshold", 0.55) or 0.55)),
    )
    velocity_threshold = max(
        1.0,
        float(getattr(cfg, "option_flow_signal_filter_velocity_ratio", 1.25) or 1.25),
    )
    top_share_threshold = max(
        0.0,
        min(1.0, float(getattr(cfg, "option_flow_signal_filter_top_strike_share", 0.20) or 0.20)),
    )
    neutral_balance = max(
        0.0,
        min(0.5, float(getattr(cfg, "option_flow_signal_filter_neutral_balance", 0.35) or 0.35)),
    )
    greeks_enabled = bool(getattr(cfg, "option_flow_signal_filter_greeks_enabled", False))
    greeks_min_contracts = max(1, int(getattr(cfg, "option_flow_signal_filter_greeks_min_contracts", 4) or 4))
    delta_threshold = max(0.0, min(1.0, float(getattr(cfg, "option_flow_signal_filter_delta_threshold", 0.25) or 0.25)))
    gamma_threshold = max(0.0, min(1.0, float(getattr(cfg, "option_flow_signal_filter_gamma_threshold", 0.25) or 0.25)))
    greeks_ready = greeks_enabled and int(number("greeks_contracts") or 0) >= greeks_min_contracts
    thresholds = {
        "min_evidence": min_evidence,
        "direction": round(direction_threshold, 4),
        "neutral_direction": round(neutral_direction_threshold, 4),
        "velocity_ratio": round(velocity_threshold, 4),
        "top_strike_share": round(top_share_threshold, 4),
        "neutral_balance": round(neutral_balance, 4),
        "greeks_enabled": greeks_enabled,
        "greeks_min_contracts": greeks_min_contracts,
        "delta": round(delta_threshold, 4),
        "gamma": round(gamma_threshold, 4),
    }
    shadow: dict[str, Any] = {
        "mode": "active" if bool(getattr(cfg, "option_flow_signal_filter_enabled", False)) else "shadow",
        "active_enabled": bool(getattr(cfg, "option_flow_signal_filter_enabled", False)),
        "strategy_variant": variant,
        "candidate_direction": candidate_direction,
        "available": available,
        "source_reason": str(flow_detail.get("reason") or "not_collected"),
        "verdict": "unavailable" if not available else "neutral",
        "would_block": False,
        "applied": False,
        "fail_open": True,
        "greeks_available": greeks_ready,
        "support_evidence": [],
        "conflict_evidence": [],
        "thresholds": thresholds,
    }
    if not available:
        if result.entry_snapshot is None:
            result.entry_snapshot = {}
        result.entry_snapshot["option_flow_signal_filter_shadow"] = shadow
        return shadow

    direction_score = max(-1.0, min(1.0, number("direction_score") or 0.0))
    top_share = max(0.0, min(1.0, number("top_strike_share") or 0.0))
    top_right = str(metrics.get("top_strike_right") or "").strip().lower()
    support: list[str] = []
    conflict: list[str] = []

    if candidate_direction in {"bullish", "bearish"}:
        sign = 1.0 if candidate_direction == "bullish" else -1.0
        desired_right = "call" if sign > 0 else "put"
        opposite_right = "put" if sign > 0 else "call"
        alignment = sign * direction_score
        desired_velocity = number(f"{desired_right}_velocity_ratio")
        opposite_velocity = number(f"{opposite_right}_velocity_ratio")
        if alignment >= direction_threshold:
            support.append("premium_flow_direction")
        elif alignment <= -direction_threshold:
            conflict.append("premium_flow_direction")
        if desired_velocity is not None and desired_velocity >= velocity_threshold and (
            opposite_velocity is None or desired_velocity >= opposite_velocity
        ):
            support.append("candidate_side_velocity")
        if opposite_velocity is not None and opposite_velocity >= velocity_threshold and (
            desired_velocity is None or opposite_velocity > desired_velocity
        ):
            conflict.append("opposite_side_velocity")
        if top_right and top_share >= top_share_threshold:
            if top_right == desired_right:
                support.append("top_strike_direction")
            elif top_right == opposite_right:
                conflict.append("top_strike_direction")
        if greeks_ready:
            delta_flow_score = max(-1.0, min(1.0, number("delta_flow_score") or 0.0))
            gamma_flow_score = max(-1.0, min(1.0, number("gamma_flow_score") or 0.0))
            if sign * delta_flow_score >= delta_threshold:
                support.append("greeks_delta_flow")
            elif sign * delta_flow_score <= -delta_threshold:
                conflict.append("greeks_delta_flow")
            if sign * gamma_flow_score >= gamma_threshold:
                support.append("greeks_gamma_flow")
            elif sign * gamma_flow_score <= -gamma_threshold:
                conflict.append("greeks_gamma_flow")
    else:
        balance = max(0.0, min(1.0, number("two_sided_balance") or 0.0))
        total_velocity = number("volume_velocity_ratio")
        if abs(direction_score) >= neutral_direction_threshold:
            conflict.append("one_sided_premium_flow")
        if balance <= neutral_balance:
            conflict.append("low_two_sided_balance")
        if balance >= 1.0 - neutral_balance:
            support.append("two_sided_balance")
        if total_velocity is not None and total_velocity >= velocity_threshold:
            support.append("total_volume_velocity")

    if len(conflict) >= min_evidence and len(conflict) > len(support):
        verdict = "conflict"
    elif len(support) >= min_evidence and len(support) > len(conflict):
        verdict = "support"
    else:
        verdict = "neutral"
    shadow.update(
        {
            "verdict": verdict,
            "would_block": verdict == "conflict",
            "applied": bool(
                getattr(cfg, "option_flow_signal_filter_enabled", False)
                and verdict == "conflict"
            ),
            "support_evidence": support,
            "conflict_evidence": conflict,
            "observed": {
                "direction_score": round(direction_score, 4),
                "call_velocity_ratio": number("call_velocity_ratio"),
                "put_velocity_ratio": number("put_velocity_ratio"),
                "volume_velocity_ratio": number("volume_velocity_ratio"),
                "two_sided_balance": number("two_sided_balance"),
                "top_strike_right": top_right or None,
                "top_strike_share": round(top_share, 4),
                "greeks_contracts": number("greeks_contracts"),
                "greeks_coverage_pct": number("greeks_coverage_pct"),
                "delta_flow_score": number("delta_flow_score"),
                "gamma_flow_score": number("gamma_flow_score"),
                "gamma_exposure_score": number("gamma_exposure_score"),
            },
        }
    )
    if result.entry_snapshot is None:
        result.entry_snapshot = {}
    result.entry_snapshot["option_flow_signal_filter_shadow"] = shadow
    return shadow


def _option_flow_signal_filter_blocks(shadow: dict[str, Any] | None) -> bool:
    """Return true only when the active flow gate vetoed this entry signal."""
    return bool(
        isinstance(shadow, dict)
        and shadow.get("mode") == "active"
        and shadow.get("would_block")
        and shadow.get("applied")
    )


def _append_option_flow_signal_filter_log(
    result: BarProcessResult,
    shadow: dict[str, Any] | None,
    *,
    bar_index: int,
    bar: Bar,
    cfg: Qqq0dteConfig,
) -> None:
    if shadow is None:
        return
    result.logs.append(
        DecisionLogEntry(
            bar_index=bar_index,
            as_of=to_ny(bar.date, cfg.assume_bars_timezone).isoformat(),
            message="option_flow_signal_filter_shadow",
            extra=shadow,
        )
    )


def _multi_strategy_shadow_score(
    result: BarProcessResult,
    variant: str,
    order_index: int,
    cfg: Qqq0dteConfig | None = None,
) -> dict[str, Any]:
    """Build comparable candidate diagnostics without affecting live selection."""
    positive: list[str] = []
    negative: list[str] = []

    def walk(value: Any, path: str = "", depth: int = 0) -> None:
        if depth > 5:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                key_name = str(key or "").strip().lower()
                child_path = f"{path}.{key_name}" if path else key_name
                if key_name in _SHADOW_POSITIVE_CHECK_KEYS and bool(child):
                    positive.append(child_path)
                elif key_name in _SHADOW_NEGATIVE_CHECK_KEYS and bool(child):
                    negative.append(child_path)
                walk(child, child_path, depth + 1)
        elif isinstance(value, (list, tuple)):
            for idx, child in enumerate(value[:12]):
                walk(child, f"{path}[{idx}]", depth + 1)

    walk(result.entry_snapshot or {})
    walk(result.exit_snapshot or {})
    has_signal = bool(result.intents or result.entry_snapshot)
    raw_score = 0.5 + (0.08 * len(set(positive))) - (0.10 * len(set(negative)))
    if not has_signal:
        raw_score -= 0.25
    base_score = max(0.0, min(1.0, raw_score))
    flow_adjustment, flow_detail = _option_flow_score_adjustment(result, cfg)
    shadow_score = max(0.0, min(1.0, base_score + flow_adjustment))
    priority_enabled = bool(getattr(cfg, "option_flow_priority_enabled", False))
    return {
        "variant": variant,
        "order_index": order_index,
        "has_signal": has_signal,
        "signal_type": "entry" if has_signal else "none",
        "score": round(shadow_score if priority_enabled else base_score, 4),
        "base_score": round(base_score, 4),
        "option_flow_shadow_score": round(shadow_score, 4),
        "option_flow_shadow_adjustment": flow_adjustment,
        "option_flow_priority_enabled": priority_enabled,
        "option_flow": flow_detail,
        "positive_checks": sorted(set(positive)),
        "negative_checks": sorted(set(negative)),
    }


def _bars_by_ny_date(bars: Sequence[Bar], tz_name: str) -> dict[date, list[Bar]]:
    m: dict[date, list[Bar]] = defaultdict(list)
    for b in bars:
        m[ny_date(b.date, tz_name)].append(b)
    for d in m:
        m[d].sort(key=lambda x: x.date)
    return dict(m)


def _underlying_px_strangle(bar: Bar, field: str) -> float:
    f = (field or "low").strip().lower()
    if f == "open":
        return float(bar.open)
    if f == "high":
        return float(bar.high)
    if f == "close":
        return float(bar.close)
    return float(bar.low)


def _strangle_original_cost(pos: OpenPosition) -> float:
    c = float(getattr(pos, "strangle_original_entry_px", 0.0) or 0.0)
    if c > 0:
        return c
    return float(getattr(pos, "entry_px", 0.0) or 0.0)


def _strangle_combo_r(pos: OpenPosition, call_mark: float, put_mark: float) -> float:
    c = _strangle_original_cost(pos)
    realized = max(0.0, float(getattr(pos, "strangle_realized_exit_px", 0.0) or 0.0))
    call_active = bool(getattr(pos, "strangle_call_active", True))
    put_active = bool(getattr(pos, "strangle_put_active", True))
    v = realized
    if call_active:
        v += max(0.0, float(call_mark))
    if put_active:
        v += max(0.0, float(put_mark))
    return (v - c) / max(c, 1e-12)


def _apply_strangle_leg_closed_to_pos(pos: OpenPosition, which: str, exit_px: float) -> None:
    if which == "call":
        pos.strangle_realized_exit_px += max(0.0, float(exit_px))
        pos.strangle_call_active = False
        pos.call_entry_px = 0.0
        pos.call_strike = 0.0
    elif which == "put":
        pos.strangle_realized_exit_px += max(0.0, float(exit_px))
        pos.strangle_put_active = False
        pos.put_entry_px = 0.0
        pos.put_strike = 0.0
    ac = float(pos.call_entry_px) if pos.strangle_call_active else 0.0
    ap = float(pos.put_entry_px) if pos.strangle_put_active else 0.0
    pos.entry_px = float(ac + ap)


def _double_strangle_active_legs(pos: OpenPosition) -> dict[str, dict[str, Any]]:
    legs = getattr(pos, "double_strangle_legs", None)
    if not isinstance(legs, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key in DOUBLE_STRANGLE_LEG_KEYS:
        leg = legs.get(key)
        if isinstance(leg, dict) and bool(leg.get("active", True)):
            out[key] = leg
    return out


def _double_strangle_original_cost(pos: OpenPosition) -> float:
    c = float(getattr(pos, "strangle_original_entry_px", 0.0) or 0.0)
    if c > 0:
        return c
    legs = getattr(pos, "double_strangle_legs", None)
    if isinstance(legs, dict):
        return sum(float(x.get("entry_px") or 0.0) for x in legs.values() if isinstance(x, dict))
    return float(getattr(pos, "entry_px", 0.0) or 0.0)


def _double_strangle_combo_r(pos: OpenPosition, leg_marks: dict[str, float]) -> float:
    c = _double_strangle_original_cost(pos)
    realized = max(0.0, float(getattr(pos, "strangle_realized_exit_px", 0.0) or 0.0))
    v = realized
    for key in _double_strangle_active_legs(pos):
        v += max(0.0, float(leg_marks.get(key) or 0.0))
    return (v - c) / max(c, 1e-12)


def _apply_double_strangle_leg_closed_to_pos(pos: OpenPosition, leg_key: str, exit_px: float) -> None:
    legs = getattr(pos, "double_strangle_legs", None)
    if not isinstance(legs, dict):
        return
    leg = legs.get(leg_key)
    if not isinstance(leg, dict):
        return
    pos.strangle_realized_exit_px += max(0.0, float(exit_px))
    leg["active"] = False
    leg["entry_px"] = 0.0
    remaining = _double_strangle_active_legs(pos)
    pos.entry_px = float(sum(float(x.get("entry_px") or 0.0) for x in remaining.values()))
    pos.call_entry_px = float(
        sum(float(x.get("entry_px") or 0.0) for x in remaining.values() if str(x.get("right") or "") == "call")
    )
    pos.put_entry_px = float(
        sum(float(x.get("entry_px") or 0.0) for x in remaining.values() if str(x.get("right") or "") == "put")
    )


def _first_rth_open_of_day(today_bars: Sequence[Bar], session_date: date, cfg: Qqq0dteConfig, tz_name: str) -> float | None:
    open_t, _ = rth_bounds(cfg, session_date)
    for b in today_bars:
        if to_ny(b.date, tz_name) >= open_t:
            return float(b.open)
    return None


def _single_leg_marks_tp_sl(
    mark_syn_raw: float,
    slip: float,
    live_bid: float | None,
    live_last: float | None,
    *,
    synthetic_baseline: str = "mid",
) -> tuple[float, float, bool]:
    """
    K 线内单腿：止盈用 bid 优先；止损仅使用 last（last 缺失则本轮跳过止损）。
    无注入时：synthetic_baseline=\"mid\" 用合成 mid（反应区历史口径）；否则用 synthetic*(1-slip)（gamma / 方向等历史口径）。
    """
    raw = float(mark_syn_raw)
    disc = max(0.0, raw * (1.0 - float(slip)))
    base_syn = raw if str(synthetic_baseline) == "mid" else disc
    b_ok = live_bid is not None and float(live_bid) > 0
    l_ok = live_last is not None and float(live_last) > 0
    if not b_ok and not l_ok:
        return base_syn, 0.0, False
    bid_v = float(live_bid) if b_ok else None
    last_v = float(live_last) if l_ok else None
    tp_src = bid_v if bid_v is not None else last_v
    sl_src = last_v if last_v is not None else 0.0
    if tp_src is None:
        return base_syn, 0.0, False
    return max(0.0, float(tp_src)), max(0.0, float(sl_src)), True


def _today_vwap(today_bars: Sequence[Bar]) -> float | None:
    pv = 0.0
    vv = 0.0
    for b in today_bars:
        vol = max(0.0, float(getattr(b, "volume", 0.0) or 0.0))
        if vol <= 0:
            continue
        tp = (float(b.high) + float(b.low) + float(b.close)) / 3.0
        pv += tp * vol
        vv += vol
    if vv <= 0:
        return None
    return pv / max(vv, 1e-12)


def _pro_strategy_invalidation(
    pos: OpenPosition,
    today_sofar: Sequence[Bar],
    cfg: Qqq0dteConfig,
) -> tuple[bool, str, str]:
    if not bool(getattr(cfg, "pro_strategy_invalidation_enabled", True)):
        return False, "", "none"
    variant = str(getattr(pos, "entry_strategy_variant", "") or getattr(cfg, "strategy_variant", "")).strip().lower()
    if variant not in {"reaction_zone_pro", "morning_strangle_pro", "gamma_pro", "opening_orb_retest_pro", "oa_orb_60m_0dte"}:
        return False, "", "none"
    entry_underlying = float(getattr(pos, "entry_underlying_px", 0.0) or 0.0)
    confirm_bars = max(1, int(getattr(cfg, "pro_strategy_invalidation_confirm_bars", 2) or 1))
    if entry_underlying <= 0 or len(today_sofar) < confirm_bars:
        return False, "", "none"
    vwap = _today_vwap(today_sofar)
    if vwap is None or float(vwap) <= 0:
        return False, "", "none"
    tolerance = max(0.0, float(getattr(cfg, "pro_strategy_invalidation_vwap_tolerance_pct", 0.0005) or 0.0))
    closes = [float(bar.close) for bar in today_sofar[-confirm_bars:]]

    direction = ""
    leg = "none"
    if pos.side == "long_call":
        direction = "bullish"
    elif pos.side == "long_put":
        direction = "bearish"
    elif pos.side == "strangle":
        call_steps = int(getattr(pos, "call_strikes_otm", 0) or 0)
        put_steps = int(getattr(pos, "put_strikes_otm", 0) or 0)
        if call_steps < put_steps and bool(getattr(pos, "strangle_call_active", True)):
            direction, leg = "bullish", "call"
        elif put_steps < call_steps and bool(getattr(pos, "strangle_put_active", True)):
            direction, leg = "bearish", "put"
    if not direction:
        return False, "", "none"

    if direction == "bullish":
        invalid = all(px <= float(vwap) * (1.0 - tolerance) and px <= entry_underlying * (1.0 - tolerance) for px in closes)
    else:
        invalid = all(px >= float(vwap) * (1.0 + tolerance) and px >= entry_underlying * (1.0 + tolerance) for px in closes)
    if not invalid:
        return False, "", "none"
    detail = (
        f"pro_thesis_invalidated:direction={direction},confirm_bars={confirm_bars},"
        f"entry_underlying={entry_underlying:.4f},vwap={float(vwap):.4f},last={closes[-1]:.4f}"
    )
    return True, detail, leg


def _reaction_zone_pro_dynamic_bias(
    *,
    opening_bias_calls: bool,
    opening_bias_puts: bool,
    spot: float,
    open_px: float,
    prev_close: float | None,
    today_sofar: Sequence[Bar],
    minutes_from_open: float | None,
    volume_ratio: float | None,
    cfg: Qqq0dteConfig,
) -> tuple[bool, bool, dict[str, Any]]:
    enabled = bool(getattr(cfg, "reaction_zone_pro_dynamic_bias_enabled", True))
    min_minutes = max(0, int(getattr(cfg, "reaction_zone_pro_dynamic_bias_min_minutes", 8) or 0))
    break_pct = max(0.0, float(getattr(cfg, "reaction_zone_pro_dynamic_bias_break_pct", 0.001) or 0.0))
    volume_min = max(0.0, float(getattr(cfg, "reaction_zone_pro_dynamic_bias_volume_ratio_min", 1.2) or 0.0))
    vwap_confirm = bool(getattr(cfg, "reaction_zone_pro_dynamic_bias_vwap_confirm", True))
    vwap = _today_vwap(today_sofar)
    detail: dict[str, Any] = {
        "enabled": enabled,
        "opening_bias_calls": bool(opening_bias_calls),
        "opening_bias_puts": bool(opening_bias_puts),
        "bias_calls": bool(opening_bias_calls),
        "bias_puts": bool(opening_bias_puts),
        "spot": float(spot),
        "open_px": float(open_px),
        "prev_close": float(prev_close) if prev_close is not None else None,
        "vwap": float(vwap) if vwap is not None else None,
        "minutes_from_open": minutes_from_open,
        "min_minutes": min_minutes,
        "break_pct": break_pct,
        "volume_ratio": volume_ratio,
        "volume_ratio_min": volume_min,
        "vwap_confirm": vwap_confirm,
        "direction": "opening_bias",
        "changed": False,
    }
    if not enabled:
        detail["reason"] = "disabled"
        return bool(opening_bias_calls), bool(opening_bias_puts), detail
    if minutes_from_open is None or float(minutes_from_open) < float(min_minutes):
        detail["reason"] = "too_early"
        return bool(opening_bias_calls), bool(opening_bias_puts), detail
    if open_px <= 0:
        detail["reason"] = "missing_open"
        return bool(opening_bias_calls), bool(opening_bias_puts), detail
    if prev_close is None or float(prev_close) <= 0:
        detail["reason"] = "missing_prev_close"
        return bool(opening_bias_calls), bool(opening_bias_puts), detail
    if volume_min > 0 and (volume_ratio is None or float(volume_ratio) < volume_min):
        detail["reason"] = "volume_not_confirmed"
        return bool(opening_bias_calls), bool(opening_bias_puts), detail

    prev = float(prev_close)
    spot_v = float(spot)
    open_v = float(open_px)
    bearish_open = spot_v <= open_v * (1.0 - break_pct)
    bullish_open = spot_v >= open_v * (1.0 + break_pct)
    bearish_prev = spot_v <= prev * (1.0 - break_pct)
    bullish_prev = spot_v >= prev * (1.0 + break_pct)
    bearish_vwap = (not vwap_confirm) or (vwap is not None and float(vwap) > 0 and spot_v < float(vwap))
    bullish_vwap = (not vwap_confirm) or (vwap is not None and float(vwap) > 0 and spot_v > float(vwap))
    detail.update(
        {
            "bearish_open_break": bearish_open,
            "bearish_prev_break": bearish_prev,
            "bearish_vwap_confirm": bearish_vwap,
            "bullish_open_break": bullish_open,
            "bullish_prev_break": bullish_prev,
            "bullish_vwap_confirm": bullish_vwap,
        }
    )

    if bearish_open and bearish_prev and bearish_vwap:
        detail["bias_calls"] = False
        detail["bias_puts"] = True
        detail["direction"] = "bearish_flip"
        detail["reason"] = "bearish_break_open_prev_vwap"
    elif bullish_open and bullish_prev and bullish_vwap:
        detail["bias_calls"] = True
        detail["bias_puts"] = False
        detail["direction"] = "bullish_flip"
        detail["reason"] = "bullish_break_open_prev_vwap"
    else:
        detail["reason"] = "no_flip"

    detail["changed"] = (
        bool(detail["bias_calls"]) != bool(opening_bias_calls)
        or bool(detail["bias_puts"]) != bool(opening_bias_puts)
    )
    return bool(detail["bias_calls"]), bool(detail["bias_puts"]), detail


def _reaction_zone_pro_neutralize_repaired_opening_bias(
    *,
    bias_calls: bool,
    bias_puts: bool,
    opening_bias_calls: bool,
    opening_bias_puts: bool,
    spot: float,
    open_px: float,
    prev_close: float | None,
    today_sofar: Sequence[Bar],
    cfg: Qqq0dteConfig,
) -> tuple[bool, bool, dict[str, Any]]:
    enabled = bool(getattr(cfg, "reaction_zone_pro_neutralize_repaired_opening_bias", True))
    vwap = _today_vwap(today_sofar)
    tol = max(0.0, float(getattr(cfg, "reaction_zone_pro_vwap_direction_tolerance_pct", 0.0005) or 0.0))
    detail: dict[str, Any] = {
        "enabled": enabled,
        "bias_calls_before": bool(bias_calls),
        "bias_puts_before": bool(bias_puts),
        "opening_bias_calls": bool(opening_bias_calls),
        "opening_bias_puts": bool(opening_bias_puts),
        "spot": float(spot),
        "open_px": float(open_px),
        "prev_close": float(prev_close) if prev_close is not None else None,
        "vwap": float(vwap) if vwap is not None else None,
        "tolerance_pct": tol,
        "changed": False,
    }
    if not enabled:
        detail["reason"] = "disabled"
        return bool(bias_calls), bool(bias_puts), detail
    if open_px <= 0:
        detail["reason"] = "missing_open"
        return bool(bias_calls), bool(bias_puts), detail
    if vwap is None or float(vwap) <= 0:
        detail["reason"] = "missing_vwap"
        return bool(bias_calls), bool(bias_puts), detail

    spot_v = float(spot)
    open_v = float(open_px)
    vwap_v = float(vwap)
    bearish_repaired = (
        bool(opening_bias_puts)
        and not bool(opening_bias_calls)
        and spot_v >= open_v * (1.0 + tol)
        and spot_v >= vwap_v * (1.0 + tol)
    )
    bullish_repaired = (
        bool(opening_bias_calls)
        and not bool(opening_bias_puts)
        and spot_v <= open_v * (1.0 - tol)
        and spot_v <= vwap_v * (1.0 - tol)
    )
    detail.update(
        {
            "bearish_opening_bias_repaired": bearish_repaired,
            "bullish_opening_bias_repaired": bullish_repaired,
        }
    )

    if bearish_repaired:
        detail["bias_calls_after"] = bool(bias_calls)
        detail["bias_puts_after"] = False
        detail["changed"] = bool(bias_puts)
        detail["reason"] = "bearish_opening_bias_repaired_above_open_vwap"
        return bool(bias_calls), False, detail
    if bullish_repaired:
        detail["bias_calls_after"] = False
        detail["bias_puts_after"] = bool(bias_puts)
        detail["changed"] = bool(bias_calls)
        detail["reason"] = "bullish_opening_bias_repaired_below_open_vwap"
        return False, bool(bias_puts), detail

    detail["bias_calls_after"] = bool(bias_calls)
    detail["bias_puts_after"] = bool(bias_puts)
    detail["reason"] = "not_repaired"
    return bool(bias_calls), bool(bias_puts), detail


def _rth_bars_until(
    today_bars: Sequence[Bar],
    *,
    current_ny: datetime,
    session_date: date,
    cfg: Qqq0dteConfig,
    tz_name: str,
) -> list[Bar]:
    open_t, close_t = rth_bounds(cfg, session_date)
    out: list[Bar] = []
    for b in today_bars:
        bn = to_ny(b.date, tz_name)
        if open_t <= bn <= current_ny and bn < close_t:
            out.append(b)
    return out


def _opening_range_bars(
    rth_bars: Sequence[Bar],
    *,
    session_date: date,
    cfg: Qqq0dteConfig,
    minutes: int,
    tz_name: str,
) -> list[Bar]:
    open_t, _ = rth_bounds(cfg, session_date)
    end_t = open_t + timedelta(minutes=max(1, int(minutes)))
    return [b for b in rth_bars if open_t <= to_ny(b.date, tz_name) < end_t]


def _volume_ratio_to_recent(rth_bars: Sequence[Bar], cfg: Qqq0dteConfig) -> float | None:
    if not rth_bars:
        return None
    cur = max(0.0, float(getattr(rth_bars[-1], "volume", 0.0) or 0.0))
    lookback = max(1, int(getattr(cfg, "volume_lookback_bars", 20) or 20))
    prev = list(rth_bars[:-1])[-lookback:]
    vols = [max(0.0, float(getattr(b, "volume", 0.0) or 0.0)) for b in prev]
    vols = [v for v in vols if v > 0]
    if not vols:
        return None
    avg = sum(vols) / max(1, len(vols))
    if avg <= 0:
        return None
    return cur / avg


def _breakout_confirmed_after_hold(
    bars: Sequence[Bar],
    index: int,
    *,
    level: float,
    direction: str,
    buffer_pct: float,
    confirm_bars: int,
) -> bool:
    if confirm_bars <= 0:
        return True
    if index - confirm_bars < 0 or level <= 0:
        return False
    if direction == "up":
        threshold = float(level) * (1.0 + max(0.0, float(buffer_pct)))
        return all(float(bars[index - i].close) >= threshold for i in range(confirm_bars + 1))
    threshold = float(level) * (1.0 - max(0.0, float(buffer_pct)))
    return all(float(bars[index - i].close) <= threshold for i in range(confirm_bars + 1))


def _false_break_reclaim(bar: Bar, *, high_level: float, low_level: float, buffer_pct: float, reclaim_pct: float) -> str:
    buffer_pct = max(0.0, float(buffer_pct))
    reclaim_pct = max(0.0, float(reclaim_pct))
    if high_level > 0 and float(bar.high) >= float(high_level) * (1.0 + buffer_pct) and float(bar.close) <= float(high_level) * (1.0 + reclaim_pct):
        return "reclaim_after_up_break"
    if low_level > 0 and float(bar.low) <= float(low_level) * (1.0 - buffer_pct) and float(bar.close) >= float(low_level) * (1.0 - reclaim_pct):
        return "reclaim_after_down_break"
    return ""


def _direction_overheated(bars: Sequence[Bar], index: int, *, side: str, lookback: int, move_pct: float) -> tuple[bool, float | None]:
    lookback = max(1, int(lookback or 1))
    move_pct = max(0.0, float(move_pct or 0.0))
    if move_pct <= 0 or index < lookback:
        return False, None
    ref = float(bars[index - lookback].close)
    if ref <= 0:
        return False, None
    move = (float(bars[index].close) - ref) / ref
    if side in {"call", "bullish", "long_call"}:
        return move > move_pct, move
    return move < -move_pct, move


def _pro_market_regime_gate(
    bars: Sequence[Bar],
    *,
    side: str,
    cfg: Qqq0dteConfig,
    allow_countertrend: bool = False,
) -> tuple[bool, dict[str, Any]]:
    enabled = bool(getattr(cfg, "pro_market_regime_enabled", True))
    lookback = max(3, int(getattr(cfg, "pro_market_regime_lookback_bars", 6) or 6))
    min_range = max(0.0, float(getattr(cfg, "pro_market_regime_min_range_pct", 0.001) or 0.0))
    min_efficiency = max(0.0, min(1.0, float(getattr(cfg, "pro_market_regime_min_efficiency", 0.45) or 0.0)))
    sample = list(bars[-lookback:])
    detail: dict[str, Any] = {
        "enabled": enabled,
        "side": side,
        "lookback_bars": lookback,
        "bars_used": len(sample),
        "min_range_pct": min_range,
        "min_efficiency": min_efficiency,
        "allow_countertrend": bool(allow_countertrend),
    }
    if not enabled:
        detail["reason"] = "disabled"
        return True, detail
    if len(sample) < 3:
        detail["reason"] = "insufficient_bars_allow"
        return True, detail

    first_close = max(float(sample[0].close), 1e-12)
    last_close = float(sample[-1].close)
    high = max(float(bar.high) for bar in sample)
    low = min(float(bar.low) for bar in sample)
    path = sum(abs(float(sample[i].close) - float(sample[i - 1].close)) for i in range(1, len(sample)))
    net_move = last_close - first_close
    range_pct = (high - low) / first_close
    efficiency = abs(net_move) / path if path > 1e-12 else 0.0
    trend = "up" if net_move > 0 else "down" if net_move < 0 else "flat"
    desired = "up" if side in {"call", "bullish", "long_call"} else "down"
    detail.update(
        {
            "range_pct": range_pct,
            "net_move_pct": net_move / first_close,
            "path_efficiency": efficiency,
            "trend": trend,
            "desired_trend": desired,
        }
    )
    if range_pct < min_range:
        detail["reason"] = "quiet_range"
        return False, detail
    if efficiency < min_efficiency:
        detail["reason"] = "choppy_path"
        return False, detail
    if not allow_countertrend and trend != desired:
        detail["reason"] = "direction_conflict"
        return False, detail
    detail["reason"] = "ok"
    return True, detail


def _reaction_zone_pro_wick_ratio(bar: Bar, side: str) -> float:
    rng = max(float(bar.high) - float(bar.low), 1e-12)
    if side == "call":
        wick = float(bar.high) - max(float(bar.open), float(bar.close))
    else:
        wick = min(float(bar.open), float(bar.close)) - float(bar.low)
    return max(0.0, float(wick)) / rng


def _reaction_zone_pro_pullback_ok(
    bars: Sequence[Bar],
    index: int,
    zone: Any,
    side: str,
    cfg: Qqq0dteConfig,
) -> bool:
    if index < 1:
        return False
    tol = max(0.0, float(getattr(cfg, "reaction_zone_pro_pullback_tolerance_pct", 0.0008) or 0.0))
    start = max(0, index - 3)
    recent = list(bars[start:index])
    cur = bars[index]
    prev = bars[index - 1]
    if side == "call":
        touched = any(float(b.low) <= float(zone.high) * (1.0 + tol) for b in recent)
        resumed = float(cur.close) > float(prev.close) and float(cur.close) >= float(zone.center)
        return touched and resumed
    touched = any(float(b.high) >= float(zone.low) * (1.0 - tol) for b in recent)
    resumed = float(cur.close) < float(prev.close) and float(cur.close) <= float(zone.center)
    return touched and resumed


def _reaction_zone_pro_gate(
    *,
    side: str,
    spot: float,
    zone: Any,
    bar: Bar,
    all_bars: Sequence[Bar],
    index: int,
    today_sofar: Sequence[Bar],
    cfg: Qqq0dteConfig,
) -> tuple[bool, dict[str, Any]]:
    max_chase = max(0.0, float(getattr(cfg, "reaction_zone_pro_max_chase_pct", 0.0015) or 0.0))
    max_vwap_dev = max(0.0, float(getattr(cfg, "reaction_zone_pro_max_vwap_deviation_pct", 0.004) or 0.0))
    wick_max = max(0.0, float(getattr(cfg, "reaction_zone_pro_wick_ratio_max", 0.45) or 0.0))
    lookback = max(1, int(getattr(cfg, "reaction_zone_pro_overheat_lookback_bars", 4) or 4))
    overheat = max(0.0, float(getattr(cfg, "reaction_zone_pro_overheat_move_pct", 0.003) or 0.0))
    detail: dict[str, Any] = {
        "side": side,
        "zone_center": float(zone.center),
        "zone_low": float(zone.low),
        "zone_high": float(zone.high),
        "max_chase_pct": max_chase,
        "max_vwap_deviation_pct": max_vwap_dev,
        "wick_ratio_max": wick_max,
        "overheat_lookback_bars": lookback,
        "overheat_move_pct": overheat,
    }

    center = max(float(zone.center), 1e-12)
    chase_pct = (float(spot) - center) / center
    detail["chase_pct_from_zone_center"] = chase_pct
    if max_chase > 0:
        if side == "call" and chase_pct > max_chase:
            detail["reason"] = "chase_call"
            return False, detail
        if side == "put" and chase_pct < -max_chase:
            detail["reason"] = "chase_put"
            return False, detail

    vwap = _today_vwap(today_sofar)
    detail["vwap"] = vwap
    if vwap is not None and vwap > 0 and max_vwap_dev > 0:
        vwap_dev = (float(spot) - float(vwap)) / max(float(vwap), 1e-12)
        detail["vwap_deviation_pct"] = vwap_dev
        if side == "call" and vwap_dev > max_vwap_dev:
            detail["reason"] = "vwap_overextended_call"
            return False, detail
        if side == "put" and vwap_dev < -max_vwap_dev:
            detail["reason"] = "vwap_overextended_put"
            return False, detail

    require_vwap_direction = bool(getattr(cfg, "reaction_zone_pro_require_vwap_direction", True))
    vwap_direction_tol = max(0.0, float(getattr(cfg, "reaction_zone_pro_vwap_direction_tolerance_pct", 0.0005) or 0.0))
    detail["require_vwap_direction"] = require_vwap_direction
    detail["vwap_direction_tolerance_pct"] = vwap_direction_tol
    if require_vwap_direction:
        if vwap is None or vwap <= 0:
            detail["reason"] = "missing_vwap_direction"
            return False, detail
        vwap_dev = (float(spot) - float(vwap)) / max(float(vwap), 1e-12)
        detail["vwap_deviation_pct"] = vwap_dev
        if side == "call" and vwap_dev < -vwap_direction_tol:
            detail["reason"] = "vwap_direction_call"
            return False, detail
        if side == "put" and vwap_dev > vwap_direction_tol:
            detail["reason"] = "vwap_direction_put"
            return False, detail

    wick_ratio = _reaction_zone_pro_wick_ratio(bar, side)
    detail["wick_ratio"] = wick_ratio
    if wick_max > 0 and wick_ratio > wick_max:
        detail["reason"] = "wick_rejection"
        return False, detail

    if index >= lookback and overheat > 0:
        ref = float(all_bars[index - lookback].close)
        if ref > 0:
            move_pct = (float(bar.close) - ref) / ref
            detail["lookback_move_pct"] = move_pct
            if side == "call" and move_pct > overheat:
                detail["reason"] = "overheat_call"
                return False, detail
            if side == "put" and move_pct < -overheat:
                detail["reason"] = "overheat_put"
                return False, detail

    require_pullback = bool(getattr(cfg, "reaction_zone_pro_require_pullback_confirm", False))
    detail["require_pullback_confirm"] = require_pullback
    if require_pullback and not _reaction_zone_pro_pullback_ok(all_bars, index, zone, side, cfg):
        detail["reason"] = "pullback_not_confirmed"
        return False, detail

    detail["reason"] = "ok"
    return True, detail


def _strangle_pro_direction_signal(
    *,
    spot: float,
    opening_high: float,
    opening_low: float,
    prev_close: float,
    rth_open: float | None,
    vwap: float | None,
    volume_ratio: float | None,
    cfg: Qqq0dteConfig,
) -> tuple[str | None, float, dict[str, Any]]:
    buffer_pct = max(0.0, float(getattr(cfg, "strangle_pro_breakout_buffer_pct", 0.0002) or 0.0))
    vol_min = max(0.0, float(getattr(cfg, "strangle_pro_volume_ratio_min", 1.0) or 0.0))
    mid = (float(opening_high) + float(opening_low)) / 2.0
    bullish_break = float(spot) >= float(opening_high) * (1.0 + buffer_pct)
    bearish_break = float(spot) <= float(opening_low) * (1.0 - buffer_pct)
    bull = 0.0
    bear = 0.0
    reasons: list[str] = []
    if bullish_break:
        bull += 0.35
        reasons.append("breakout_up")
    if bearish_break:
        bear += 0.35
        reasons.append("breakout_down")
    if vwap is not None and float(vwap) > 0:
        if float(spot) >= float(vwap):
            bull += 0.20
            reasons.append("above_vwap")
        else:
            bear += 0.20
            reasons.append("below_vwap")
    if rth_open is not None and float(rth_open) > 0:
        if float(spot) >= float(rth_open):
            bull += 0.15
            reasons.append("above_rth_open")
        else:
            bear += 0.15
            reasons.append("below_rth_open")
    if prev_close > 0:
        if float(spot) >= float(prev_close):
            bull += 0.10
            reasons.append("above_prev_close")
        else:
            bear += 0.10
            reasons.append("below_prev_close")
    if float(spot) >= mid:
        bull += 0.10
        reasons.append("upper_opening_range")
    else:
        bear += 0.10
        reasons.append("lower_opening_range")
    if volume_ratio is None or vol_min <= 0 or float(volume_ratio) >= vol_min:
        if bull >= bear:
            bull += 0.10
        else:
            bear += 0.10
        reasons.append("volume_ok")
    direction = "bullish" if bull > bear else "bearish" if bear > bull else None
    confidence = max(bull, bear)
    detail = {
        "bullish_score": round(bull, 4),
        "bearish_score": round(bear, 4),
        "bullish_breakout": bullish_break,
        "bearish_breakout": bearish_break,
        "opening_mid": mid,
        "vwap": vwap,
        "rth_open": rth_open,
        "volume_ratio": volume_ratio,
        "volume_ratio_min": vol_min,
        "reasons": reasons,
    }
    return direction, confidence, detail


def _strangle_pro_dynamic_bias(
    *,
    direction: str,
    spot: float,
    opening_high: float,
    opening_low: float,
    prev_close: float,
    rth_open: float | None,
    vwap: float | None,
    minutes_from_open: float | None,
    volume_ratio: float | None,
    cfg: Qqq0dteConfig,
) -> tuple[str | None, dict[str, Any]]:
    enabled = bool(getattr(cfg, "strangle_pro_dynamic_bias_enabled", True))
    min_minutes = max(0, int(getattr(cfg, "strangle_pro_dynamic_bias_min_minutes", 8) or 0))
    break_pct = max(0.0, float(getattr(cfg, "strangle_pro_dynamic_bias_break_pct", 0.001) or 0.0))
    volume_min = max(0.0, float(getattr(cfg, "strangle_pro_dynamic_bias_volume_ratio_min", 1.2) or 0.0))
    vwap_confirm = bool(getattr(cfg, "strangle_pro_dynamic_bias_vwap_confirm", True))
    spot_v = float(spot)
    prev_v = float(prev_close)
    open_v = float(rth_open) if rth_open is not None else 0.0
    detail: dict[str, Any] = {
        "enabled": enabled,
        "signal_direction": direction,
        "direction": direction,
        "changed": False,
        "blocked": False,
        "spot": spot_v,
        "opening_high": float(opening_high),
        "opening_low": float(opening_low),
        "prev_close": prev_v,
        "rth_open": open_v if open_v > 0 else None,
        "vwap": float(vwap) if vwap is not None else None,
        "minutes_from_open": minutes_from_open,
        "min_minutes": min_minutes,
        "break_pct": break_pct,
        "volume_ratio": volume_ratio,
        "volume_ratio_min": volume_min,
        "vwap_confirm": vwap_confirm,
    }
    opening_bias: str | None = None
    if open_v > 0 and prev_v > 0:
        if open_v >= prev_v * (1.0 + break_pct):
            opening_bias = "bullish"
        elif open_v <= prev_v * (1.0 - break_pct):
            opening_bias = "bearish"
    detail["opening_bias_direction"] = opening_bias
    if not enabled:
        detail["reason"] = "disabled"
        return direction, detail
    if direction not in {"bullish", "bearish"}:
        detail["reason"] = "invalid_direction"
        return direction, detail
    if minutes_from_open is None or float(minutes_from_open) < float(min_minutes):
        detail["reason"] = "too_early"
        return direction, detail
    if prev_v <= 0:
        detail["reason"] = "missing_prev_close"
        return direction, detail
    if open_v <= 0:
        detail["reason"] = "missing_rth_open"
        return direction, detail
    if opening_bias is None:
        detail["reason"] = "no_opening_bias"
        return direction, detail
    if opening_bias == direction:
        detail["reason"] = "signal_agrees_opening_bias"
        return direction, detail

    bearish_opening_range = spot_v <= float(opening_low) * (1.0 - break_pct)
    bullish_opening_range = spot_v >= float(opening_high) * (1.0 + break_pct)
    bearish_open = spot_v <= open_v * (1.0 - break_pct)
    bullish_open = spot_v >= open_v * (1.0 + break_pct)
    bearish_prev = spot_v <= prev_v * (1.0 - break_pct)
    bullish_prev = spot_v >= prev_v * (1.0 + break_pct)
    bearish_vwap = (not vwap_confirm) or (vwap is not None and float(vwap) > 0 and spot_v < float(vwap))
    bullish_vwap = (not vwap_confirm) or (vwap is not None and float(vwap) > 0 and spot_v > float(vwap))
    detail.update(
        {
            "bearish_opening_range_break": bearish_opening_range,
            "bearish_open_break": bearish_open,
            "bearish_prev_break": bearish_prev,
            "bearish_vwap_confirm": bearish_vwap,
            "bullish_opening_range_break": bullish_opening_range,
            "bullish_open_break": bullish_open,
            "bullish_prev_break": bullish_prev,
            "bullish_vwap_confirm": bullish_vwap,
        }
    )

    if volume_min > 0 and (volume_ratio is None or float(volume_ratio) < volume_min):
        detail["reason"] = "volume_not_confirmed"
        detail["blocked"] = True
        return None, detail

    if opening_bias == "bullish" and direction == "bearish" and bearish_opening_range and bearish_open and bearish_prev and bearish_vwap:
        detail["reason"] = "bearish_break_opening_range_open_prev_vwap"
    elif opening_bias == "bearish" and direction == "bullish" and bullish_opening_range and bullish_open and bullish_prev and bullish_vwap:
        detail["reason"] = "bullish_break_opening_range_open_prev_vwap"
    else:
        detail["reason"] = "opening_bias_conflict_not_confirmed"
        detail["blocked"] = True
        return None, detail

    detail["changed"] = True
    return direction, detail


class StrategyController:
    def __init__(self, cfg: Qqq0dteConfig | None = None) -> None:
        self.cfg = cfg or Qqq0dteConfig()
        self._pos: OpenPosition | None = None
        self._trades_today: dict[date, int] = defaultdict(int)
        self._by_date: dict[date, list[Bar]] | None = None
        self._sorted_dates: list[date] | None = None
        self._gamma_vwap_armed: dict[date, str] = defaultdict(str)
        # LIVE：Worker 每根 K 前注入两腿 bid（止盈/卖一口径）与 last（止损）；缺省为 None 时用合成价。
        self.strangle_live_leg_bids: tuple[float | None, float | None] | None = None
        self.strangle_live_leg_lasts: tuple[float | None, float | None] | None = None
        self.double_strangle_live_leg_bids: dict[str, float | None] | None = None
        self.double_strangle_live_leg_lasts: dict[str, float | None] | None = None
        self.option_live_bid: float | None = None
        self.option_live_last: float | None = None

    def reset(self) -> None:
        self._pos = None
        self._trades_today.clear()
        self._by_date = None
        self._sorted_dates = None
        self._gamma_vwap_armed.clear()
        self.strangle_live_leg_bids = None
        self.strangle_live_leg_lasts = None
        self.double_strangle_live_leg_bids = None
        self.double_strangle_live_leg_lasts = None
        self.option_live_bid = None
        self.option_live_last = None

    def _multi_strategy_variants(self) -> list[str]:
        raw = getattr(self.cfg, "multi_strategy_variants", "") or ""
        values: list[str] = []
        if isinstance(raw, str):
            parts = raw.replace(";", ",").replace("|", ",").split(",")
            values = [p.strip().lower() for p in parts]
        elif isinstance(raw, (list, tuple)):
            values = [str(x or "").strip().lower() for x in raw]
        out: list[str] = []
        for value in values:
            if not value or value == "multi_strategy" or value not in _SINGLE_STRATEGY_VARIANTS or value in out:
                continue
            out.append(value)
        return out or list(_DEFAULT_MULTI_STRATEGY_VARIANTS)

    def _config_for_variant(self, variant: str) -> Qqq0dteConfig:
        return self.cfg.for_variant(variant)

    def _dispatch_variant(self, variant: str, index: int, all_bars: Sequence[Bar]) -> BarProcessResult:
        if variant == "oa_orb_credit_60m_0dte":
            raise ValueError("native_credit_spread_requires_real_two_leg_engine")
        if variant in {"iron_butterfly", "iron_condor"}:
            raise ValueError(
                f"research_only_strategy_not_live_publishable:{variant} "
                "iron four-leg native execution is not available"
            )
        if variant in {"morning_strangle", "morning_strangle_pro"}:
            return self._process_morning_strangle_bar(index, all_bars)
        if variant == "morning_double_strangle":
            return self._process_morning_double_strangle_bar(index, all_bars)
        if variant == "morning_directional":
            return self._process_morning_directional_bar(index, all_bars)
        if variant == "gamma_scalping":
            return self._process_gamma_scalping_bar(index, all_bars)
        if variant == "gamma_pro":
            return self._process_gamma_pro_bar(index, all_bars)
        if variant == "opening_orb_retest_pro":
            return self._process_opening_orb_retest_pro_bar(index, all_bars)
        if variant == "oa_orb_60m_0dte":
            # Research-only public-rule template. Keep the execution path
            # explicit so it cannot silently become part of multi-strategy.
            old_cfg = self.cfg
            effective_cfg = self.cfg.for_variant(variant)
            effective_cfg.orb_retest_entry_start_hhmm_et = "10:30"
            effective_cfg.orb_retest_entry_end_hhmm_et = "12:00"
            effective_cfg.orb_retest_opening_range_minutes = max(
                60, int(getattr(effective_cfg, "orb_retest_opening_range_minutes", 60) or 60)
            )
            self.cfg = effective_cfg
            try:
                return self._process_opening_orb_retest_pro_bar(index, all_bars)
            finally:
                self.cfg = old_cfg
        return self._process_reaction_zone_bar(index, all_bars)

    def _process_multi_strategy_bar(self, index: int, all_bars: Sequence[Bar]) -> BarProcessResult:
        original_variant = str(getattr(self.cfg, "strategy_variant", "reaction_zone") or "reaction_zone").strip().lower()
        entry_variant = ""
        if self._pos is not None:
            entry_variant = str(getattr(self._pos, "entry_strategy_variant", "") or "").strip().lower()
        if entry_variant:
            old_cfg = self.cfg
            self.cfg = self._config_for_variant(entry_variant)
            try:
                result = self._dispatch_variant(entry_variant, index, all_bars)
            finally:
                self.cfg = old_cfg
            if result.exit_snapshot is not None:
                result.exit_snapshot.setdefault("entry_strategy_variant", entry_variant)
                result.exit_snapshot.setdefault("multi_strategy_parent", original_variant)
            return result

        combined = BarProcessResult()
        variants = self._multi_strategy_variants()
        shadow_enabled = bool(getattr(self.cfg, "multi_strategy_scoring_shadow_enabled", True))
        priority_enabled = bool(getattr(self.cfg, "multi_strategy_scoring_priority_enabled", True))
        score_enabled = shadow_enabled or priority_enabled
        shadow_candidates: list[dict[str, Any]] = []
        signal_candidates: list[dict[str, Any]] = []
        for order_index, variant in enumerate(variants):
            pos_before = self._pos
            trades_before = dict(self._trades_today)
            gamma_before = dict(self._gamma_vwap_armed)
            old_cfg = self.cfg
            effective_cfg = self._config_for_variant(variant)
            self.cfg = effective_cfg
            try:
                result = self._dispatch_variant(variant, index, all_bars)
            finally:
                self.cfg = old_cfg
            _attach_option_flow_shadow(result, effective_cfg)
            flow_filter_shadow = _option_flow_signal_filter_shadow(result, variant, effective_cfg)
            _append_option_flow_signal_filter_log(
                result,
                flow_filter_shadow,
                bar_index=index,
                bar=all_bars[index],
                cfg=effective_cfg,
            )
            combined.logs.extend(result.logs)
            if score_enabled:
                candidate_score = _multi_strategy_shadow_score(result, variant, order_index, effective_cfg)
                shadow_candidates.append(candidate_score)
            if result.close_position or result.exit_snapshot:
                if result.exit_snapshot is None:
                    result.exit_snapshot = {}
                result.exit_snapshot["entry_strategy_variant"] = variant
                result.exit_snapshot["multi_strategy_parent"] = original_variant
                if shadow_enabled:
                    result.exit_snapshot["multi_strategy_score_shadow"] = shadow_candidates
                    result.exit_snapshot["multi_strategy_score_selected_variant"] = variant
                result.logs = combined.logs
                return result
            if _option_flow_signal_filter_blocks(flow_filter_shadow):
                # A strategy may mutate controller state while producing its
                # signal. Restore the pre-candidate state before trying the
                # next variant or returning no entry.
                result.intents.clear()
                self._pos = pos_before
                self._trades_today.clear()
                self._trades_today.update(trades_before)
                self._gamma_vwap_armed.clear()
                self._gamma_vwap_armed.update(gamma_before)
                continue
            if result.intents or result.entry_snapshot:
                if not priority_enabled:
                    if self._pos is not None:
                        self._pos.entry_strategy_variant = variant
                    if result.entry_snapshot is None:
                        result.entry_snapshot = {}
                    result.entry_snapshot["strategy_variant"] = variant
                    result.entry_snapshot["entry_strategy_variant"] = variant
                    result.entry_snapshot["multi_strategy_parent"] = original_variant
                    if shadow_enabled:
                        result.entry_snapshot["multi_strategy_score_shadow"] = shadow_candidates
                        result.entry_snapshot["multi_strategy_score_selected_variant"] = variant
                        result.entry_snapshot["multi_strategy_score_selected_by"] = "configured_order"
                    result.logs = combined.logs
                    return result
                signal_candidates.append(
                    {
                        "result": result,
                        "variant": variant,
                        "score": candidate_score["score"],
                        "order_index": order_index,
                        "pos": self._pos,
                        "trades": dict(self._trades_today),
                        "gamma": dict(self._gamma_vwap_armed),
                    }
                )
            self._pos = pos_before
            self._trades_today.clear()
            self._trades_today.update(trades_before)
            self._gamma_vwap_armed.clear()
            self._gamma_vwap_armed.update(gamma_before)
        if signal_candidates:
            selected = max(signal_candidates, key=lambda item: (item["score"], -item["order_index"]))
            selected_result = selected["result"]
            selected_variant = selected["variant"]
            self._pos = selected["pos"]
            self._trades_today.clear()
            self._trades_today.update(selected["trades"])
            self._gamma_vwap_armed.clear()
            self._gamma_vwap_armed.update(selected["gamma"])
            if self._pos is not None:
                self._pos.entry_strategy_variant = selected_variant
            if selected_result.entry_snapshot is None:
                selected_result.entry_snapshot = {}
            selected_result.entry_snapshot["strategy_variant"] = selected_variant
            selected_result.entry_snapshot["entry_strategy_variant"] = selected_variant
            selected_result.entry_snapshot["multi_strategy_parent"] = original_variant
            if shadow_enabled:
                selected_result.entry_snapshot["multi_strategy_score_shadow"] = shadow_candidates
                selected_result.entry_snapshot["multi_strategy_score_selected_variant"] = selected_variant
            selected_result.entry_snapshot["multi_strategy_score_selected_by"] = (
                "score_then_configured_order" if priority_enabled else "configured_order"
            )
            selected_result.entry_snapshot["multi_strategy_score_selected"] = selected["score"]
            combined.logs.append(
                DecisionLogEntry(
                    bar_index=index,
                    as_of=to_ny(all_bars[index].date, self.cfg.assume_bars_timezone).isoformat(),
                    message="multi_strategy_score_shadow",
                    extra={
                        "candidates": shadow_candidates,
                        "selected_variant": selected_variant,
                        "selection": selected_result.entry_snapshot["multi_strategy_score_selected_by"],
                    },
                )
            )
            selected_result.logs = combined.logs
            return selected_result
        if combined.logs:
            combined.logs.append(
                DecisionLogEntry(
                    bar_index=index,
                    as_of=to_ny(all_bars[index].date, self.cfg.assume_bars_timezone).isoformat(),
                    message="multi_strategy_no_entry",
                    extra={
                        "variants": variants,
                        "candidates": shadow_candidates,
                        "selected_variant": None,
                    },
                )
            )
        return combined

    def prepare(self, all_bars: Sequence[Bar]) -> None:
        tz = self.cfg.assume_bars_timezone
        self._by_date = _bars_by_ny_date(all_bars, tz)
        self._sorted_dates = sorted(self._by_date.keys())

    def process_bar(self, index: int, all_bars: Sequence[Bar]) -> BarProcessResult:
        variant = str(getattr(self.cfg, "strategy_variant", "reaction_zone") or "reaction_zone").strip().lower()
        if variant == "multi_strategy":
            return self._process_multi_strategy_bar(index, all_bars)
        pos_before = self._pos
        trades_before = dict(self._trades_today)
        gamma_before = dict(self._gamma_vwap_armed)
        result = self._dispatch_variant(variant, index, all_bars)
        _attach_option_flow_shadow(result, self.cfg)
        flow_filter_shadow = _option_flow_signal_filter_shadow(result, variant, self.cfg)
        _append_option_flow_signal_filter_log(
            result,
            flow_filter_shadow,
            bar_index=index,
            bar=all_bars[index],
            cfg=self.cfg,
        )
        if _option_flow_signal_filter_blocks(flow_filter_shadow):
            result.intents.clear()
            self._pos = pos_before
            self._trades_today.clear()
            self._trades_today.update(trades_before)
            self._gamma_vwap_armed.clear()
            self._gamma_vwap_armed.update(gamma_before)
            if result.entry_snapshot is None:
                result.entry_snapshot = {}
            result.entry_snapshot["entry_blocked_by"] = "option_flow_signal_filter"
        return result

    def _gamma_leader_gate(self, side: str) -> tuple[bool, dict[str, Any]]:
        cfg = self.cfg
        if not bool(getattr(cfg, "gamma_require_leader_confirmation", True)):
            return True, {"gate": "disabled"}
        qqq = float(getattr(cfg, "gamma_rt_qqq_change_pct", 0.0))
        l1 = float(getattr(cfg, "gamma_rt_leader1_change_pct", 0.0))
        l2 = float(getattr(cfg, "gamma_rt_leader2_change_pct", 0.0))
        mn = float(getattr(cfg, "gamma_leader_min_move_pct", 0.6))
        lag = float(getattr(cfg, "gamma_leader_lag_pct", 0.1))
        if side == "long_call":
            lead = max(l1, l2)
            ok = lead >= mn and qqq <= (lead - lag)
            return ok, {"qqq": qqq, "leader_max": lead, "min_move": mn, "lag_pct": lag}
        lead = min(l1, l2)
        ok = lead <= -mn and qqq >= (lead + lag)
        return ok, {"qqq": qqq, "leader_min": lead, "min_move": mn, "lag_pct": lag}

    def _gamma_pro_leader_gate(self, side: str) -> tuple[bool, dict[str, Any]]:
        cfg = self.cfg
        if not bool(getattr(cfg, "gamma_pro_require_leader_confirmation", True)):
            return True, {"gate": "disabled"}
        qqq = float(getattr(cfg, "gamma_rt_qqq_change_pct", 0.0))
        l1 = float(getattr(cfg, "gamma_rt_leader1_change_pct", 0.0))
        l2 = float(getattr(cfg, "gamma_rt_leader2_change_pct", 0.0))
        mn = float(getattr(cfg, "gamma_leader_min_move_pct", 0.6))
        lag = float(getattr(cfg, "gamma_leader_lag_pct", 0.1))
        if side == "long_call":
            lead = max(l1, l2)
            ok = lead >= mn and qqq <= (lead - lag)
            return ok, {"qqq": qqq, "leader_max": lead, "min_move": mn, "lag_pct": lag}
        lead = min(l1, l2)
        ok = lead <= -mn and qqq >= (lead + lag)
        return ok, {"qqq": qqq, "leader_min": lead, "min_move": mn, "lag_pct": lag}

    def _process_gamma_scalping_bar(self, index: int, all_bars: Sequence[Bar]) -> BarProcessResult:
        cfg = self.cfg
        tz = cfg.assume_bars_timezone
        out = BarProcessResult()
        bar = all_bars[index]
        session_d = ny_date(bar.date, tz)

        if self._by_date is None:
            self.prepare(all_bars)
        assert self._by_date is not None and self._sorted_dates is not None
        prior_d = prior_trading_date_with_data(self._sorted_dates, session_d)
        prior_day_bars: list[Bar] = self._by_date.get(prior_d, []) if prior_d else []
        today_all: list[Bar] = self._by_date.get(session_d, [])
        today_sofar = [b for b in today_all if b.date <= bar.date]
        levels = build_key_levels(
            session_date=session_d,
            prior_day_bars=prior_day_bars,
            today_bars_before_now=today_sofar,
            cfg=cfg,
            tz_name=tz,
            spot_for_psych=float(bar.close),
        )
        prev_close = levels.prev_close
        ny = to_ny(bar.date, tz)
        slip = float(cfg.option_slippage_pct)
        spot = float(bar.close)

        def log(msg: str, **extra: Any) -> None:
            if cfg.log_decisions:
                out.logs.append(
                    DecisionLogEntry(
                        bar_index=index,
                        as_of=ny.isoformat(),
                        message=msg,
                        extra=extra,
                    )
                )

        if not is_within_rth(bar.date, cfg, tz):
            log("skip_not_rth")
            return out

        if self._pos is not None:
            if self._pos.side not in ("long_call", "long_put"):
                log("gamma_unexpected_position", side=self._pos.side)
                return out
            pos = self._pos
            right = "call" if pos.side == "long_call" else "put"
            mark_raw = synthetic_option_price_at_bar(
                all_bars, index, strike=pos.strike, right=right, session_date=session_d, cfg=cfg, tz_name=tz
            )
            lb = getattr(self, "option_live_bid", None)
            ll = getattr(self, "option_live_last", None)
            mark_tp, mark_sl, live_on = _single_leg_marks_tp_sl(
                mark_raw, slip, lb, ll, synthetic_baseline="discounted"
            )
            reason, detail = (
                evaluate_gamma_exit(pos, mark_tp, ny, cfg, tz, mark_sl=mark_sl)
                if live_on
                else evaluate_gamma_exit(pos, mark_tp, ny, cfg, tz)
            )
            if reason != "hold":
                exit_px = max(0.0, mark_tp if live_on else float(mark_raw) * (1.0 - slip))
                out.close_position = True
                out.close_reason = f"{reason}:{detail}"
                out.exit_snapshot = {
                    "entry_strategy_variant": getattr(pos, "entry_strategy_variant", "") or "gamma_scalping",
                    "side": pos.side,
                    "strike": pos.strike,
                    "entry_px": pos.entry_px,
                    "exit_px": exit_px,
                    "contracts": pos.contracts,
                    "mark_mid": mark_raw,
                    "mark_tp": mark_tp,
                    "mark_sl": mark_sl,
                }
                log("exit", reason=reason, detail=detail, mark_tp=mark_tp, mark_sl=mark_sl)
                self._pos = None
            else:
                r = (mark_tp - pos.entry_px) / max(pos.entry_px, 1e-12)
                held = (ny - pos.entry_time).total_seconds() / 60.0
                log("hold_gamma", R=r, mark_tp=mark_tp, mark_sl=mark_sl, held_min=held)
            return out

        if self._trades_today[session_d] >= int(cfg.max_trades_per_day):
            log("skip_max_trades_day")
            return out
        start_s = str(getattr(cfg, "gamma_entry_start_hhmm_et", "09:30") or "09:30")
        end_s = str(getattr(cfg, "gamma_entry_end_hhmm_et", "10:00") or "10:00")
        if not is_within_et_hhmm_interval(ny, start_s, end_s):
            log("skip_gamma_entry_window", start=start_s, end=end_s)
            return out
        if prev_close is None or prev_close <= 0:
            log("skip_gamma_no_prev_close")
            return out

        side: str | None = None
        # 1) 前日区间突破 + VIX 上行：站上昨高 → 买 Call；跌破昨低 → 买 Put
        if bool(getattr(cfg, "gamma_require_breakout_prev_day", True)) and levels.prev_high and levels.prev_low:
            ph = float(levels.prev_high)
            pl = float(levels.prev_low)
            if spot >= ph:
                side = "long_call"
            elif spot <= pl:
                side = "long_put"
            if side is not None and bool(getattr(cfg, "gamma_require_vix_rising", True)):
                vix_chg = float(getattr(cfg, "gamma_rt_vix_change_pct", 0.0))
                vix_min = float(getattr(cfg, "gamma_vix_rising_min_pct", 0.3))
                if vix_chg < vix_min:
                    log("skip_gamma_vix_not_rising", vix_change_pct=vix_chg, min_pct=vix_min, breakout_side=side)
                    side = None

        # 2) VWAP 偏离后首次回抽确认（若突破未触发）
        if side is None and bool(getattr(cfg, "gamma_enable_vwap_reversion", True)):
            vwap = _today_vwap(today_sofar)
            if vwap and vwap > 0:
                dev = (spot - vwap) / max(vwap, 1e-12)
                thr = float(getattr(cfg, "gamma_vwap_deviation_pct", 0.003))
                arm = self._gamma_vwap_armed.get(session_d, "")
                if dev <= -thr:
                    self._gamma_vwap_armed[session_d] = "below"
                    arm = "below"
                elif dev >= thr:
                    self._gamma_vwap_armed[session_d] = "above"
                    arm = "above"
                if arm == "below" and spot >= vwap:
                    side = "long_call"
                    self._gamma_vwap_armed[session_d] = ""
                elif arm == "above" and spot <= vwap:
                    side = "long_put"
                    self._gamma_vwap_armed[session_d] = ""
                if side is None:
                    log("skip_gamma_vwap_wait", dev=dev, thr=thr, arm=arm)

        if side is None:
            log("skip_gamma_no_entry_signal")
            return out

        ok_leader, leader_info = self._gamma_leader_gate(side)
        if not ok_leader:
            log("skip_gamma_leader_gate", side=side, **leader_info)
            return out

        und = _underlying_px_strangle(bar, str(getattr(cfg, "strangle_underlying_field", "close") or "close"))
        if side == "long_call":
            k = select_strike(
                und,
                "call",
                strike_step=cfg.strike_step,
                otm_steps=int(getattr(cfg, "gamma_call_otm_steps", cfg.call_strikes_otm)),
            )
            right = "call"
            intent_kind = TradeIntentKind.BUY_CALL
            reason = "gamma_scalping_call"
        else:
            k = select_strike(
                und,
                "put",
                strike_step=cfg.strike_step,
                otm_steps=int(getattr(cfg, "gamma_put_otm_steps", cfg.put_strikes_otm)),
            )
            right = "put"
            intent_kind = TradeIntentKind.BUY_PUT
            reason = "gamma_scalping_put"
        theo = synthetic_option_price_at_bar(all_bars, index, strike=k, right=right, session_date=session_d, cfg=cfg, tz_name=tz)
        entry = theo * (1.0 + slip)
        qty = int(cfg.initial_option_contracts)
        self._pos = OpenPosition(
            side=side,
            strike=k,
            entry_bar_index=index,
            entry_time=ny,
            entry_px=entry,
            contracts=qty,
            entry_strategy_variant="gamma_scalping",
        )
        self._trades_today[session_d] += 1
        out.intents.append(
            TradeIntent(
                kind=intent_kind,
                underlying=cfg.symbol,
                strike=k,
                right=right,  # type: ignore[arg-type]
                contracts=qty,
                reason=reason,
            )
        )
        out.entry_snapshot = {
            "strategy_variant": "gamma_scalping",
            "entry_strategy_variant": "gamma_scalping",
            "side": side,
            "strike": k,
            "entry_px": entry,
            "theoretical": theo,
            "contracts": qty,
            "und_px": und,
            "prev_close": float(prev_close),
            "leader_gate": leader_info,
        }
        log("enter_gamma", side=side, strike=k, entry_px=entry, und=und, leader_gate=leader_info)
        return out

    def _process_gamma_pro_bar(self, index: int, all_bars: Sequence[Bar]) -> BarProcessResult:
        cfg = self.cfg
        tz = cfg.assume_bars_timezone
        out = BarProcessResult()
        bar = all_bars[index]
        session_d = ny_date(bar.date, tz)

        if self._by_date is None:
            self.prepare(all_bars)
        assert self._by_date is not None and self._sorted_dates is not None
        prior_d = prior_trading_date_with_data(self._sorted_dates, session_d)
        prior_day_bars: list[Bar] = self._by_date.get(prior_d, []) if prior_d else []
        today_all: list[Bar] = self._by_date.get(session_d, [])
        today_sofar = [b for b in today_all if b.date <= bar.date]
        levels = build_key_levels(
            session_date=session_d,
            prior_day_bars=prior_day_bars,
            today_bars_before_now=today_sofar,
            cfg=cfg,
            tz_name=tz,
            spot_for_psych=float(bar.close),
        )
        ny = to_ny(bar.date, tz)
        slip = float(cfg.option_slippage_pct)
        spot = float(bar.close)

        def log(msg: str, **extra: Any) -> None:
            if cfg.log_decisions:
                out.logs.append(
                    DecisionLogEntry(
                        bar_index=index,
                        as_of=ny.isoformat(),
                        message=msg,
                        extra=extra,
                    )
                )

        if not is_within_rth(bar.date, cfg, tz):
            log("skip_not_rth")
            return out

        if self._pos is not None:
            if self._pos.side not in ("long_call", "long_put"):
                log("gamma_pro_unexpected_position", side=self._pos.side)
                return out
            pos = self._pos
            right = "call" if pos.side == "long_call" else "put"
            mark_raw = synthetic_option_price_at_bar(
                all_bars, index, strike=pos.strike, right=right, session_date=session_d, cfg=cfg, tz_name=tz
            )
            lb = getattr(self, "option_live_bid", None)
            ll = getattr(self, "option_live_last", None)
            mark_tp, mark_sl, live_on = _single_leg_marks_tp_sl(
                mark_raw, slip, lb, ll, synthetic_baseline="discounted"
            )
            reason, detail = (
                evaluate_gamma_pro_exit(pos, mark_tp, ny, cfg, tz, mark_sl=mark_sl)
                if live_on
                else evaluate_gamma_pro_exit(pos, mark_tp, ny, cfg, tz)
            )
            if reason == "hold":
                invalidated, invalid_detail, _ = _pro_strategy_invalidation(pos, today_sofar, cfg)
                if invalidated:
                    reason, detail = "strategy_invalidated", invalid_detail
            if reason != "hold":
                exit_px = max(0.0, mark_tp if live_on else float(mark_raw) * (1.0 - slip))
                out.close_position = True
                out.close_reason = f"{reason}:{detail}"
                out.exit_snapshot = {
                    "entry_strategy_variant": getattr(pos, "entry_strategy_variant", "") or "gamma_pro",
                    "side": pos.side,
                    "strike": pos.strike,
                    "entry_px": pos.entry_px,
                    "exit_px": exit_px,
                    "contracts": pos.contracts,
                    "mark_mid": mark_raw,
                    "mark_tp": mark_tp,
                    "mark_sl": mark_sl,
                    "entry_underlying_px": pos.entry_underlying_px,
                    "peak_return": pos.peak_return,
                }
                log("exit", reason=reason, detail=detail, mark_tp=mark_tp, mark_sl=mark_sl)
                self._pos = None
            else:
                r = (mark_tp - pos.entry_px) / max(pos.entry_px, 1e-12)
                held = (ny - pos.entry_time).total_seconds() / 60.0
                log("hold_gamma_pro", R=r, mark_tp=mark_tp, mark_sl=mark_sl, held_min=held)
            return out

        if self._trades_today[session_d] >= int(cfg.max_trades_per_day):
            log("skip_max_trades_day")
            return out

        st = str(getattr(cfg, "gamma_pro_entry_start_hhmm_et", "10:00") or "10:00")
        ed = str(getattr(cfg, "gamma_pro_entry_end_hhmm_et", "15:30") or "15:30")
        if not is_within_et_hhmm_interval(ny, st, ed):
            log("skip_gamma_pro_entry_window", start=st, end=ed)
            return out
        md_s = str(getattr(cfg, "gamma_pro_midday_skip_start_hhmm_et", "12:00") or "12:00")
        md_e = str(getattr(cfg, "gamma_pro_midday_skip_end_hhmm_et", "13:00") or "13:00")
        if is_within_et_hhmm_interval(ny, md_s, md_e):
            log("skip_gamma_pro_midday_pause", start=md_s, end=md_e)
            return out

        ph = float(levels.prev_high) if levels.prev_high else 0.0
        pl = float(levels.prev_low) if levels.prev_low else 0.0
        vwap = _today_vwap(today_sofar)
        vol_spike = volume_spike_at(all_bars, index, cfg)
        side: str | None = None
        signal = "none"

        # 1) 真突破：关键位突破 + 放量 + 实体方向一致
        body = abs(float(bar.close) - float(bar.open))
        rng = max(1e-12, float(bar.high) - float(bar.low))
        body_ratio = body / rng
        breakout_buffer = max(0.0, float(getattr(cfg, "gamma_pro_breakout_buffer_pct", getattr(cfg, "strangle_pro_breakout_buffer_pct", 0.0002)) or 0.0))
        confirm_bars = max(0, int(getattr(cfg, "gamma_pro_breakout_confirm_bars", 1) or 0))
        vwap_max_dev = max(0.0, float(getattr(cfg, "gamma_pro_vwap_max_deviation_pct", 0.006) or 0.0))
        overheat_lookback = max(1, int(getattr(cfg, "gamma_pro_overheat_lookback_bars", 3) or 3))
        overheat_move = max(0.0, float(getattr(cfg, "gamma_pro_overheat_move_pct", 0.003) or 0.0))

        def breakout_guard(level: float, direction: str, side_name: str) -> tuple[bool, dict[str, Any]]:
            detail: dict[str, Any] = {
                "level": level,
                "direction": direction,
                "side": side_name,
                "confirm_bars": confirm_bars,
                "vwap": vwap,
                "vwap_max_deviation_pct": vwap_max_dev,
                "overheat_lookback_bars": overheat_lookback,
                "overheat_move_pct": overheat_move,
            }
            if not _breakout_confirmed_after_hold(
                today_sofar,
                len(today_sofar) - 1,
                level=level,
                direction=direction,
                buffer_pct=breakout_buffer,
                confirm_bars=confirm_bars,
            ):
                detail["reason"] = "breakout_not_confirmed"
                return False, detail
            if vwap is not None and float(vwap) > 0 and vwap_max_dev > 0:
                dev = (spot - float(vwap)) / max(float(vwap), 1e-12)
                detail["vwap_deviation_pct"] = dev
                if side_name == "long_call" and dev > vwap_max_dev:
                    detail["reason"] = "vwap_overextended_call"
                    return False, detail
                if side_name == "long_put" and dev < -vwap_max_dev:
                    detail["reason"] = "vwap_overextended_put"
                    return False, detail
            overheated, move = _direction_overheated(
                today_sofar,
                len(today_sofar) - 1,
                side=side_name,
                lookback=overheat_lookback,
                move_pct=overheat_move,
            )
            detail["lookback_move_pct"] = move
            if overheated:
                detail["reason"] = "overheat"
                return False, detail
            detail["reason"] = "ok"
            return True, detail

        if ph > 0 and spot > ph * (1.0 + breakout_buffer) and vol_spike and body_ratio >= 0.45:
            ok_breakout, breakout_detail = breakout_guard(ph, "up", "long_call")
            if ok_breakout:
                side = "long_call"
                signal = "breakout_call"
            else:
                log("skip_gamma_pro_breakout_guard", signal="breakout_call", **breakout_detail)
        elif pl > 0 and spot < pl * (1.0 - breakout_buffer) and vol_spike and body_ratio >= 0.45:
            ok_breakout, breakout_detail = breakout_guard(pl, "down", "long_put")
            if ok_breakout:
                side = "long_put"
                signal = "breakout_put"
            else:
                log("skip_gamma_pro_breakout_guard", signal="breakout_put", **breakout_detail)

        # 2) 假突破：穿越关键位后收回关键位内 + 未放量
        if side is None and bool(getattr(cfg, "gamma_pro_enable_false_breakout_reversal", True)):
            reclaim = _false_break_reclaim(
                bar,
                high_level=ph,
                low_level=pl,
                buffer_pct=breakout_buffer,
                reclaim_pct=0.0,
            )
            if reclaim and vol_spike:
                log("skip_gamma_pro_false_break_volume_confirmed", reclaim=reclaim)
            elif reclaim == "reclaim_after_up_break":
                side = "long_put"
                signal = "false_breakout_put"
            elif reclaim == "reclaim_after_down_break":
                side = "long_call"
                signal = "false_breakout_call"

        # 3) 午后趋势续航：顺着 VWAP 方向回踩 + 量缩后重新放量
        aft = str(getattr(cfg, "gamma_pro_afternoon_start_hhmm_et", "13:30") or "13:30")
        if side is None and is_within_et_hhmm_interval(ny, aft, ed) and vwap and len(today_sofar) >= 3:
            b1 = today_sofar[-2]
            b2 = today_sofar[-3]
            v0 = max(0.0, float(bar.volume))
            v1 = max(0.0, float(b1.volume))
            v2 = max(0.0, float(b2.volume))
            pb = float(getattr(cfg, "gamma_pro_vwap_pullback_pct", 0.0015))
            pullback_call = float(b1.low) <= float(vwap) * (1.0 + pb) and spot > float(vwap)
            pullback_put = float(b1.high) >= float(vwap) * (1.0 - pb) and spot < float(vwap)
            vol_pattern = v2 > v1 and v0 > v1
            if pullback_call and vol_pattern:
                side = "long_call"
                signal = "afternoon_follow_call"
            elif pullback_put and vol_pattern:
                side = "long_put"
                signal = "afternoon_follow_put"

        if side is None:
            log("skip_gamma_pro_no_entry_signal", prev_high=ph, prev_low=pl, vol_spike=vol_spike, vwap=vwap)
            return out

        market_ok, market_regime = _pro_market_regime_gate(
            today_sofar,
            side=side,
            cfg=cfg,
            allow_countertrend=signal.startswith("false_breakout"),
        )
        if not market_ok:
            log("skip_gamma_pro_market_regime", signal=signal, **market_regime)
            return out

        ok_leader, leader_info = self._gamma_pro_leader_gate(side)
        if not ok_leader:
            log("skip_gamma_pro_leader_gate", side=side, signal=signal, **leader_info)
            return out

        und = _underlying_px_strangle(bar, str(getattr(cfg, "strangle_underlying_field", "close") or "close"))
        if side == "long_call":
            k = select_strike(
                und,
                "call",
                strike_step=cfg.strike_step,
                otm_steps=int(getattr(cfg, "gamma_pro_call_otm_steps", cfg.call_strikes_otm)),
            )
            right = "call"
            intent_kind = TradeIntentKind.BUY_CALL
            reason = "gamma_pro_call"
        else:
            k = select_strike(
                und,
                "put",
                strike_step=cfg.strike_step,
                otm_steps=int(getattr(cfg, "gamma_pro_put_otm_steps", cfg.put_strikes_otm)),
            )
            right = "put"
            intent_kind = TradeIntentKind.BUY_PUT
            reason = "gamma_pro_put"
        theo = synthetic_option_price_at_bar(all_bars, index, strike=k, right=right, session_date=session_d, cfg=cfg, tz_name=tz)
        entry = theo * (1.0 + slip)
        qty = int(cfg.initial_option_contracts)
        self._pos = OpenPosition(
            side=side,
            strike=k,
            entry_bar_index=index,
            entry_time=ny,
            entry_px=entry,
            contracts=qty,
            entry_strategy_variant="gamma_pro",
            entry_underlying_px=und,
        )
        self._trades_today[session_d] += 1
        out.intents.append(
            TradeIntent(
                kind=intent_kind,
                underlying=cfg.symbol,
                strike=k,
                right=right,  # type: ignore[arg-type]
                contracts=qty,
                reason=reason,
            )
        )
        out.entry_snapshot = {
            "strategy_variant": "gamma_pro",
            "entry_strategy_variant": "gamma_pro",
            "side": side,
            "signal": signal,
            "strike": k,
            "entry_px": entry,
            "theoretical": theo,
            "contracts": qty,
            "und_px": und,
            "leader_gate": leader_info,
            "pro_market_regime": market_regime,
            "vwap": vwap,
            "vol_spike": vol_spike,
        }
        log("enter_gamma_pro", side=side, signal=signal, strike=k, entry_px=entry, und=und, leader_gate=leader_info)
        return out

    def _process_opening_orb_retest_pro_bar(self, index: int, all_bars: Sequence[Bar]) -> BarProcessResult:
        """开盘区间回踩突破 Pro：确认 ORB 后等待回踩再做单腿方向交易。"""
        cfg = self.cfg
        strategy_id = str(getattr(cfg, "strategy_variant", "opening_orb_retest_pro") or "opening_orb_retest_pro").strip().lower()
        tz = cfg.assume_bars_timezone
        out = BarProcessResult()
        bar = all_bars[index]
        session_d = ny_date(bar.date, tz)
        if self._by_date is None:
            self.prepare(all_bars)
        assert self._by_date is not None and self._sorted_dates is not None
        prior_d = prior_trading_date_with_data(self._sorted_dates, session_d)
        prior_day_bars: list[Bar] = self._by_date.get(prior_d, []) if prior_d else []
        today_all: list[Bar] = self._by_date.get(session_d, [])
        today_sofar = [b for b in today_all if b.date <= bar.date]
        levels = build_key_levels(
            session_date=session_d,
            prior_day_bars=prior_day_bars,
            today_bars_before_now=today_sofar,
            cfg=cfg,
            tz_name=tz,
            spot_for_psych=float(bar.close),
        )
        ny = to_ny(bar.date, tz)
        slip = float(cfg.option_slippage_pct)
        spot = float(bar.close)

        def log(msg: str, **extra: Any) -> None:
            if cfg.log_decisions:
                out.logs.append(DecisionLogEntry(index, ny.isoformat(), msg, extra))

        if not is_within_rth(bar.date, cfg, tz):
            log("skip_not_rth")
            return out

        if self._pos is not None:
            if self._pos.side not in ("long_call", "long_put"):
                log("orb_retest_unexpected_position", side=self._pos.side)
                return out
            pos = self._pos
            right = "call" if self._pos.side == "long_call" else "put"
            mark_raw = synthetic_option_price_at_bar(
                all_bars, index, strike=pos.strike, right=right, session_date=session_d, cfg=cfg, tz_name=tz
            )
            lb = getattr(self, "option_live_bid", None)
            ll = getattr(self, "option_live_last", None)
            mark_tp, mark_sl, live_on = _single_leg_marks_tp_sl(mark_raw, slip, lb, ll, synthetic_baseline="discounted")
            reason, detail = (
                evaluate_orb_retest_exit(pos, mark_tp, ny, cfg, tz, mark_sl=mark_sl)
                if live_on
                else evaluate_orb_retest_exit(pos, mark_tp, ny, cfg, tz)
            )
            if reason == "hold":
                invalidated, invalid_detail, _ = _pro_strategy_invalidation(pos, today_sofar, cfg)
                if invalidated:
                    reason, detail = "strategy_invalidated", invalid_detail
            if reason != "hold":
                exit_px = max(0.0, mark_tp if live_on else float(mark_raw) * (1.0 - slip))
                out.close_position = True
                out.close_reason = f"{reason}:{detail}"
                out.exit_snapshot = {
                    "entry_strategy_variant": getattr(pos, "entry_strategy_variant", "") or strategy_id,
                    "side": pos.side,
                    "strike": pos.strike,
                    "entry_px": pos.entry_px,
                    "exit_px": exit_px,
                    "contracts": pos.contracts,
                    "mark_mid": mark_raw,
                    "mark_tp": mark_tp,
                    "mark_sl": mark_sl,
                    "entry_underlying_px": pos.entry_underlying_px,
                }
                log("exit_orb_retest", reason=reason, detail=detail, mark_tp=mark_tp, mark_sl=mark_sl)
                self._pos = None
            else:
                log(
                    "hold_orb_retest",
                    R=(mark_tp - pos.entry_px) / max(pos.entry_px, 1e-12),
                    mark_tp=mark_tp,
                    mark_sl=mark_sl,
                )
            return out

        if self._trades_today[session_d] >= int(cfg.max_trades_per_day):
            log("skip_max_trades_day")
            return out
        start_s = str(getattr(cfg, "orb_retest_entry_start_hhmm_et", "09:36") or "09:36")
        end_s = str(getattr(cfg, "orb_retest_entry_end_hhmm_et", "10:15") or "10:15")
        force_close_s = str(getattr(cfg, "orb_retest_force_close_hhmm_et", "15:45") or "15:45")
        if not is_within_et_hhmm_interval(ny, start_s, end_s):
            log("skip_orb_retest_entry_window", start=start_s, end=end_s)
            return out
        if is_at_or_after_et_hhmm(ny, force_close_s):
            log("skip_orb_retest_past_force_close", force_close=force_close_s)
            return out

        open_minutes = max(1, int(getattr(cfg, "orb_retest_opening_range_minutes", 5) or 5))
        rth_sofar = _rth_bars_until(today_all, current_ny=ny, session_date=session_d, cfg=cfg, tz_name=tz)
        opening_bars = _opening_range_bars(rth_sofar, session_date=session_d, cfg=cfg, minutes=open_minutes, tz_name=tz)
        if len(opening_bars) < open_minutes:
            log("skip_orb_retest_opening_range_wait", bars=len(opening_bars), required=open_minutes)
            return out
        opening_high = max(float(b.high) for b in opening_bars)
        opening_low = min(float(b.low) for b in opening_bars)
        if strategy_id == "oa_orb_60m_0dte":
            min_range_pct = max(0.0, float(getattr(cfg, "oa_orb_min_range_pct", 0.002) or 0.0))
            range_pct = (opening_high - opening_low) / max(abs(opening_low), 1e-12)
            if range_pct < min_range_pct:
                log("skip_oa_orb_range", range_pct=range_pct, min_range_pct=min_range_pct)
                return out
        buffer_pct = max(0.0, float(getattr(cfg, "orb_retest_breakout_buffer_pct", 0.0002) or 0.0))
        tolerance_pct = max(0.0, float(getattr(cfg, "orb_retest_retest_tolerance_pct", 0.0008) or 0.0))
        confirm_bars = max(1, int(getattr(cfg, "orb_retest_breakout_confirm_bars", 2) or 1))
        current_idx = len(rth_sofar) - 1
        direction: str | None = None
        breakout_idx: int | None = None
        retest_detail: dict[str, Any] = {}
        search_start = max(open_minutes, current_idx - 5)
        for candidate_idx in range(current_idx - 1, search_start - 1, -1):
            candidate = rth_sofar[candidate_idx]
            if float(candidate.close) >= opening_high * (1.0 + buffer_pct):
                confirmed = _breakout_confirmed_after_hold(
                    rth_sofar, candidate_idx, level=opening_high, direction="up", buffer_pct=buffer_pct, confirm_bars=confirm_bars
                )
                current_low = float(bar.low)
                current_close = float(bar.close)
                touched = current_low <= opening_high * (1.0 + tolerance_pct) and current_low >= opening_high * (1.0 - tolerance_pct)
                held = current_close >= opening_high * (1.0 + buffer_pct)
                if confirmed and touched and held:
                    direction, breakout_idx = "bullish", candidate_idx
                    retest_detail = {"level": opening_high, "breakout_idx": candidate_idx, "retest_low": current_low, "retest_close": current_close}
                    break
            if float(candidate.close) <= opening_low * (1.0 - buffer_pct):
                confirmed = _breakout_confirmed_after_hold(
                    rth_sofar, candidate_idx, level=opening_low, direction="down", buffer_pct=buffer_pct, confirm_bars=confirm_bars
                )
                current_high = float(bar.high)
                current_close = float(bar.close)
                touched = current_high >= opening_low * (1.0 - tolerance_pct) and current_high <= opening_low * (1.0 + tolerance_pct)
                held = current_close <= opening_low * (1.0 - buffer_pct)
                if confirmed and touched and held:
                    direction, breakout_idx = "bearish", candidate_idx
                    retest_detail = {"level": opening_low, "breakout_idx": candidate_idx, "retest_high": current_high, "retest_close": current_close}
                    break
        if direction is None or breakout_idx is None:
            log("skip_orb_retest_no_confirmed_retest", opening_high=opening_high, opening_low=opening_low)
            return out

        volume_ratio = _volume_ratio_to_recent(rth_sofar, cfg)
        volume_min = max(0.0, float(getattr(cfg, "orb_retest_volume_ratio_min", 1.2) or 0.0))
        volume_ok = volume_ratio is not None and float(volume_ratio) >= volume_min
        if not volume_ok:
            log("skip_orb_retest_volume", volume_ratio=volume_ratio, volume_ratio_min=volume_min)
            return out
        vwap = _today_vwap(rth_sofar)
        vwap_tol = max(0.0, float(getattr(cfg, "orb_retest_vwap_tolerance_pct", 0.0003) or 0.0))
        vwap_ok = vwap is not None and ((direction == "bullish" and spot >= float(vwap) * (1.0 + vwap_tol)) or (direction == "bearish" and spot <= float(vwap) * (1.0 - vwap_tol)))
        if not vwap_ok:
            log("skip_orb_retest_vwap", direction=direction, vwap=vwap, spot=spot, tolerance=vwap_tol)
            return out
        max_chase = max(0.0, float(getattr(cfg, "orb_retest_max_chase_pct", 0.0015) or 0.0))
        level = opening_high if direction == "bullish" else opening_low
        chase_pct = abs(spot - level) / max(abs(level), 1e-12)
        if max_chase > 0 and chase_pct > max_chase:
            log("skip_orb_retest_chase", chase_pct=chase_pct, max_chase_pct=max_chase, level=level, spot=spot)
            return out
        overheated, overheat_move = _direction_overheated(
            rth_sofar, current_idx, side="long_call" if direction == "bullish" else "long_put",
            lookback=max(1, int(getattr(cfg, "orb_retest_overheat_lookback_bars", 3) or 3)),
            move_pct=max(0.0, float(getattr(cfg, "orb_retest_overheat_move_pct", 0.003) or 0.0)),
        )
        if overheated:
            log("skip_orb_retest_overheat", move_pct=overheat_move)
            return out
        side = "long_call" if direction == "bullish" else "long_put"
        market_ok, market_regime = _pro_market_regime_gate(rth_sofar, side=side, cfg=cfg)
        if not market_ok:
            log("skip_orb_retest_market_regime", **market_regime)
            return out

        right = "call" if direction == "bullish" else "put"
        intent_kind = TradeIntentKind.BUY_CALL if right == "call" else TradeIntentKind.BUY_PUT
        otm_steps = int(getattr(cfg, "orb_retest_call_otm_steps" if right == "call" else "orb_retest_put_otm_steps", 0) or 0)
        strike = select_strike(spot, right, strike_step=cfg.strike_step, otm_steps=max(0, otm_steps))
        theo = synthetic_option_price_at_bar(all_bars, index, strike=strike, right=right, session_date=session_d, cfg=cfg, tz_name=tz)
        entry = theo * (1.0 + slip)
        qty = int(cfg.initial_option_contracts)
        self._pos = OpenPosition(side=side, strike=strike, entry_bar_index=index, entry_time=ny, entry_px=entry, contracts=qty, entry_strategy_variant=strategy_id, entry_underlying_px=spot)
        self._trades_today[session_d] += 1
        out.intents.append(TradeIntent(kind=intent_kind, underlying=cfg.symbol, strike=strike, right=right, contracts=qty, reason=strategy_id))
        out.entry_snapshot = {
            "strategy_variant": strategy_id,
            "entry_strategy_variant": strategy_id,
            "side": side,
            "signal": "bullish_orb_retest" if direction == "bullish" else "bearish_orb_retest",
            "strike": strike,
            "entry_px": entry,
            "theoretical": theo,
            "contracts": qty,
            "und_px": spot,
            "opening_range_high": opening_high,
            "opening_range_low": opening_low,
            "opening_range_minutes": open_minutes,
            "breakout_confirmed": True,
            "pullback_confirmed": True,
            "retest": retest_detail,
            "volume_confirmed": True,
            "volume_ratio": volume_ratio,
            "vwap_direction_ok": True,
            "vwap": vwap,
            "chase_pct": chase_pct,
            "overheat_move_pct": overheat_move,
            "market_regime_ok": True,
            "pro_market_regime": market_regime,
        }
        log("enter_opening_orb_retest_pro" if strategy_id == "opening_orb_retest_pro" else "enter_oa_orb_60m_0dte", side=side, strike=strike, entry_px=entry, **retest_detail)
        return out

    def _process_morning_directional_bar(self, index: int, all_bars: Sequence[Bar]) -> BarProcessResult:
        cfg = self.cfg
        tz = cfg.assume_bars_timezone
        out = BarProcessResult()
        bar = all_bars[index]
        session_d = ny_date(bar.date, tz)

        if self._by_date is None:
            self.prepare(all_bars)

        assert self._by_date is not None and self._sorted_dates is not None
        prior_d = prior_trading_date_with_data(self._sorted_dates, session_d)
        prior_day_bars: list[Bar] = self._by_date.get(prior_d, []) if prior_d else []
        today_all: list[Bar] = self._by_date.get(session_d, [])
        today_sofar = [b for b in today_all if b.date <= bar.date]

        levels = build_key_levels(
            session_date=session_d,
            prior_day_bars=prior_day_bars,
            today_bars_before_now=today_sofar,
            cfg=cfg,
            tz_name=tz,
            spot_for_psych=float(bar.close),
        )
        prev_close = levels.prev_close
        prev_close_source = levels.prev_close_source

        def log(msg: str, **extra: Any) -> None:
            if cfg.log_decisions:
                out.logs.append(
                    DecisionLogEntry(
                        bar_index=index,
                        as_of=to_ny(bar.date, tz).isoformat(),
                        message=msg,
                        extra=extra,
                    )
                )

        if not is_within_rth(bar.date, cfg, tz):
            log("skip_not_rth")
            return out

        ny = to_ny(bar.date, tz)
        slip = float(cfg.option_slippage_pct)
        variant = str(getattr(cfg, "strategy_variant", "reaction_zone") or "reaction_zone").strip().lower()

        if self._pos is not None:
            if self._pos.side == "strangle":
                log("directional_mode_unexpected_strangle")
                return out
            if self._pos.side not in ("long_call", "long_put"):
                log("directional_mode_unexpected_position", side=self._pos.side)
                return out
            pos = self._pos
            right = "call" if pos.side == "long_call" else "put"
            mark_raw = synthetic_option_price_at_bar(
                all_bars,
                index,
                strike=pos.strike,
                right=right,
                session_date=session_d,
                cfg=cfg,
                tz_name=tz,
            )
            lb = getattr(self, "option_live_bid", None)
            ll = getattr(self, "option_live_last", None)
            mark_tp, mark_sl, live_on = _single_leg_marks_tp_sl(
                mark_raw, slip, lb, ll, synthetic_baseline="discounted"
            )
            reason, detail = evaluate_morning_directional_exit(
                pos, mark_tp, ny, cfg, tz, mark_sl=mark_sl
            )
            if reason != "hold":
                if live_on:
                    lim = mark_sl if reason == "stop_loss" else mark_tp
                else:
                    lim = float(mark_raw) * (1.0 - slip)
                exit_px = max(0.0, lim)
                out.close_position = True
                out.close_reason = f"{reason}:{detail}"
                out.exit_snapshot = {
                    "entry_strategy_variant": getattr(pos, "entry_strategy_variant", "") or "morning_directional",
                    "side": pos.side,
                    "strike": pos.strike,
                    "entry_px": pos.entry_px,
                    "exit_px": exit_px,
                    "contracts": pos.contracts,
                    "mark_mid": mark_raw,
                    "mark_tp": mark_tp,
                    "mark_sl": mark_sl,
                }
                log("exit", reason=reason, detail=detail, mark_tp=mark_tp, mark_sl=mark_sl, exit_px=exit_px)
                self._pos = None
            else:
                log(
                    "hold_directional",
                    mark_tp=mark_tp,
                    mark_sl=mark_sl,
                    R=(mark_tp - pos.entry_px) / max(pos.entry_px, 1e-12),
                )
            return out

        if self._trades_today[session_d] >= int(cfg.max_trades_per_day):
            log("skip_max_trades_day")
            return out

        fc_s = str(getattr(cfg, "strangle_force_close_hhmm_et", "12:00") or "12:00")
        if is_at_or_after_et_hhmm(ny, fc_s):
            log("skip_directional_past_force_close", ny=ny.isoformat(), force_close_et=fc_s)
            return out

        start_s = str(getattr(cfg, "strangle_entry_start_hhmm_et", "09:35") or "09:35")
        end_s = str(getattr(cfg, "strangle_entry_end_hhmm_et", "10:00") or "10:00")
        if not is_within_et_hhmm_interval(ny, start_s, end_s):
            log("skip_directional_entry_window", ny=ny.isoformat(), start=start_s, end=end_s)
            return out

        if prev_close is None or prev_close <= 0:
            log("skip_directional_no_prev_close")
            return out

        und = _underlying_px_strangle(bar, str(getattr(cfg, "strangle_underlying_field", "low") or "low"))
        denom_prev_close = max(float(prev_close), 1e-12)
        chg = (und - float(prev_close)) / denom_prev_close
        down_thr = float(getattr(cfg, "directional_down_pct", 0.01))
        up_thr = float(getattr(cfg, "directional_up_pct", 0.01))
        qty = int(cfg.initial_option_contracts)

        if chg <= -down_thr:
            k = select_strike(und, "call", strike_step=cfg.strike_step, otm_steps=int(cfg.call_strikes_otm))
            theo = synthetic_option_price_at_bar(
                all_bars, index, strike=k, right="call", session_date=session_d, cfg=cfg, tz_name=tz
            )
            entry = theo * (1.0 + slip)
            self._pos = OpenPosition(
                side="long_call",
                strike=k,
                entry_bar_index=index,
                entry_time=ny,
                entry_px=entry,
                contracts=qty,
                entry_strategy_variant="morning_directional",
            )
            self._trades_today[session_d] += 1
            out.intents.append(
                TradeIntent(
                    kind=TradeIntentKind.BUY_CALL,
                    underlying=cfg.symbol,
                    strike=k,
                    right="call",
                    contracts=qty,
                    reason="morning_directional_call",
                )
            )
            out.entry_snapshot = {
                "strategy_variant": "morning_directional",
                "entry_strategy_variant": "morning_directional",
                "side": "long_call",
                "strike": k,
                "entry_px": entry,
                "theoretical": theo,
                "contracts": qty,
                "und_px": und,
                "prev_close": float(prev_close),
                "prev_close_source": prev_close_source,
                "chg_from_prev_close": chg,
            }
            log(
                "enter_directional_call",
                strike=k,
                entry_px=entry,
                chg=chg,
                down_thr=-down_thr,
                prev_close=prev_close,
                prev_close_source=prev_close_source,
            )
            return out

        if chg >= up_thr:
            k = select_strike(und, "put", strike_step=cfg.strike_step, otm_steps=int(cfg.put_strikes_otm))
            theo = synthetic_option_price_at_bar(
                all_bars, index, strike=k, right="put", session_date=session_d, cfg=cfg, tz_name=tz
            )
            entry = theo * (1.0 + slip)
            self._pos = OpenPosition(
                side="long_put",
                strike=k,
                entry_bar_index=index,
                entry_time=ny,
                entry_px=entry,
                contracts=qty,
                entry_strategy_variant="morning_directional",
            )
            self._trades_today[session_d] += 1
            out.intents.append(
                TradeIntent(
                    kind=TradeIntentKind.BUY_PUT,
                    underlying=cfg.symbol,
                    strike=k,
                    right="put",
                    contracts=qty,
                    reason="morning_directional_put",
                )
            )
            out.entry_snapshot = {
                "strategy_variant": "morning_directional",
                "entry_strategy_variant": "morning_directional",
                "side": "long_put",
                "strike": k,
                "entry_px": entry,
                "theoretical": theo,
                "contracts": qty,
                "und_px": und,
                "prev_close": float(prev_close),
                "prev_close_source": prev_close_source,
                "chg_from_prev_close": chg,
            }
            log(
                "enter_directional_put",
                strike=k,
                entry_px=entry,
                chg=chg,
                up_thr=up_thr,
                prev_close=prev_close,
                prev_close_source=prev_close_source,
            )
            return out

        log(
            "skip_directional_threshold",
            chg=chg,
            down_trigger=-down_thr,
            up_trigger=up_thr,
            und=und,
            prev_close=prev_close,
            prev_close_source=prev_close_source,
        )
        return out

    def _process_morning_strangle_bar(self, index: int, all_bars: Sequence[Bar]) -> BarProcessResult:
        cfg = self.cfg
        tz = cfg.assume_bars_timezone
        out = BarProcessResult()
        bar = all_bars[index]
        session_d = ny_date(bar.date, tz)

        if self._by_date is None:
            self.prepare(all_bars)

        assert self._by_date is not None and self._sorted_dates is not None
        prior_d = prior_trading_date_with_data(self._sorted_dates, session_d)
        prior_day_bars: list[Bar] = self._by_date.get(prior_d, []) if prior_d else []
        today_all: list[Bar] = self._by_date.get(session_d, [])
        today_sofar = [b for b in today_all if b.date <= bar.date]

        levels = build_key_levels(
            session_date=session_d,
            prior_day_bars=prior_day_bars,
            today_bars_before_now=today_sofar,
            cfg=cfg,
            tz_name=tz,
            spot_for_psych=float(bar.close),
        )
        prev_close = levels.prev_close
        prev_close_source = levels.prev_close_source

        def log(msg: str, **extra: Any) -> None:
            if cfg.log_decisions:
                out.logs.append(
                    DecisionLogEntry(
                        bar_index=index,
                        as_of=to_ny(bar.date, tz).isoformat(),
                        message=msg,
                        extra=extra,
                    )
                )

        if not is_within_rth(bar.date, cfg, tz):
            log("skip_not_rth")
            return out

        ny = to_ny(bar.date, tz)
        slip = float(cfg.option_slippage_pct)
        variant = str(getattr(cfg, "strategy_variant", "reaction_zone") or "reaction_zone").strip().lower()

        if self._pos is not None:
            if self._pos.side != "strangle":
                log("strangle_mode_unexpected_position", side=self._pos.side)
                return out
            pos = self._pos
            call_active = bool(getattr(pos, "strangle_call_active", True))
            put_active = bool(getattr(pos, "strangle_put_active", True))
            mark_c_syn = synthetic_option_price_at_bar(
                all_bars, index, strike=pos.call_strike, right="call", session_date=session_d, cfg=cfg, tz_name=tz
            )
            mark_p_syn = synthetic_option_price_at_bar(
                all_bars, index, strike=pos.put_strike, right="put", session_date=session_d, cfg=cfg, tz_name=tz
            )
            live_b = getattr(self, "strangle_live_leg_bids", None)
            live_l = getattr(self, "strangle_live_leg_lasts", None)
            applied_c_b = applied_c_l = applied_p_b = applied_p_l = False
            raw_c_tp = float(mark_c_syn)
            raw_p_tp = float(mark_p_syn)
            raw_c_sl = 0.0
            raw_p_sl = 0.0
            if isinstance(live_b, (tuple, list)) and len(live_b) >= 2:
                b_c, b_p = live_b[0], live_b[1]
                if call_active and b_c is not None and float(b_c) > 0:
                    raw_c_tp = float(b_c)
                    applied_c_b = True
                if put_active and b_p is not None and float(b_p) > 0:
                    raw_p_tp = float(b_p)
                    applied_p_b = True
            if isinstance(live_l, (tuple, list)) and len(live_l) >= 2:
                l_c, l_p = live_l[0], live_l[1]
                if call_active and l_c is not None and float(l_c) > 0:
                    raw_c_sl = float(l_c)
                    applied_c_l = True
                if put_active and l_p is not None and float(l_p) > 0:
                    raw_p_sl = float(l_p)
                    applied_p_l = True
            call_tp = max(0.0, float(raw_c_tp) if applied_c_b else float(raw_c_tp) * (1.0 - slip))
            put_tp = max(0.0, float(raw_p_tp) if applied_p_b else float(raw_p_tp) * (1.0 - slip))
            call_sl = max(0.0, float(raw_c_sl)) if applied_c_l else 0.0
            put_sl = max(0.0, float(raw_p_sl)) if applied_p_l else 0.0
            reason, detail, leg_close = evaluate_strangle_exit(pos, call_tp, put_tp, call_sl, put_sl, ny, cfg, tz)
            if reason == "hold" and variant == "morning_strangle_pro":
                invalidated, invalid_detail, invalid_leg = _pro_strategy_invalidation(pos, today_sofar, cfg)
                if invalidated:
                    reason, detail, leg_close = "strategy_invalidated", invalid_detail, invalid_leg
            if reason != "hold":
                out.close_position = True
                out.close_reason = f"{reason}:{detail}"
                if leg_close == "none":
                    close_call = bool(getattr(pos, "strangle_call_active", True))
                    close_put = bool(getattr(pos, "strangle_put_active", True))
                elif leg_close == "call":
                    close_call, close_put = True, False
                else:
                    close_call, close_put = False, True
                out.exit_snapshot = {
                    "entry_strategy_variant": getattr(pos, "entry_strategy_variant", "") or variant,
                    "side": "strangle",
                    "call_strike": pos.call_strike,
                    "put_strike": pos.put_strike,
                    "entry_px": pos.entry_px,
                    "call_entry_px": pos.call_entry_px,
                    "put_entry_px": pos.put_entry_px,
                    "strangle_original_entry_px": _strangle_original_cost(pos),
                    "strangle_realized_exit_px": float(getattr(pos, "strangle_realized_exit_px", 0.0) or 0.0),
                    "exit_px": (call_tp if close_call else 0.0) + (put_tp if close_put else 0.0),
                    "call_exit_px": call_tp if close_call else 0.0,
                    "put_exit_px": put_tp if close_put else 0.0,
                    "contracts": pos.contracts,
                    "mark_call_mid": mark_c_syn,
                    "mark_put_mid": mark_p_syn,
                    "mark_call_tp": call_tp,
                    "mark_put_tp": put_tp,
                    "mark_call_sl": call_sl,
                    "mark_put_sl": put_sl,
                    "close_call": close_call,
                    "close_put": close_put,
                    "strangle_partial_leg": leg_close,
                    "entry_underlying_px": pos.entry_underlying_px,
                    "peak_return": pos.peak_return,
                }
                log(
                    "exit",
                    reason=reason,
                    detail=detail,
                    call_tp=call_tp,
                    put_tp=put_tp,
                    call_sl=call_sl,
                    put_sl=put_sl,
                    R=_strangle_combo_r(pos, call_tp, put_tp),
                    strangle_partial_leg=leg_close,
                )
                if leg_close == "none":
                    self._pos = None
            else:
                log(
                    "hold_strangle",
                    call_tp=call_tp,
                    put_tp=put_tp,
                    call_sl=call_sl,
                    put_sl=put_sl,
                    R=_strangle_combo_r(pos, call_tp, put_tp),
                )
            return out

        if self._trades_today[session_d] >= int(cfg.max_trades_per_day):
            log("skip_max_trades_day")
            return out

        fc_s = str(getattr(cfg, "strangle_force_close_hhmm_et", "12:00") or "12:00")
        if is_at_or_after_et_hhmm(ny, fc_s):
            log("skip_strangle_past_force_close", ny=ny.isoformat(), force_close_et=fc_s)
            return out

        start_s = str(getattr(cfg, "strangle_entry_start_hhmm_et", "09:35") or "09:35")
        end_s = str(getattr(cfg, "strangle_entry_end_hhmm_et", "10:00") or "10:00")
        if not is_within_et_hhmm_interval(ny, start_s, end_s):
            log("skip_strangle_entry_window", ny=ny.isoformat(), start=start_s, end=end_s)
            return out

        if prev_close is None or prev_close <= 0:
            log("skip_strangle_no_prev_close")
            return out

        is_pro = variant == "morning_strangle_pro"
        und_field = (
            str(getattr(cfg, "strangle_pro_underlying_field", "close") or "close")
            if is_pro
            else str(getattr(cfg, "strangle_underlying_field", "low") or "low")
        )
        und = _underlying_px_strangle(bar, und_field)
        denom_prev_close = max(float(prev_close), 1e-12)
        chg = (und - float(prev_close)) / denom_prev_close
        call_steps = int(cfg.call_strikes_otm)
        put_steps = int(cfg.put_strikes_otm)
        entry_extra: dict[str, Any] = {"strategy_variant": variant}
        entry_log_message = "enter_strangle"
        intent_reason = "morning_strangle"
        if is_pro:
            open_minutes = max(1, int(getattr(cfg, "strangle_pro_opening_range_minutes", 5) or 5))
            minutes_open = minutes_since_rth_open(bar.date, cfg, tz)
            if minutes_open is None or float(minutes_open) < float(open_minutes):
                log(
                    "skip_strangle_pro_opening_range_wait",
                    minutes_since_open=minutes_open,
                    required_minutes=open_minutes,
                )
                return out
            rth_sofar = _rth_bars_until(today_all, current_ny=ny, session_date=session_d, cfg=cfg, tz_name=tz)
            opening_bars = _opening_range_bars(
                rth_sofar,
                session_date=session_d,
                cfg=cfg,
                minutes=open_minutes,
                tz_name=tz,
            )
            if not opening_bars:
                log("skip_strangle_pro_no_opening_range", required_minutes=open_minutes)
                return out
            opening_high = max(float(b.high) for b in opening_bars)
            opening_low = min(float(b.low) for b in opening_bars)
            opening_width_pct = (opening_high - opening_low) / denom_prev_close
            min_width = max(0.0, float(getattr(cfg, "strangle_pro_min_opening_range_pct", 0.0) or 0.0))
            max_width = max(0.0, float(getattr(cfg, "strangle_pro_max_opening_range_pct", 0.012) or 0.0))
            if min_width > 0 and opening_width_pct < min_width:
                log(
                    "skip_strangle_pro_opening_range_narrow",
                    opening_width_pct=opening_width_pct,
                    min_opening_range_pct=min_width,
                    opening_high=opening_high,
                    opening_low=opening_low,
                )
                return out
            if max_width > 0 and opening_width_pct > max_width:
                log(
                    "skip_strangle_pro_opening_range_wide",
                    opening_width_pct=opening_width_pct,
                    max_opening_range_pct=max_width,
                    opening_high=opening_high,
                    opening_low=opening_low,
                )
                return out
            breakout_buffer = max(0.0, float(getattr(cfg, "strangle_pro_breakout_buffer_pct", 0.0002) or 0.0))
            reclaim_pct = max(0.0, float(getattr(cfg, "strangle_pro_false_break_reclaim_pct", 0.0) or 0.0))
            reclaim = _false_break_reclaim(
                bar,
                high_level=opening_high,
                low_level=opening_low,
                buffer_pct=breakout_buffer,
                reclaim_pct=reclaim_pct,
            )
            if reclaim:
                log(
                    "skip_strangle_pro_false_break_reclaim",
                    reason=reclaim,
                    opening_high=opening_high,
                    opening_low=opening_low,
                    close=float(bar.close),
                    high=float(bar.high),
                    low=float(bar.low),
                )
                return out
            vwap = _today_vwap(rth_sofar)
            vwap_max_dev = max(0.0, float(getattr(cfg, "strangle_pro_vwap_max_deviation_pct", 0.006) or 0.0))
            vwap_deviation_pct = abs(und - float(vwap)) / max(float(vwap), 1e-12) if vwap is not None and float(vwap) > 0 else None
            if vwap_deviation_pct is not None and vwap_max_dev > 0 and float(vwap_deviation_pct) > vwap_max_dev:
                log(
                    "skip_strangle_pro_vwap_deviation",
                    vwap=vwap,
                    vwap_deviation_pct=vwap_deviation_pct,
                    max_vwap_deviation_pct=vwap_max_dev,
                    und=und,
                )
                return out
            volume_ratio = _volume_ratio_to_recent(rth_sofar, cfg)
            vol_min = max(0.0, float(getattr(cfg, "strangle_pro_volume_ratio_min", 1.0) or 0.0))
            if volume_ratio is not None and vol_min > 0 and float(volume_ratio) < vol_min:
                log(
                    "skip_strangle_pro_volume_ratio",
                    volume_ratio=volume_ratio,
                    volume_ratio_min=vol_min,
                )
                return out
            rth_open = _first_rth_open_of_day(rth_sofar, session_d, cfg, tz)
            direction, confidence, signal_detail = _strangle_pro_direction_signal(
                spot=und,
                opening_high=opening_high,
                opening_low=opening_low,
                prev_close=float(prev_close),
                rth_open=rth_open,
                vwap=vwap,
                volume_ratio=volume_ratio,
                cfg=cfg,
            )
            threshold = max(0.0, float(getattr(cfg, "strangle_pro_direction_confidence_threshold", 0.60) or 0.0))
            if direction is None or confidence < threshold:
                log(
                    "skip_strangle_pro_direction_confidence",
                    direction=direction,
                    confidence=confidence,
                    threshold=threshold,
                    signal=signal_detail,
                    und=und,
                    prev_close=prev_close,
                    prev_close_source=prev_close_source,
                    chg=chg,
                )
                return out
            dynamic_bias_detail: dict[str, Any] | None = None
            direction_before_dynamic = direction
            adjusted_direction, dynamic_bias_detail = _strangle_pro_dynamic_bias(
                direction=direction,
                spot=und,
                opening_high=opening_high,
                opening_low=opening_low,
                prev_close=float(prev_close),
                rth_open=rth_open,
                vwap=vwap,
                minutes_from_open=minutes_open,
                volume_ratio=volume_ratio,
                cfg=cfg,
            )
            if adjusted_direction is None:
                log(
                    "skip_strangle_pro_dynamic_bias_not_confirmed",
                    direction=direction,
                    dynamic_bias=dynamic_bias_detail,
                    und=und,
                    prev_close=prev_close,
                    prev_close_source=prev_close_source,
                    chg=chg,
                )
                return out
            direction = adjusted_direction
            if dynamic_bias_detail.get("changed"):
                log("strangle_pro_dynamic_bias_flip", **dynamic_bias_detail)
            confirm_bars = max(0, int(getattr(cfg, "strangle_pro_breakout_confirm_bars", 1) or 0))
            confirmed = _breakout_confirmed_after_hold(
                rth_sofar,
                len(rth_sofar) - 1,
                level=opening_high if direction == "bullish" else opening_low,
                direction="up" if direction == "bullish" else "down",
                buffer_pct=breakout_buffer,
                confirm_bars=confirm_bars,
            )
            if not confirmed:
                log(
                    "skip_strangle_pro_breakout_confirm",
                    direction=direction,
                    confirm_bars=confirm_bars,
                    opening_high=opening_high,
                    opening_low=opening_low,
                    und=und,
                )
                return out
            overheat_lookback = max(1, int(getattr(cfg, "strangle_pro_overheat_lookback_bars", 3) or 3))
            overheat_move = max(0.0, float(getattr(cfg, "strangle_pro_overheat_move_pct", 0.003) or 0.0))
            overheated, overheat_move_pct = _direction_overheated(
                rth_sofar,
                len(rth_sofar) - 1,
                side=direction,
                lookback=overheat_lookback,
                move_pct=overheat_move,
            )
            if overheated:
                log(
                    "skip_strangle_pro_overheat",
                    direction=direction,
                    lookback_bars=overheat_lookback,
                    move_pct=overheat_move_pct,
                    max_move_pct=overheat_move,
                )
                return out
            market_ok, market_regime = _pro_market_regime_gate(
                rth_sofar,
                side=direction,
                cfg=cfg,
            )
            if not market_ok:
                log("skip_strangle_pro_market_regime", direction=direction, **market_regime)
                return out
            near_steps = max(0, int(getattr(cfg, "strangle_pro_near_leg_otm_steps", 1) or 0))
            far_steps = max(0, int(getattr(cfg, "strangle_pro_far_leg_otm_steps", 7) or 0))
            if far_steps < near_steps:
                log("skip_strangle_pro_invalid_steps", near_steps=near_steps, far_steps=far_steps)
                return out
            if direction == "bullish":
                call_steps, put_steps = near_steps, far_steps
            else:
                call_steps, put_steps = far_steps, near_steps
            entry_extra.update(
                {
                    "strategy_variant": "morning_strangle_pro",
                    "strangle_pro_direction": direction,
                    "strangle_pro_direction_before_dynamic_bias": direction_before_dynamic,
                    "strangle_pro_confidence": confidence,
                    "strangle_pro_signal": signal_detail,
                    "strangle_pro_dynamic_bias": dynamic_bias_detail,
                    "opening_range_high": opening_high,
                    "opening_range_low": opening_low,
                    "opening_range_width_pct": opening_width_pct,
                    "rth_open": rth_open,
                    "vwap": vwap,
                    "vwap_deviation_pct": vwap_deviation_pct,
                    "volume_ratio": volume_ratio,
                    "breakout_confirm_bars": confirm_bars,
                    "overheat_move_pct": overheat_move_pct,
                    "pro_market_regime": market_regime,
                    "near_leg_otm_steps": near_steps,
                    "far_leg_otm_steps": far_steps,
                }
            )
            entry_log_message = "enter_strangle_pro"
            intent_reason = "morning_strangle_pro"
        else:
            rng = float(getattr(cfg, "strangle_range_pct", 0.003))
            if abs(chg) > rng:
                log(
                    "skip_strangle_range",
                    chg=chg,
                    max_abs=rng,
                    und=und,
                    prev_close=prev_close,
                    prev_close_source=prev_close_source,
                )
                return out

        kc = select_strike(und, "call", strike_step=cfg.strike_step, otm_steps=call_steps)
        kp = select_strike(und, "put", strike_step=cfg.strike_step, otm_steps=put_steps)
        theo_c = synthetic_option_price_at_bar(
            all_bars, index, strike=kc, right="call", session_date=session_d, cfg=cfg, tz_name=tz
        )
        theo_p = synthetic_option_price_at_bar(
            all_bars, index, strike=kp, right="put", session_date=session_d, cfg=cfg, tz_name=tz
        )
        call_entry = theo_c * (1.0 + slip)
        put_entry = theo_p * (1.0 + slip)
        cost = call_entry + put_entry
        qty = int(cfg.initial_option_contracts)
        self._pos = OpenPosition(
            side="strangle",
            strike=0.0,
            call_strike=kc,
            put_strike=kp,
            entry_bar_index=index,
            entry_time=ny,
            entry_px=cost,
            call_entry_px=call_entry,
            put_entry_px=put_entry,
            strangle_original_entry_px=cost,
            contracts=qty,
            call_strikes_otm=call_steps,
            put_strikes_otm=put_steps,
            entry_strategy_variant=intent_reason,
            entry_underlying_px=und,
        )
        self._trades_today[session_d] += 1
        out.intents.append(
            TradeIntent(
                kind=TradeIntentKind.BUY_CALL,
                underlying=cfg.symbol,
                strike=kc,
                right="call",
                contracts=qty,
                reason=intent_reason,
            )
        )
        out.intents.append(
            TradeIntent(
                kind=TradeIntentKind.BUY_PUT,
                underlying=cfg.symbol,
                strike=kp,
                right="put",
                contracts=qty,
                reason=intent_reason,
            )
        )
        out.entry_snapshot = {
            "side": "strangle",
            "call_strike": kc,
            "put_strike": kp,
            "entry_px": cost,
            "call_entry_px": call_entry,
            "put_entry_px": put_entry,
            "theoretical_call": theo_c,
            "theoretical_put": theo_p,
            "contracts": qty,
            "und_px": und,
            "prev_close": float(prev_close),
            "prev_close_source": prev_close_source,
            "chg_from_prev_close": chg,
            "call_strikes_otm": call_steps,
            "put_strikes_otm": put_steps,
            **entry_extra,
            "strategy_variant": intent_reason,
            "entry_strategy_variant": intent_reason,
        }
        log(
            entry_log_message,
            call_strike=kc,
            put_strike=kp,
            call_strikes_otm=call_steps,
            put_strikes_otm=put_steps,
            cost=cost,
            und=und,
            chg=chg,
            prev_close=prev_close,
            prev_close_source=prev_close_source,
            **entry_extra,
        )
        return out

    def _process_morning_double_strangle_bar(self, index: int, all_bars: Sequence[Bar]) -> BarProcessResult:
        cfg = self.cfg
        tz = cfg.assume_bars_timezone
        out = BarProcessResult()
        bar = all_bars[index]
        session_d = ny_date(bar.date, tz)

        if self._by_date is None:
            self.prepare(all_bars)

        assert self._by_date is not None and self._sorted_dates is not None
        prior_d = prior_trading_date_with_data(self._sorted_dates, session_d)
        prior_day_bars: list[Bar] = self._by_date.get(prior_d, []) if prior_d else []
        today_all: list[Bar] = self._by_date.get(session_d, [])
        today_sofar = [b for b in today_all if b.date <= bar.date]

        levels = build_key_levels(
            session_date=session_d,
            prior_day_bars=prior_day_bars,
            today_bars_before_now=today_sofar,
            cfg=cfg,
            tz_name=tz,
            spot_for_psych=float(bar.close),
        )
        prev_close = levels.prev_close
        prev_close_source = levels.prev_close_source

        def log(msg: str, **extra: Any) -> None:
            if cfg.log_decisions:
                out.logs.append(
                    DecisionLogEntry(
                        bar_index=index,
                        as_of=to_ny(bar.date, tz).isoformat(),
                        message=msg,
                        extra=extra,
                    )
                )

        if not is_within_rth(bar.date, cfg, tz):
            log("skip_not_rth")
            return out

        ny = to_ny(bar.date, tz)
        slip = float(cfg.option_slippage_pct)

        if self._pos is not None:
            if self._pos.side != "double_strangle":
                log("double_strangle_mode_unexpected_position", side=self._pos.side)
                return out
            pos = self._pos
            active = _double_strangle_active_legs(pos)
            live_b = getattr(self, "double_strangle_live_leg_bids", None)
            live_l = getattr(self, "double_strangle_live_leg_lasts", None)
            if not isinstance(live_b, dict):
                live_b = {}
            if not isinstance(live_l, dict):
                live_l = {}
            leg_mid: dict[str, float] = {}
            leg_tp: dict[str, float] = {}
            leg_sl: dict[str, float] = {}
            live_applied: dict[str, dict[str, bool]] = {}
            for key, leg in active.items():
                strike = float(leg.get("strike") or 0.0)
                right = str(leg.get("right") or "")
                mark_syn = synthetic_option_price_at_bar(
                    all_bars, index, strike=strike, right=right, session_date=session_d, cfg=cfg, tz_name=tz
                )
                leg_mid[key] = float(mark_syn)
                b = live_b.get(key)
                l = live_l.get(key)
                b_ok = b is not None and float(b) > 0
                l_ok = l is not None and float(l) > 0
                leg_tp[key] = max(0.0, float(b) if b_ok else float(mark_syn) * (1.0 - slip))
                leg_sl[key] = max(0.0, float(l) if l_ok else 0.0)
                live_applied[key] = {"bid": bool(b_ok), "last": bool(l_ok)}

            reason, detail, leg_close = evaluate_double_strangle_exit(pos, leg_tp, leg_sl, ny, cfg, tz)
            if reason != "hold":
                out.close_position = True
                out.close_reason = f"{reason}:{detail}"
                close_keys = list(active.keys()) if leg_close == "none" else [leg_close]
                leg_exit_px = {key: float(leg_tp.get(key) or 0.0) for key in close_keys}
                out.exit_snapshot = {
                    "entry_strategy_variant": getattr(pos, "entry_strategy_variant", "") or "morning_double_strangle",
                    "side": "double_strangle",
                    "contracts": pos.contracts,
                    "entry_px": pos.entry_px,
                    "strangle_original_entry_px": _double_strangle_original_cost(pos),
                    "strangle_realized_exit_px": float(getattr(pos, "strangle_realized_exit_px", 0.0) or 0.0),
                    "double_strangle_legs": pos.double_strangle_legs,
                    "close_leg_keys": close_keys,
                    "leg_exit_px": leg_exit_px,
                    "exit_px": sum(leg_exit_px.values()),
                    "mark_leg_mid": leg_mid,
                    "mark_leg_tp": leg_tp,
                    "mark_leg_sl": leg_sl,
                    "strangle_partial_leg": leg_close,
                }
                log(
                    "exit_double_strangle",
                    reason=reason,
                    detail=detail,
                    close_leg_keys=close_keys,
                    leg_tp=leg_tp,
                    leg_sl=leg_sl,
                    live_applied=live_applied,
                    R=_double_strangle_combo_r(pos, leg_tp),
                )
                if leg_close == "none":
                    self._pos = None
            else:
                log(
                    "hold_double_strangle",
                    leg_tp=leg_tp,
                    leg_sl=leg_sl,
                    live_applied=live_applied,
                    R=_double_strangle_combo_r(pos, leg_tp),
                )
            return out

        if self._trades_today[session_d] >= int(cfg.max_trades_per_day):
            log("skip_max_trades_day")
            return out

        fc_s = str(getattr(cfg, "strangle_force_close_hhmm_et", "12:00") or "12:00")
        if is_at_or_after_et_hhmm(ny, fc_s):
            log("skip_double_strangle_past_force_close", ny=ny.isoformat(), force_close_et=fc_s)
            return out

        start_s = str(getattr(cfg, "strangle_entry_start_hhmm_et", "09:35") or "09:35")
        end_s = str(getattr(cfg, "strangle_entry_end_hhmm_et", "10:00") or "10:00")
        if not is_within_et_hhmm_interval(ny, start_s, end_s):
            log("skip_double_strangle_entry_window", ny=ny.isoformat(), start=start_s, end=end_s)
            return out

        if prev_close is None or prev_close <= 0:
            log("skip_double_strangle_no_prev_close")
            return out

        und = _underlying_px_strangle(bar, str(getattr(cfg, "strangle_underlying_field", "low") or "low"))
        denom_prev_close = max(float(prev_close), 1e-12)
        chg = (und - float(prev_close)) / denom_prev_close
        rng = float(getattr(cfg, "strangle_range_pct", 0.003))
        if abs(chg) > rng:
            log(
                "skip_double_strangle_range",
                chg=chg,
                max_abs=rng,
                und=und,
                prev_close=prev_close,
                prev_close_source=prev_close_source,
            )
            return out

        call_long_steps = int(getattr(cfg, "double_strangle_call_long_strikes_otm", 2) or 0)
        call_short_steps = int(getattr(cfg, "double_strangle_call_short_strikes_otm", 1) or 0)
        put_long_steps = int(getattr(cfg, "double_strangle_put_long_strikes_otm", 2) or 0)
        put_short_steps = int(getattr(cfg, "double_strangle_put_short_strikes_otm", 1) or 0)
        if call_long_steps <= call_short_steps or put_long_steps <= put_short_steps:
            log(
                "skip_double_strangle_invalid_steps",
                call_long=call_long_steps,
                call_short=call_short_steps,
                put_long=put_long_steps,
                put_short=put_short_steps,
            )
            return out

        specs = [
            ("call_long", "call", call_long_steps),
            ("call_short", "call", call_short_steps),
            ("put_long", "put", put_long_steps),
            ("put_short", "put", put_short_steps),
        ]
        legs: dict[str, dict[str, Any]] = {}
        for key, right, steps in specs:
            strike = select_strike(und, right, strike_step=cfg.strike_step, otm_steps=steps)
            theo = synthetic_option_price_at_bar(
                all_bars, index, strike=strike, right=right, session_date=session_d, cfg=cfg, tz_name=tz
            )
            entry = float(theo) * (1.0 + slip)
            legs[key] = {
                "right": right,
                "strike": float(strike),
                "entry_px": float(entry),
                "theoretical": float(theo),
                "active": True,
                "strikes_otm": int(steps),
            }
        cost = sum(float(x.get("entry_px") or 0.0) for x in legs.values())
        max_debit = float(getattr(cfg, "double_strangle_max_total_debit", 0.0) or 0.0)
        if max_debit > 0 and cost > max_debit:
            log("skip_double_strangle_max_debit", cost=cost, max_debit=max_debit)
            return out

        qty = int(cfg.initial_option_contracts)
        call_entry = float(legs["call_long"]["entry_px"]) + float(legs["call_short"]["entry_px"])
        put_entry = float(legs["put_long"]["entry_px"]) + float(legs["put_short"]["entry_px"])
        self._pos = OpenPosition(
            side="double_strangle",
            strike=0.0,
            call_strike=float(legs["call_short"]["strike"]),
            put_strike=float(legs["put_short"]["strike"]),
            entry_bar_index=index,
            entry_time=ny,
            entry_px=cost,
            call_entry_px=call_entry,
            put_entry_px=put_entry,
            strangle_original_entry_px=cost,
            contracts=qty,
            call_strikes_otm=call_short_steps,
            put_strikes_otm=put_short_steps,
            double_strangle_legs=legs,
            entry_strategy_variant="morning_double_strangle",
        )
        self._trades_today[session_d] += 1
        for key, leg in legs.items():
            out.intents.append(
                TradeIntent(
                    kind=TradeIntentKind.BUY_CALL if str(leg.get("right")) == "call" else TradeIntentKind.BUY_PUT,
                    underlying=cfg.symbol,
                    strike=float(leg.get("strike") or 0.0),
                    right=str(leg.get("right") or "call"),  # type: ignore[arg-type]
                    contracts=qty,
                    reason="morning_double_strangle",
                    leg_key=key,
                )
            )
        out.entry_snapshot = {
            "strategy_variant": "morning_double_strangle",
            "entry_strategy_variant": "morning_double_strangle",
            "side": "double_strangle",
            "entry_px": cost,
            "call_entry_px": call_entry,
            "put_entry_px": put_entry,
            "contracts": qty,
            "double_strangle_legs": legs,
            "und_px": und,
            "prev_close": float(prev_close),
            "prev_close_source": prev_close_source,
            "chg_from_prev_close": chg,
        }
        log(
            "enter_double_strangle",
            cost=cost,
            legs=legs,
            und=und,
            chg=chg,
            prev_close=prev_close,
            prev_close_source=prev_close_source,
        )
        return out

    def _process_reaction_zone_bar(self, index: int, all_bars: Sequence[Bar]) -> BarProcessResult:
        cfg = self.cfg
        variant = str(getattr(cfg, "strategy_variant", "reaction_zone") or "reaction_zone").strip().lower()
        is_pro = variant == "reaction_zone_pro"
        tz = cfg.assume_bars_timezone
        out = BarProcessResult()
        bar = all_bars[index]
        session_d = ny_date(bar.date, tz)

        if self._by_date is None:
            self.prepare(all_bars)

        assert self._by_date is not None and self._sorted_dates is not None
        prior_d = prior_trading_date_with_data(self._sorted_dates, session_d)
        prior_day_bars: list[Bar] = self._by_date.get(prior_d, []) if prior_d else []
        today_all: list[Bar] = self._by_date.get(session_d, [])
        today_sofar = [b for b in today_all if b.date <= bar.date]

        spot = float(bar.close)
        levels = build_key_levels(
            session_date=session_d,
            prior_day_bars=prior_day_bars,
            today_bars_before_now=today_sofar,
            cfg=cfg,
            tz_name=tz,
            spot_for_psych=spot,
        )
        level_prices = collect_level_prices(levels)
        zones = build_zones_from_levels(level_prices, float(cfg.reaction_zone_half_width_pct))
        zone = find_active_zone(spot, zones)

        open_px = _first_rth_open_of_day(today_sofar, session_d, cfg, tz)
        if open_px is None:
            open_px = float(bar.open)
        regime = opening_regime(open_px, levels.prev_close, cfg)

        def log(msg: str, **extra: Any) -> None:
            if cfg.log_decisions:
                out.logs.append(
                    DecisionLogEntry(
                        bar_index=index,
                        as_of=to_ny(bar.date, tz).isoformat(),
                        message=msg,
                        extra=extra,
                    )
                )

        if not is_within_rth(bar.date, cfg, tz):
            log("skip_not_rth")
            return out

        if self._pos is not None:
            if self._pos.side not in ("long_call", "long_put"):
                log("reaction_zone_unexpected_position", side=self._pos.side)
                return out
            strike = self._pos.strike
            right = "call" if self._pos.side == "long_call" else "put"
            slip = float(cfg.option_slippage_pct)
            mark = synthetic_option_price_at_bar(
                all_bars,
                index,
                strike=strike,
                right=right,
                session_date=session_d,
                cfg=cfg,
                tz_name=tz,
            )
            lb = getattr(self, "option_live_bid", None)
            ll = getattr(self, "option_live_last", None)
            mark_tp, mark_sl, live_on = _single_leg_marks_tp_sl(mark, slip, lb, ll, synthetic_baseline="mid")
            reason, detail = (
                evaluate_exit(self._pos, mark_tp, to_ny(bar.date, tz), cfg, tz, mark_sl=mark_sl)
                if live_on
                else evaluate_exit(self._pos, mark_tp, to_ny(bar.date, tz), cfg, tz)
            )
            if reason == "hold" and is_pro:
                invalidated, invalid_detail, _ = _pro_strategy_invalidation(self._pos, today_sofar, cfg)
                if invalidated:
                    reason, detail = "strategy_invalidated", invalid_detail
            if reason != "hold":
                exit_px = max(0.0, mark_tp if live_on else float(mark) * (1.0 - slip))
                pos = self._pos
                out.close_position = True
                out.close_reason = f"{reason}:{detail}"
                out.exit_snapshot = {
                    "entry_strategy_variant": getattr(pos, "entry_strategy_variant", "") or variant,
                    "side": pos.side,
                    "strike": pos.strike,
                    "entry_px": pos.entry_px,
                    "exit_px": exit_px,
                    "contracts": pos.contracts,
                    "mark_mid": mark,
                    "mark_tp": mark_tp,
                    "mark_sl": mark_sl,
                    "entry_underlying_px": pos.entry_underlying_px,
                    "peak_return": pos.peak_return,
                }
                log("exit", reason=reason, detail=detail, mark_mid=mark, mark_tp=mark_tp, mark_sl=mark_sl, exit_px=exit_px)
                self._pos = None
            else:
                log("hold_position", mark_mid=mark, mark_tp=mark_tp, mark_sl=mark_sl)
            return out

        if is_no_trade_opening_window(bar.date, cfg, tz):
            log("skip_no_trade_opening")
            return out

        current_ny = to_ny(bar.date, tz)
        start_s = str(getattr(cfg, "reaction_zone_entry_start_hhmm_et", "09:35") or "09:35")
        end_s = str(getattr(cfg, "reaction_zone_entry_end_hhmm_et", "15:30") or "15:30")
        if not is_within_et_hhmm_interval(current_ny, start_s, end_s):
            log("skip_reaction_zone_entry_window", ny=current_ny.isoformat(), start=start_s, end=end_s)
            return out

        if is_past_new_trade_cutoff(bar.date, cfg, tz):
            co = new_trades_cutoff_datetime(session_d, cfg)
            log(
                "skip_past_new_trade_cutoff",
                cutoff_et=co.isoformat() if co is not None else None,
            )
            return out

        if self._trades_today[session_d] >= int(cfg.max_trades_per_day):
            log("skip_max_trades_day")
            return out

        if zone is None:
            log("no_reaction_zone")
            return out

        if not volume_spike_at(all_bars, index, cfg):
            log("no_volume_spike")
            return out

        m_open = minutes_since_rth_open(bar.date, cfg, tz)
        if m_open is not None and m_open >= float(cfg.restricted_opening_minutes):
            pass
        else:
            log("restricted_opening_period")
            return out

        rth_sofar = _rth_bars_until(
            today_all,
            current_ny=current_ny,
            session_date=session_d,
            cfg=cfg,
            tz_name=tz,
        )
        volume_ratio = _volume_ratio_to_recent(rth_sofar or today_sofar, cfg)
        bias_calls = bool(regime.bias_calls)
        bias_puts = bool(regime.bias_puts)
        dynamic_bias_detail: dict[str, Any] | None = None
        repaired_bias_detail: dict[str, Any] | None = None
        if is_pro:
            bias_calls, bias_puts, dynamic_bias_detail = _reaction_zone_pro_dynamic_bias(
                opening_bias_calls=regime.bias_calls,
                opening_bias_puts=regime.bias_puts,
                spot=spot,
                open_px=open_px,
                prev_close=levels.prev_close,
                today_sofar=rth_sofar or today_sofar,
                minutes_from_open=m_open,
                volume_ratio=volume_ratio,
                cfg=cfg,
            )
            if dynamic_bias_detail.get("changed"):
                log("reaction_zone_pro_dynamic_bias_flip", **dynamic_bias_detail)
            bias_calls, bias_puts, repaired_bias_detail = _reaction_zone_pro_neutralize_repaired_opening_bias(
                bias_calls=bias_calls,
                bias_puts=bias_puts,
                opening_bias_calls=regime.bias_calls,
                opening_bias_puts=regime.bias_puts,
                spot=spot,
                open_px=open_px,
                prev_close=levels.prev_close,
                today_sofar=rth_sofar or today_sofar,
                cfg=cfg,
            )
            if repaired_bias_detail.get("changed"):
                log("reaction_zone_pro_opening_bias_repaired", **repaired_bias_detail)

        call_confirm = breakout_confirmed(all_bars, index, zone.high, "up", cfg) or reversal_after_zone_touch(
            all_bars, index, zone, "up", cfg
        )
        put_confirm = breakout_confirmed(all_bars, index, zone.low, "down", cfg) or reversal_after_zone_touch(
            all_bars, index, zone, "down", cfg
        )

        call_pro_detail: dict[str, Any] | None = None
        put_pro_detail: dict[str, Any] | None = None
        call_market_regime: dict[str, Any] | None = None
        put_market_regime: dict[str, Any] | None = None
        if is_pro and call_confirm:
            call_ok, call_pro_detail = _reaction_zone_pro_gate(
                side="call",
                spot=spot,
                zone=zone,
                bar=bar,
                all_bars=all_bars,
                index=index,
                today_sofar=today_sofar,
                cfg=cfg,
            )
            if not call_ok:
                log(f"skip_reaction_zone_pro_{call_pro_detail.get('reason')}", **call_pro_detail)
                call_confirm = False
            else:
                market_ok, call_market_regime = _pro_market_regime_gate(
                    rth_sofar or today_sofar,
                    side="call",
                    cfg=cfg,
                )
                if not market_ok:
                    log("skip_reaction_zone_pro_market_regime", **call_market_regime)
                    call_confirm = False
        if is_pro and put_confirm:
            put_ok, put_pro_detail = _reaction_zone_pro_gate(
                side="put",
                spot=spot,
                zone=zone,
                bar=bar,
                all_bars=all_bars,
                index=index,
                today_sofar=today_sofar,
                cfg=cfg,
            )
            if not put_ok:
                log(f"skip_reaction_zone_pro_{put_pro_detail.get('reason')}", **put_pro_detail)
                put_confirm = False
            else:
                market_ok, put_market_regime = _pro_market_regime_gate(
                    rth_sofar or today_sofar,
                    side="put",
                    cfg=cfg,
                )
                if not market_ok:
                    log("skip_reaction_zone_pro_market_regime", **put_market_regime)
                    put_confirm = False

        slip = float(cfg.option_slippage_pct)
        reason_prefix = "reaction_zone_pro" if is_pro else "reaction_zone"

        if bias_calls and call_confirm:
            k = select_strike(spot, "call", strike_step=cfg.strike_step, otm_steps=int(cfg.call_strikes_otm))
            theo = synthetic_option_price_at_bar(
                all_bars, index, strike=k, right="call", session_date=session_d, cfg=cfg, tz_name=tz
            )
            entry = theo * (1.0 + slip)
            self._pos = OpenPosition(
                side="long_call",
                strike=k,
                entry_bar_index=index,
                entry_time=to_ny(bar.date, tz),
                entry_px=entry,
                contracts=int(cfg.initial_option_contracts),
                entry_strategy_variant=variant,
                entry_underlying_px=spot,
            )
            self._trades_today[session_d] += 1
            out.intents.append(
                TradeIntent(
                    kind=TradeIntentKind.BUY_CALL,
                    underlying=cfg.symbol,
                    strike=k,
                    right="call",
                    contracts=int(cfg.initial_option_contracts),
                    reason=f"{reason_prefix}_volume_confirmation_call",
                )
            )
            out.entry_snapshot = {
                "strategy_variant": variant,
                "entry_strategy_variant": variant,
                "side": "long_call",
                "strike": k,
                "entry_px": entry,
                "theoretical": theo,
                "contracts": int(cfg.initial_option_contracts),
            }
            if call_pro_detail is not None:
                out.entry_snapshot["reaction_zone_pro"] = call_pro_detail
            if call_market_regime is not None:
                out.entry_snapshot["pro_market_regime"] = call_market_regime
            if dynamic_bias_detail is not None:
                out.entry_snapshot["reaction_zone_pro_dynamic_bias"] = dynamic_bias_detail
            if repaired_bias_detail is not None:
                out.entry_snapshot["reaction_zone_pro_opening_bias_repair"] = repaired_bias_detail
            log("enter_call", strategy_variant=variant, strike=k, entry_px=entry, theo=theo, reaction_zone_pro=call_pro_detail)
            return out

        if bias_puts and put_confirm:
            k = select_strike(spot, "put", strike_step=cfg.strike_step, otm_steps=int(cfg.put_strikes_otm))
            theo = synthetic_option_price_at_bar(
                all_bars, index, strike=k, right="put", session_date=session_d, cfg=cfg, tz_name=tz
            )
            entry = theo * (1.0 + slip)
            self._pos = OpenPosition(
                side="long_put",
                strike=k,
                entry_bar_index=index,
                entry_time=to_ny(bar.date, tz),
                entry_px=entry,
                contracts=int(cfg.initial_option_contracts),
                entry_strategy_variant=variant,
                entry_underlying_px=spot,
            )
            self._trades_today[session_d] += 1
            out.intents.append(
                TradeIntent(
                    kind=TradeIntentKind.BUY_PUT,
                    underlying=cfg.symbol,
                    strike=k,
                    right="put",
                    contracts=int(cfg.initial_option_contracts),
                    reason=f"{reason_prefix}_volume_confirmation_put",
                )
            )
            out.entry_snapshot = {
                "strategy_variant": variant,
                "entry_strategy_variant": variant,
                "side": "long_put",
                "strike": k,
                "entry_px": entry,
                "theoretical": theo,
                "contracts": int(cfg.initial_option_contracts),
            }
            if put_pro_detail is not None:
                out.entry_snapshot["reaction_zone_pro"] = put_pro_detail
            if put_market_regime is not None:
                out.entry_snapshot["pro_market_regime"] = put_market_regime
            if dynamic_bias_detail is not None:
                out.entry_snapshot["reaction_zone_pro_dynamic_bias"] = dynamic_bias_detail
            if repaired_bias_detail is not None:
                out.entry_snapshot["reaction_zone_pro_opening_bias_repair"] = repaired_bias_detail
            log("enter_put", strategy_variant=variant, strike=k, entry_px=entry, theo=theo, reaction_zone_pro=put_pro_detail)
            return out

        log(
            "no_directional_signal",
            bias_calls=bias_calls,
            bias_puts=bias_puts,
            opening_bias_calls=regime.bias_calls,
            opening_bias_puts=regime.bias_puts,
            reaction_zone_pro_dynamic_bias=dynamic_bias_detail,
            reaction_zone_pro_opening_bias_repair=repaired_bias_detail,
        )
        return out
