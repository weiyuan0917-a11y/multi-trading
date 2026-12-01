"""Account-scoped native spread execution and recovery boundary."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from api.brokers import service_layer as broker
from api.services.credit_spread_store import SpreadStore, reconcile
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from mcp_server.strategy_qqq_0dte.credit_spread import MODEL, VARIANT, ET, at, close_debit, fees, number, select_spread, spread_meta, validate_config


def scope_paths(root: Path, owner: str, account: str):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{2,79}", owner or "") or not account:
        raise ValueError("spread_owner_and_account_required")
    directory = root / "data" / "owners" / owner / "qqq_0dte"
    scope = hashlib.sha256((owner + ":" + account).encode()).hexdigest()
    return directory, scope, SpreadStore(directory / "credit_spreads.sqlite3")


def read_config(directory: Path, account: str) -> tuple[dict, Qqq0dteConfig]:
    raw = json.loads((directory / "live_worker_config.json").read_text(encoding="utf-8-sig"))
    if raw.get("account_id") != account or raw.get("owner_id") not in (None, "", directory.parent.name) or raw.get("broker_provider") not in {"longbridge", "longport"}:
        raise ValueError("spread_account_or_broker_mismatch")
    evidence_path = directory / ("credit_spread_readiness_" + hashlib.sha256(account.encode()).hexdigest()[:24] + ".json")
    if evidence_path.exists():
        raw["credit_spread_account_readiness"] = json.loads(evidence_path.read_text(encoding="utf-8"))
    cfg = Qqq0dteConfig.from_dict(raw.get("strategy_config") or {})
    return raw, cfg


def save_readiness(root: Path, owner: str, account: str, evidence: dict) -> dict:
    directory, _, _ = scope_paths(root, owner, account)
    read_config(directory, account)
    now = datetime.now(timezone.utc)
    value = {**evidence, "account_id": account, "verified_by": owner, "verified_at": now.isoformat()}
    rights = value.get("verified_rights") or []
    if not rights:
        raise ValueError("spread_at_least_one_verified_right_required")
    for right in rights:
        readiness({"credit_spread_account_readiness": value}, account, right, now)
    if (at(value["expires_at"]) - now).total_seconds() > 7 * 86400:
        raise ValueError("spread_readiness_validity_cannot_exceed_seven_days")
    from api.services.agent_strategy_lab_service import _write_json_atomic
    path = directory / ("credit_spread_readiness_" + hashlib.sha256(account.encode()).hexdigest()[:24] + ".json")
    _write_json_atomic(path, value)
    from api.services.audit_service import append_event
    append_event("credit_spread_account_attested", {"evidence": value}, owner_id=owner, account_id=account)
    return value


def signed_positions(tctx) -> list[dict]:
    positions = broker.get_stock_positions(tctx)
    return [{"symbol": row.symbol, "quantity": number(row.quantity)} for channel in positions.channels for row in channel.positions]


def fresh_quotes(qctx, symbols: list[str]) -> dict:
    # Depth has no source timestamp in the old SDK. Use the option quote's
    # exchange timestamp conservatively; a recently received stale quote fails.
    stamps = {row.symbol: row.timestamp for row in broker.get_option_quotes(qctx, symbols)}
    result = {}
    for symbol in symbols:
        depth = broker.get_depth(qctx, symbol)
        bids, asks = depth.bids, depth.asks
        if not bids or not asks or symbol not in stamps:
            continue
        result[symbol] = {"bid": number(bids[0].price), "ask": number(asks[0].price), "timestamp": at(stamps[symbol]).isoformat()}
    return result


def select_live(qctx, cfg: Qqq0dteConfig, signal: dict) -> dict | None:
    from datetime import date
    chain = broker.get_option_chain_by_date(qctx, cfg.symbol, date.fromisoformat(signal["expiry"]))
    candidates = []
    for item in chain:
        if not item.standard:
            continue
        strike = number(item.price)
        spot = number(signal["spot"])
        if abs(strike - spot) <= cfg.oa_credit_short_otm_distance + cfg.oa_credit_wing_width + 5:
            symbol = item.put_symbol if signal["right"] == "put" else item.call_symbol
            if symbol:
                candidates.append(symbol)
    return select_spread(fresh_quotes(qctx, candidates), signal, cfg, datetime.now(timezone.utc))


def native_payload(row: dict, *, closing: bool = False) -> dict:
    # Debit vertical convention: Call low/high, Put high/low. The account
    # readiness attestation must include a broker-confirmed direction mapping.
    return {"side": "Buy" if closing else "Sell", "order_type": "LO", "submitted_quantity": str(row["exit_quantity"] if closing else row["contracts"]), "submitted_price": str(row["exit_limit_price"] if closing else row["net_credit"]), "strategy": "VerticalCallSpread" if row["right"] == "call" else "VerticalPutSpread", "legs": [{"symbol": row[key], "ratio_quantity": "1"} for key in ("short_symbol", "protection_symbol")], "remark": "mt-spread:" + (row["exit_request_id"] if closing else row["id"]), "client_request_id": row["exit_request_id"] if closing else row["id"]}


def readiness(raw: dict, account: str, right: str, now: datetime) -> dict:
    evidence = raw.get("credit_spread_account_readiness") or {}
    if evidence.get("account_id") != account or evidence.get("permission_confirmed") is not True or evidence.get("native_leg_directions_confirmed") is not True or not evidence.get("verified_by") or not evidence.get("broker_evidence"):
        raise ValueError("spread_account_permission_and_native_directions_unconfirmed")
    if right not in evidence.get("verified_rights", []):
        raise ValueError("spread_native_direction_not_verified_for_right")
    if not at(evidence["verified_at"]) <= now < at(evidence["expires_at"]):
        raise ValueError("spread_account_readiness_expired")
    # A brokerage-approved reservation is a cap, not a claimed margin preview.
    if number(evidence.get("margin_reservation_usd", 0)) <= 0:
        raise ValueError("spread_broker_margin_reservation_unconfirmed")
    return evidence


def enter(root: Path, owner: str, account: str, body: dict, qctx, tctx) -> dict:
    directory, scope, store = scope_paths(root, owner, account)
    raw, cfg = read_config(directory, account)
    validate_config(cfg)
    release = raw.get("strategy_release") or {}
    if cfg.strategy_variant != VARIANT or not release.get("release_id") or body.get("release_id") != release["release_id"] or body.get("config_hash") != release.get("config_hash"):
        raise ValueError("spread_approved_release_required")
    from api.services.agent_strategy_lab_service import _strategy_config_fingerprint
    if release["config_hash"] != _strategy_config_fingerprint(raw["strategy_config"]):
        raise ValueError("spread_config_hash_mismatch")
    previous_request = store.request(scope, str(body["request_id"]))
    if previous_request:
        for key in ("short_symbol", "protection_symbol", "release_id", "config_hash"):
            if previous_request.get(key) != body.get(key):
                raise ValueError("spread_request_id_reused_with_different_intent")
        return previous_request
    if raw.get("dry_run", True):
        raise ValueError("spread_worker_simulation_mode")
    from api.services.runtime_monitor_service import entry_risk_check
    monitor = entry_risk_check(owner_id=owner, instance="0dte", root=root)
    if not monitor.get("monitor_present") or not monitor.get("open_entries_allowed"):
        raise ValueError("spread_runtime_entry_blocked")
    now = datetime.now(timezone.utc)
    signal = body["signal"]
    if not 60 <= (now - at(signal["at"])).total_seconds() <= 90 or signal["expiry"] != now.astimezone(ET).date().isoformat() or not cfg.oa_credit_entry_start_hhmm_et <= now.astimezone(ET).strftime("%H:%M") < cfg.oa_credit_entry_end_hhmm_et:
        raise ValueError("spread_signal_stale_or_outside_window")
    if number(signal["range_high"]) <= number(signal["range_low"]) or not (number(signal["spot"]) < number(signal["range_low"]) * (1 - cfg.oa_credit_breakout_buffer_pct) if signal["right"] == "call" else number(signal["spot"]) > number(signal["range_high"]) * (1 + cfg.oa_credit_breakout_buffer_pct)):
        raise ValueError("spread_signal_direction_inconsistent_with_range")
    evidence = readiness(raw, account, signal["right"], now)
    symbols = [body["short_symbol"], body["protection_symbol"]]
    chosen = select_spread(fresh_quotes(qctx, symbols), signal, cfg, now)
    if not chosen:
        raise ValueError("spread_selection_failed_on_fresh_quotes")
    if chosen["short_symbol"] != body["short_symbol"] or chosen["protection_symbol"] != body["protection_symbol"]:
        raise ValueError("spread_requested_leg_direction_mismatch")
    positions = signed_positions(tctx)
    from api.services.option_short_guard import parse_option_symbol
    if any((meta := parse_option_symbol(row["symbol"])) and meta.underlying == "QQQ" and row["quantity"] != 0 for row in positions):
        raise ValueError("spread_existing_leg_ownership_conflict")
    balance = broker.get_account_balance(tctx)
    usd = [row for row in balance if str(row.currency).upper() == "USD"]
    reserve = number(evidence["margin_reservation_usd"])
    collateral = chosen["width"] * 100 * chosen["contracts"] + chosen["estimated_round_trip_fee"]
    if not usd or reserve < collateral or number(usd[0].buy_power) < reserve:
        raise ValueError("spread_margin_reservation_or_USD_buying_power_insufficient")
    today = now.astimezone(ET).date().isoformat()
    previous = store.rows(scope)
    if sum(row.get("session_date") == today and row.get("entry_order_id") is not None and row.get("state") != "dry_run" for row in previous) >= cfg.max_trades_per_day:
        raise ValueError("spread_daily_entry_limit")
    risk_config = raw.get("intraday_risk_guard") or {}
    closed = sorted([row for row in previous if row.get("state") == "closed" and at(row["closed_at"]).astimezone(ET).date().isoformat() == today], key=lambda row: row["closed_at"])
    pnl = sum(number(row["net_pnl"]) for row in closed)
    streak = 0
    for item in reversed(closed):
        if number(item["net_pnl"]) >= 0:
            break
        streak += 1
    loss_limit = number(risk_config.get("max_realized_loss", 300))
    streak_limit = int(risk_config.get("max_consecutive_losses", 3))
    if (loss_limit > 0 and pnl <= -loss_limit) or (streak_limit > 0 and streak >= streak_limit):
        raise ValueError("spread_intraday_loss_limit")
    row, created = store.reserve(scope, str(body["request_id"]), {**chosen, "release_id": release["release_id"], "config_hash": release["config_hash"], "strategy_config": raw["strategy_config"], "entry_at": now.isoformat(), "session_date": today, "owner_id": owner, "account_id": account, "broker_provider": raw["broker_provider"], "worker_id": body.get("worker_id"), "margin_reservation_usd": reserve})
    if not created:
        return row
    try:
        result = broker.submit_native_vertical(tctx, payload=native_payload(row))
    except Exception:
        store.update(scope, row["id"], {"state": "submission_unknown"}, "entry_submission_unconfirmed")
        raise
    return store.update(scope, row["id"], {"entry_order_id": str(result["order_id"]), "state": "dry_run" if result.get("dry_run") else "entry_pending", "entry_terminal": bool(result.get("dry_run"))}, "native_combo_submitted")


def observe(root: Path, owner: str, account: str, combo_id: str, tctx) -> dict:
    _, scope, store = scope_paths(root, owner, account)
    row = store.get(scope, combo_id)
    closing = bool(row.get("exit_order_id"))
    order_id = row.get("exit_order_id" if closing else "entry_order_id")
    if order_id and row["state"] != "dry_run":
        detail = broker.native_combo_detail(tctx, order_id)
        legs = (detail.get("multi_leg") or {}).get("legs") or []
        expected = {row["short_symbol"]: "Buy" if closing else "Sell", row["protection_symbol"]: "Sell" if closing else "Buy"}
        actual = {leg.get("symbol"): leg.get("side") for leg in legs if str(leg.get("ratio_quantity")) == "1"}
        if actual != expected:
            return store.update(scope, combo_id, {"state": "broker_leg_mapping_unconfirmed", "reconciliation": "unconfirmed"}, "native_leg_direction_mismatch")
        row = store.apply_order(scope, combo_id, detail, closing=closing)
    try:
        check = reconcile(row, signed_positions(tctx))
    except Exception:
        check = reconcile(row, None)
    return store.update(scope, combo_id, {"reconciliation": check["status"], "broker_position_check": check}, "broker_positions_reconciled")


def close(root: Path, owner: str, account: str, combo_id: str, qctx, tctx) -> dict:
    _, scope, store = scope_paths(root, owner, account)
    row = observe(root, owner, account, combo_id, tctx)
    cfg = Qqq0dteConfig.from_dict(row["strategy_config"])
    now = datetime.now(timezone.utc)
    quotes = fresh_quotes(qctx, [row["short_symbol"], row["protection_symbol"]])
    price = close_debit(row, quotes[row["short_symbol"]], quotes[row["protection_symbol"]], now, cfg)
    row, created = store.reserve_exit(scope, combo_id, price)
    if not created:
        return row
    try:
        result = broker.submit_native_vertical(tctx, payload=native_payload(row, closing=True))
    except Exception:
        store.update(scope, combo_id, {"state": "exit_submission_unknown"}, "exit_submission_unconfirmed")
        raise
    if result.get("dry_run"):
        return store.update(scope, combo_id, {"exit_order_id": None, "state": "open", "exit_terminal": True, "last_exit_simulated_at": now.isoformat()}, "combo_exit_simulated_without_fill")
    return store.update(scope, combo_id, {"exit_order_id": str(result["order_id"]), "state": "exit_pending"}, "native_combo_exit_submitted")


def cancel(root: Path, owner: str, account: str, combo_id: str, tctx) -> dict:
    _, scope, store = scope_paths(root, owner, account)
    row = store.get(scope, combo_id)
    closing = row.get("exit_terminal") is False
    if row.get("exit_terminal" if closing else "entry_terminal"):
        raise ValueError("spread_order_already_terminal")
    order_id = row.get("exit_order_id" if closing else "entry_order_id")
    if not order_id:
        raise ValueError("spread_unknown_submission_requires_broker_review")
    broker.cancel_order(tctx, order_id)
    prefix = "exit" if closing else "entry"
    return store.update(scope, combo_id, {"state": "cancel_requested", prefix + "_cancel_requested_at": datetime.now(timezone.utc).isoformat()}, "combo_cancel_requested")


def recover(root: Path, owner: str, account: str, combo_id: str, order_id: str, closing: bool, tctx) -> dict:
    _, scope, store = scope_paths(root, owner, account)
    row = store.get(scope, combo_id)
    prefix = "exit" if closing else "entry"
    expected_remark = "mt-spread:" + (row.get("exit_request_id", "") if closing else combo_id)
    detail = broker.native_combo_detail(tctx, order_id)
    if row.get(prefix + "_order_id") or detail.get("remark") != expected_remark or float(detail.get("quantity", 0)) != (row.get("exit_quantity") if closing else row["contracts"]):
        raise ValueError("spread_recovery_order_identity_unconfirmed")
    store.update(scope, combo_id, {prefix + "_order_id": order_id}, "unknown_submission_matched_to_broker_order")
    return observe(root, owner, account, combo_id, tctx)
