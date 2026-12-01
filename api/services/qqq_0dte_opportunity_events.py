"""Stable identifiers and safe snapshots for QQQ 0DTE opportunity events.

This module deliberately has no worker, broker, or filesystem dependency.  It
is shared by the live worker and the daily-research archive so an event can be
correlated without importing the trading process while replaying a past day.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from typing import Any


OPPORTUNITY_ID_VERSION = "qqq_0dte_opportunity.v1"
MARKET_SNAPSHOT_ID_VERSION = "qqq_daily_market_snapshot.v1"


def _text(value: Any, *, lower: bool = False, upper: bool = False) -> str:
    text = str(value or "").strip()
    return text.lower() if lower else text.upper() if upper else text


def canonical_bar_utc(value: Any) -> str:
    """Return a second-granularity UTC timestamp without raising on bad input."""
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return str(value or "").strip()
        return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except (TypeError, ValueError):
        return str(value or "").strip()


def opportunity_identity(
    *,
    owner_id: Any,
    account_id: Any,
    broker_provider: Any,
    instance_id: Any,
    session_date: Any,
    symbol: Any,
    bar_utc: Any,
    slot_kind: Any = "bar",
) -> dict[str, str]:
    """Canonical identity for one evaluated opportunity slot.

    A slot is intentionally independent of the selected strategy variant.  At
    a given bar the actual strategy and an enabled shadow candidate can then be
    compared under the same ID, while their variants remain event attributes.
    """
    return {
        "version": OPPORTUNITY_ID_VERSION,
        "owner_id": _text(owner_id, lower=True),
        "account_id": _text(account_id),
        "broker_provider": _text(broker_provider, lower=True),
        "instance_id": _text(instance_id, lower=True),
        "session_date": _text(session_date),
        "symbol": _text(symbol, upper=True),
        "bar_utc": canonical_bar_utc(bar_utc),
        "slot_kind": _text(slot_kind, lower=True) or "bar",
    }


def make_market_slot_id(**kwargs: Any) -> str:
    """Create a deterministic ID for the shared market opportunity slot."""
    identity = opportunity_identity(**kwargs)
    encoded = json.dumps(identity, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
    return f"slot_{digest}"


def make_market_snapshot_id(*, session_date: Any, symbol: Any, bar_utc: Any) -> str:
    """Create the explicit shared key for a daily market observation.

    This deliberately excludes owner, account, worker instance, strategy, and
    option right.  It represents one recorded QQQ market observation at a
    point in time, so a worker event can be joined to the corresponding
    day-report C/P opportunity samples without a timestamp-nearest lookup.
    """
    identity = {
        "version": MARKET_SNAPSHOT_ID_VERSION,
        "session_date": _text(session_date),
        "symbol": _text(symbol, upper=True),
        "bar_utc": canonical_bar_utc(bar_utc),
    }
    encoded = json.dumps(identity, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
    return f"msnp_{digest}"


def make_opportunity_id(
    *,
    strategy_variant: Any = "",
    intent_signature: Any = "",
    candidate_id: Any = "",
    **kwargs: Any,
) -> str:
    """Create a deterministic ID for one strategy attempt inside a slot."""
    identity = {
        **opportunity_identity(**kwargs),
        "strategy_variant": _text(strategy_variant, lower=True),
        "intent_signature": _text(intent_signature, lower=True),
        "candidate_id": _text(candidate_id, lower=True),
    }
    encoded = json.dumps(identity, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]
    return f"opp_{digest}"


def make_event_id(*, opportunity_id: Any, event_type: Any, event_stage: Any, action_name: Any = "") -> str:
    """Stable event identity used to deduplicate archive and tail sources."""
    identity = {
        "version": OPPORTUNITY_ID_VERSION,
        "opportunity_id": _text(opportunity_id),
        "event_type": _text(event_type, lower=True),
        "event_stage": _text(event_stage, lower=True),
        "action_name": _text(action_name, lower=True),
    }
    encoded = json.dumps(identity, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return f"oppe_{hashlib.sha256(encoded.encode('utf-8')).hexdigest()[:24]}"


def safe_event_value(value: Any, *, depth: int = 0) -> Any:
    """Make snapshots JSON-safe without serializing arbitrary runtime objects."""
    if depth > 12:
        return None
    if isinstance(value, dict):
        return {str(key): safe_event_value(item, depth=depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe_event_value(item, depth=depth + 1) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)
