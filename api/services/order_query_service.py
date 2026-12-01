"""Account-isolated order snapshots and cross-process query coordination.

Only read requests are paced. Mutations are never retried by this service.
SQLite failures fail closed instead of silently bypassing the broker budget.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from api.services.broker_client_service import broker_rate_limit_retry_after, is_broker_rate_limited


class OrderQueryUnavailable(RuntimeError):
    def __init__(self, reason: str, retry_after: float = 1.0, *, throttled: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = max(0.1, float(retry_after))
        self.status_code = 429 if throttled else 503


ORDER_QUERY_PURPOSE: ContextVar[str] = ContextVar("order_query_purpose", default="safety")
ORDER_QUERY_META: ContextVar[dict[str, Any] | None] = ContextVar("order_query_meta", default=None)


def order_status_name(value: Any) -> str:
    text = str(value or "").rsplit(".", 1)[-1].strip()
    aliases = {"partiallyfilled": "PartialFilled", "cancelled": "Canceled"}
    return aliases.get(text.lower().replace("_", ""), text)


def order_status_matches(value: Any, requested: str) -> bool:
    status = order_status_name(value).lower().replace("_", "").replace(" ", "")
    if requested == "active":
        # Unknown/pending-cancel orders cannot establish that the account is clear.
        return status not in {"filled", "canceled", "cancelled", "partialwithdrawal", "rejected", "expired", "failed"}
    if requested == "filled":
        return status == "filled"
    if requested == "cancelled":
        return status in {"canceled", "cancelled", "partialwithdrawal"}
    return True


@contextmanager
def order_query_policy(purpose: str = "safety"):
    token = ORDER_QUERY_PURPOSE.set(purpose if purpose in {"display", "safety", "confirm"} else "safety")
    meta_token = ORDER_QUERY_META.set(None)
    try:
        yield
    finally:
        ORDER_QUERY_META.reset(meta_token)
        ORDER_QUERY_PURPOSE.reset(token)


def identity_keys(provider: str, owner: str, account: str, credential_identity: str) -> tuple[str, str]:
    # Identical credentials under two aliases share a quota, never cached data.
    quota = hashlib.sha256(json.dumps([provider, credential_identity], ensure_ascii=True).encode()).hexdigest()
    scope = hashlib.sha256(json.dumps([provider, owner, account, credential_identity], ensure_ascii=True).encode()).hexdigest()
    return scope, quota


def _encode(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return {"__order_datetime__": value.isoformat()}
    if isinstance(value, date):
        return {"__order_date__": value.isoformat()}
    if isinstance(value, Decimal):
        return {"__order_decimal__": str(value)}
    if isinstance(value, dict):
        return {str(k): _encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    # SDK enums have no useful JSON representation; callers already normalize str(enum).
    return str(value)


def _decode(value: dict[str, Any]) -> Any:
    if len(value) == 1:
        if "__order_datetime__" in value:
            return datetime.fromisoformat(value["__order_datetime__"])
        if "__order_date__" in value:
            return date.fromisoformat(value["__order_date__"])
        if "__order_decimal__" in value:
            return Decimal(value["__order_decimal__"])
    return value


def serialize_orders(rows: list[Any]) -> str:
    out = []
    for row in rows:
        if isinstance(row, dict):
            fields = row
        else:
            fields = {}
            for name in dir(row):
                if name.startswith("_"):
                    continue
                value = getattr(row, name)
                if not callable(value):
                    fields[name] = value
        out.append(_encode(fields))
    return json.dumps(out, ensure_ascii=True, allow_nan=False)


def deserialize_orders(payload: str) -> list[Any]:
    return [SimpleNamespace(**row) for row in json.loads(payload, object_hook=_decode)]


class SharedOrderQueries:
    def __init__(self, path: str | Path, *, interval: float = 1.5, wait_seconds: float = 5.0):
        self.path = str(path)
        self.interval = max(0.01, interval)
        self.wait_seconds = max(0.05, wait_seconds)
        try:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            with self._db() as db:
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE IF NOT EXISTS order_query_budget (
                        quota TEXT PRIMARY KEY, next_at REAL NOT NULL DEFAULT 0,
                        cooldown_until REAL NOT NULL DEFAULT 0, lease TEXT,
                        lease_until REAL NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0,
                        interval_seconds REAL NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS order_query_snapshots (
                        scope TEXT PRIMARY KEY, generation INTEGER NOT NULL,
                        day TEXT NOT NULL, started_at REAL NOT NULL, fetched_at REAL NOT NULL,
                        payload TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS order_query_mutations (
                        token TEXT PRIMARY KEY, quota TEXT NOT NULL, expires_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS order_query_waiters (
                        token TEXT PRIMARY KEY, quota TEXT NOT NULL, expires_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS order_query_metrics (
                        scope TEXT NOT NULL, day TEXT NOT NULL, purpose TEXT NOT NULL,
                        metric TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY(scope,day,purpose,metric)
                    );
                """)
        except sqlite3.Error as exc:
            raise OrderQueryUnavailable("order_query_store_unavailable") from exc

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=2.0)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _metric(db, scope: str, purpose: str, metric: str):
        db.execute(
            "INSERT INTO order_query_metrics VALUES (?,?,?,?,1) "
            "ON CONFLICT(scope,day,purpose,metric) DO UPDATE SET count=count+1",
            (scope, datetime.now(timezone.utc).date().isoformat(), purpose, metric),
        )

    def invalidate(self, quota: str) -> None:
        try:
            with self._db() as db:
                db.execute("INSERT OR IGNORE INTO order_query_budget(quota) VALUES (?)", (quota,))
                db.execute("UPDATE order_query_budget SET generation=generation+1 WHERE quota=?", (quota,))
        except sqlite3.Error as exc:
            raise OrderQueryUnavailable("order_query_store_unavailable") from exc

    def begin_mutation(self, quota: str) -> str:
        token = uuid.uuid4().hex
        try:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT OR IGNORE INTO order_query_budget(quota) VALUES (?)", (quota,))
                db.execute("UPDATE order_query_budget SET generation=generation+1 WHERE quota=?", (quota,))
                db.execute("INSERT INTO order_query_mutations VALUES (?,?,?)", (token, quota, time.time() + 90.0))
        except sqlite3.Error as exc:
            raise OrderQueryUnavailable("order_query_store_unavailable") from exc
        return token

    def end_mutation(self, quota: str, token: str) -> None:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE order_query_budget SET generation=generation+1 WHERE quota=?", (quota,))
            db.execute("DELETE FROM order_query_mutations WHERE quota=? AND token=?", (quota, token))

    def query(self, scope: str, quota: str, loader: Callable[[], list[Any]], *, purpose: str = "safety") -> tuple[list[Any], dict[str, Any]]:
        waiter = uuid.uuid4().hex
        try:
            if purpose != "display":
                with self._db() as db:
                    db.execute("INSERT INTO order_query_waiters VALUES (?,?,?)", (waiter, quota, time.time() + self.wait_seconds))
            return self._query(scope, quota, loader, purpose=purpose)
        except sqlite3.Error as exc:
            raise OrderQueryUnavailable("order_query_store_unavailable") from exc
        finally:
            if purpose != "display":
                try:
                    with self._db() as db:
                        db.execute("DELETE FROM order_query_waiters WHERE token=?", (waiter,))
                except sqlite3.Error:
                    pass  # Expiry releases a crashed/failed waiter.

    def _query(self, scope, quota, loader, *, purpose):
        requested = time.time()
        max_age = 8.0 if purpose == "display" else (0.0 if purpose == "confirm" else 1.5)
        cutoff = requested - max_age
        deadline = time.monotonic() + self.wait_seconds
        lease = uuid.uuid4().hex
        with self._db() as db:
            self._metric(db, scope, purpose, "requests")
        while True:
            now = time.time()
            day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
            error = None
            cached = None
            claimed = False
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("INSERT OR IGNORE INTO order_query_budget(quota) VALUES (?)", (quota,))
                state = db.execute("SELECT * FROM order_query_budget WHERE quota=?", (quota,)).fetchone()
                snapshot = db.execute("SELECT * FROM order_query_snapshots WHERE scope=?", (scope,)).fetchone()
                # Never serve a snapshot across a mutation, future clock jump or UTC day boundary.
                mutation = db.execute("SELECT 1 FROM order_query_mutations WHERE quota=? AND expires_at>? LIMIT 1", (quota, now)).fetchone()
                db.execute("DELETE FROM order_query_mutations WHERE quota=? AND expires_at<=?", (quota, now))
                freshness_cutoff = cutoff if max_age == 0 else max(cutoff, now - max_age)
                if mutation:
                    error = OrderQueryUnavailable("order_query_mutation_pending", 0.5)
                elif (snapshot and snapshot["generation"] == state["generation"] and snapshot["day"] == day
                        and freshness_cutoff <= snapshot["fetched_at"] <= now):
                    cached = snapshot
                    self._metric(db, scope, purpose, "cache_hits")
                elif state["cooldown_until"] > now:
                    self._metric(db, scope, purpose, "cooldown_hits")
                    error = OrderQueryUnavailable("order_query_rate_limited", state["cooldown_until"] - now, throttled=True)
                else:
                    pause = max(0.0, state["next_at"] - now)
                    if purpose == "display" and db.execute("SELECT 1 FROM order_query_waiters WHERE quota=? AND expires_at>? LIMIT 1", (quota, now)).fetchone():
                        pause = max(pause, 0.05)
                    db.execute("DELETE FROM order_query_waiters WHERE quota=? AND expires_at<=?", (quota, now))
                    if state["lease"] and state["lease_until"] > now:
                        pause = max(pause, 0.05)
                    if pause <= 0:
                        interval = max(self.interval, state["interval_seconds"])
                        next_at = now + interval
                        db.execute("UPDATE order_query_budget SET next_at=?,lease=?,lease_until=? WHERE quota=?",
                                   (next_at, lease, now + 90.0, quota))
                        generation = state["generation"]
                        started = now
                        claimed = True
                        self._metric(db, scope, purpose, "broker_calls")
                    elif time.monotonic() >= deadline:
                        self._metric(db, scope, purpose, "deferred")
                        error = OrderQueryUnavailable("order_query_busy", max(0.1, pause), throttled=True)
            if cached is not None:
                return deserialize_orders(cached["payload"]), self._metadata(cached["fetched_at"], "cache", purpose, requested)
            if error:
                raise error
            if claimed:
                break
            time.sleep(min(0.05, pause))
        try:
            rows = list(loader())
            payload = serialize_orders(rows)
        except Exception as exc:
            limited = is_broker_rate_limited(exc)
            retry = (broker_rate_limit_retry_after(exc) or 3.0) + 0.25 if limited else 1.0
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                self._metric(db, scope, purpose, "rate_limited" if limited else "errors")
                db.execute(
                    "UPDATE order_query_budget SET lease=NULL,lease_until=0,cooldown_until=MAX(cooldown_until,?), "
                    "interval_seconds=MAX(interval_seconds,?) WHERE quota=? AND lease=?",
                    (time.time() + retry if limited else 0.0,
                     min(6.0, max(self.interval * 2, retry)) if limited else self.interval, quota, lease),
                )
            if limited:
                raise OrderQueryUnavailable("order_query_rate_limited", retry, throttled=True) from exc
            raise
        fetched = time.time()
        valid = False
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            state = db.execute("SELECT * FROM order_query_budget WHERE quota=?", (quota,)).fetchone()
            valid = state["lease"] == lease and state["generation"] == generation
            valid = valid and datetime.fromtimestamp(fetched, timezone.utc).date().isoformat() == day
            if valid:
                db.execute("INSERT OR REPLACE INTO order_query_snapshots VALUES (?,?,?,?,?,?)",
                           (scope, generation, day, started, fetched, payload))
            db.execute("UPDATE order_query_budget SET lease=NULL,lease_until=0 WHERE quota=? AND lease=?", (quota, lease))
        if not valid:
            raise OrderQueryUnavailable("order_query_changed_during_refresh", self.interval)
        return deserialize_orders(payload), self._metadata(fetched, "broker", purpose, requested)

    @staticmethod
    def _metadata(fetched, source, purpose, requested):
        return {"source": source, "purpose": purpose, "fetched_at": datetime.fromtimestamp(fetched, timezone.utc).isoformat(),
                "age_seconds": round(max(0.0, time.time() - fetched), 3), "wait_ms": round((time.time() - requested) * 1000, 1)}

    def metrics(self, scope: str) -> dict[str, Any]:
        with self._db() as db:
            rows = db.execute("SELECT purpose,metric,count FROM order_query_metrics WHERE scope=? AND day=?",
                              (scope, datetime.now(timezone.utc).date().isoformat())).fetchall()
        out: dict[str, Any] = {}
        for row in rows:
            out.setdefault(row["purpose"], {})[row["metric"]] = row["count"]
        return out


_STORES: dict[tuple[str, float], SharedOrderQueries] = {}
_STORES_LOCK = threading.Lock()


def configured_store() -> SharedOrderQueries:
    root = Path(os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[2])
    path = str(Path(os.getenv("MULTITRADING_ORDER_QUERY_DB") or root / "data/trade/order_queries.sqlite3").resolve())
    interval = float(os.getenv("MULTITRADING_ORDER_QUERY_INTERVAL_SECONDS", "1.5"))
    with _STORES_LOCK:
        key = (path, interval)
        if key not in _STORES:
            _STORES[key] = SharedOrderQueries(path, interval=interval)
        return _STORES[key]
