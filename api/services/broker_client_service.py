from __future__ import annotations

import os
import re
import time
from datetime import datetime
from typing import Callable

from api.services.runtime_state import RuntimeState

BROKER_CONNECT_BREAKER_SECONDS = max(
    5.0,
    float(
        os.getenv(
            "BROKER_CONNECT_BREAKER_SECONDS",
            os.getenv("LONGPORT_CONNECT_BREAKER_SECONDS", "45"),
        )
    ),
)
BROKER_RESET_MIN_INTERVAL_SECONDS = max(
    0.5,
    float(
        os.getenv(
            "BROKER_RESET_MIN_INTERVAL_SECONDS",
            os.getenv("LONGPORT_RESET_MIN_INTERVAL_SECONDS", "3"),
        )
    ),
)


def is_broker_rate_limited(err: Exception | str) -> bool:
    """Return True for broker/API throttling responses.

    Longbridge wraps both transport and business failures in OpenApiException;
    keep throttling separate so callers can back off without tearing down a
    still-valid broker context.
    """
    text = str(err or "").lower()
    return bool(
        re.search(
            r"(?:rate[ _-]*limit|too many requests|retry after|429(?:0\d{2})?)",
            text,
        )
    )


def broker_rate_limit_retry_after(err: Exception | str) -> float | None:
    """Extract a broker-provided retry delay, when present."""
    match = re.search(r"retry\s+after\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*s", str(err or ""), re.I)
    if not match:
        return None
    try:
        return max(0.0, float(match.group(1)))
    except (TypeError, ValueError):
        return None


def is_broker_connect_error(err: Exception | str) -> bool:
    text = str(err or "").lower()
    # OpenApiException is a broad SDK wrapper: it also covers business
    # rejections (wrong price/tick, quantity, permissions) and rate limits.
    # Those must not tear down a healthy Quote/Trade context.
    if is_broker_rate_limited(text) or any(
        key in text
        for key in (
            "wrong bid size",
            "602035",
            "quantity_below_lot_size",
            "insufficient",
            "invalid price",
        )
    ):
        return False
    return any(
        key in text
        for key in (
            "client error (connect)",
            "error sending request for url",
            "/v1/socket/token",
            "socket disconnected",
            "socket closed",
            "connection aborted",
            "connection reset",
            "connection broken",
            "name or service not known",
            "timed out",
            "connection refused",
            "breaker_open",
            "connect_in_progress",
            "token empty",
            "401001",
            "credentials_required",
            "access_token_required",
            "app_key_required",
            "app_secret_required",
            "longbridge_access_token_expired",
            "token expired",
        )
    )


def can_try_context_init(state: RuntimeState) -> bool:
    return time.time() >= float(state.broker_connect_breaker_until_ts or 0.0)


def mark_context_connect_success(state: RuntimeState) -> None:
    state.broker_connect_breaker_until_ts = 0.0
    state.broker_last_error = None
    state.broker_last_init_at = datetime.now().isoformat()


def mark_context_connect_failure(state: RuntimeState, err: Exception | str) -> None:
    if is_broker_connect_error(err):
        state.broker_connect_breaker_until_ts = time.time() + BROKER_CONNECT_BREAKER_SECONDS
    state.broker_last_error = str(err)


def mark_context_connect_failure_with_checker(
    state: RuntimeState,
    err: Exception | str,
    connect_error_checker: Callable[[Exception | str], bool],
) -> None:
    if connect_error_checker(err):
        state.broker_connect_breaker_until_ts = time.time() + BROKER_CONNECT_BREAKER_SECONDS
    state.broker_last_error = str(err)


def throttled_reset_contexts(reset_fn: Callable[[], None], state: RuntimeState) -> bool:
    now = time.time()
    last = float(state.broker_last_reset_ts or 0.0)
    if (now - last) < BROKER_RESET_MIN_INTERVAL_SECONDS:
        return False
    state.broker_last_reset_ts = now
    try:
        reset_fn()
        return True
    except Exception:
        return False


# Backward-compatible aliases.
is_longport_connect_error = is_broker_connect_error
