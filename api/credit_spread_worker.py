"""Native spread lifecycle; exits use the position's original strategy config."""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

from api.services.agent_strategy_lab_service import _write_json_atomic
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from mcp_server.strategy_qqq_0dte.credit_spread import MODEL, VARIANT, ET, at, close_debit, exit_reason, fees, orb_signal


TERMINAL = {"closed", "rejected", "cancelled", "dry_run"}


def dry_mode(raw):
    return bool(raw.get("dry_run", True)) or any(os.getenv(key, "").strip().lower() in {"1", "true", "yes", "on"} for key in ("QQQ_0DTE_LIVE_DRY_RUN", "TRADE_DRY_RUN", "LIVE_TRADING_DRY_RUN"))


def completed_bars(bars, cfg, now):
    return [row for row in bars if at(row.get("date") if isinstance(row, dict) else row.date, cfg.assume_bars_timezone) + timedelta(minutes=1) <= now]


def command(w, raw, action, **payload):
    body = {"action": action, "account_id": w._effective_account_id(raw), **payload}
    if action != "select":
        body["confirmation_token"] = w._effective_confirmation_token(raw)
    ok, result = w._api_post_json("/options/credit-spread", body)
    if action != "select":
        cfg = Qqq0dteConfig.from_dict(raw["strategy_config"])
        now = datetime.now(timezone.utc)
        w._append_decision_tail(symbol=cfg.symbol, session_date=now.astimezone(ET).date().isoformat(), bar_dt=now, cfg=cfg, logs=[], action={"step": "native_credit_spread_" + action, "ok": ok, "response": result}, market_opportunity=False)
    if not ok:
        raise RuntimeError(json.dumps(result, ensure_ascii=False))
    return result


def quotes(w, raw, row):
    response = w._api_get_json("/options/credit-spread-quotes?" + urlencode({"short_symbol": row["short_symbol"], "protection_symbol": row["protection_symbol"], "account_id": w._effective_account_id(raw)}))
    if not response or not response.get("ok"):
        raise RuntimeError("spread_two_leg_quotes_unavailable")
    return response["quotes"]


def _flush_shadow_event(w, path, states, state):
    event = state.get("pending_event")
    if not event:
        return
    target = Path(w._shadow_tail_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
    state.pop("pending_event")
    _write_json_atomic(path, states)
    w._SHADOW_LAST_EVENT = event
    w._SHADOW_EVENT_COUNT += 1


def shadow_step(w, raw, bars):
    spec = w._shadow_spec(raw)
    config = spec.get("strategy_config") or {}
    if config.get("strategy_variant") != VARIANT:
        return None
    cfg = Qqq0dteConfig.from_dict(config)
    cfg = w._apply_auto_kline_time_basis(cfg, raw=raw, bars=bars, source="credit_shadow")
    now = datetime.now(timezone.utc)
    bars = completed_bars(bars, cfg, now)
    day = now.astimezone(ET).date().isoformat()
    path = Path(w._shadow_tail_path()).with_name("credit_shadow_state.json")
    states = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    key = str(spec["trial_id"]) + ":" + str(spec["config_hash"])
    state = states.setdefault(key, {"position": None, "attempts": [], "closed": 0})
    _flush_shadow_event(w, path, states, state)
    event = None
    if state["position"]:
        position = state["position"]
        q = quotes(w, raw, position)
        debit = close_debit(position, q[position["short_symbol"]], q[position["protection_symbol"]], now, cfg)
        reason = exit_reason(position, debit, now, cfg)
        if reason:
            event = {"event": "exit_signal", "position": position, "close_reason": reason, "exit_price": debit, "exit_quotes": q, "net_pnl": (position["entry_price"] - debit) * 100 * position["contracts"] - position["estimated_round_trip_fee"]}
            state["position"] = None
            state["closed"] += 1
    else:
        signal = orb_signal(bars, cfg)
        if signal and 0 <= (now - at(signal["at"])).total_seconds() <= 90 and signal["expiry"] == day and day + ":" + signal["right"] not in state["attempts"] and sum(item.startswith(day + ":") for item in state["attempts"]) < cfg.max_trades_per_day:
            response = command(w, raw, "select", strategy_config=config, signal=signal)
            chosen = response.get("spread")
            if chosen:
                state["attempts"].append(day + ":" + signal["right"])
                state["position"] = {**chosen, "entry_at": now.isoformat(), "entry_price": chosen["net_credit"]}
                event = {"event": "entry_signal", "position": state["position"]}
    if event:
        event.update(at=now.isoformat(), session_date=day, trial_id=spec["trial_id"], candidate_id=spec.get("candidate_id"), run_id=spec.get("run_id"), config_hash=spec["config_hash"], execution_model=MODEL, price_source="synchronized_two_leg_bid_ask", recording_only=True, orders_sent=False, **w._worker_account_context(raw))
        event["event_id"] = hashlib.sha256((key + ":" + event["position"]["entry_at"] + ":" + event["event"]).encode()).hexdigest()
        # Persist the transition and event together before appending the tail.
        # A crash may repeat the same event ID, which the report deduplicates.
        state["pending_event"] = event
        _write_json_atomic(path, states)
        _flush_shadow_event(w, path, states, state)
    return {"execution_model": MODEL, "trial_id": spec["trial_id"], "open_position": state["position"], "closed_signals": state["closed"], "orders_sent": False}


def position_rows(rows, raw):
    positions = []
    for row in rows:
        qty = row["entry_filled"] - row["exit_filled"]
        if qty <= 0:
            continue
        for key, sign in (("short_symbol", -1), ("protection_symbol", 1)):
            positions.append({"symbol": row[key], "quantity": sign * qty, "contracts": sign * qty, "ownership": "owned", "release_id": row["release_id"], "config_hash": row["config_hash"], "combo_id": row["id"], "side": "short" if sign < 0 else "long", "account_id": row["account_id"], "broker_provider": row["broker_provider"], "saved_at": row["updated_at"], "owner": {"owner_id": raw.get("owner_id"), "account_id": row["account_id"], "broker_provider": row["broker_provider"]}})
    return positions


def run(w, config_path, raw, cfg):
    w._write_pid()
    rows = []
    dry = dry_mode(raw)
    try:
        while not w._should_stop():
            now = datetime.now(timezone.utc)
            status, error, last_bar = "credit_spread_monitoring", None, None
            try:
                response = w._api_get_json("/options/credit-spreads?" + urlencode({"account_id": w._effective_account_id(raw), "refresh": "true"}))
                if not response or not response.get("ok"):
                    raise RuntimeError("spread_broker_order_sync_unavailable")
                rows = response["combos"]
                # A rejected config update must leave owned-position exits running.
                try:
                    fresh = w._apply_worker_account_context(w._load_worker_config(config_path))
                    if w._effective_account_id(fresh) != w._effective_account_id(raw) or fresh.get("broker_provider") != raw.get("broker_provider"):
                        raise RuntimeError("spread_account_switch_requires_worker_restart")
                    active = [row for row in rows if row["state"] not in TERMINAL]
                    next_cfg, _ = w._resolve_cfg(fresh)
                    validation = w._validate_0dte_config(fresh, next_cfg)
                    if not validation["valid"]:
                        raise RuntimeError("spread_config_reload_invalid")
                    if next_cfg.strategy_variant != VARIANT:
                        raise RuntimeError("spread_engine_switch_requires_flat_account_and_worker_restart")
                    allowed, decision = w._controlled_release_reload_decision(raw, fresh, open_position=active[0] if active else None)
                    if allowed:
                        raw, cfg = fresh, next_cfg
                        w._set_active_strategy_release(raw)
                        dry = dry_mode(raw)
                    else:
                        status = str(decision.get("reason"))
                except Exception as exc:
                    status, error = "credit_spread_config_reload_rejected", str(exc)[:400]
                if not dry:
                    for row in rows:
                        if row["state"] in TERMINAL:
                            continue
                        closing = row.get("exit_terminal") is False
                        prefix = "exit" if closing else "entry"
                        if not row.get(prefix + "_terminal"):
                            stamp = at(row.get("exit_requested_at") if closing else row["entry_at"])
                            if (now - stamp).total_seconds() > cfg.oa_credit_order_timeout_seconds and row.get(prefix + "_order_id") and not row.get(prefix + "_cancel_requested_at"):
                                command(w, raw, "cancel", combo_id=row["id"])
                            continue
                        if row["entry_filled"] > row["exit_filled"]:
                            owned_cfg = Qqq0dteConfig.from_dict(row["strategy_config"])
                            q = quotes(w, raw, row)
                            debit = close_debit(row, q[row["short_symbol"]], q[row["protection_symbol"]], now, owned_cfg)
                            if exit_reason(row, debit, now, owned_cfg):
                                command(w, raw, "close", combo_id=row["id"])
                bars, source = w._fetch_bars(cfg.symbol, 2, "1m")
                cfg = w._apply_auto_kline_time_basis(cfg, raw=raw, bars=bars, source=source)
                bars = completed_bars(bars, cfg, now)
                if bars:
                    last_bar = at(bars[-1].date, cfg.assume_bars_timezone).isoformat()
                shadow_step(w, raw, bars)
                if not dry and status == "credit_spread_monitoring" and not any(row["state"] not in TERMINAL for row in rows):
                    signal = orb_signal(bars, cfg)
                    if signal and 0 <= (now - at(signal["at"])).total_seconds() <= 90:
                        selection = command(w, raw, "select", strategy_config=raw["strategy_config"], signal=signal).get("spread")
                        if selection:
                            release = raw.get("strategy_release") or {}
                            request_id = hashlib.sha256((str(release.get("release_id")) + ":" + signal["expiry"] + ":" + signal["right"]).encode()).hexdigest()
                            command(w, raw, "enter", worker_id=w._worker_account_context(raw).get("worker_instance_id") or os.getenv("MT_WORKER_INSTANCE_ID") or w._WORKER_INSTANCE, request_id=request_id, signal=signal, short_symbol=selection["short_symbol"], protection_symbol=selection["protection_symbol"], release_id=release.get("release_id"), config_hash=release.get("config_hash"))
            except Exception as exc:
                status, error = "credit_spread_blocked", str(exc)[:400]
            w._write_runtime({"status": status, "error": error, "last_loop_at": now.isoformat(), "last_order_sync_at": now.isoformat() if status != "credit_spread_blocked" else None, "last_bar": last_bar, "config_path": config_path, "symbol": cfg.symbol, "dry_run": dry, "execution_model": MODEL, "native_credit_spread_positions": position_rows(rows, raw), "native_credit_spread_combos": rows, "manual_review_locked": any(row["state"] in {"submission_unknown", "exit_submission_unknown", "broker_leg_mapping_unconfirmed", "submitting", "exit_submitting"} or (row["entry_filled"] > row["exit_filled"] and row.get("reconciliation") != "confirmed") for row in rows)}, force=True)
            if not dry:
                positions, read_error = w._api_get_option_positions_checked(raw)
                from api.services.runtime_monitor_service import refresh_runtime_monitor
                try:
                    refresh_runtime_monitor(instance="0dte", owner_id=w._effective_owner_id(raw), root=Path(w.ROOT), broker_read_requested=True, broker_positions=positions, broker_error=read_error)
                except Exception:
                    pass  # The order boundary rejects stale monitor evidence.
            time.sleep(max(5, min(float(raw.get("poll_seconds", 30)), 30)))
    finally:
        w._write_runtime({"status": "stopped", "last_loop_at": datetime.now(timezone.utc).isoformat(), "dry_run": dry, "native_credit_spread_positions": position_rows(rows, raw), "native_credit_spread_combos": rows}, force=True)
        w._remove_pid()
