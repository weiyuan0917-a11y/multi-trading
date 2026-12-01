from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from api.brokers import service_layer as broker_service
from api.brokers.longbridge_endpoints import endpoint_kwargs
from longbridge.openapi import Config, QuoteContext


_LOCK = threading.RLock()
_CACHE: dict[tuple[str, str, str, str], Any] = {}


@dataclass(frozen=True)
class GlobalQuoteContextInfo:
    quote_ctx: Any
    owner_id: str
    source: str


def _normalize_owner(owner_id: str | None) -> str:
    return str(owner_id or "").strip().lower()


_RESERVED_OWNER_IDS = frozenset(
    {"", "admin", "root", "system", "__system__", "null", "undefined", "persist_user"}
)


def _effective_owner(owner_id: str | None) -> str:
    """Resolve market-data ownership without falling back to system accounts."""
    requested = _normalize_owner(owner_id)
    if requested not in _RESERVED_OWNER_IDS:
        return requested
    for candidate in (
        os.getenv("LOCAL_AGENT_OWNER_ID"),
        os.getenv("AUTO_TRADER_OWNER_ID"),
        os.getenv("X_MT_LOCAL_OWNER"),
    ):
        resolved = _normalize_owner(candidate)
        if resolved not in _RESERVED_OWNER_IDS:
            return resolved
    return ""


def _project_root() -> Path:
    return Path(os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[2]).resolve()


def _longbridge_credentials_for_owner(owner_id: str | None, root: Path | None = None) -> tuple[str, str, str, str]:
    owner = _effective_owner(owner_id)
    if owner:
        try:
            from api.services.account_registry import get_account_registry

            rec = get_account_registry().get_account_record(owner_id=owner)
            if str(getattr(rec, "broker_provider", "") or "").strip().lower() in {"longbridge", "longport"}:
                credentials = getattr(rec, "credentials", None)
                app_key = str(getattr(credentials, "app_key", "") or "").strip()
                app_secret = str(getattr(credentials, "app_secret", "") or "").strip()
                access_token = str(getattr(credentials, "access_token", "") or "").strip()
                if app_key and app_secret and access_token:
                    return app_key, app_secret, access_token, f"account_registry:{owner}"
        except Exception:
            pass
        try:
            from config.user_env_store import resolve_user_env_with_defaults

            data = resolve_user_env_with_defaults(owner, root or _project_root())
            app_key = str(data.get("LONGPORT_APP_KEY") or "").strip()
            app_secret = str(data.get("LONGPORT_APP_SECRET") or "").strip()
            access_token = str(data.get("LONGPORT_ACCESS_TOKEN") or "").strip()
            if app_key and app_secret and access_token:
                return app_key, app_secret, access_token, f"user_env:{owner}"
        except Exception:
            pass

    app_key = str(os.getenv("LONGPORT_APP_KEY") or "").strip()
    app_secret = str(os.getenv("LONGPORT_APP_SECRET") or "").strip()
    access_token = str(os.getenv("LONGPORT_ACCESS_TOKEN") or "").strip()
    if app_key and app_secret and access_token:
        return app_key, app_secret, access_token, "process_env"
    return "", "", "", "missing"


def get_global_longbridge_quote_context(owner_id: str | None = None) -> GlobalQuoteContextInfo | None:
    """
    Return a read-only Longbridge QuoteContext for market-data fallback.

    This intentionally does not expose or cache a TradeContext, so orders and
    positions keep using the selected broker account (for example Fosun).
    """
    owner = _effective_owner(owner_id)
    app_key, app_secret, access_token, source = _longbridge_credentials_for_owner(owner)
    if not (app_key and app_secret and access_token):
        return None
    cache_key = (owner, app_key, app_secret, access_token)
    with _LOCK:
        ctx = _CACHE.get(cache_key)
        if ctx is None:
            cfg = Config.from_apikey(
                app_key,
                app_secret,
                access_token,
                **endpoint_kwargs(),
                enable_overnight=True,
                enable_print_quote_packages=False,
            )
            ctx = QuoteContext(cfg)
            broker_service.bind_contexts_to_broker(ctx, None, "longbridge")
            _CACHE[cache_key] = ctx
        return GlobalQuoteContextInfo(quote_ctx=ctx, owner_id=owner, source=source)


def close_global_quote_contexts() -> None:
    with _LOCK:
        rows = list(_CACHE.values())
        _CACHE.clear()
    for ctx in rows:
        try:
            broker_service.unbind_contexts(ctx, None)
        except Exception:
            pass
        close_fn = getattr(ctx, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
