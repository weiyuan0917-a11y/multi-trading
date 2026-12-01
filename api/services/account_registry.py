from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional
from urllib.parse import quote, unquote

from api.brokers import BrokerCredentials, get_broker_adapter
from api.brokers import service_layer as broker_service
from api.services.broker_client_service import (
    BROKER_CONNECT_BREAKER_SECONDS,
    broker_rate_limit_retry_after,
    is_broker_rate_limited,
)
from api.services.credential_vault import decrypt_credentials, encrypt_credentials
from config.live_settings import live_settings

_ROOT = os.path.abspath(
    os.getenv("MULTITRADING_ROOT")
    or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
_ACCOUNTS_DATA_DIR = os.path.join(_ROOT, "data", "accounts")
BROKER_CONNECT_IN_PROGRESS_SECONDS = max(2.0, float(os.getenv("BROKER_CONNECT_IN_PROGRESS_SECONDS", "8")))


def _connect_failure_cooldown(err: Exception | str) -> float:
    retry_after = broker_rate_limit_retry_after(err)
    if retry_after is not None:
        # Keep a small floor to avoid a thundering herd when the broker says
        # "retry after: 0.xs" and cap untrusted server values.
        return min(300.0, max(5.0, retry_after))
    return BROKER_CONNECT_BREAKER_SECONDS


def _close_context(ctx: Any) -> None:
    if ctx is None:
        return
    close_fn = getattr(ctx, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _unbind_and_close_contexts(rec: "AccountRecord") -> None:
    broker_service.unbind_contexts(rec.quote_ctx, rec.trade_ctx)
    _close_context(rec.quote_ctx)
    _close_context(rec.trade_ctx)


@dataclass
class AccountRecord:
    owner_id: str
    account_id: str
    broker_provider: str
    credentials: BrokerCredentials
    is_default: bool = False
    status: str = "registered"
    last_error: Optional[str] = None
    last_init_at: Optional[str] = None
    connect_breaker_until_ts: float = 0.0
    last_reset_ts: float = 0.0
    manual_disconnected: bool = False
    quote_ctx: Optional[Any] = None
    trade_ctx: Optional[Any] = None
    lock: threading.RLock = field(default_factory=threading.RLock)
    connect_lock: threading.Lock = field(default_factory=threading.Lock)


class AccountRegistry:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._accounts: dict[str, dict[str, AccountRecord]] = {}
        self._default_account_ids: dict[str, str] = {}
        self._persist_locks: dict[str, threading.Lock] = {}
        self._load_all_from_disk()

    @staticmethod
    def _normalize_owner_id(owner_id: str | None = None) -> str:
        v = str(owner_id or "").strip().lower()
        return v or "__system__"

    @staticmethod
    def _owner_file_name(owner_id: str) -> str:
        return f"{quote(owner_id, safe='')}.json"

    def _owner_file_path(self, owner_id: str) -> str:
        return os.path.join(_ACCOUNTS_DATA_DIR, self._owner_file_name(owner_id))

    @staticmethod
    def _safe_status(status: str | None) -> str:
        s = str(status or "").strip()
        return s or "registered"

    def _record_to_dict(self, rec: AccountRecord) -> dict[str, Any]:
        credential_payload = {
            "app_key": rec.credentials.app_key,
            "app_secret": rec.credentials.app_secret,
            "access_token": rec.credentials.access_token,
            "extras": dict(rec.credentials.extras or {}),
        }
        return {
            "owner_id": rec.owner_id,
            "account_id": rec.account_id,
            "broker_provider": rec.broker_provider,
            "credentials": {"encrypted": encrypt_credentials(credential_payload)},
            "is_default": bool(rec.is_default),
            "status": self._safe_status(rec.status),
            "last_error": rec.last_error,
            "last_init_at": rec.last_init_at,
            "connect_breaker_until_ts": float(rec.connect_breaker_until_ts or 0.0),
            "last_reset_ts": float(rec.last_reset_ts or 0.0),
            "manual_disconnected": bool(rec.manual_disconnected),
        }

    def _persist_owner(self, owner_id: str) -> None:
        owner = self._normalize_owner_id(owner_id)
        with self._lock:
            owner_accounts = self._accounts.get(owner) or {}
            default_id = self._default_account_ids.get(owner)
            payload = {
                "owner_id": owner,
                "default_account_id": default_id,
                "accounts": [self._record_to_dict(rec) for rec in owner_accounts.values()],
            }
        os.makedirs(_ACCOUNTS_DATA_DIR, exist_ok=True)
        path = self._owner_file_path(owner)
        with self._lock:
            persist_lock = self._persist_locks.setdefault(owner, threading.Lock())
        with persist_lock:
            tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, path)

    def _load_owner_from_disk_locked(self, owner_id: str) -> None:
        owner = self._normalize_owner_id(owner_id)
        if owner in self._accounts:
            return
        path = self._owner_file_path(owner)
        if not os.path.isfile(path):
            self._accounts[owner] = {}
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            self._accounts[owner] = {}
            return
        rows = data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            self._accounts[owner] = {}
            return
        loaded: dict[str, AccountRecord] = {}
        owner_had_plaintext_credentials = False
        for row in rows:
            if not isinstance(row, dict):
                continue
            aid = str(row.get("account_id", "")).strip()
            provider = str(row.get("broker_provider", "")).strip().lower()
            raw_creds = row.get("credentials") if isinstance(row.get("credentials"), dict) else {}
            if not aid or not provider:
                continue
            try:
                get_broker_adapter(provider)
                decoded_creds, legacy_plaintext = decrypt_credentials(
                    raw_creds.get("encrypted") if "encrypted" in raw_creds else raw_creds
                )
                owner_had_plaintext_credentials = owner_had_plaintext_credentials or legacy_plaintext
            except Exception:
                continue
            rec = AccountRecord(
                owner_id=owner,
                account_id=aid,
                broker_provider=provider,
                credentials=BrokerCredentials(
                    app_key=str(decoded_creds.get("app_key", "")),
                    app_secret=str(decoded_creds.get("app_secret", "")),
                    access_token=str(decoded_creds.get("access_token", "")),
                    extras=dict(decoded_creds.get("extras") if isinstance(decoded_creds.get("extras"), dict) else {}),
                ),
                is_default=bool(row.get("is_default", False)),
                # Contexts are process-local and never survive a backend restart.
                status="disconnected" if bool(row.get("manual_disconnected", False)) else "registered",
                last_error=(str(row.get("last_error")) if row.get("last_error") is not None else None),
                last_init_at=(str(row.get("last_init_at")) if row.get("last_init_at") is not None else None),
                connect_breaker_until_ts=float(row.get("connect_breaker_until_ts", 0.0) or 0.0),
                last_reset_ts=float(row.get("last_reset_ts", 0.0) or 0.0),
                manual_disconnected=bool(row.get("manual_disconnected", False)),
                quote_ctx=None,
                trade_ctx=None,
            )
            loaded[aid] = rec
        self._accounts[owner] = loaded
        did = str((data.get("default_account_id") if isinstance(data, dict) else "") or "").strip()
        if did and did in loaded:
            self._default_account_ids[owner] = did
            for aid, rec in loaded.items():
                rec.is_default = aid == did
        elif loaded:
            first_id = next(iter(loaded.keys()))
            self._default_account_ids[owner] = first_id
            for aid, rec in loaded.items():
                rec.is_default = aid == first_id
        if owner_had_plaintext_credentials:
            self._persist_owner(owner)

    def _load_all_from_disk(self) -> None:
        with self._lock:
            os.makedirs(_ACCOUNTS_DATA_DIR, exist_ok=True)
            for name in os.listdir(_ACCOUNTS_DATA_DIR):
                if not name.endswith(".json"):
                    continue
                owner = unquote(name[:-5])
                if not owner:
                    continue
                self._load_owner_from_disk_locked(owner)

    def register_account(
        self,
        *,
        owner_id: str | None = None,
        account_id: str,
        broker_provider: str,
        credentials: BrokerCredentials,
        is_default: bool = False,
        overwrite: bool = False,
    ) -> AccountRecord:
        aid = str(account_id or "").strip()
        if not aid:
            raise ValueError("account_id_required")
        provider = str(broker_provider or "").strip().lower()
        get_broker_adapter(provider)
        owner = self._normalize_owner_id(owner_id)
        with self._lock:
            self._load_owner_from_disk_locked(owner)
            owner_accounts = self._accounts.setdefault(owner, {})
            if aid in owner_accounts and not overwrite:
                raise ValueError(f"account_exists: {aid}")
            prev = owner_accounts.get(aid)
            current_default_id = self._default_account_ids.get(owner)
            credentials_changed = bool(prev) and (
                str(getattr(prev, "broker_provider", "") or "").strip().lower() != provider
                or getattr(prev, "credentials", None) != credentials
            )
            if prev is not None and credentials_changed:
                with prev.lock:
                    _unbind_and_close_contexts(prev)
                    prev.quote_ctx = None
                    prev.trade_ctx = None
            rec = AccountRecord(
                owner_id=owner,
                account_id=aid,
                broker_provider=provider,
                credentials=credentials,
                # Registration stores configuration only. Switching an existing
                # active account must go through connect_account's validation.
                is_default=(current_default_id is None) or current_default_id == aid,
                status=("registered" if credentials_changed else (prev.status if prev else "registered")),
                last_error=(None if credentials_changed else (prev.last_error if prev else None)),
                last_init_at=(None if credentials_changed else (prev.last_init_at if prev else None)),
                connect_breaker_until_ts=(0.0 if credentials_changed else (prev.connect_breaker_until_ts if prev else 0.0)),
                last_reset_ts=(time.time() if credentials_changed else (prev.last_reset_ts if prev else 0.0)),
                manual_disconnected=(prev.manual_disconnected if prev else False),
                quote_ctx=(None if credentials_changed else (prev.quote_ctx if prev else None)),
                trade_ctx=(None if credentials_changed else (prev.trade_ctx if prev else None)),
            )
            owner_accounts[aid] = rec
            if rec.is_default:
                self._default_account_ids[owner] = aid
                for k, v in owner_accounts.items():
                    if k != aid:
                        v.is_default = False
            elif self._default_account_ids.get(owner) is None:
                self._default_account_ids[owner] = aid
                rec.is_default = True
        self._persist_owner(owner)
        return rec

    def ensure_default_account(self, owner_id: str | None = None) -> AccountRecord:
        owner = self._normalize_owner_id(owner_id)
        with self._lock:
            self._load_owner_from_disk_locked(owner)
            owner_accounts = self._accounts.get(owner) or {}
            default_id = self._default_account_ids.get(owner)
            if default_id and default_id in owner_accounts:
                return owner_accounts[default_id]
        if owner != "__system__":
            raise ValueError("default_account_not_set")
        account_id = str(getattr(live_settings, "DEFAULT_ACCOUNT_ID", "default")).strip() or "default"
        provider = live_settings.active_broker()
        extras = None
        if provider == "futu":
            app_key, app_secret, access_token, extras = live_settings.get_futu_credentials()
        else:
            app_key, app_secret, access_token = live_settings.get_longbridge_credentials()
        rec = self.register_account(
            owner_id=owner,
            account_id=account_id,
            broker_provider=provider,
            credentials=BrokerCredentials(
                app_key=app_key,
                app_secret=app_secret,
                access_token=access_token,
                extras=extras,
            ),
            is_default=True,
            overwrite=True,
        )
        return rec

    def get_default_account_id(self, owner_id: str | None = None) -> str:
        rec = self.ensure_default_account(owner_id=owner_id)
        return rec.account_id

    def _resolve_account_id(self, account_id: str | None, owner_id: str | None = None) -> tuple[str, str]:
        owner = self._normalize_owner_id(owner_id)
        aid = str(account_id or "").strip()
        if aid:
            return owner, aid
        return owner, self.get_default_account_id(owner_id=owner)

    def get_account_record(self, account_id: str | None = None, owner_id: str | None = None) -> AccountRecord:
        owner, aid = self._resolve_account_id(account_id, owner_id=owner_id)
        with self._lock:
            self._load_owner_from_disk_locked(owner)
            rec = (self._accounts.get(owner) or {}).get(aid)
            if rec is None:
                raise ValueError(f"account_not_found: {aid}")
            return rec

    def list_accounts(self, owner_id: str | None = None) -> list[dict[str, Any]]:
        owner = self._normalize_owner_id(owner_id)
        with self._lock:
            self._load_owner_from_disk_locked(owner)
            out: list[dict[str, Any]] = []
            for rec in (self._accounts.get(owner) or {}).values():
                out.append(
                    {
                        "owner_id": rec.owner_id,
                        "account_id": rec.account_id,
                        "broker_provider": rec.broker_provider,
                        "is_default": bool(rec.is_default),
                        "status": rec.status,
                        "quote_ready": rec.quote_ctx is not None,
                        "trade_ready": rec.trade_ctx is not None,
                        "last_error": rec.last_error,
                        "last_init_at": rec.last_init_at,
                        "connect_retry_after_seconds": max(0.0, float(rec.connect_breaker_until_ts or 0.0) - time.time()),
                        "manual_disconnected": bool(rec.manual_disconnected),
                    }
                )
            return out

    def ensure_contexts(
        self,
        account_id: str | None = None,
        owner_id: str | None = None,
        *,
        allow_non_default: bool = False,
        allow_manual_reconnect: bool = False,
    ) -> tuple[Any, Any, str]:
        rec = self.get_account_record(account_id, owner_id=owner_id)
        owner = self._normalize_owner_id(owner_id)
        with self._lock:
            default_id = self._default_account_ids.get(owner)
        if default_id and rec.account_id != default_id and not allow_non_default:
            raise ValueError(f"account_not_default_connect_and_switch_required: {rec.account_id}")
        with rec.lock:
            if rec.manual_disconnected:
                if not allow_manual_reconnect:
                    rec.last_error = "account_manual_disconnected"
                    rec.status = "disconnected"
                    self._persist_owner(rec.owner_id)
                    raise ValueError(f"account_disconnected_manual_connect_required: {rec.account_id}")
                # A previous account switch used to mark every other account
                # as manually disconnected. Read-only market routes may reopen
                # that legacy state without changing the execution default.
                rec.manual_disconnected = False
                rec.status = "registered"
                rec.last_error = None
                rec.connect_breaker_until_ts = 0.0
                self._persist_owner(rec.owner_id)
            if rec.quote_ctx is not None and rec.trade_ctx is not None:
                broker_service.bind_contexts_to_broker(rec.quote_ctx, rec.trade_ctx, rec.broker_provider, rec.account_id, owner_id=rec.owner_id, credentials=rec.credentials)
                return rec.quote_ctx, rec.trade_ctx, rec.account_id
            now = time.time()
            if now < float(rec.connect_breaker_until_ts or 0.0):
                if rec.status != "throttled":
                    rec.last_error = "broker_connect_breaker_open"
                if rec.status not in {"throttled", "connecting"}:
                    rec.status = "error"
                raise RuntimeError("broker_connect_breaker_open")

        if not rec.connect_lock.acquire(blocking=False):
            raise RuntimeError("broker_connect_in_progress")
        try:
            with rec.lock:
                if rec.manual_disconnected:
                    if not allow_manual_reconnect:
                        rec.last_error = "account_manual_disconnected"
                        rec.status = "disconnected"
                        self._persist_owner(rec.owner_id)
                        raise ValueError(f"account_disconnected_manual_connect_required: {rec.account_id}")
                    rec.manual_disconnected = False
                    rec.status = "registered"
                    rec.last_error = None
                    rec.connect_breaker_until_ts = 0.0
                    self._persist_owner(rec.owner_id)
                if rec.quote_ctx is not None and rec.trade_ctx is not None:
                    broker_service.bind_contexts_to_broker(rec.quote_ctx, rec.trade_ctx, rec.broker_provider, rec.account_id, owner_id=rec.owner_id, credentials=rec.credentials)
                    return rec.quote_ctx, rec.trade_ctx, rec.account_id
                now = time.time()
                if now < float(rec.connect_breaker_until_ts or 0.0):
                    if rec.status != "throttled":
                        rec.last_error = "broker_connect_breaker_open"
                    if rec.status not in {"throttled", "connecting"}:
                        rec.status = "error"
                    raise RuntimeError("broker_connect_breaker_open")
                adapter = get_broker_adapter(rec.broker_provider)
                rec.status = "connecting"
                rec.last_error = None
                rec.connect_breaker_until_ts = now + BROKER_CONNECT_IN_PROGRESS_SECONDS
                self._persist_owner(rec.owner_id)
            try:
                contexts = adapter.create_contexts(rec.credentials)
                with rec.lock:
                    rec.quote_ctx = contexts.quote
                    rec.trade_ctx = contexts.trade
                    broker_service.bind_contexts_to_broker(rec.quote_ctx, rec.trade_ctx, rec.broker_provider, rec.account_id, owner_id=rec.owner_id, credentials=rec.credentials)
                    rec.last_error = None
                    rec.last_init_at = datetime.now().isoformat()
                    rec.connect_breaker_until_ts = 0.0
                    rec.status = "ready"
                    self._persist_owner(rec.owner_id)
                    return rec.quote_ctx, rec.trade_ctx, rec.account_id
            except Exception as e:
                with rec.lock:
                    rec.last_error = str(e)
                    if is_broker_rate_limited(e):
                        rec.status = "throttled"
                        rec.connect_breaker_until_ts = time.time() + _connect_failure_cooldown(e)
                    elif adapter.is_connect_error(e):
                        rec.status = "error"
                        rec.connect_breaker_until_ts = time.time() + BROKER_CONNECT_BREAKER_SECONDS
                    else:
                        rec.status = "error"
                        rec.connect_breaker_until_ts = 0.0
                    self._persist_owner(rec.owner_id)
                raise
        finally:
            rec.connect_lock.release()

    def mark_broker_connect_error(self, err: Exception | str, account_id: str | None = None, owner_id: str | None = None) -> None:
        rec = self.get_account_record(account_id, owner_id=owner_id)
        now = time.time()
        with rec.lock:
            adapter = get_broker_adapter(rec.broker_provider)
            # A 429 is a temporary throttle, not a broken session. Preserve
            # live contexts so the next request can resume after cooldown.
            if is_broker_rate_limited(err) and self.is_record_connected(rec):
                rec.status = "throttled"
            else:
                _unbind_and_close_contexts(rec)
                rec.quote_ctx = None
                rec.trade_ctx = None
                rec.status = "throttled" if is_broker_rate_limited(err) else "error"
            rec.manual_disconnected = False
            rec.last_error = str(err)
            rec.connect_breaker_until_ts = (
                now + _connect_failure_cooldown(err)
                if is_broker_rate_limited(err) or adapter.is_connect_error(err)
                else 0.0
            )
            rec.last_reset_ts = now
            self._persist_owner(rec.owner_id)

    def connect_account(self, account_id: str, owner_id: str | None = None) -> tuple[Any, Any, AccountRecord]:
        rec = self.get_account_record(account_id, owner_id=owner_id)
        owner = self._normalize_owner_id(owner_id)
        if not rec.connect_lock.acquire(blocking=False):
            raise RuntimeError("broker_connect_in_progress")
        try:
            with rec.lock:
                existing_ready = self.is_record_connected(rec)
                adapter = get_broker_adapter(rec.broker_provider)
            if existing_ready:
                new_quote, new_trade = rec.quote_ctx, rec.trade_ctx
            else:
                # Prepare and validate the target before changing the active account.
                contexts = adapter.create_contexts(rec.credentials)
                new_quote, new_trade = contexts.quote, contexts.trade
                if new_quote is None or new_trade is None:
                    _close_context(new_quote)
                    _close_context(new_trade)
                    raise RuntimeError("broker_context_not_ready")

            with self._lock:
                owner_accounts = self._accounts.get(owner) or {}
                for aid, other in owner_accounts.items():
                    if aid == rec.account_id:
                        continue
                    with other.lock:
                        # Account contexts are independent. Switching the
                        # execution default must not tear down a separately
                        # configured market-data account.
                        other.is_default = False
                with rec.lock:
                    rec.quote_ctx = new_quote
                    rec.trade_ctx = new_trade
                    broker_service.bind_contexts_to_broker(new_quote, new_trade, rec.broker_provider, rec.account_id, owner_id=rec.owner_id, credentials=rec.credentials)
                    rec.is_default = True
                    rec.manual_disconnected = False
                    rec.status = "ready"
                    rec.last_error = None
                    rec.last_init_at = datetime.now().isoformat()
                    rec.connect_breaker_until_ts = 0.0
                self._default_account_ids[owner] = rec.account_id
                self._persist_owner(owner)
            return new_quote, new_trade, rec
        except Exception as exc:
            with rec.lock:
                if not self.is_record_connected(rec):
                    rec.status = "throttled" if is_broker_rate_limited(exc) else "error"
                    rec.last_error = str(exc)
                    adapter = get_broker_adapter(rec.broker_provider)
                    rec.connect_breaker_until_ts = (
                        time.time() + _connect_failure_cooldown(exc)
                        if is_broker_rate_limited(exc) or adapter.is_connect_error(exc)
                        else 0.0
                    )
                    self._persist_owner(owner)
            raise
        finally:
            rec.connect_lock.release()

    def disconnect_account(self, account_id: str, owner_id: str | None = None) -> AccountRecord:
        rec = self.get_account_record(account_id, owner_id=owner_id)
        with rec.lock:
            _unbind_and_close_contexts(rec)
            rec.quote_ctx = None
            rec.trade_ctx = None
            rec.status = "disconnected"
            rec.manual_disconnected = True
            rec.last_error = None
            rec.last_reset_ts = time.time()
            self._persist_owner(rec.owner_id)
        return rec

    def delete_account(self, account_id: str, owner_id: str | None = None) -> AccountRecord:
        owner, aid = self._resolve_account_id(account_id, owner_id=owner_id)
        with self._lock:
            self._load_owner_from_disk_locked(owner)
            owner_accounts = self._accounts.setdefault(owner, {})
            rec = owner_accounts.get(aid)
            if rec is None:
                raise ValueError(f"account_not_found: {aid}")
            with rec.lock:
                _unbind_and_close_contexts(rec)
                rec.quote_ctx = None
                rec.trade_ctx = None
                rec.status = "deleted"
                rec.manual_disconnected = True
                rec.last_error = None
                rec.last_reset_ts = time.time()
            del owner_accounts[aid]

            current_default = self._default_account_ids.get(owner)
            if owner_accounts:
                next_default = current_default if current_default in owner_accounts else next(iter(owner_accounts.keys()))
                self._default_account_ids[owner] = next_default
                for key, other in owner_accounts.items():
                    other.is_default = key == next_default
            else:
                self._default_account_ids.pop(owner, None)
        self._persist_owner(owner)
        return rec

    def has_connected_account(self, owner_id: str | None = None) -> bool:
        owner = self._normalize_owner_id(owner_id)
        with self._lock:
            self._load_owner_from_disk_locked(owner)
            owner_accounts = self._accounts.get(owner) or {}
            for rec in owner_accounts.values():
                if self.is_record_connected(rec):
                    return True
            return False

    @staticmethod
    def is_record_connected(rec: AccountRecord) -> bool:
        return bool(
            not rec.manual_disconnected
            and str(rec.status or "").strip().lower() == "ready"
            and rec.quote_ctx is not None
            and rec.trade_ctx is not None
        )

    def reset_contexts(self, account_id: str | None = None, owner_id: str | None = None) -> None:
        owner = self._normalize_owner_id(owner_id)
        if account_id is None:
            with self._lock:
                ids = list((self._accounts.get(owner) or {}).keys())
            for aid in ids:
                self.reset_contexts(aid, owner_id=owner)
            return
        rec = self.get_account_record(account_id, owner_id=owner)
        with rec.lock:
            _unbind_and_close_contexts(rec)
            rec.quote_ctx = None
            rec.trade_ctx = None
            rec.status = "registered"
            rec.manual_disconnected = False
            rec.last_error = None
            rec.connect_breaker_until_ts = 0.0
            rec.last_reset_ts = time.time()
            self._persist_owner(rec.owner_id)


_ACCOUNT_REGISTRY = AccountRegistry()


def get_account_registry() -> AccountRegistry:
    _ACCOUNT_REGISTRY.ensure_default_account()
    return _ACCOUNT_REGISTRY
