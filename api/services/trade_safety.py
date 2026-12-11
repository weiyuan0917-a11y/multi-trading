from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any


_ROOT = Path(os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[2]).resolve()
_DEFAULT_AUDIT_FILE = _ROOT / "logs" / "trade_audit.jsonl"
_IDEMPOTENCY_LOCK = threading.RLock()
_RECENT_ORDER_KEYS: dict[str, float] = {}
_IDEMPOTENCY_CONNECTION_LOCK = threading.RLock()


@dataclass(frozen=True)
class ExistingOrderResponse:
    """A previously accepted order returned for an idempotent retry."""

    order_id: str
    dry_run: bool = False
    idempotent_replay: bool = True


class TradeSafetyBlocked(RuntimeError):
    """Raised when a global live-trading safety guard blocks an order."""

    def __init__(self, reason: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = dict(details or {})


@dataclass(frozen=True)
class DryRunOrderResponse:
    order_id: str
    dry_run: bool = True


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _to_jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, "value"):
        return str(getattr(value, "value"))
    return str(value)


def _audit_file() -> Path:
    raw = str(os.getenv("TRADE_AUDIT_LOG_FILE", "")).strip()
    return Path(raw) if raw else _DEFAULT_AUDIT_FILE


def append_trade_audit(event: str, payload: dict[str, Any]) -> bool:
    row = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": event,
        **payload,
    }
    try:
        path = _audit_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False, default=_to_jsonable, sort_keys=True))
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        return True
    except Exception:
        logging.getLogger(__name__).exception("Trade audit append failed: %s", event)
        return False


def _order_fingerprint(
    *,
    symbol: str,
    side: Any,
    submitted_quantity: int,
    order_type: Any,
    time_in_force: Any,
    submitted_price: Any = None,
) -> str:
    payload = {
        "symbol": str(symbol or "").strip().upper(),
        "side": _to_jsonable(side),
        "quantity": int(submitted_quantity),
        "order_type": _to_jsonable(order_type),
        "time_in_force": _to_jsonable(time_in_force),
        "price": _to_jsonable(submitted_price),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=_to_jsonable)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _dedupe_window_seconds() -> float:
    try:
        return max(0.0, float(os.getenv("TRADE_IDEMPOTENCY_WINDOW_SECONDS", "20")))
    except ValueError:
        return 20.0


def _idempotency_db_path() -> Path:
    configured = str(os.getenv("TRADE_IDEMPOTENCY_DB_PATH", "")).strip()
    return Path(configured).expanduser().resolve() if configured else _ROOT / "data" / "trade" / "order_idempotency.sqlite3"


def _open_idempotency_db() -> sqlite3.Connection:
    path = _idempotency_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=15.0, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS order_idempotency (
            scope_key TEXT NOT NULL,
            request_key TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            response_json TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            expires_at REAL,
            audit_recording_pending INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (scope_key, request_key)
        )"""
    )
    return connection


def _claim_persistent_order(
    *,
    scope_key: str,
    request_key: str,
    payload_hash: str,
    expires_at: float | None,
) -> ExistingOrderResponse | None:
    now = time.time()
    connection = _open_idempotency_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM order_idempotency WHERE expires_at IS NOT NULL AND expires_at < ?", (now,))
        row = connection.execute(
            "SELECT payload_hash, status, response_json FROM order_idempotency WHERE scope_key=? AND request_key=?",
            (scope_key, request_key),
        ).fetchone()
        if row:
            old_hash, status, response_json = row
            if str(old_hash) != payload_hash:
                connection.rollback()
                raise TradeSafetyBlocked(
                    "idempotency_key_payload_conflict",
                    details={"scope": scope_key, "request_key": request_key},
                )
            if status == "submitted" and response_json:
                try:
                    response = json.loads(response_json)
                except json.JSONDecodeError:
                    response = {}
                order_id = str(response.get("order_id") or "").strip() if isinstance(response, dict) else ""
                if order_id:
                    connection.commit()
                    return ExistingOrderResponse(
                        order_id=order_id,
                        dry_run=bool(response.get("dry_run", False)) if isinstance(response, dict) else False,
                    )
            if status == "failed_before_send":
                connection.execute(
                    "UPDATE order_idempotency SET status='submitting', response_json=NULL, updated_at=?, expires_at=? "
                    "WHERE scope_key=? AND request_key=?",
                    (now, expires_at, scope_key, request_key),
                )
                connection.commit()
                return None
            connection.rollback()
            raise TradeSafetyBlocked(
                "submission_outcome_unknown" if status in {"submitting", "unknown"} else "duplicate_order_window",
                details={"scope": scope_key, "request_key": request_key, "status": status},
            )
        connection.execute(
            "INSERT INTO order_idempotency(scope_key, request_key, payload_hash, status, created_at, updated_at, expires_at) "
            "VALUES (?, ?, ?, 'submitting', ?, ?, ?)",
            (scope_key, request_key, payload_hash, now, now, expires_at),
        )
        connection.commit()
        return None
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def _update_persistent_order(
    *,
    scope_key: str | None,
    request_key: str | None,
    status: str,
    response: dict[str, Any] | None = None,
    audit_pending: bool = False,
) -> None:
    if not scope_key or not request_key:
        return
    encoded = json.dumps(response or {}, ensure_ascii=False, sort_keys=True)
    with _IDEMPOTENCY_CONNECTION_LOCK:
        connection = _open_idempotency_db()
        try:
            connection.execute(
                "UPDATE order_idempotency SET status=?, response_json=?, updated_at=?, audit_recording_pending=?, "
                "expires_at=CASE WHEN ?='unknown' THEN NULL ELSE expires_at END "
                "WHERE scope_key=? AND request_key=?",
                (status, encoded, time.time(), int(audit_pending), status, scope_key, request_key),
            )
        finally:
            connection.close()


def _assert_not_duplicate(order_key: str, now: float) -> None:
    window = _dedupe_window_seconds()
    if window <= 0:
        return
    cutoff = now - window
    with _IDEMPOTENCY_LOCK:
        stale = [k for k, ts in _RECENT_ORDER_KEYS.items() if ts < cutoff]
        for key in stale:
            _RECENT_ORDER_KEYS.pop(key, None)
        prev = _RECENT_ORDER_KEYS.get(order_key)
        if prev is not None and prev >= cutoff:
            raise TradeSafetyBlocked(
                "duplicate_order_window",
                details={"order_key": order_key, "window_seconds": window},
            )
        _RECENT_ORDER_KEYS[order_key] = now


def live_trading_kill_switch_enabled() -> bool:
    return _env_bool("TRADE_KILL_SWITCH", False) or _env_bool("LIVE_TRADING_DISABLED", False)


def live_trading_dry_run_enabled() -> bool:
    return _env_bool("TRADE_DRY_RUN", False) or _env_bool("LIVE_TRADING_DRY_RUN", False)


def guard_before_submit_order(
    *,
    symbol: str,
    side: Any,
    submitted_quantity: int,
    order_type: Any,
    time_in_force: Any,
    submitted_price: Any = None,
    source: str = "broker_service.submit_order",
    execution_scope: str | None = None,
    client_request_id: str | None = None,
) -> tuple[str, DryRunOrderResponse | None]:
    order_key = _order_fingerprint(
        symbol=symbol,
        side=side,
        submitted_quantity=int(submitted_quantity),
        order_type=order_type,
        time_in_force=time_in_force,
        submitted_price=submitted_price,
    )
    base = {
        "source": source,
        "order_key": order_key,
        "symbol": str(symbol or "").strip().upper(),
        "side": _to_jsonable(side),
        "quantity": int(submitted_quantity),
        "order_type": _to_jsonable(order_type),
        "time_in_force": _to_jsonable(time_in_force),
        "submitted_price": _to_jsonable(submitted_price),
    }
    if live_trading_kill_switch_enabled():
        append_trade_audit("order.blocked", {**base, "reason": "kill_switch"})
        raise TradeSafetyBlocked("live_trading_kill_switch_enabled", details=base)
    scope_key = str(execution_scope or "default").strip().lower() or "default"
    request_id = str(client_request_id or "").strip()
    payload = {key: base[key] for key in ("symbol", "side", "quantity", "order_type", "time_in_force", "submitted_price")}
    payload_hash = hashlib.sha256(json.dumps(payload | {"scope": scope_key}, sort_keys=True, default=_to_jsonable).encode("utf-8")).hexdigest()
    if request_id:
        request_key = "request:" + request_id
    else:
        request_key = "fingerprint:" + order_key
    window = _dedupe_window_seconds()
    expires_at = None if request_id or window <= 0 else time.time() + window
    if window > 0 or request_id:
        existing = _claim_persistent_order(
            scope_key=scope_key,
            request_key=request_key,
            payload_hash=payload_hash,
            expires_at=expires_at,
        )
        if existing is not None:
            return order_key, existing
    else:
        _assert_not_duplicate(f"{scope_key}:{order_key}", time.monotonic())
    if live_trading_dry_run_enabled():
        order_id = f"DRYRUN-{order_key}"
        append_trade_audit("order.dry_run", {**base, "order_id": order_id})
        _update_persistent_order(scope_key=scope_key, request_key=request_key, status="submitted", response={"order_id": order_id, "dry_run": True})
        return order_key, DryRunOrderResponse(order_id=order_id)
    if not append_trade_audit("order.submit_attempt", {**base, "execution_scope": scope_key, "client_request_id": request_id or None}):
        _update_persistent_order(scope_key=scope_key, request_key=request_key, status="failed_before_send")
        raise TradeSafetyBlocked("trade_audit_unavailable", details={"order_key": order_key})
    with _IDEMPOTENCY_LOCK:
        _RECENT_ORDER_KEYS[f"{scope_key}:{order_key}"] = time.monotonic()
    # The scoped persistent claim remains in 'submitting' until a broker result
    # is recorded. A process crash therefore cannot trigger an unsafe replay.
    submission_key = hashlib.sha256(f"{scope_key}:{request_key}:{order_key}".encode("utf-8")).hexdigest()[:24]
    _SUBMISSION_CONTEXT[submission_key] = (scope_key, request_key)
    return submission_key, None


def record_submit_result(order_key: str, response: Any) -> None:
    response_payload = {
        "order_id": getattr(response, "order_id", None) or (response.get("order_id") if isinstance(response, dict) else None),
        "dry_run": bool(getattr(response, "dry_run", False) or (response.get("dry_run", False) if isinstance(response, dict) else False)),
    }
    scope_key, request_key = _SUBMISSION_CONTEXT.pop(order_key, (None, None))
    order_id = str(response_payload.get("order_id") or "").strip()
    outcome_known = bool(order_id) or response_payload.get("dry_run", False)
    audit_ok = append_trade_audit(
        "order.submit_result" if outcome_known else "order.submit_outcome_unknown",
        {
            "order_key": order_key,
            **response_payload,
        },
    )
    try:
        _update_persistent_order(
            scope_key=scope_key,
            request_key=request_key,
            status="submitted" if outcome_known else "unknown",
            response=response_payload,
            audit_pending=not audit_ok,
        )
    except Exception:
        logging.getLogger(__name__).exception("Order accepted but idempotency result persistence failed; order_id=%s", response_payload.get("order_id"))


def is_broker_price_rejection(error: Exception) -> bool:
    from longbridge.openapi import ErrorKind, OpenApiException

    return (isinstance(error, OpenApiException) and error.kind == ErrorKind.OpenApi
            and error.code == 602035)


def record_submit_error(order_key: str, error: Exception) -> None:
    scope_key, request_key = _SUBMISSION_CONTEXT.pop(order_key, (None, None))
    rejected = is_broker_price_rejection(error)
    response = {"error_type": type(error).__name__}
    if rejected:
        response["broker_code"] = 602035
    try:
        _update_persistent_order(scope_key=scope_key, request_key=request_key,
                                 status="rejected" if rejected else "unknown", response=response)
    except Exception:
        logging.getLogger(__name__).exception("Order submit outcome could not be persisted")
    append_trade_audit(
        "order.submit_error",
        {
            "order_key": order_key,
            "error_type": type(error).__name__,
            "error": str(error),
        },
    )


_SUBMISSION_CONTEXT: dict[str, tuple[str | None, str | None]] = {}
