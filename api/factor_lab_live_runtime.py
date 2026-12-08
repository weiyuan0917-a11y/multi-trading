"""Longbridge adapter for manual factor batches; all broker reads fail closed."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from math import isfinite
import re

from fastapi import HTTPException
from filelock import Timeout

from api.factor_lab_handoff import build_paper_handoff
from api.factor_lab_live import (FactorLiveStore, LiveError, LiveAccountBody, LivePolicyBody, LivePreviewBody,
                                 LiveConfirmBody, LiveCancelBody, LiveRebindBody, fingerprint, status_name, TERMINAL)
from api.factor_lab_strategy import FactorStrategyStore, signal_schedule
from api.factor_lab_worker import market_session_state, validate_quotes
from api.services.trade_safety import live_trading_kill_switch_enabled, live_trading_dry_run_enabled


def number(value):
    parsed = float(value)
    if not isfinite(parsed):
        raise LiveError("broker_number_invalid")
    return parsed


def integer(value):
    parsed = number(value)
    if parsed < 0 or parsed != int(parsed):
        raise LiveError("broker_quantity_invalid")
    return int(parsed)


class BrokerInventoryQueryError(RuntimeError):
    """Safe, stage-specific failure for the account inventory preflight."""

    def __init__(self, stage, cause_or_code):
        if isinstance(cause_or_code, BaseException):
            code = next((getattr(cause_or_code, name, None) for name in ("code", "error_code", "status_code")
                         if getattr(cause_or_code, name, None) is not None), None)
            if not isinstance(code, (str, int)) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(code)):
                code = type(cause_or_code).__name__
        else:
            code = str(cause_or_code)
        self.stage = str(stage)
        self.code = str(code)
        super().__init__(f"broker_inventory_{self.stage}_failed:{self.code}")


def _inventory_query(stage, callback):
    try:
        return callback()
    except BrokerInventoryQueryError:
        raise
    except Exception as exc:
        raise BrokerInventoryQueryError(stage, exc) from exc


def order_dict(row):
    return {"order_id": str(row.order_id), "symbol": str(row.symbol).upper(), "side": status_name(row.side),
            "quantity": integer(row.quantity if hasattr(row, "quantity") else row.submitted_quantity),
            "filled_quantity": integer(row.executed_quantity if hasattr(row, "executed_quantity") else row.executed_qty),
            "order_type": status_name(getattr(row, "order_type", "")),
            "trigger_status": status_name(getattr(row, "trigger_status", "")),
            "trigger_price": str(getattr(row, "trigger_price", None) or 0),
            "tif": status_name(getattr(row, "time_in_force", "")),
            "outside_rth": status_name(getattr(row, "outside_rth", "")),
            "status": status_name(row.status), "remark": str(getattr(row, "remark", "")),
            "price": number(getattr(row, "price", None) or getattr(row, "submitted_price", 0) or 0),
            "avg_fill_price": number(getattr(row, "executed_price", 0) or 0)}


def live_source(root, request):
    store = FactorStrategyStore(root, request["market"])
    version = store.get(request["strategy_id"])
    now = datetime.now(timezone.utc)
    schedule = signal_schedule(version["payload"], now)
    if schedule["status"] != "ready":
        raise LiveError("strategy_not_due")
    source = store._signal(store.root / "signals" / request["strategy_id"] / f"{schedule['as_of']}.json")
    if any(source[key] != request[key] for key in ("snapshot_id", "artifact_hash")):
        raise LiveError("strategy_signal_changed_refresh_required")
    research_at = datetime.fromisoformat(source["strategy_source"]["research_generated_at"].replace("Z", "+00:00"))
    if not 0 <= (now - research_at).total_seconds() <= 90 * 86400:
        raise LiveError("strategy_research_stale")
    if (now.date() - datetime.fromisoformat(schedule["as_of"]).date()).days > 7:
        raise LiveError("strategy_signal_stale")
    # Pure validation. This does not publish to or consume the Paper queue.
    build_paper_handoff(source, {**request, "confirmation": "PUBLISH_PAPER_ONLY", "min_test_days": 40,
                                "min_sharpe_ratio": 0, "max_drawdown_pct": 30}, now=now)
    return source


class LiveBroker:
    def __init__(self, main, owner, account_id, market):
        self.m, self.owner, self.account_id, self.market = main, owner, account_id, market
        rec = main.ACCOUNT_REGISTRY.get_account_record(account_id, owner_id=owner)
        if rec.broker_provider != "longbridge" or market not in {"us", "hk"}:
            raise LiveError("live_market_or_broker_unsupported")
        if main._gateway_enabled():
            raise LiveError("live_gateway_route_unsupported")
        self.identity = self._identity_for(rec)
        self.qctx, self.tctx = main.ensure_contexts(account_id, owner_id=owner)

    @staticmethod
    def _identity_for(record):
        return fingerprint([record.account_id, record.credentials.app_key, record.credentials.access_token])

    def current_identity(self):
        """Re-read the owner-scoped record before committing a credential rotation."""
        rec = self.m.ACCOUNT_REGISTRY.get_account_record(self.account_id, owner_id=self.owner)
        if rec.broker_provider != "longbridge":
            raise LiveError("live_market_or_broker_unsupported")
        return self._identity_for(rec)

    def inventory(self):
        """Read the complete account order/stock inventory without quote or cash calls."""
        from longbridge.openapi import OrderStatus
        today = _inventory_query("today_orders", lambda: list(self.m.broker_get_today_orders(self.tctx)))
        # OrderStatus.Unknown is an SDK sentinel, not a queryable broker status;
        # including it makes Longbridge reject history_orders with error 13.
        pending_statuses = [getattr(OrderStatus, name) for name in dir(OrderStatus)
                            if not name.startswith("_") and status_name(name) not in TERMINAL | {"unknown"}]
        # No implicit 90-day default: include older unfilled GTC orders too.
        history = _inventory_query("history_orders", lambda: list(self.tctx.history_orders(status=pending_statuses,
            start_at=datetime(2000, 1, 1, tzinfo=timezone.utc), end_at=datetime.now(timezone.utc))))
        if len(today) >= 1000 or len(history) >= 1000:
            raise BrokerInventoryQueryError("history_orders", "result_may_be_truncated")
        orders = _inventory_query("order_data", lambda: {row["order_id"]: row for raw in today + history for row in [order_dict(raw)]})
        open_orders = sorted([row for row in orders.values() if row["status"] not in TERMINAL], key=lambda row: row["order_id"])
        def read_positions():
            positions = {}
            for channel in self.m.broker_get_stock_positions(self.tctx).channels:
                for row in channel.positions:
                    symbol = str(row.symbol).upper()
                    current = positions.setdefault(symbol, {"quantity": 0, "available_quantity": 0})
                    current["quantity"] += integer(row.quantity)
                    current["available_quantity"] += integer(row.available_quantity)
            return positions
        positions = _inventory_query("positions", read_positions)
        return {"positions": positions, "open_orders": open_orders}

    def account(self, symbols):
        inventory = self.inventory()
        positions, open_orders = inventory["positions"], inventory["open_orders"]
        currency = {"us": "USD", "hk": "HKD"}[self.market]
        balances = self.m.broker_get_account_balance(self.tctx)
        cash_values = {number(info.available_cash) for balance in balances for info in balance.cash_infos if str(info.currency) == currency}
        if len(cash_values) != 1:
            raise LiveError("broker_currency_cash_unavailable")
        quotes = self.m.broker_get_quotes(self.qctx, symbols)
        static = {str(row.symbol).upper(): row for row in self.m.broker_get_static_info(self.qctx, symbols)}
        payload = {}
        for row in quotes:
            symbol = str(row.symbol).upper()
            time = self.m._extract_quote_timestamp(row)
            payload[symbol] = {"price": number(row.last_done), "timestamp": time.isoformat() if time else None,
                               "lot_size": getattr(static.get(symbol), "lot_size", None)}
        prices, lots = validate_quotes(payload, symbols, now=datetime.now(timezone.utc), max_age_seconds=30)
        blocks = []
        if live_trading_kill_switch_enabled():
            blocks.append("global_kill_switch")
        if live_trading_dry_run_enabled():
            blocks.append("global_dry_run_enabled")
        return {"positions": positions, "open_orders": open_orders, "available_cash": next(iter(cash_values)),
                "currency": currency, "broker_identity": self.identity, "blocks": blocks,
                "in_session": market_session_state(self.market)["in_session"],
                "quotes": {symbol: {"price": prices[symbol], "lot_size": lots[symbol]} for symbol in symbols}}

    def audit_inventory(self):
        """Read-only account audit for a credential rebind; intentionally no quotes/cash."""
        result = self.inventory()
        # The data was read through the context built at __init__. Do not bind it to a
        # different record if credentials changed during the read.
        result["broker_identity"] = self.current_identity()
        return result

    def preflight(self, order, account):
        if live_trading_kill_switch_enabled() or live_trading_dry_run_enabled():
            raise LiveError("live_global_guard_blocked")
        if not market_session_state(self.market)["in_session"]:
            raise LiveError("outside_market_session")
        # Apply the existing risk manager using same-currency cash and the bounded allocation.
        result = self.m.get_manager().full_check_before_order(symbol=order["symbol"], action=order["side"],
            quantity=order["quantity"], price=order["price"], total_assets=account["risk_capital"],
            available_cash=account["available_cash"],
            existing_position_value=account["positions"].get(order["symbol"], {}).get("quantity", 0) * order["price"])
        if not result["passed"]:
            raise LiveError("existing_trade_risk_blocked")

    def submit(self, row):
        if live_trading_kill_switch_enabled() or live_trading_dry_run_enabled() or not market_session_state(self.market)["in_session"]:
            raise LiveError("live_global_guard_blocked")
        quote = self.m.broker_get_quotes(self.qctx, [row["symbol"]])[0]
        stamp = self.m._extract_quote_timestamp(quote)
        if stamp is None or not -5 <= (datetime.now(timezone.utc) - stamp).total_seconds() <= 30 or abs(number(quote.last_done) / row["price"] - 1) > .005:
            raise LiveError("live_quote_changed_before_submit")
        # Refresh buying capacity per order as earlier orders reserve cash.
        if row["side"] == "buy":
            from longbridge.openapi import OrderType, OrderSide
            estimate = self.tctx.estimate_max_purchase_quantity(symbol=row["symbol"], order_type=OrderType.LO,
                side=OrderSide.Buy, price=Decimal(str(row["price"])), currency={"us": "USD", "hk": "HKD"}[self.market], fractional_shares=False)
            if integer(estimate.cash_max_qty) < row["quantity"]:
                raise LiveError("cash_purchase_capacity_changed")
        else:
            available = sum(integer(position.available_quantity)
                for channel in self.m.broker_get_stock_positions(self.tctx).channels
                for position in channel.positions if str(position.symbol).upper() == row["symbol"])
            if available < row["quantity"]:
                raise LiveError("sell_quantity_unavailable")
        response = self.m.broker_service.submit_order(self.tctx, symbol=row["symbol"], order_type="limit", side=row["side"],
            submitted_quantity=row["quantity"], time_in_force="day", submitted_price=Decimal(str(row["price"])),
            remark=row["remark"], client_request_id=row["remark"])
        return {"order_id": str(response.order_id), "dry_run": bool(getattr(response, "dry_run", False))}

    def lookup(self, row):
        if row.get("order_id"):
            return order_dict(self.m.broker_get_order_detail(self.tctx, row["order_id"]))
        start = datetime.fromisoformat(row["created_at"]) - timedelta(days=1)
        all_rows = list(self.m.broker_get_today_orders(self.tctx)) + list(self.tctx.history_orders(start_at=start, end_at=datetime.now(timezone.utc)))
        matches = {str(raw.order_id): raw for raw in all_rows if str(getattr(raw, "remark", "")) == row["remark"]}
        if len(matches) > 1:
            raise LiveError("multiple_orders_for_intent")
        return order_dict(next(iter(matches.values()))) if matches else None


def factor_live_action(action, body, *, owner_id):
    from api import main
    models = {"configure": LivePolicyBody, "preview": LivePreviewBody, "confirm": LiveConfirmBody,
              "cancel": LiveCancelBody, "rebind": LiveRebindBody}
    request = models.get(action, LiveAccountBody).model_validate(body).model_dump()
    root = main._factor_lab_store_for_owner(owner_id).root
    store = FactorLiveStore(root, request["account_id"], request["market"])
    # Resolve explicitly within the logged-in owner's registry, never a changing default account.
    main.ACCOUNT_REGISTRY.get_account_record(request["account_id"], owner_id=owner_id)
    try:
        if action == "status":
            return store.snapshot()
        if action == "pause":
            return store.pause()
        if action == "rebind":
            # Do not even initialize a broker context for credential rotation until
            # the caller proves L3 authority. This action performs broker reads only.
            main._ensure_l3_confirmation(request["confirmation_token"], owner_id=owner_id)
            broker = LiveBroker(main, owner_id, request["account_id"], request["market"])
            # Bring durable factor intent/accounting up to date first. Unknown or
            # unfilled local records then block rebind rather than being overlooked.
            reconciled = store.reconcile_all(broker.lookup)
            outcome = store.rebind_identity(broker.identity, broker.audit_inventory, owner_id=owner_id)
            return {**outcome, "reconciled_order_count": len(reconciled["orders"])}
        broker = LiveBroker(main, owner_id, request["account_id"], request["market"])
        if action == "configure":
            FactorStrategyStore(root, request["market"]).get(request["strategy_id"])
            if request["enabled"]:
                main._ensure_l3_confirmation(request["confirmation_token"], owner_id=owner_id)
            previous = store.policy()
            if previous.get("broker_identity") not in {None, broker.identity}:
                raise LiveError("live_account_credentials_changed")
            policy = store.configure({**request, "broker_identity": broker.identity})
            if request["enabled"]:
                store.resume_marker()
            return {"ok": True, "policy": policy}
        if store.policy().get("broker_identity") != broker.identity:
            raise LiveError("live_account_credentials_changed")
        if action in {"confirm", "cancel"}:
            main._ensure_l3_confirmation(request["confirmation_token"], owner_id=owner_id)
        if action == "refresh":
            return store.reconcile(broker.lookup)
        if action == "cancel":
            return store.cancel(request["order_key"], lambda oid: main.broker_cancel_order(broker.tctx, oid))
        def account(symbols):
            result = broker.account(symbols)
            result["risk_capital"] = store.policy()["capital"]
            return result
        if action == "preview":
            store.reconcile(broker.lookup)
            return store.preview(live_source(root, request), request, account)
        if action == "confirm":
            return store.confirm(request, lambda req: live_source(root, req), account, broker.submit, broker.preflight)
        raise LiveError("live_action_invalid")
    except (ValueError, Timeout) as exc:
        raise HTTPException(status_code=409, detail={"error": "factor_live_rejected", "message": str(exc)}) from exc
