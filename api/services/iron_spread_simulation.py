"""Durable local ledger for four-leg iron spread simulation.

The ledger is intentionally owner/account scoped and rejects malformed or
non-finite state before it can be used for a new entry.
"""
from __future__ import annotations

import json
import hashlib
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api.services.agent_strategy_lab_service import _write_json_atomic
from mcp_server.strategy_qqq_0dte.iron_spread import MODEL, IRON_VARIANTS, local_position_rows, reconcile_local


SCHEMA = "iron_four_leg_simulation.v1"


def state_path(root: Path, owner_id: str, account_id: str) -> Path:
    if not owner_id or not account_id:
        raise ValueError("iron_simulation_owner_and_account_required")
    directory = root / "data" / "owners" / owner_id / "qqq_0dte"
    directory.mkdir(parents=True, exist_ok=True)
    account_key = hashlib.sha256(str(account_id).encode("utf-8")).hexdigest()[:24]
    return directory / ("iron_spread_simulation_" + account_key + ".json")


def empty_state(owner_id: str, account_id: str) -> dict[str, Any]:
    return {"schema": SCHEMA, "owner_id": owner_id, "account_id": account_id, "execution_model": MODEL, "position": None, "closed_trades": [], "events": [], "updated_at": datetime.now(timezone.utc).isoformat()}


def _finite_json(value: Any) -> None:
    # json.dumps with allow_nan=False catches nested NaN/Infinity values.
    json.dumps(value, ensure_ascii=False, allow_nan=False)


def validate_state(state: dict[str, Any], owner_id: str, account_id: str) -> dict[str, Any]:
    if not isinstance(state, dict) or state.get("schema") != SCHEMA:
        raise ValueError("iron_simulation_state_schema_invalid")
    if state.get("owner_id") != owner_id or state.get("account_id") != account_id:
        raise ValueError("iron_simulation_state_scope_mismatch")
    if state.get("execution_model") != MODEL:
        raise ValueError("iron_simulation_execution_model_invalid")
    position = state.get("position")
    if position is not None:
        if position.get("variant") not in IRON_VARIANTS or len(position.get("legs") or []) != 4:
            raise ValueError("iron_simulation_position_requires_four_legs")
        if len({str(leg.get("symbol")) for leg in position["legs"]}) != 4:
            raise ValueError("iron_simulation_position_legs_not_distinct")
        if int(position.get("contracts", 0)) <= 0:
            raise ValueError("iron_simulation_position_quantity_invalid")
    _finite_json(state)
    return state


def load(root: Path, owner_id: str, account_id: str) -> dict[str, Any]:
    path = state_path(root, owner_id, account_id)
    if not path.exists():
        return empty_state(owner_id, account_id)
    try:
        state = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("iron_simulation_state_unreadable") from exc
    return validate_state(state, owner_id, account_id)


def save(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    state = {**state, "schema": SCHEMA, "execution_model": MODEL, "updated_at": datetime.now(timezone.utc).isoformat()}
    validate_state(state, str(state.get("owner_id")), str(state.get("account_id")))
    _write_json_atomic(state_path(root, state["owner_id"], state["account_id"]), state)
    return state


def record_event(root: Path, state: dict[str, Any], event: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    events = list(state.get("events") or [])
    events.append({"event_id": str(uuid.uuid4()), "event": event, "at": datetime.now(timezone.utc).isoformat(), **(payload or {})})
    state = {**state, "events": events[-200:]}
    return save(root, state)


def open_position(root: Path, state: dict[str, Any], position: dict[str, Any]) -> dict[str, Any]:
    if state.get("position") is not None:
        raise ValueError("iron_simulation_active_position_exists")
    position = {**position, "combo_id": position.get("combo_id") or uuid.uuid4().hex[:24], "entry_at": position.get("entry_at") or datetime.now(timezone.utc).isoformat(), "entry_price": position.get("entry_price", position.get("net_credit")), "state": "open", "execution_model": MODEL, "simulation_only": True}
    return record_event(root, {**state, "position": position}, "local_four_leg_entry_filled", {"combo_id": position["combo_id"], "legs": local_position_rows(position)})


def close_position(root: Path, state: dict[str, Any], *, exit_price: float, reason: str, exit_at: str | None = None) -> dict[str, Any]:
    position = state.get("position")
    if not position:
        raise ValueError("iron_simulation_no_active_position")
    pnl = (float(position["entry_price"]) - float(exit_price)) * 100 * int(position["contracts"]) - float(position.get("estimated_round_trip_fee", 0))
    trade = {**position, "exit_at": exit_at or datetime.now(timezone.utc).isoformat(), "exit_price": float(exit_price), "exit_reason": reason, "net_pnl": round(pnl, 6), "state": "closed", "execution_model": MODEL, "simulation_only": True}
    return record_event(root, {**state, "position": None, "closed_trades": [*(state.get("closed_trades") or []), trade][-500:]}, "local_four_leg_exit_filled", {"combo_id": position.get("combo_id"), "reason": reason, "net_pnl": trade["net_pnl"]})


def restore(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    position = state.get("position")
    if position is None:
        return record_event(root, state, "local_four_leg_restore_empty", {"reconciliation": {"status": "confirmed_local", "confirmed": True}})
    check = reconcile_local(position, local_position_rows(position))
    return record_event(root, state, "local_four_leg_restored", {"combo_id": position.get("combo_id"), "reconciliation": check})
