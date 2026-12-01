from __future__ import annotations

"""Chronological, no-lookahead replay primitives for ETF pair strategies.

Signals are evaluated using bars through the current close. Orders are filled at
that leg's *next* bar open with adverse slippage and per-side fees. This module
is intentionally broker-independent and does not enable live execution.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable, Literal
import math

from mcp_server.backtest_engine import Bar, coerce_bar_datetime

SignalSide = Literal["long", "short", "flat"]
SignalProvider = Callable[[datetime, list[Bar], list[Bar]], SignalSide]


@dataclass(frozen=True)
class ReplayTrade:
    side: str
    symbol: str
    entry_time: str
    exit_time: str
    entry_price: float
    exit_price: float
    quantity: int
    gross_pnl: float
    fees: float
    net_pnl: float
    reason: str


@dataclass(frozen=True)
class _Position:
    side: str
    symbol: str
    quantity: int
    entry_price: float
    entry_time: datetime
    entry_fee: float


def _valid_bars(rows: list[Any]) -> list[Bar]:
    out: list[Bar] = []
    for row in rows:
        try:
            def field(name: str, default: Any = None) -> Any:
                return row.get(name, default) if isinstance(row, dict) else getattr(row, name, default)
            bar = row if isinstance(row, Bar) else Bar(
                date=coerce_bar_datetime(field("date")),
                open=float(field("open")),
                high=float(field("high")),
                low=float(field("low")),
                close=float(field("close")),
                volume=float(field("volume", 0.0)),
            )
            stamp = coerce_bar_datetime(bar.date)
            vals = (bar.open, bar.high, bar.low, bar.close)
            if not all(math.isfinite(float(x)) and float(x) > 0 for x in vals):
                continue
            out.append(Bar(stamp, *map(float, vals), float(bar.volume)))
        except (KeyError, TypeError, ValueError, IndexError):
            continue
    return sorted(out, key=lambda b: coerce_bar_datetime(b.date))


def run_intraday_pair_replay(
    long_symbol: str,
    short_symbol: str,
    long_bars: list[Any],
    short_bars: list[Any],
    signal_provider: SignalProvider,
    *,
    initial_capital: float = 100_000.0,
    allocation_ratio: float = 0.20,
    slippage_bps: float = 5.0,
    fee_bps_per_side: float = 1.0,
    no_overnight: bool = True,
) -> dict[str, Any]:
    """Replay one-leg-at-a-time decisions in timestamp order.

    ``signal_provider`` receives (current_timestamp, long_prefix, short_prefix)
    and returns the desired exposure. It must only use the supplied prefixes.
    A changed/flat signal closes at the next bar open; a reversal requires a
    later decision and cannot use the same execution event to reverse.
    """
    long_rows, short_rows = _valid_bars(long_bars), _valid_bars(short_bars)
    long_by_time = {coerce_bar_datetime(b.date): b for b in long_rows}
    short_by_time = {coerce_bar_datetime(b.date): b for b in short_rows}
    stamps = sorted(long_by_time.keys() & short_by_time.keys())
    if len(stamps) < 2:
        return {"ok": False, "error": "at_least_two_synchronized_bars_required", "trades": [], "equity_curve": []}
    if initial_capital <= 0 or not (0 < allocation_ratio <= 1):
        return {"ok": False, "error": "invalid_capital_or_allocation", "trades": [], "equity_curve": []}
    slip = max(0.0, float(slippage_bps)) / 10_000.0
    fee_rate = max(0.0, float(fee_bps_per_side)) / 10_000.0
    allocation = float(initial_capital) * float(allocation_ratio)
    equity = float(initial_capital)
    position: _Position | None = None
    trades: list[ReplayTrade] = []
    curve: list[dict[str, Any]] = [{"timestamp": stamps[0].isoformat(), "equity": round(equity, 2)}]
    decisions = 0
    skipped = 0

    def fill_price(bar: Bar, side: str, opening: bool) -> float:
        # Buy exposure pays up; selling exposure receives less. For the inverse
        # ETF leg, the ETF itself is still bought/sold (not shorted).
        buying = opening
        return float(bar.open) * (1.0 + slip if buying else 1.0 - slip)

    def close_position(bar: Bar, stamp: datetime, reason: str, at_close: bool = False) -> None:
        nonlocal equity, position
        if position is None:
            return
        raw = float(bar.close if at_close else bar.open)
        exit_price = raw * (1.0 - slip)
        gross = (exit_price - position.entry_price) * position.quantity
        exit_fee = exit_price * position.quantity * fee_rate
        fees = position.entry_fee + exit_fee
        net = gross - fees
        # Entry fee was deducted when opening; only realize gross P&L and the
        # exit fee here to avoid charging it twice to portfolio equity.
        equity += gross - exit_fee
        trades.append(ReplayTrade(position.side, position.symbol, position.entry_time.isoformat(), stamp.isoformat(), round(position.entry_price, 6), round(exit_price, 6), position.quantity, round(gross, 2), round(fees, 2), round(net, 2), reason))
        position = None

    prefixes_l: list[Bar] = []
    prefixes_s: list[Bar] = []
    for idx, stamp in enumerate(stamps):
        lbar, sbar = long_by_time[stamp], short_by_time[stamp]
        prefixes_l.append(lbar)
        prefixes_s.append(sbar)
        if idx == len(stamps) - 1:
            if position:
                close_position(long_by_time[stamp] if position.side == "long" else short_by_time[stamp], stamp, "end_of_data", at_close=True)
            curve.append({"timestamp": stamp.isoformat(), "equity": round(equity, 2)})
            break

        # The signal at this close is executed only at the next synchronized bar.
        try:
            desired = str(signal_provider(stamp, list(prefixes_l), list(prefixes_s))).lower()
        except Exception:
            desired = "flat"
            skipped += 1
        if desired not in {"long", "short", "flat"}:
            desired = "flat"
            skipped += 1
        decisions += 1
        next_stamp = stamps[idx + 1]
        next_l, next_s = long_by_time[next_stamp], short_by_time[next_stamp]

        if position and no_overnight and next_stamp.date() != stamp.date():
            held_bar = lbar if position.side == "long" else sbar
            close_position(held_bar, stamp, "end_of_session", at_close=True)
        elif position and desired != position.side:
            held_bar = next_l if position.side == "long" else next_s
            close_position(held_bar, next_stamp, "signal_exit")
            # Deliberately do not reverse at the same fill; the next signal may reopen.
        elif position is None and desired in {"long", "short"} and not (no_overnight and next_stamp.date() != stamp.date()):
            bar = next_l if desired == "long" else next_s
            sym = long_symbol if desired == "long" else short_symbol
            price = fill_price(bar, desired, opening=True)
            qty = int(allocation // price)
            if qty > 0:
                entry_fee = price * qty * fee_rate
                equity -= entry_fee
                position = _Position(desired, sym, qty, price, next_stamp, entry_fee)
            else:
                skipped += 1
        mark_equity = equity
        if position is not None:
            mark_bar = next_l if position.side == "long" else next_s
            mark_equity += (float(mark_bar.close) - position.entry_price) * position.quantity
        curve.append({"timestamp": next_stamp.isoformat(), "equity": round(mark_equity, 2)})

    wins = sum(t.net_pnl > 0 for t in trades)
    losses = sum(t.net_pnl < 0 for t in trades)
    gross_profit = sum(t.net_pnl for t in trades if t.net_pnl > 0)
    gross_loss = -sum(t.net_pnl for t in trades if t.net_pnl < 0)
    peak = float(initial_capital)
    max_drawdown = 0.0
    for point in curve:
        peak = max(peak, float(point["equity"]))
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - float(point["equity"])) / peak)
    final_equity = curve[-1]["equity"] if curve else initial_capital
    return {
        "ok": True,
        "mode": "chronological_intraday_replay",
        "lookahead": False,
        "execution": {"signal": "bar_close", "fill": "next_synchronized_bar_open", "slippage_bps_per_side": slippage_bps, "fee_bps_per_side": fee_bps_per_side, "no_overnight": no_overnight},
        "initial_capital": round(initial_capital, 2),
        "final_capital": round(float(final_equity), 2),
        "total_return_pct": round((float(final_equity) / initial_capital - 1) * 100, 4),
        "max_drawdown_pct": round(max_drawdown * 100, 4),
        "trade_count": len(trades),
        "win_rate_pct": round(wins / len(trades) * 100, 2) if trades else 0.0,
        "profit_factor": round(gross_profit / gross_loss, 4) if gross_loss else (None if not gross_profit else "inf"),
        "net_pnl": round(sum(t.net_pnl for t in trades), 2),
        "decisions": decisions,
        "skipped_decisions": skipped,
        "trades": [t.__dict__ for t in trades],
        "equity_curve": curve,
    }
