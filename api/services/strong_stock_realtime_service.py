from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from api.brokers.longbridge_endpoints import endpoint_kwargs
from api.services.account_registry import get_account_registry


MAX_SYMBOLS_PER_CLIENT = 30
QUOTE_MAX_AGE_SECONDS = 5.0
TICKET_TTL_SECONDS = 60.0


def _positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _attr(value: Any, *names: str) -> Any:
    for name in names:
        candidate = value.get(name) if isinstance(value, dict) else getattr(value, name, None)
        if candidate is not None:
            return candidate
    return None


@dataclass
class _Listener:
    owner_id: str
    symbols: set[str]
    events: queue.Queue[dict[str, Any]] = field(default_factory=lambda: queue.Queue(maxsize=200))


class StrongStockRealtimeService:
    """Owner-scoped Longbridge quote/depth subscriptions for the strong-stock UI."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._contexts: dict[str, Any] = {}
        self._subscribed: dict[str, set[str]] = {}
        self._depth_available: dict[str, bool] = {}
        self._quotes: dict[str, dict[str, dict[str, Any]]] = {}
        self._listeners: dict[str, _Listener] = {}
        self._tickets: dict[str, tuple[str, float]] = {}
        self._last_error: dict[str, str] = {}

    @staticmethod
    def _provider(owner_id: str) -> str:
        try:
            record = get_account_registry().get_account_record(owner_id=owner_id)
            return str(getattr(record, "broker_provider", "") or "").strip().lower()
        except Exception:
            return ""

    @staticmethod
    def _credentials(owner_id: str) -> tuple[str, str, str] | None:
        try:
            record = get_account_registry().get_account_record(owner_id=owner_id)
            credentials = getattr(record, "credentials", None)
            app_key = str(getattr(credentials, "app_key", "") or "").strip()
            app_secret = str(getattr(credentials, "app_secret", "") or "").strip()
            access_token = str(getattr(credentials, "access_token", "") or "").strip()
            if app_key and app_secret and access_token:
                return app_key, app_secret, access_token
        except Exception:
            return None
        return None

    def issue_ticket(self, owner_id: str) -> dict[str, Any]:
        owner = str(owner_id or "").strip().lower()
        if not owner:
            raise ValueError("owner_required")
        ticket = uuid4().hex
        expires_at = time.time() + TICKET_TTL_SECONDS
        with self._lock:
            self._purge_tickets_locked()
            self._tickets[ticket] = (owner, expires_at)
        return {"ticket": ticket, "expires_in_seconds": int(TICKET_TTL_SECONDS)}

    def consume_ticket(self, ticket: str) -> str | None:
        with self._lock:
            self._purge_tickets_locked()
            row = self._tickets.pop(str(ticket or ""), None)
        if not row:
            return None
        owner, expires_at = row
        return owner if expires_at >= time.time() else None

    def open_listener(self, owner_id: str, symbols: list[str]) -> tuple[str, _Listener, dict[str, Any]]:
        owner = str(owner_id or "").strip().lower()
        normalized = self._normalize_symbols(symbols)
        listener = _Listener(owner_id=owner, symbols=set(normalized))
        listener_id = uuid4().hex
        with self._lock:
            self._listeners[listener_id] = listener
        status = self.subscribe(owner, normalized)
        snapshot = self._snapshot(owner, normalized)
        return listener_id, listener, {"type": "ready", "symbols": normalized, "quotes": snapshot, **status}

    def close_listener(self, listener_id: str) -> None:
        with self._lock:
            listener = self._listeners.pop(listener_id, None)
        if listener is not None:
            self._unsubscribe_unused(listener.owner_id)

    def subscribe(self, owner_id: str, symbols: list[str]) -> dict[str, Any]:
        owner = str(owner_id or "").strip().lower()
        normalized = self._normalize_symbols(symbols)
        provider = self._provider(owner)
        if provider not in {"longbridge", "longport"}:
            return {"available": False, "reason": "broker_not_longbridge", "provider": provider or None}
        context = self._context_for(owner)
        if context is None:
            return {"available": False, "reason": self._last_error.get(owner, "push_context_unavailable"), "provider": provider}
        subscribed = self._subscribed.setdefault(owner, set())
        try:
            from longbridge.openapi import SubType

            missing = [symbol for symbol in normalized if symbol not in subscribed]
            depth_available = self._depth_available.get(owner, True)
            if missing:
                try:
                    context.subscribe(missing, [SubType.Quote, SubType.Depth])
                    depth_available = True
                except Exception:
                    # Depth is an optional market-data entitlement. Keep the
                    # list live with Quote when the account lacks depth access.
                    context.subscribe(missing, [SubType.Quote])
                    depth_available = False
                subscribed.update(missing)
                self._depth_available[owner] = depth_available
                realtime_quote = getattr(context, "realtime_quote", None)
                if callable(realtime_quote):
                    try:
                        for symbol, row in zip(missing, realtime_quote(missing) or []):
                            self._on_quote(owner, symbol, row)
                    except Exception:
                        pass
            return {"available": True, "provider": provider, "subscribed_count": len(subscribed), "depth_available": depth_available}
        except Exception as exc:
            self._last_error[owner] = str(exc)[:300]
            return {"available": False, "reason": "push_subscribe_failed", "provider": provider}

    def _context_for(self, owner: str) -> Any | None:
        with self._lock:
            existing = self._contexts.get(owner)
            if existing is not None:
                return existing
            credentials = self._credentials(owner)
            if not credentials:
                self._last_error[owner] = "longbridge_push_credentials_unavailable"
                return None
            try:
                from longbridge.openapi import Config, QuoteContext

                app_key, app_secret, access_token = credentials
                config = Config.from_apikey(app_key, app_secret, access_token, **endpoint_kwargs(), enable_overnight=True, enable_print_quote_packages=False)
                context = QuoteContext(config)
                context.set_on_quote(lambda symbol, event: self._on_quote(owner, symbol, event))
                context.set_on_depth(lambda symbol, event: self._on_depth(owner, symbol, event))
                self._contexts[owner] = context
                return context
            except Exception as exc:
                self._last_error[owner] = str(exc)[:300]
                return None

    def _unsubscribe_unused(self, owner: str) -> None:
        with self._lock:
            subscribed = set(self._subscribed.get(owner, set()))
            wanted = set().union(*(listener.symbols for listener in self._listeners.values() if listener.owner_id == owner))
            stale = sorted(subscribed - wanted)
            context = self._contexts.get(owner)
        if not stale or context is None:
            return
        try:
            from longbridge.openapi import SubType

            try:
                context.unsubscribe(stale, [SubType.Quote, SubType.Depth])
            except Exception:
                context.unsubscribe(stale, [SubType.Quote])
            with self._lock:
                self._subscribed.setdefault(owner, set()).difference_update(stale)
        except Exception:
            # A failed unsubscribe must not interrupt the browser connection;
            # the next successful subscription still refreshes the active set.
            pass

    def _on_quote(self, owner: str, symbol: str, event: Any) -> None:
        update = self._quote_update(owner, symbol, event)
        if update:
            self._publish(owner, update)

    def _on_depth(self, owner: str, symbol: str, event: Any) -> None:
        update = self._depth_update(owner, symbol, event)
        if update:
            self._publish(owner, update)

    def _quote_update(self, owner: str, symbol: str, event: Any) -> dict[str, Any] | None:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return None
        with self._lock:
            row = dict(self._quotes.setdefault(owner, {}).get(sym) or {})
            row.update({"symbol": sym, "available": True, "source": "longbridge_push_quote", "realtime_push": True, "updated_at": datetime.now(timezone.utc).isoformat(), "_updated": time.time()})
            mapping = {
                "last": ("last", "last_done", "price"),
                "prev_close": ("prev_close", "prev_close_price"),
                "open": ("open", "open_price"),
                "high": ("high", "high_price"),
                "low": ("low", "low_price"),
                "volume": ("volume",),
            }
            for target, names in mapping.items():
                value = _positive(_attr(event, *names))
                if value is not None:
                    row[target] = value
            if row.get("last") and row.get("prev_close"):
                row["change_pct"] = round((float(row["last"]) - float(row["prev_close"])) / float(row["prev_close"]) * 100.0, 4)
            self._quotes[owner][sym] = row
            return self._public_row(row)

    def _depth_update(self, owner: str, symbol: str, event: Any) -> dict[str, Any] | None:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return None
        bids = _attr(event, "bids")
        asks = _attr(event, "asks")
        bid = self._first_depth_price(bids)
        ask = self._first_depth_price(asks)
        if bid is None and ask is None:
            return None
        with self._lock:
            row = dict(self._quotes.setdefault(owner, {}).get(sym) or {})
            row.update({"symbol": sym, "available": True, "source": row.get("source") or "longbridge_push_depth", "depth_source": "longbridge_push_depth", "realtime_push": True, "updated_at": datetime.now(timezone.utc).isoformat(), "_updated": time.time()})
            if bid is not None:
                row["bid"] = bid
            if ask is not None:
                row["ask"] = ask
            self._quotes[owner][sym] = row
            return self._public_row(row)

    @staticmethod
    def _first_depth_price(rows: Any) -> float | None:
        if not isinstance(rows, (list, tuple)) or not rows:
            return None
        return _positive(_attr(rows[0], "price", "bid", "ask"))

    def _snapshot(self, owner: str, symbols: list[str]) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public_row(self._quotes.get(owner, {}).get(symbol, {"symbol": symbol, "available": False})) for symbol in symbols]

    def _publish(self, owner: str, quote: dict[str, Any]) -> None:
        event = {"type": "quote", "quote": quote}
        symbol = str(quote.get("symbol") or "")
        with self._lock:
            listeners = [listener for listener in self._listeners.values() if listener.owner_id == owner and symbol in listener.symbols]
        for listener in listeners:
            try:
                listener.events.put_nowait(event)
            except queue.Full:
                try:
                    listener.events.get_nowait()
                    listener.events.put_nowait(event)
                except queue.Empty:
                    pass

    @staticmethod
    def _normalize_symbols(symbols: list[str]) -> list[str]:
        return list(dict.fromkeys(str(symbol or "").strip().upper() for symbol in symbols if str(symbol or "").strip()))[:MAX_SYMBOLS_PER_CLIENT]

    @staticmethod
    def _public_row(row: dict[str, Any]) -> dict[str, Any]:
        age = time.time() - float(row.get("_updated") or 0.0)
        available = bool(row.get("available")) and age <= QUOTE_MAX_AGE_SECONDS
        return {key: value for key, value in row.items() if not key.startswith("_")} | {"available": available, "age_seconds": round(age, 3) if row.get("_updated") else None}

    def _purge_tickets_locked(self) -> None:
        now = time.time()
        self._tickets = {ticket: row for ticket, row in self._tickets.items() if row[1] >= now}


_SERVICE = StrongStockRealtimeService()


def get_strong_stock_realtime_service() -> StrongStockRealtimeService:
    return _SERVICE
