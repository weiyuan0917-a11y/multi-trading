"""Durable combo intents and cumulative fills; no retry of unknown submissions."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class SpreadStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS combos (id TEXT PRIMARY KEY, scope TEXT NOT NULL, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS combo_events (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT, at TEXT, event TEXT, payload TEXT)")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def encode(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)

    def _save(self, db, row, event):
        previous = db.execute("SELECT payload FROM combos WHERE id=?", (row["id"],)).fetchone()
        if previous and event != "entry_intent_reserved":
            old = json.loads(previous["payload"])
            if {k: v for k, v in old.items() if k != "updated_at"} == {k: v for k, v in row.items() if k != "updated_at"}:
                return
        row["updated_at"] = datetime.now(timezone.utc).isoformat()
        db.execute("UPDATE combos SET payload=? WHERE id=?", (self.encode(row), row["id"]))
        db.execute("INSERT INTO combo_events(id,at,event,payload) VALUES (?,?,?,?)", (row["id"], row["updated_at"], event, self.encode(row)))
        if row.get("owner_id") and row.get("account_id"):
            from api.services.audit_service import append_event
            try:
                append_event("credit_spread_" + event, row, owner_id=row["owner_id"], account_id=row["account_id"])
            except OSError:
                import logging
                logging.getLogger(__name__).exception("Combo evidence persisted in SQLite; global audit append failed")

    def rows(self, scope: str) -> list[dict]:
        with self.connect() as db:
            return [json.loads(row["payload"]) for row in db.execute("SELECT payload FROM combos WHERE scope=?", (scope,))]

    def get(self, scope: str, combo_id: str) -> dict:
        with self.connect() as db:
            found = db.execute("SELECT payload FROM combos WHERE scope=? AND id=?", (scope, combo_id)).fetchone()
        if not found:
            raise ValueError("spread_not_found_in_account")
        return json.loads(found["payload"])

    def request(self, scope: str, request_id: str) -> dict | None:
        combo_id = hashlib.sha256((scope + ":" + request_id).encode()).hexdigest()[:40]
        with self.connect() as db:
            found = db.execute("SELECT payload FROM combos WHERE scope=? AND id=?", (scope, combo_id)).fetchone()
        return json.loads(found["payload"]) if found else None

    def reserve(self, scope: str, request_id: str, payload: dict) -> tuple[dict, bool]:
        combo_id = hashlib.sha256((scope + ":" + request_id).encode()).hexdigest()[:40]
        row = {**payload, "id": combo_id, "scope": scope, "request_id": request_id, "entry_filled": 0, "exit_filled": 0, "state": "submitting", "entry_terminal": False, "exit_terminal": True}
        row["intent_hash"] = hashlib.sha256(self.encode(payload).encode()).hexdigest()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT payload FROM combos WHERE id=?", (combo_id,)).fetchone()
            if previous:
                old = json.loads(previous["payload"])
                if old["intent_hash"] != row["intent_hash"]:
                    raise ValueError("spread_request_id_reused_with_different_intent")
                return old, False
            for item in db.execute("SELECT payload FROM combos WHERE scope=?", (scope,)):
                old = json.loads(item["payload"])
                if old["state"] not in {"closed", "rejected", "cancelled", "dry_run"}:
                    raise ValueError("spread_active_or_unresolved_order_exists")
            db.execute("INSERT INTO combos VALUES (?,?,?)", (combo_id, scope, self.encode(row)))
            self._save(db, row, "entry_intent_reserved")
        return row, True

    def update(self, scope: str, combo_id: str, patch: dict, event: str) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            stored = db.execute("SELECT payload FROM combos WHERE scope=? AND id=?", (scope, combo_id)).fetchone()
            if not stored:
                raise ValueError("spread_not_found_in_account")
            row = {**json.loads(stored["payload"]), **patch}
            self._save(db, row, event)
        return row

    def reserve_exit(self, scope: str, combo_id: str, price: float) -> tuple[dict, bool]:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            found = db.execute("SELECT payload FROM combos WHERE scope=? AND id=?", (scope, combo_id)).fetchone()
            if not found:
                raise ValueError("spread_not_found_in_account")
            row = json.loads(found["payload"])
            if row.get("exit_terminal") is False:
                return row, False
            remaining = row["entry_filled"] - row["exit_filled"]
            if remaining <= 0 or not row["entry_terminal"] or row.get("reconciliation") != "confirmed":
                raise ValueError("spread_exit_requires_terminal_entry_and_confirmed_positions")
            attempt = int(row.get("exit_attempt", 0)) + 1
            row.update(state="exit_submitting", exit_terminal=False, exit_attempt=attempt, exit_request_id=f"{combo_id}-x{attempt}", exit_order_id=None, exit_attempt_filled=0, exit_attempt_notional=0.0, exit_attempt_fee=0.0, exit_quantity=remaining, exit_limit_price=price, exit_requested_at=datetime.now(timezone.utc).isoformat(), exit_cancel_requested_at=None)
            self._save(db, row, "exit_intent_reserved")
        return row, True

    def apply_order(self, scope: str, combo_id: str, detail: dict, *, closing: bool = False) -> dict:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            found = db.execute("SELECT payload FROM combos WHERE scope=? AND id=?", (scope, combo_id)).fetchone()
            if not found:
                raise ValueError("spread_not_found_in_account")
            row = json.loads(found["payload"])
            prefix = "exit" if closing else "entry"
            if str(detail.get("order_id")) != str(row.get(prefix + "_order_id")):
                raise ValueError("spread_order_id_mismatch")
            status = str(detail.get("status", "")).split(".")[-1].lower().removesuffix("status")
            status = {"partialwithdrawal": "partialwithdrawal", "withdrawn": "cancelled"}.get(status, status)
            terminal = status in {"filled", "cancelled", "canceled", "rejected", "expired", "partialwithdrawal"}
            fill = float(detail.get("executed_quantity", 0))
            quantity = row["exit_quantity"] if closing else row["contracts"]
            if not fill.is_integer() or not 0 <= fill <= quantity:
                raise ValueError("invalid_combo_fill_quantity")
            fill = int(fill)
            previous = row.get("exit_attempt_filled", 0) if closing else row["entry_filled"]
            if fill < previous:
                return row  # Ignore an older broker snapshot.
            if row.get(prefix + "_terminal") and not terminal:
                return row
            import math
            price = float(detail.get("executed_price", 0))
            if fill and (not math.isfinite(price) or price <= 0):
                raise ValueError("combo_fill_price_missing")
            if status == "filled" and fill != quantity:
                raise ValueError("filled_combo_quantity_inconsistent")
            changed = fill != previous or row.get(prefix + "_status") != status or (fill and row.get(prefix + "_price") != price)
            if closing:
                row["exit_filled"] += fill - previous
                row["exit_attempt_filled"] = fill
                notional = fill * price * 100
                row["exit_notional"] = row.get("exit_notional", 0) + notional - row.get("exit_attempt_notional", 0)
                row["exit_attempt_notional"] = notional
                from mcp_server.strategy_qqq_0dte.credit_spread import fees
                attempt_fee = fees(fill, 0, 0, closing=True) if fill else 0
                row["exit_fee_estimate"] = row.get("exit_fee_estimate", 0) + attempt_fee - row.get("exit_attempt_fee", 0)
                row["exit_attempt_fee"] = attempt_fee
            else:
                row["entry_filled"] = fill
                row["entry_notional"] = fill * price * 100
            row[prefix + "_terminal"] = terminal
            row[prefix + "_status"] = status
            if fill:
                row[prefix + "_price"] = float(detail["executed_price"])
            if changed:
                row["reconciliation"] = "pending"
            remaining = row["entry_filled"] - row["exit_filled"]
            row["state"] = ("closed" if not remaining else "open") if terminal else ("exit_pending" if closing else "entry_partial" if fill else "entry_pending")
            if terminal and not row["entry_filled"]:
                row["state"] = "rejected" if status == "rejected" else "cancelled"
            if row["state"] == "closed" and row["entry_filled"]:
                from mcp_server.strategy_qqq_0dte.credit_spread import fees
                row["net_pnl"] = row.get("entry_notional", 0) - row.get("exit_notional", 0) - fees(row["entry_filled"], 0, 0) - row.get("exit_fee_estimate", 0)
                row["pnl_source"] = "broker_net_fills_with_estimated_leg_fees"
                row["closed_at"] = row.get("closed_at") or datetime.now(timezone.utc).isoformat()
            self._save(db, row, "combo_order_observed")
        return row


def reconcile(row: dict, broker_positions: list[dict] | None) -> dict[str, Any]:
    if broker_positions is None:
        return {"status": "unreadable", "confirmed": False}
    quantities = {}
    for item in broker_positions:
        symbol = str(item.get("symbol", "")).upper()
        quantity = float(item.get("quantity", 0))
        quantities[symbol] = quantities.get(symbol, 0) + quantity
    remaining = row["entry_filled"] - row["exit_filled"]
    expected = {row["short_symbol"]: -remaining, row["protection_symbol"]: remaining}
    mismatches = {symbol: {"expected": qty, "broker": quantities.get(symbol, 0)} for symbol, qty in expected.items() if quantities.get(symbol, 0) != qty}
    return {"status": "quantity_or_ownership_mismatch" if mismatches else "confirmed", "confirmed": not mismatches, "expected": expected, "mismatches": mismatches}
