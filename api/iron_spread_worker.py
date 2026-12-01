"""Worker loop for four-leg iron spread local simulation.

The loop uses live synchronized quotes for paper fills, but never invokes a
broker order endpoint.  Its durable JSON ledger is the source of truth for
restart recovery and local position reconciliation.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from api.services import iron_spread_simulation as ledger
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from mcp_server.strategy_qqq_0dte.iron_spread import ET, IRON_VARIANTS, MODEL, close_debit, exit_reason, local_position_rows


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _within_entry(cfg: Qqq0dteConfig, variant: str, now: datetime) -> bool:
    prefix = variant
    stamp = now.astimezone(ET).strftime("%H:%M")
    return str(getattr(cfg, prefix + "_entry_start_hhmm_et")) <= stamp < str(getattr(cfg, prefix + "_entry_end_hhmm_et"))


def _signal(cfg: Qqq0dteConfig, bar: object, now: datetime) -> dict:
    stamp = getattr(bar, "date", None) if not isinstance(bar, dict) else bar.get("date")
    close = getattr(bar, "close", None) if not isinstance(bar, dict) else bar.get("close")
    value = float(close)
    return {"spot": value, "at": str(stamp), "expiry": now.astimezone(ET).date().isoformat(), "source": "local_four_leg_worker_bar"}


def _request_quotes(w, raw: dict, position: dict) -> dict:
    symbols = [str(leg["symbol"]) for leg in position.get("legs", [])]
    result = w._api_post_json("/options/iron-spread", {"action": "quotes", "account_id": w._effective_account_id(raw), "symbols": symbols})
    if not result[0] or not result[1].get("ok"):
        raise RuntimeError("iron_spread_local_quotes_unavailable")
    return result[1].get("quotes") or {}


def _select(w, raw: dict, cfg: Qqq0dteConfig, signal: dict) -> dict | None:
    ok, result = w._api_post_json("/options/iron-spread", {"action": "select", "account_id": w._effective_account_id(raw), "strategy_config": raw.get("strategy_config") or {}, "signal": signal})
    if not ok or not result.get("ok"):
        raise RuntimeError(json.dumps(result, ensure_ascii=False))
    return result.get("spread")


def run(w, config_path: str, raw: dict, cfg: Qqq0dteConfig):
    variant = str(cfg.strategy_variant)
    if variant not in IRON_VARIANTS:
        raise ValueError("iron_spread_worker_variant_required")
    w._write_pid()
    owner = w._effective_owner_id(raw)
    account = w._effective_account_id(raw)
    root = Path(w.ROOT)
    state = ledger.restore(root, ledger.load(root, owner, account))
    status = "iron_spread_local_simulation"
    try:
        while not w._should_stop():
            now = _now()
            error = None
            last_bar = None
            try:
                bars, source = w._fetch_bars(cfg.symbol, max(2, int(raw.get("history_days", 2))), str(raw.get("kline", "1m")))
                bars = [bar for bar in bars if (getattr(bar, "date", None) if not isinstance(bar, dict) else bar.get("date"))]
                if bars:
                    last_bar = str(getattr(bars[-1], "date", None) if not isinstance(bars[-1], dict) else bars[-1].get("date"))
                position = state.get("position")
                if position:
                    quotes = _request_quotes(w, raw, position)
                    debit = close_debit(position, quotes, now, cfg, variant)
                    reason = exit_reason(position, debit, now, cfg, variant)
                    if reason:
                        state = ledger.close_position(root, state, exit_price=debit, reason=reason, exit_at=now.isoformat())
                elif bars and _within_entry(cfg, variant, now):
                    signal = _signal(cfg, bars[-1], now)
                    spread = _select(w, raw, cfg, signal)
                    if spread:
                        state = ledger.open_position(root, state, {**spread, "entry_at": now.isoformat(), "entry_price": spread["net_credit"]})
                status = "iron_spread_local_simulation"
            except Exception as exc:
                status, error = "iron_spread_local_simulation_blocked", str(exc)[:500]
            runtime = {
                "status": status,
                "error": error,
                "last_loop_at": now.isoformat(),
                "last_bar": last_bar,
                "config_path": config_path,
                "symbol": cfg.symbol,
                "dry_run": True,
                "simulation_only": True,
                "orders_sent": False,
                "execution_model": MODEL,
                "iron_spread_position": state.get("position"),
                "iron_spread_positions": local_position_rows(state.get("position") or {}, owner_id=owner, account_id=account),
                "iron_spread_closed_trades": state.get("closed_trades") or [],
                "iron_spread_reconciliation": {"status": "confirmed_local", "confirmed": True, "source": "local_simulation"},
                "state_updated_at": state.get("updated_at"),
                "source": source if "source" in locals() else None,
            }
            w._write_runtime(runtime, force=True)
            time.sleep(max(5, min(float(raw.get("poll_seconds", 30)), 30)))
    finally:
        w._write_runtime({"status": "stopped", "dry_run": True, "simulation_only": True, "orders_sent": False, "execution_model": MODEL, "iron_spread_position": state.get("position"), "iron_spread_positions": local_position_rows(state.get("position") or {}, owner_id=owner, account_id=account)}, force=True)
        w._remove_pid()
