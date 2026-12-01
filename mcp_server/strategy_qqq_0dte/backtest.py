"""按 1m（或其它周期）K 线回放 StrategyController，汇总 PnL 与费用。"""
from __future__ import annotations

from collections import Counter, deque
from typing import Any, Sequence

try:
    from mcp_server.backtest_engine import Bar
except ImportError:
    from backtest_engine import Bar

try:
    from mcp_server.fee_model import estimate_us_option_multi_leg_fee
except ImportError:
    from fee_model import estimate_us_option_multi_leg_fee

from .config import Qqq0dteConfig
from .controller import (
    BarProcessResult,
    StrategyController,
    _apply_double_strangle_leg_closed_to_pos,
    _apply_strangle_leg_closed_to_pos,
    _double_strangle_original_cost,
    _strangle_original_cost,
)
from .decision_log_summary import label_for_message, summarize_decision_messages
from .pricer import synthetic_option_price_at_bar
from .session_us import ny_date, to_ny


def _sum_open_premium_debit_usd(trades: list[dict[str, Any]], contract_multiplier: int) -> float:
    """回测内每次开仓付出的权利金合计（每股价 × 张数 × 合约乘数），不含手续费。"""
    mult = max(1, int(contract_multiplier))
    total = 0.0
    for t in trades:
        if t.get("event") != "open":
            continue
        qty = int(t.get("contracts") or 0)
        if qty <= 0:
            continue
        side = str(t.get("side") or "")
        if side == "double_strangle":
            legs = t.get("double_strangle_legs")
            if isinstance(legs, dict):
                total += sum(float(x.get("entry_px") or 0.0) for x in legs.values() if isinstance(x, dict)) * qty * mult
        elif side == "strangle":
            cep = float(t.get("call_entry_px") or 0.0)
            pep = float(t.get("put_entry_px") or 0.0)
            total += (cep + pep) * qty * mult
        else:
            ep = float(t.get("entry_px") or 0.0)
            total += ep * qty * mult
    return total


def _entry_debit_usd(row: dict[str, Any], contract_multiplier: int) -> float:
    qty = max(0, int(row.get("contracts") or 0))
    mult = max(1, int(contract_multiplier))
    if qty <= 0:
        return 0.0
    side = str(row.get("side") or "")
    if side == "double_strangle":
        legs = row.get("double_strangle_legs")
        if isinstance(legs, dict):
            return sum(float(x.get("entry_px") or 0.0) for x in legs.values() if isinstance(x, dict)) * qty * mult
    if side == "strangle":
        return (float(row.get("call_entry_px") or 0.0) + float(row.get("put_entry_px") or 0.0)) * qty * mult
    return float(row.get("entry_px") or 0.0) * qty * mult


def _forced_session_rollover_exit(
    ctl: StrategyController,
    all_bars: Sequence[Bar],
    index: int,
    cfg: Qqq0dteConfig,
) -> BarProcessResult | None:
    pos = getattr(ctl, "_pos", None)
    if pos is None:
        return None
    bar = all_bars[index]
    tz = cfg.assume_bars_timezone
    session_d = ny_date(bar.date, tz)
    slip = float(cfg.option_slippage_pct)
    side = str(getattr(pos, "side", "") or "")
    qty = int(getattr(pos, "contracts", 0) or 0)
    if qty <= 0:
        return None

    if side in {"long_call", "long_put"}:
        right = "call" if side == "long_call" else "put"
        mark = synthetic_option_price_at_bar(
            all_bars,
            index,
            strike=float(getattr(pos, "strike", 0.0) or 0.0),
            right=right,
            session_date=session_d,
            cfg=cfg,
            tz_name=tz,
        )
        exit_px = max(0.0, float(mark) * (1.0 - slip))
        snapshot = {
            "side": side,
            "strike": getattr(pos, "strike", 0.0),
            "entry_px": float(getattr(pos, "entry_px", 0.0) or 0.0),
            "exit_px": exit_px,
            "contracts": qty,
            "mark_mid": mark,
            "mark_tp": exit_px,
            "mark_sl": exit_px,
        }
    elif side == "strangle":
        call_active = bool(getattr(pos, "strangle_call_active", True))
        put_active = bool(getattr(pos, "strangle_put_active", True))
        call_mark = (
            synthetic_option_price_at_bar(
                all_bars,
                index,
                strike=float(getattr(pos, "call_strike", 0.0) or 0.0),
                right="call",
                session_date=session_d,
                cfg=cfg,
                tz_name=tz,
            )
            if call_active
            else 0.0
        )
        put_mark = (
            synthetic_option_price_at_bar(
                all_bars,
                index,
                strike=float(getattr(pos, "put_strike", 0.0) or 0.0),
                right="put",
                session_date=session_d,
                cfg=cfg,
                tz_name=tz,
            )
            if put_active
            else 0.0
        )
        call_exit = max(0.0, float(call_mark) * (1.0 - slip)) if call_active else 0.0
        put_exit = max(0.0, float(put_mark) * (1.0 - slip)) if put_active else 0.0
        snapshot = {
            "entry_strategy_variant": str(getattr(pos, "entry_strategy_variant", "") or ""),
            "side": "strangle",
            "call_strike": getattr(pos, "call_strike", 0.0),
            "put_strike": getattr(pos, "put_strike", 0.0),
            "entry_px": float(getattr(pos, "entry_px", 0.0) or 0.0),
            "call_entry_px": float(getattr(pos, "call_entry_px", 0.0) or 0.0),
            "put_entry_px": float(getattr(pos, "put_entry_px", 0.0) or 0.0),
            "strangle_original_entry_px": _strangle_original_cost(pos),
            "strangle_realized_exit_px": float(getattr(pos, "strangle_realized_exit_px", 0.0) or 0.0),
            "exit_px": call_exit + put_exit,
            "call_exit_px": call_exit,
            "put_exit_px": put_exit,
            "contracts": qty,
            "mark_call_mid": call_mark,
            "mark_put_mid": put_mark,
            "mark_call_tp": call_exit,
            "mark_put_tp": put_exit,
            "mark_call_sl": call_exit,
            "mark_put_sl": put_exit,
            "close_call": call_active,
            "close_put": put_active,
            "strangle_partial_leg": "none",
        }
    elif side == "double_strangle":
        legs = getattr(pos, "double_strangle_legs", None)
        if not isinstance(legs, dict):
            return None
        close_keys: list[str] = []
        leg_exit_px: dict[str, float] = {}
        leg_marks: dict[str, float] = {}
        for key, leg in legs.items():
            if not isinstance(leg, dict) or not bool(leg.get("active", True)):
                continue
            strike = float(leg.get("strike") or 0.0)
            right = str(leg.get("right") or "")
            if right not in {"call", "put"}:
                continue
            mark = synthetic_option_price_at_bar(
                all_bars,
                index,
                strike=strike,
                right=right,
                session_date=session_d,
                cfg=cfg,
                tz_name=tz,
            )
            close_keys.append(str(key))
            leg_marks[str(key)] = mark
            leg_exit_px[str(key)] = max(0.0, float(mark) * (1.0 - slip))
        snapshot = {
            "entry_strategy_variant": str(getattr(pos, "entry_strategy_variant", "") or ""),
            "side": "double_strangle",
            "entry_px": float(getattr(pos, "entry_px", 0.0) or 0.0),
            "strangle_original_entry_px": _double_strangle_original_cost(pos),
            "strangle_realized_exit_px": float(getattr(pos, "strangle_realized_exit_px", 0.0) or 0.0),
            "double_strangle_legs": legs,
            "close_leg_keys": close_keys,
            "leg_exit_px": leg_exit_px,
            "leg_mark_mid": leg_marks,
            "contracts": qty,
            "strangle_partial_leg": "none",
        }
    else:
        return None

    return BarProcessResult(
        close_position=True,
        close_reason="time_exit:eod_session_rollover",
        exit_snapshot=snapshot,
    )


def run_qqq_0dte_backtest(bars: Sequence[Bar], cfg: Qqq0dteConfig | None = None) -> dict[str, Any]:
    cfg = cfg or Qqq0dteConfig()
    sorted_bars = sorted(list(bars), key=lambda b: b.date)
    ctl = StrategyController(cfg)
    ctl.prepare(sorted_bars)

    mult = max(1, int(cfg.contract_multiplier))
    trades: list[dict[str, Any]] = []
    total_fee = 0.0
    realized_pnl = 0.0
    open_count = 0
    close_count = 0
    log_enabled = bool(cfg.log_decisions)
    msg_counter: Counter[str] = Counter()
    preview_logs: deque[dict[str, Any]] = deque(maxlen=48)

    def append_close_event(r: BarProcessResult, close_bar: Bar, close_index: int) -> None:
        nonlocal total_fee, realized_pnl, close_count
        if not (r.close_position and r.exit_snapshot):
            return
        xs = r.exit_snapshot
        qty = int(xs["contracts"])
        if str(xs.get("side") or "") == "double_strangle":
            legs_map = xs.get("double_strangle_legs")
            close_keys = xs.get("close_leg_keys")
            leg_exit_px = xs.get("leg_exit_px")
            if not isinstance(close_keys, list):
                close_keys = []
            if not isinstance(leg_exit_px, dict):
                leg_exit_px = {}
            fee_legs = []
            gross = 0.0
            exit_credit = 0.0
            if isinstance(legs_map, dict):
                for key in close_keys:
                    leg = legs_map.get(str(key))
                    if not isinstance(leg, dict):
                        continue
                    entry = float(leg.get("entry_px") or 0.0)
                    xp = float(leg_exit_px.get(str(key)) or 0.0)
                    if entry <= 0:
                        continue
                    gross += (xp - entry) * qty * mult
                    exit_credit += xp * qty * mult
                    fee_legs.append({"side": "sell", "contracts": qty, "price": max(0.0, xp), "symbol": "SYNTH.OPT"})
            fee_sell = float(estimate_us_option_multi_leg_fee(fee_legs)["total_fee"]) if fee_legs else 0.0
        elif str(xs.get("side") or "") == "strangle":
            c0 = float(xs["call_entry_px"])
            p0 = float(xs["put_entry_px"])
            cx = float(xs["call_exit_px"])
            px = float(xs["put_exit_px"])
            cc = bool(xs.get("close_call", True))
            cp = bool(xs.get("close_put", True))
            fee_legs = []
            gross = 0.0
            exit_credit = 0.0
            if cc and c0 > 0:
                gross += (cx - c0) * qty * mult
                exit_credit += cx * qty * mult
                fee_legs.append({"side": "sell", "contracts": qty, "price": max(0.0, cx), "symbol": "SYNTH.OPT"})
            if cp and p0 > 0:
                gross += (px - p0) * qty * mult
                exit_credit += px * qty * mult
                fee_legs.append({"side": "sell", "contracts": qty, "price": max(0.0, px), "symbol": "SYNTH.OPT"})
            fee_sell = float(estimate_us_option_multi_leg_fee(fee_legs)["total_fee"]) if fee_legs else 0.0
        else:
            ep = float(xs["entry_px"])
            xp = float(xs["exit_px"])
            gross = (xp - ep) * qty * mult
            exit_credit = xp * qty * mult
            fee_sell = float(
                estimate_us_option_multi_leg_fee(
                    [{"side": "sell", "contracts": qty, "price": xp, "symbol": "SYNTH.OPT"}]
                )["total_fee"]
            )
        total_fee += fee_sell
        net = gross - fee_sell
        realized_pnl += net
        close_count += 1
        bar_time_raw = close_bar.date.isoformat()
        bar_time_et = to_ny(close_bar.date, cfg.assume_bars_timezone).isoformat()
        entry_debit = _entry_debit_usd(xs, cfg.contract_multiplier)
        trades.append(
            {
                "event": "close",
                "bar_index": close_index,
                "bar_time_raw": bar_time_raw,
                "bar_time_et": bar_time_et,
                # 鍏煎鏃у墠绔瓧娈?
                "bar_time_utc": bar_time_raw,
                "bar_time_local": bar_time_et,
                "underlying_exit_px": round(float(close_bar.close), 4),
                "underlying_px": round(float(close_bar.close), 4),
                "entry_debit_usd": round(entry_debit, 4),
                "exit_credit_usd": round(exit_credit, 4),
                "exit_cash_after_fee_usd": round(exit_credit - fee_sell, 4),
                "gross_pnl": round(gross, 4),
                "fee": round(fee_sell, 4),
                "net_pnl": round(net, 4),
                "reason": r.close_reason,
                **xs,
            }
        )
        if str(xs.get("side") or "") == "strangle":
            partial_leg = str(xs.get("strangle_partial_leg") or "none")
            pos = ctl._pos
            if pos is not None and partial_leg in {"call", "put"}:
                exit_px = float(xs.get("call_exit_px" if partial_leg == "call" else "put_exit_px") or 0.0)
                _apply_strangle_leg_closed_to_pos(pos, partial_leg, exit_px)
        elif str(xs.get("side") or "") == "double_strangle":
            partial_leg = str(xs.get("strangle_partial_leg") or "none")
            pos = ctl._pos
            if pos is not None and partial_leg not in {"", "none"}:
                leg_exit_px = xs.get("leg_exit_px") if isinstance(xs.get("leg_exit_px"), dict) else {}
                _apply_double_strangle_leg_closed_to_pos(pos, partial_leg, float(leg_exit_px.get(partial_leg) or 0.0))

    for i, _bar in enumerate(sorted_bars):
        if i > 0 and ny_date(sorted_bars[i - 1].date, cfg.assume_bars_timezone) != ny_date(_bar.date, cfg.assume_bars_timezone):
            rollover = _forced_session_rollover_exit(ctl, sorted_bars, i - 1, cfg)
            if rollover is not None:
                append_close_event(rollover, sorted_bars[i - 1], i - 1)
                ctl._pos = None
        r = ctl.process_bar(i, sorted_bars)
        # 原始 K 线时间戳（按输入 bars 原样记录）+ 转换后的美东时间，避免把原始墙钟误标为 UTC。
        bar_time_raw = _bar.date.isoformat()
        bar_time_et = to_ny(_bar.date, cfg.assume_bars_timezone).isoformat()
        if log_enabled:
            for log_entry in r.logs:
                m = str(log_entry.message or "")
                msg_counter[m] += 1
                preview_logs.append(
                    {
                        "bar_index": int(log_entry.bar_index),
                        "as_of": str(log_entry.as_of),
                        "message": m,
                        "label_zh": label_for_message(m),
                    }
                )
        if r.entry_snapshot:
            es = r.entry_snapshot
            qty = int(es["contracts"])
            if str(es.get("side") or "") == "double_strangle":
                legs_map = es.get("double_strangle_legs")
                fee_legs = []
                if isinstance(legs_map, dict):
                    for leg in legs_map.values():
                        if isinstance(leg, dict):
                            fee_legs.append(
                                {
                                    "side": "buy",
                                    "contracts": qty,
                                    "price": float(leg.get("entry_px") or 0.0),
                                    "symbol": "SYNTH.OPT",
                                }
                            )
                fee_buy = float(estimate_us_option_multi_leg_fee(fee_legs)["total_fee"]) if fee_legs else 0.0
            elif str(es.get("side") or "") == "strangle":
                cep = float(es["call_entry_px"])
                pep = float(es["put_entry_px"])
                fee_buy = float(
                    estimate_us_option_multi_leg_fee(
                        [
                            {"side": "buy", "contracts": qty, "price": cep, "symbol": "SYNTH.OPT"},
                            {"side": "buy", "contracts": qty, "price": pep, "symbol": "SYNTH.OPT"},
                        ]
                    )["total_fee"]
                )
            else:
                ep = float(es["entry_px"])
                fee_buy = float(
                    estimate_us_option_multi_leg_fee(
                        [{"side": "buy", "contracts": qty, "price": ep, "symbol": "SYNTH.OPT"}]
                    )["total_fee"]
                )
            total_fee += fee_buy
            open_count += 1
            trades.append(
                {
                    "event": "open",
                    "bar_index": i,
                    "bar_time_raw": bar_time_raw,
                    "bar_time_et": bar_time_et,
                    # 兼容旧前端字段
                    "bar_time_utc": bar_time_raw,
                    "bar_time_local": bar_time_et,
                    "underlying_entry_px": round(float(_bar.close), 4),
                    "underlying_px": round(float(_bar.close), 4),
                    "fee": round(fee_buy, 4),
                    **es,
                }
            )
        if r.close_position and r.exit_snapshot:
            xs = r.exit_snapshot
            qty = int(xs["contracts"])
            if str(xs.get("side") or "") == "double_strangle":
                legs_map = xs.get("double_strangle_legs")
                close_keys = xs.get("close_leg_keys")
                leg_exit_px = xs.get("leg_exit_px")
                if not isinstance(close_keys, list):
                    close_keys = []
                if not isinstance(leg_exit_px, dict):
                    leg_exit_px = {}
                fee_legs = []
                gross = 0.0
                exit_credit = 0.0
                if isinstance(legs_map, dict):
                    for key in close_keys:
                        leg = legs_map.get(str(key))
                        if not isinstance(leg, dict):
                            continue
                        entry = float(leg.get("entry_px") or 0.0)
                        xp = float(leg_exit_px.get(str(key)) or 0.0)
                        if entry <= 0:
                            continue
                        gross += (xp - entry) * qty * mult
                        exit_credit += xp * qty * mult
                        fee_legs.append({"side": "sell", "contracts": qty, "price": max(0.0, xp), "symbol": "SYNTH.OPT"})
                fee_sell = float(estimate_us_option_multi_leg_fee(fee_legs)["total_fee"]) if fee_legs else 0.0
            elif str(xs.get("side") or "") == "strangle":
                c0 = float(xs["call_entry_px"])
                p0 = float(xs["put_entry_px"])
                cx = float(xs["call_exit_px"])
                px = float(xs["put_exit_px"])
                cc = bool(xs.get("close_call", True))
                cp = bool(xs.get("close_put", True))
                fee_legs: list[dict[str, Any]] = []
                gross = 0.0
                exit_credit = 0.0
                if cc and c0 > 0:
                    gross += (cx - c0) * qty * mult
                    exit_credit += cx * qty * mult
                    fee_legs.append({"side": "sell", "contracts": qty, "price": max(0.0, cx), "symbol": "SYNTH.OPT"})
                if cp and p0 > 0:
                    gross += (px - p0) * qty * mult
                    exit_credit += px * qty * mult
                    fee_legs.append({"side": "sell", "contracts": qty, "price": max(0.0, px), "symbol": "SYNTH.OPT"})
                fee_sell = float(estimate_us_option_multi_leg_fee(fee_legs)["total_fee"]) if fee_legs else 0.0
            else:
                ep = float(xs["entry_px"])
                xp = float(xs["exit_px"])
                gross = (xp - ep) * qty * mult
                exit_credit = xp * qty * mult
                fee_sell = float(
                    estimate_us_option_multi_leg_fee(
                        [{"side": "sell", "contracts": qty, "price": xp, "symbol": "SYNTH.OPT"}]
                    )["total_fee"]
                )
            total_fee += fee_sell
            net = gross - fee_sell
            realized_pnl += net
            close_count += 1
            entry_debit = _entry_debit_usd(xs, cfg.contract_multiplier)
            trades.append(
                {
                    "event": "close",
                    "bar_index": i,
                    "bar_time_raw": bar_time_raw,
                    "bar_time_et": bar_time_et,
                    # 兼容旧前端字段
                    "bar_time_utc": bar_time_raw,
                    "bar_time_local": bar_time_et,
                    "underlying_exit_px": round(float(_bar.close), 4),
                    "underlying_px": round(float(_bar.close), 4),
                    "entry_debit_usd": round(entry_debit, 4),
                    "exit_credit_usd": round(exit_credit, 4),
                    "exit_cash_after_fee_usd": round(exit_credit - fee_sell, 4),
                    "gross_pnl": round(gross, 4),
                    "fee": round(fee_sell, 4),
                    "net_pnl": round(net, 4),
                    "reason": r.close_reason,
                    **xs,
                }
            )
            if str(xs.get("side") or "") == "strangle":
                partial_leg = str(xs.get("strangle_partial_leg") or "none")
                pos = ctl._pos
                if pos is not None and partial_leg in {"call", "put"}:
                    exit_px = float(xs.get("call_exit_px" if partial_leg == "call" else "put_exit_px") or 0.0)
                    _apply_strangle_leg_closed_to_pos(pos, partial_leg, exit_px)
            elif str(xs.get("side") or "") == "double_strangle":
                partial_leg = str(xs.get("strangle_partial_leg") or "none")
                pos = ctl._pos
                if pos is not None and partial_leg not in {"", "none"}:
                    leg_exit_px = xs.get("leg_exit_px") if isinstance(xs.get("leg_exit_px"), dict) else {}
                    _apply_double_strangle_leg_closed_to_pos(pos, partial_leg, float(leg_exit_px.get(partial_leg) or 0.0))

    closed_round_trips = close_count
    wins = sum(1 for t in trades if t.get("event") == "close" and float(t.get("net_pnl", 0)) > 0)
    losses = sum(1 for t in trades if t.get("event") == "close" and float(t.get("net_pnl", 0)) <= 0)

    decision_summary = summarize_decision_messages(
        msg_counter,
        bar_count=len(sorted_bars),
        log_decisions_enabled=log_enabled,
        preview_tail=list(preview_logs),
    )

    premium_debit = _sum_open_premium_debit_usd(trades, cfg.contract_multiplier)
    premium_debit_r = round(premium_debit, 4)
    return_pct = (
        round(float(realized_pnl) / premium_debit * 100.0, 4) if premium_debit > 0 else None
    )

    return {
        "symbol": cfg.symbol,
        "bar_count": len(sorted_bars),
        "open_events": open_count,
        "close_events": close_count,
        "realized_pnl": round(realized_pnl, 4),
        "open_premium_debit_usd": premium_debit_r,
        "return_pct": return_pct,
        "total_fee": round(total_fee, 4),
        "trades": trades,
        "stats": {
            "closed_trades": closed_round_trips,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round((wins / closed_round_trips * 100.0) if closed_round_trips else 0.0, 2),
        },
        "config": cfg.to_dict(),
        "decision_summary": decision_summary,
        "disclaimer": "合成 BS 理论价回测，非真实期权成交；参数见 config。",
    }
