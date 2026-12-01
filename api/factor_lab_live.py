"""Human-confirmed, account-scoped factor execution. Never called by Paper workers."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field

from api.factor_lab_paper import FactorLabPaperLedgerStore
from api.factor_lab_sizing import lot_adjustment


class LiveError(ValueError):
    pass


class LiveAccountBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    account_id: str = Field(min_length=1, max_length=120)
    market: Literal["us", "hk", "cn"]


class LivePolicyBody(LiveAccountBody):
    enabled: bool = False
    strategy_id: str = Field(pattern=r"^FLSV-[a-f0-9]{24}$")
    capital: float = Field(default=10000, gt=0, le=10000000)
    max_order_notional: float = Field(default=5000, gt=0, le=1000000)
    max_batch_notional: float = Field(default=10000, gt=0, le=10000000)
    max_position_weight: float = Field(default=.6, gt=0, le=1)
    fee_reserve_bps: float = Field(default=100, ge=10, le=1000)
    confirmation_token: str = Field(default="", max_length=500)


class LivePreviewBody(LiveAccountBody):
    strategy_id: str = Field(pattern=r"^FLSV-[a-f0-9]{24}$")
    snapshot_id: str = Field(min_length=1, max_length=120)
    artifact_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class LiveConfirmBody(LiveAccountBody):
    batch_id: str = Field(pattern=r"^FLL-[a-f0-9]{24}$")
    preview_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    confirmation: Literal["SUBMIT_LIVE_FACTOR_BATCH"]
    confirmation_token: str = Field(min_length=1, max_length=500)


class LiveCancelBody(LiveAccountBody):
    order_key: str = Field(pattern=r"^FLO-[a-f0-9]{24}$")
    confirmation: Literal["CANCEL_LIVE_FACTOR_ORDER"]
    confirmation_token: str = Field(min_length=1, max_length=500)


class LiveRebindBody(LiveAccountBody):
    """A deliberately separate, L3-gated credential-rotation acknowledgement."""
    confirmation: Literal["REBIND_LIVE_FACTOR_CREDENTIALS"]
    confirmation_token: str = Field(min_length=1, max_length=500)


TERMINAL = {"filled", "canceled", "rejected", "expired", "partialwithdrawal"}


def status_name(value: Any) -> str:
    return str(value).split(".")[-1].lower().removesuffix("status")


def fingerprint(value: Any) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def stamp(now=None):
    return now or datetime.now(timezone.utc)


def build_plan(signal: dict, policy: dict, owned: dict, account: dict) -> dict:
    """Pure sizing; never fund a buy with an unfilled sell or use margin."""
    blocks = list(account.get("blocks", []))
    if not policy.get("enabled"):
        blocks.append("live_disabled")
    if not account.get("in_session"):
        blocks.append("outside_market_session")
    if account.get("open_orders"):
        blocks.append("account_has_open_orders")
    targets = {row["symbol"]: row for row in signal["shadow_plan"]["target_positions"]}
    rows, orders = [], []
    capital = policy["capital"]
    exposure = 0.0
    for symbol in sorted(set(targets) | set(owned)):
        quote = account["quotes"].get(symbol) or {}
        price, lot = quote.get("price", 0), quote.get("lot_size")
        current = int(owned.get(symbol, 0))
        actual = account["positions"].get(symbol, {"quantity": 0, "available_quantity": 0})
        if actual["quantity"] != current:
            blocks.append(f"unmanaged_or_changed_position:{symbol}")
        weight = targets.get(symbol, {}).get("target_weight", 0)
        if price <= 0:
            blocks.append(f"quote_unavailable:{symbol}")
            continue
        requested = int(capital * weight / price)
        sizing = lot_adjustment(requested, lot)
        if sizing["target_quantity"] is None:
            blocks.append(f"lot_unavailable:{symbol}")
            continue
        target = sizing["target_quantity"]
        if weight > policy["max_position_weight"] + 1e-8:
            blocks.append(f"position_weight_limit:{symbol}")
        if weight > 0 and target == 0:
            blocks.append(f"below_one_lot:{symbol}")
        delta = target - current
        if current % sizing["lot_size"]:
            blocks.append(f"owned_odd_lot_requires_manual_review:{symbol}")
        if delta < 0 and -delta > actual["available_quantity"]:
            blocks.append(f"sell_quantity_unavailable:{symbol}")
        value = abs(delta) * price
        if value > policy["max_order_notional"]:
            blocks.append(f"order_notional_limit:{symbol}")
        exposure += target * price
        row = {"symbol": symbol, **sizing, "owned_quantity": current, "broker_quantity": actual["quantity"],
               "available_quantity": actual["available_quantity"], "target_weight": weight,
               "delta": delta, "limit_price": price, "notional": round(value, 4)}
        rows.append(row)
        if delta:
            orders.append({"symbol": symbol, "side": "buy" if delta > 0 else "sell", "quantity": abs(delta), "price": price})
    if exposure > capital + 1e-6:
        blocks.append("capital_limit")
    gross = sum(row["notional"] for row in rows)
    buys = sum(row["quantity"] * row["price"] for row in orders if row["side"] == "buy")
    required_cash = buys * (1 + policy["fee_reserve_bps"] / 10000)
    if gross > policy["max_batch_notional"]:
        blocks.append("batch_notional_limit")
    if required_cash > account["available_cash"]:
        blocks.append("insufficient_cash_with_fee_reserve")
    return {"rows": rows, "orders": sorted(orders, key=lambda row: row["side"] != "sell"),
            "blocks": sorted(set(blocks)), "gross_notional": round(gross, 4),
            "required_cash": round(required_cash, 4), "available_cash": account["available_cash"],
            "currency": account["currency"], "account_fingerprint": fingerprint({
                "positions": account["positions"], "open_orders": account.get("open_orders", [])})}


class FactorLiveStore:
    def __init__(self, root: Path, account_id: str, market: str):
        self.account_id, self.market = account_id, market
        # All markets of an account share one lock and ownership journal.
        self.root = Path(root) / "live_accounts" / fingerprint(account_id)[:24]
        self.state_path = self.root / "execution.json"
        self.policy_path = self.root / f"policy.{market}.json"

    def lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.root / "execution.lock"), timeout=1)

    def read(self):
        state = FactorLabPaperLedgerStore._read_json(self.state_path)
        if self.state_path.exists() and (not state or state.get("account_id") != self.account_id):
            raise LiveError("live_journal_corrupt")
        return state or {"account_id": self.account_id, "owned": {}, "orders": {}, "batches": {}, "latest_preview": {}}

    @staticmethod
    def _assert_not_rebind_pending(state):
        if state.get("rebind_pending"):
            raise LiveError("live_rebind_recovery_required")

    def write(self, state):
        FactorLabPaperLedgerStore._write_json(self.state_path, state)

    def policy(self):
        value = FactorLabPaperLedgerStore._read_json(self.policy_path)
        if self.policy_path.exists() and not value:
            raise LiveError("live_policy_corrupt")
        return value or {"enabled": False}

    def configure(self, policy: dict):
        with self.lock():
            state, previous = self.read(), self.policy()
            self._assert_not_rebind_pending(state)
            if previous.get("strategy_id") != policy["strategy_id"] and (
                any(v for k, v in state["owned"].items() if self.matches(k)) or
                any(row["market"] == self.market and row["status"] not in TERMINAL for row in state["orders"].values())):
                raise LiveError("strategy_binding_has_positions_or_orders")
            policy = {key: value for key, value in policy.items() if key != "confirmation_token"}
            policy["revision"] = uuid4().hex
            FactorLabPaperLedgerStore._write_json(self.policy_path, policy)
            return policy

    def _policy_entries(self):
        """Return every persisted market policy for this logical account."""
        entries = []
        for market in ("us", "hk", "cn"):
            path = self.root / f"policy.{market}.json"
            value = FactorLabPaperLedgerStore._read_json(path)
            if path.exists() and not value:
                raise LiveError("live_policy_corrupt")
            if value:
                entries.append((market, path, value))
        return entries

    @staticmethod
    def _all_owned(state):
        return {symbol: int(quantity) for symbol, quantity in state["owned"].items() if int(quantity) != 0}

    def rebind_identity(self, identity: str, inventory, *, owner_id: str, now=None):
        """L3-authorized, account-wide credential rotation after read-only reconciliation.

        The broker callback is invoked under the shared account lock. It must only read
        orders and positions; this prevents a local batch from being inserted between
        the final check and the policy updates.
        """
        with self.lock():
            state = self.read()
            entries = self._policy_entries()
            selected = self.policy()
            if not selected.get("broker_identity"):
                raise LiveError("live_rebind_requires_existing_binding")
            bound = [(market, path, policy) for market, path, policy in entries if policy.get("broker_identity")]
            if not bound:
                raise LiveError("live_rebind_requires_existing_binding")
            bound_prefixes = {str(policy["broker_identity"])[:12] for _, _, policy in bound}
            if len(bound_prefixes) != 1 and not state.get("rebind_pending"):
                raise LiveError("live_rebind_binding_inconsistent")
            if any(row["status"] not in TERMINAL for row in state["orders"].values()):
                raise LiveError("live_rebind_unresolved_strategy_orders")
            broker = inventory()
            open_orders = list(broker.get("open_orders") or [])
            if open_orders:
                raise LiveError(f"live_rebind_open_orders:{len(open_orders)}")
            # Only factor-owned symbols must reconcile. Other broker positions remain
            # manual/unmanaged; they are reported but never adopted into this ledger.
            expected = self._all_owned(state)
            if broker.get("broker_identity") != identity:
                raise LiveError("live_rebind_credentials_changed_during_audit")
            actual_all = {symbol: int(row["quantity"]) for symbol, row in broker.get("positions", {}).items()
                          if int(row["quantity"]) != 0}
            comparison = [{"symbol": symbol, "strategy_quantity": quantity,
                           "broker_quantity": actual_all.get(symbol, 0),
                           "matches": quantity == actual_all.get(symbol, 0)}
                          for symbol, quantity in sorted(expected.items())]
            differences = [row for row in comparison if not row["matches"]]
            if differences:
                raise LiveError("live_rebind_position_mismatch:" + json.dumps(differences, separators=(",", ":")))
            unmanaged = {symbol: quantity for symbol, quantity in actual_all.items() if symbol not in expected}
            current_identities = sorted(bound_prefixes)
            affected_markets = [market for market, _, _ in bound]
            # A partial prior write can be repaired safely: the shared journal and the
            # fresh broker snapshot above are authoritative, and every policy gets the
            # same current fingerprint below.
            duplicate = all(policy.get("broker_identity") == identity for _, _, policy in bound)
            checked_at = stamp(now).isoformat()
            verification = {"checked_at": checked_at, "open_order_count": 0,
                            "strategy_positions": expected, "position_comparison": comparison,
                            "unmanaged_positions": unmanaged,
                            "position_fingerprint": fingerprint(actual_all),
                            "identity_before_prefixes": current_identities,
                            "identity_after_prefix": identity[:12],
                            "affected_markets": affected_markets,
                            "proof_note": "Verifies current local account state and factor holdings; broker APIs do not prove old and new credentials are the same brokerage sub-account."}
            if duplicate and not state.get("rebind_pending"):
                return {"ok": True, "duplicate": True, "policy": selected, "verification": verification}
            event = {"at": checked_at, "actor_owner_id": owner_id,
                     "previous_identity_prefixes": current_identities,
                     "current_identity_prefix": identity[:12],
                     "affected_markets": affected_markets,
                     "position_fingerprint": verification["position_fingerprint"],
                     "submission_disabled": True}
            # Multiple policy files cannot be replaced as one filesystem operation.
            # Persist a fail-closed recovery marker before the first file changes; a
            # crash leaves normal execution blocked until this same L3 audit is run
            # again and every policy is made consistent.
            state["rebind_pending"] = {"at": checked_at, "current_identity_prefix": identity[:12],
                                       "affected_markets": affected_markets}
            self.write(state)
            updated_by_market = {}
            for market, path, policy in bound:
                # A rebinding never silently restores the previous permission to submit.
                # The user must separately review limits and enable it with L3 again.
                updated = {**policy, "broker_identity": identity, "enabled": False, "revision": uuid4().hex}
                FactorLabPaperLedgerStore._write_json(path, updated)
                updated_by_market[market] = updated
            # Invalidate every account-level review, including another market's preview.
            state["latest_preview"] = {}
            state.pop("rebind_pending", None)
            state["credential_rebinds"] = (list(state.get("credential_rebinds") or []) + [event])[-50:]
            self.write(state)
            return {"ok": True, "duplicate": False, "policy": updated_by_market[self.market],
                    "verification": verification, "audit": event}

    def pause(self):
        # Independent marker allows an emergency stop between submits while a batch owns the journal lock.
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / f"paused.{self.market}").touch()
        return {"ok": True, "paused": True, "message": "New submissions paused; existing orders require cancellation."}

    def resume_marker(self):
        (self.root / f"paused.{self.market}").unlink(missing_ok=True)

    def paused(self):
        return (self.root / f"paused.{self.market}").exists()

    def matches(self, symbol):
        return symbol.rsplit(".", 1)[-1] in {"us": {"US"}, "hk": {"HK"}, "cn": {"SH", "SZ"}}[self.market]

    def active_owned(self, state):
        return {k: v for k, v in state["owned"].items() if v and self.matches(k)}

    def snapshot(self):
        state = self.read()
        return {"ok": True, "account_id": self.account_id, "market": self.market, "policy": self.policy(), "paused": self.paused(),
                "rebind_pending": bool(state.get("rebind_pending")),
                "owned": self.active_owned(state), "batches": sorted([row for row in state["batches"].values() if row["market"] == self.market],
                    key=lambda row: row["created_at"], reverse=True)[:20],
                "orders": [row for row in state["orders"].values() if row["market"] == self.market]}

    def preview(self, source: dict, request: dict, load_account, *, now=None):
        with self.lock():
            state, policy = self.read(), self.policy()
            self._assert_not_rebind_pending(state)
            if policy.get("strategy_id") != request["strategy_id"]:
                raise LiveError("live_strategy_not_bound")
            symbols = sorted({row["symbol"] for row in source["shadow_plan"]["target_positions"]} | set(self.active_owned(state)))
            account = load_account(symbols)
            plan = build_plan(source, policy, self.active_owned(state), account)
            if self.paused():
                plan["blocks"].append("live_paused")
            if any(row["status"] not in TERMINAL for row in state["orders"].values()):
                plan["blocks"].append("unresolved_strategy_orders")
            current = stamp(now)
            batch_id = "FLL-" + uuid4().hex[:24]
            batch = {"batch_id": batch_id, "account_id": self.account_id, "market": self.market, "request": request,
                     "source_as_of": source["shadow_plan"]["as_of"], "strategy_id": request["strategy_id"],
                     "created_at": current.isoformat(), "expires_at": (current + timedelta(seconds=60)).isoformat(),
                     "policy_revision": policy["revision"], "status": "blocked" if plan["blocks"] else "preview", "plan": plan}
            batch["preview_hash"] = fingerprint(batch)
            state["batches"][batch_id] = batch
            state["latest_preview"][self.market] = batch_id
            self.write(state)
            return {"ok": True, "batch": batch}

    def confirm(self, request: dict, load_source, load_account, submit, preflight, *, now=None):
        with self.lock():
            state, policy = self.read(), self.policy()
            self._assert_not_rebind_pending(state)
            batch = state["batches"].get(request["batch_id"])
            if not batch or batch["market"] != self.market or batch["preview_hash"] != request["preview_hash"]:
                raise LiveError("live_preview_mismatch")
            if batch["status"] not in {"preview", "blocked"}:
                return {"ok": True, "duplicate": True, "batch": batch}
            if batch["status"] != "preview" or state["latest_preview"].get(self.market) != batch["batch_id"]:
                raise LiveError("live_preview_not_ready")
            if stamp(now) > datetime.fromisoformat(batch["expires_at"]):
                raise LiveError("live_preview_expired")
            if self.paused() or not policy.get("enabled") or policy["revision"] != batch["policy_revision"]:
                raise LiveError("live_policy_changed_or_paused")
            if any(row["status"] not in TERMINAL for row in state["orders"].values()):
                raise LiveError("unresolved_strategy_orders")
            source = load_source(batch["request"])
            symbols = [row["symbol"] for row in batch["plan"]["rows"]]
            account = load_account(symbols)
            fresh = build_plan(source, policy, self.active_owned(state), account)
            if fresh["blocks"]:
                raise LiveError("live_recheck_blocked:" + ",".join(fresh["blocks"]))
            if fresh["account_fingerprint"] != batch["plan"]["account_fingerprint"]:
                raise LiveError("live_account_changed_refresh_preview")
            # Preserve exact reviewed limits and quantities; never silently reprice.
            for row in batch["plan"]["rows"]:
                latest = account["quotes"][row["symbol"]]
                if latest["lot_size"] != row["lot_size"] or abs(latest["price"] / row["limit_price"] - 1) > .005:
                    raise LiveError("live_price_or_lot_changed_refresh_preview")
            if batch["plan"]["required_cash"] > account["available_cash"]:
                raise LiveError("insufficient_cash_with_fee_reserve")
            # All standard checks run before the first irreversible network call.
            for order in batch["plan"]["orders"]:
                preflight(order, account)
            if stamp(now) > datetime.fromisoformat(batch["expires_at"]):
                raise LiveError("live_preview_expired")
            batch["status"] = "submitting"
            batch["order_keys"] = []
            self.write(state)
            for order in batch["plan"]["orders"]:
                if self.paused():
                    batch["status"] = "stopped"
                    break
                key = "FLO-" + uuid4().hex[:24]
                intent = {**order, "order_key": key, "remark": key, "market": self.market,
                          "batch_id": batch["batch_id"], "strategy_id": batch["strategy_id"], "status": "submitting",
                          "accounted_fill": 0, "created_at": stamp(now).isoformat()}
                state["orders"][key] = intent
                batch["order_keys"].append(key)
                self.write(state)  # Crash/timeout after this point must never retry the submit.
                try:
                    response = submit(intent)
                    if not response.get("order_id") or response.get("dry_run") or str(response["order_id"]).startswith("DRYRUN-"):
                        raise LiveError("live_submit_unconfirmed")
                    intent.update(order_id=response["order_id"], status="submitted")
                except Exception:
                    intent["status"] = "unknown"
                    batch["status"] = "unknown"
                    self.write(state)
                    break
                self.write(state)
            else:
                batch["status"] = "submitted" if batch["order_keys"] else "no_change"
            self.write(state)
            return {"ok": True, "duplicate": False, "batch": batch}

    def _reconcile(self, lookup, *, all_markets: bool):
        with self.lock():
            state = self.read()
            if not all_markets:
                self._assert_not_rebind_pending(state)
            for row in state["orders"].values():
                if (not all_markets and row["market"] != self.market) or row["status"] in TERMINAL:
                    continue
                broker = lookup(deepcopy(row))
                if broker is None:
                    row["reconcile_error"] = "order_not_found_outcome_unknown"
                    self.write(state)
                    continue
                if (broker["symbol"] != row["symbol"] or broker["side"] != row["side"] or
                    broker["quantity"] != row["quantity"] or broker["remark"] != row["remark"] or
                    broker.get("price") != row["price"] or (row.get("order_id") and broker["order_id"] != row["order_id"]) or
                    broker["filled_quantity"] < row["accounted_fill"] or broker["filled_quantity"] > row["quantity"]):
                    raise LiveError("live_order_reconciliation_mismatch")
                if broker["status"] == "filled" and broker["filled_quantity"] != row["quantity"]:
                    raise LiveError("live_filled_quantity_inconsistent")
                filled = broker["filled_quantity"]
                increment = filled - row["accounted_fill"]
                quantity = state["owned"].get(row["symbol"], 0) + increment * (1 if row["side"] == "buy" else -1)
                if quantity < 0:
                    raise LiveError("live_owned_quantity_negative")
                state["owned"][row["symbol"]] = quantity
                row.update(order_id=broker["order_id"], status=broker["status"], accounted_fill=filled,
                           avg_fill_price=broker.get("avg_fill_price"), reconcile_error=None)
                self.write(state)
            for batch in state["batches"].values():
                keys = batch.get("order_keys", [])
                if keys and all(state["orders"][key]["status"] in TERMINAL for key in keys):
                    batch["status"] = "filled" if len(keys) == len(batch["plan"]["orders"]) and all(state["orders"][key]["status"] == "filled" for key in keys) else "closed_with_shortfall"
            self.write(state)
            return state

    def reconcile(self, lookup):
        self._reconcile(lookup, all_markets=False)
        return self.snapshot()

    def reconcile_all(self, lookup):
        """Reconcile every market in the shared account journal before a rebind."""
        state = self._reconcile(lookup, all_markets=True)
        return {"orders": list(state["orders"].values()), "owned": self._all_owned(state)}

    def cancel(self, key, cancel):
        with self.lock():
            state = self.read()
            self._assert_not_rebind_pending(state)
            row = state["orders"].get(key)
            if not row or row["market"] != self.market:
                raise LiveError("live_order_not_found")
            if row["status"] in TERMINAL or row["status"] == "cancel_pending":
                return {"ok": True, "duplicate": True, "order": row}
            if not row.get("order_id"):
                raise LiveError("live_unknown_order_reconcile_first")
            row["status"] = "cancel_pending"
            self.write(state)
            try:
                cancel(row["order_id"])
            except Exception:
                row["reconcile_error"] = "cancel_outcome_unknown_refresh_status"
                self.write(state)
            return {"ok": True, "order": row}
