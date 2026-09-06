"""Read-only market-data providers for the Community edition.

This module is intentionally limited to Longbridge's quote context.  It does
not import a trade context, persist broker credentials in the repository, or
expose an account/order operation.
"""
from __future__ import annotations

import importlib.util
import os
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any


class MarketDataProviderError(RuntimeError):
    """A safe-to-display provider failure."""


def _normalized_provider() -> str:
    return os.getenv("MARKET_DATA_PROVIDER", "synthetic").strip().lower()


def provider_status() -> dict[str, object]:
    """Return configuration state without disclosing any credential value."""
    provider = _normalized_provider()
    if provider != "longbridge":
        return {
            "provider": "community_synthetic_quote",
            "configured": True,
            "read_only": True,
            "setup_required": False,
        }

    client_id = os.getenv("LONGBRIDGE_OAUTH_CLIENT_ID", "").strip()
    sdk_available = importlib.util.find_spec("longbridge") is not None
    return {
        "provider": "longbridge_quote",
        "configured": bool(client_id and sdk_available),
        "read_only": True,
        "setup_required": not bool(client_id and sdk_available),
        "oauth_client_id_configured": bool(client_id),
        "sdk_available": sdk_available,
        "credential_storage": "Longbridge OAuth token store outside this repository",
    }


def _quote_value(quote: object, name: str) -> Any:
    if isinstance(quote, Mapping):
        return quote.get(name)
    return getattr(quote, name, None)


def _as_float(value: Any, field: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise MarketDataProviderError(f"longbridge_invalid_{field}") from exc


def _as_of(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return datetime.now(timezone.utc).isoformat()


def _currency_for_symbol(symbol: str) -> str:
    suffix = symbol.rsplit(".", maxsplit=1)[-1]
    return {"HK": "HKD", "US": "USD", "SG": "SGD", "CN": "CNY"}.get(suffix, "USD")


def _authorization_not_available(_: str) -> None:
    # The API must never launch an interactive OAuth flow on a quote request.
    # The user completes it explicitly through scripts/connect-longbridge.ps1.
    raise MarketDataProviderError("longbridge_oauth_setup_required")


def _fetch_longbridge_quote(symbol: str) -> dict[str, object]:
    client_id = os.getenv("LONGBRIDGE_OAUTH_CLIENT_ID", "").strip()
    if not client_id:
        raise MarketDataProviderError("longbridge_oauth_client_id_missing")
    if "." not in symbol:
        raise MarketDataProviderError("longbridge_symbol_market_suffix_required")

    try:
        from longbridge.openapi import Config, OAuthBuilder, QuoteContext
    except ImportError as exc:
        raise MarketDataProviderError("longbridge_sdk_not_installed") from exc

    try:
        oauth = OAuthBuilder(client_id).build(_authorization_not_available)
        context = QuoteContext(Config.from_oauth(oauth))
        quotes = context.quote([symbol])
    except MarketDataProviderError:
        raise
    except Exception as exc:  # The SDK has several transport-specific error types.
        raise MarketDataProviderError("longbridge_quote_unavailable") from exc

    if not quotes:
        raise MarketDataProviderError("longbridge_quote_not_found")
    quote = quotes[0]
    last = _as_float(_quote_value(quote, "last_done"), "last")
    result: dict[str, object] = {
        "symbol": str(_quote_value(quote, "symbol") or symbol).upper(),
        "last": last,
        "currency": _currency_for_symbol(symbol),
        "source": "longbridge_quote",
        "delayed": False,
        "read_only": True,
        "as_of": _as_of(_quote_value(quote, "timestamp")),
    }
    for source_name, output_name in (
        ("prev_close", "previous_close"),
        ("open", "open"),
        ("high", "high"),
        ("low", "low"),
        ("volume", "volume"),
        ("turnover", "turnover"),
    ):
        value = _quote_value(quote, source_name)
        if value is not None:
            result[output_name] = value
    return result


def configured_quote(symbol: str) -> dict[str, object] | None:
    """Fetch one quote when Longbridge is explicitly enabled, otherwise return None."""
    if _normalized_provider() != "longbridge":
        return None
    return _fetch_longbridge_quote(symbol)
