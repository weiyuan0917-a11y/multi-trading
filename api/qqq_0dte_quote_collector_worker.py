"""QQQ 0DTE option quote collector.

This worker only reads market data and writes local quote history. It never
submits orders.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from datetime import date, datetime, time as dt_time, timedelta, timezone, tzinfo
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = os.path.abspath(
    os.getenv("MULTITRADING_ROOT")
    or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.brokers import service_layer as broker_service
from api.brokers.longbridge_endpoints import LONGBRIDGE_HTTP_URL, LONGBRIDGE_QUOTE_WS_URL
from api.services.account_registry import get_account_registry
from api.services.broker_client_service import is_broker_connect_error
from api.services.account_routing import (
    MARKET_DATA_EXECUTION,
    MARKET_DATA_LONGBRIDGE,
    MARKET_DATA_PUBLIC,
    resolve_account_routing,
)
from api.services.global_market_fallback import get_global_longbridge_quote_context
from api.services.option_greeks import black_scholes_greeks
from api.services.qqq_daily_research_capture import capture_underlying_payload, underlying_capture_daily_health
from api.services.qqq_0dte_quote_store import (
    COMPLETE_DEPTH_REFRESH_OUTCOME,
    DEFAULT_DB_PATH,
    DIRECT_DEPTH_OBSERVATION_SOURCE,
    PRIORITY_DEPTH_OBSERVATION_SOURCE,
    PROVIDER_FUTURE_TOLERANCE_SECONDS,
    begin_collection_cycle,
    claim_depth_requests,
    finish_depth_requests,
    finalize_collection_cycle,
    insert_quote_snapshots,
    upsert_dte_contract_manifest,
    pending_depth_requests,
    read_dte_contract_manifest,
    record_chain_snapshot,
    record_request_events,
    quote_store_summary,
)
from api.services.request_budget import DEFAULT_BUDGET_PATH, REQUEST_BUDGET_BYPASS, SharedRequestBudget


DATA_DIR = os.path.join(ROOT, "data", "qqq_0dte_quote_collector")
CONFIG_FILE = os.path.join(DATA_DIR, "collector_config.json")
_STATE_DIR_ENV = str(os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR") or "").strip()
STATE_DIR = os.path.abspath(_STATE_DIR_ENV) if _STATE_DIR_ENV else ROOT
# Owner workers receive ``.../<owner>/qqq_0dte_quote_collector/runtime`` as
# STATE_DIR. Keep durable events beside runtime so each owner reads its own log.
EVENTS_FILE = os.path.join(os.path.dirname(STATE_DIR) if _STATE_DIR_ENV else DATA_DIR, "collector_events.jsonl")
PID_FILE = os.path.join(STATE_DIR, ".qqq_0dte_quote_collector.pid")
STOP_FILE = os.path.join(STATE_DIR, ".qqq_0dte_quote_collector.stop")
RUNTIME_FILE = os.path.join(STATE_DIR, ".qqq_0dte_quote_collector.runtime.json")
SINGLETON_LOCK_FILE = os.path.join(STATE_DIR, ".qqq_0dte_quote_collector.singleton.lock")
if _STATE_DIR_ENV:
    _state_scope_digest = hashlib.sha256(os.path.normcase(STATE_DIR).encode("utf-8")).hexdigest()[:16]
    SINGLETON_MUTEX_NAME = f"Local\\MultiTradingQqq0dteQuoteCollector-{_state_scope_digest}"
else:
    # Preserve the historical global mutex for API launches without a state-dir env.
    SINGLETON_MUTEX_NAME = "Local\\MultiTradingQqq0dteQuoteCollector"

_ET = ZoneInfo("America/New_York")
_UTC = timezone.utc
_DEFAULT_PROVIDER_QUOTE_TIMEZONE = "Asia/Shanghai"
_PROVIDER_QUOTE_TIMEZONE_ENV = "QQQ_0DTE_QUOTE_COLLECTOR_PROVIDER_QUOTE_TIMEZONE"
# A timezone-less timestamp is ambiguous.  This sentinel lets the generic
# timestamp parser retain its historical UTC behavior while option quotes can
# explicitly use the broker's documented/local wall-clock timezone.
_TIMESTAMP_TIMEZONE_UNSET = object()
_stop = threading.Event()
_SINGLETON_WIN_MUTEX_HANDLE: Any = None
_SINGLETON_POSIX_LOCK_FD: Any = None
_LAST_RUNTIME_DIGEST = ""
_LAST_RUNTIME_TS = 0.0
_LAST_QUOTE_CONTEXT_DIAGNOSTIC_KEY: tuple[Any, ...] | None = None
_UNDERLYING_PUSH_LOCK = threading.RLock()
_UNDERLYING_PUSH_CONTEXT_ID: int | None = None
_UNDERLYING_PUSH_CALLBACK: Any = None
_UNDERLYING_PUSH_STATE: dict[str, Any] = {
    "enabled": False,
    "registered": False,
    "symbol": "QQQ.US",
    "period": "1m",
    "source": "longbridge_candlestick_push",
    "initial_bars": 0,
    "confirmed_events": 0,
    "added_bars": 0,
    "last_event_at": None,
    "last_error": None,
}

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "underlying": "QQQ.US",
    "underlyings": [
        {"underlying": "QQQ.US", "enabled": True, "expiry_mode": "zero_dte"},
        {"underlying": "SPY.US", "enabled": True, "expiry_mode": "zero_dte"},
        {"underlying": "SPX.US", "enabled": True, "expiry_mode": "zero_dte"},
        {"underlying": "VIX.US", "enabled": True, "expiry_mode": "nearest"},
        {"underlying": "TSLA.US", "enabled": True, "expiry_mode": "nearest"},
        {"underlying": "NVDA.US", "enabled": True, "expiry_mode": "nearest"},
    ],
    "full_chain": False,
    "strike_window": 15,
    "greeks_risk_free_rate": 0.04,
    "greeks_dividend_yield": 0.005,
    "poll_seconds": 60,
    # The option chain is metadata. Refresh it less often so the per-minute
    # request budget stays available for selected contracts' live depth.
    "chain_refresh_seconds": 600,
    "collect_start_hhmm_et": "09:25",
    "collect_end_hhmm_et": "16:15",
    "include_calls": True,
    "include_puts": True,
    "standard_only": False,
    "fallback_depth": True,
    # A second normal quote call after a throttled/partial response doubles
    # broker load. Priority depth refresh already repairs selected contracts,
    # so production can disable this duplicate fallback.
    "option_quote_fallback_enabled": True,
    "depth_fallback_max_symbols_per_poll": 80,
    # Tiered depth recovery keeps the contracts most likely to be evaluated
    # fresh every minute while deferring the expensive outer-chain calls.
    "depth_fallback_mode": "tiered",
    "depth_fallback_broad_refresh_seconds": 300,
    "depth_fallback_hot_strike_window": 2,
    "depth_fallback_hot_max_symbols_per_poll": 10,
    # Reserve the first part of each expiry's existing depth budget for
    # strategy-selected/open-position/near-ATM contracts. Remaining slots are
    # available to the broad chain fallback.
    "depth_fallback_selected_min_symbols_per_poll": 16,
    # Reserve a bounded part of the existing depth budget for the near-ATM
    # contracts most likely to be evaluated: stale, clock-skewed, unverified
    # or incomplete quotes all get a coherent depth refresh before broad
    # fallback consumes the request budget.
    "fresh_quote_depth_refresh_enabled": True,
    "fresh_quote_depth_refresh_max_age_seconds": 60,
    "fresh_quote_depth_refresh_strike_window": 2,
    "fresh_quote_depth_refresh_max_symbols_per_poll": 16,
    # Optional per-DTE depth budgets. Disabled by default so legacy configs
    # keep the historical shared cycle budget until they opt in.
    "dte_budget": {
        "enabled": False,
        "budgets": {},
        "ratios": {},
    },
    # Keep a small, deterministic strategy core per DTE in the selected
    # refresh pool. The surrounding discovery pool may rotate so diagnostics
    # still cover the wider chain without starving the contracts used by the
    # strategy and entry gate.
    "strategy_core_manifest": {
        "enabled": True,
        "size": 6,
        "min_size": 4,
        "max_size": 8,
        "by_dte": {},
        "priority_contracts": {},
        "discovery_size": 24,
        "rotation_step": 4,
    },
    # A partial depth response on a fixed core contract is retried once in the
    # same cycle. This targets transient one-sided/size gaps without retrying
    # the rotating discovery pool.
    "strategy_core_partial_retry_enabled": True,
    "strategy_core_partial_retry_count": 1,
    "strategy_core_partial_retry_backoff_seconds": 0.1,
    "strategy_core_gap_retry_enabled": True,
    "strategy_core_gap_retry_count": 1,
    "strategy_core_gap_retry_backoff_seconds": 0.1,
    # Hard minimums for contracts that are currently selected, held, or have
    # just traded. These are collector gates; broad-chain rows remain useful
    # diagnostics but cannot consume this reserved guarantee.
    "selected_quote_max_age_seconds": 60,
    "selected_quote_min_bid_size": 1,
    "selected_quote_min_ask_size": 1,
    "request_min_interval_seconds": 0.15,
    "request_local_throttle_enabled": True,
    "request_timeout_seconds": 12,
    "request_max_retries": 2,
    "request_backoff_seconds": 0.5,
    "depth_empty_retry_count": 2,
    "depth_empty_retry_backoff_seconds": 0.25,
    "candidate_depth_queue_limit": 100,
    "request_adaptive_throttle_enabled": True,
    "request_adaptive_max_interval_seconds": 2.0,
    "request_adaptive_increase_factor": 2.0,
    "request_adaptive_decay_factor": 0.9,
    "request_adaptive_decay_after_successes": 20,
    "request_adaptive_backoff_seconds": 0.5,
    "request_shared_budget_enabled": True,
    "request_shared_budget_path": DEFAULT_BUDGET_PATH,
    "request_shared_budget_interval_seconds": 0.15,
    "request_shared_budget_lock_timeout_seconds": 2.0,
    "request_quota_enabled": True,
    "request_quota_daily_limit": 0,
    "request_cost_per_request": 0.0,
    "request_quota_warn_pct": 0.70,
    "request_quota_degrade_pct": 0.85,
    "request_quota_core_underlyings": ["QQQ.US", "SPY.US"],
    "db_path": DEFAULT_DB_PATH,
    "account_id": None,
    "broker_provider": None,
    # Longbridge's OptionQuote.timestamp is timezone-less in the current SDK
    # and represents broker-side local wall-clock time (UTC+8 here).
    "provider_quote_timezone": _DEFAULT_PROVIDER_QUOTE_TIMEZONE,
    "owner_id": None,
}

PRODUCT_PROFILES: dict[str, dict[str, Any]] = {
    "equity_etf": {
        "product_class": "equity_etf",
        "multiplier": 100,
        "expiry_semantics": "american_or_weekly_equity_option",
    },
    "index": {
        "product_class": "index",
        "multiplier": 100,
        "expiry_semantics": "index_option",
    },
    "volatility_index": {
        "product_class": "volatility_index",
        "multiplier": 100,
        "expiry_semantics": "volatility_index_option",
    },
}


def product_profile(underlying: Any) -> dict[str, Any]:
    """Return explicit product semantics for contract normalization and gates."""
    root = _normalize_underlying(underlying).split(".", 1)[0]
    if root == "VIX":
        return dict(PRODUCT_PROFILES["volatility_index"])
    if root == "SPX":
        return dict(PRODUCT_PROFILES["index"])
    return dict(PRODUCT_PROFILES["equity_etf"])


def _normalize_underlying(value: Any) -> str:
    symbol = str(value or "").strip().upper()
    if not symbol:
        return ""
    if "." not in symbol:
        symbol = f"{symbol}.US"
    return symbol


def normalize_underlyings(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize the configurable universe while preserving legacy underlying."""
    configured = raw.get("underlyings") if isinstance(raw, dict) else None
    items = configured if isinstance(configured, list) else []
    if not items:
        legacy = _normalize_underlying(raw.get("underlying") if isinstance(raw, dict) else "")
        items = [{"underlying": legacy or "QQQ.US", "enabled": True}]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            symbol, enabled = _normalize_underlying(item), True
            overrides: dict[str, Any] = {}
        elif isinstance(item, dict):
            symbol = _normalize_underlying(item.get("underlying") or item.get("symbol"))
            enabled = bool(item.get("enabled", True))
            overrides = {k: v for k, v in item.items() if k not in {"underlying", "symbol", "enabled"}}
        else:
            continue
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        mode = str(overrides.get("expiry_mode") or "zero_dte").strip().lower()
        if mode not in {"zero_dte", "nearest", "selected_dtes", "all_within_days"}:
            mode = "zero_dte"
        try:
            expiry_days = max(0, min(90, int(overrides.get("expiry_days") or 7)))
        except (TypeError, ValueError):
            expiry_days = 7
        out.append(
            {
                "underlying": symbol,
                "enabled": enabled,
                "expiry_mode": mode,
                "selected_dtes": _int_list(overrides.get("selected_dtes"))[:10],
                "expiry_days": expiry_days,
                **product_profile(symbol),
                **{k: v for k, v in overrides.items() if k not in {"expiry_mode", "selected_dtes", "expiry_days"}},
            }
        )
    return out


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _observed_fixed_holiday(year: int, month: int, day: int) -> date:
    holiday = date(year, month, day)
    if holiday.weekday() == 5:
        return holiday - timedelta(days=1)
    if holiday.weekday() == 6:
        return holiday + timedelta(days=1)
    return holiday


def _easter_sunday(year: int) -> date:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def us_market_holidays(year: int) -> set[date]:
    """NYSE-style full-day holidays used to avoid weekend/holiday API calls."""
    holidays = {
        _observed_fixed_holiday(year, 1, 1),
        _observed_fixed_holiday(year, 7, 4),
        _observed_fixed_holiday(year, 12, 25),
        _easter_sunday(year) - timedelta(days=2),
    }
    if year >= 2022:
        holidays.add(_observed_fixed_holiday(year, 6, 19))
    jan1 = date(year, 1, 1)
    holidays.add(date(year, 1, 1) + timedelta(days=(7 - jan1.weekday()) % 7 + 14))
    feb1 = date(year, 2, 1)
    holidays.add(feb1 + timedelta(days=(7 - feb1.weekday()) % 7 + 14))
    sep1 = date(year, 9, 1)
    holidays.add(sep1 + timedelta(days=(7 - sep1.weekday()) % 7))
    nov1 = date(year, 11, 1)
    holidays.add(nov1 + timedelta(days=(7 - nov1.weekday()) % 7 + 21))
    may31 = date(year, 5, 31)
    holidays.add(may31 - timedelta(days=(may31.weekday() - 0) % 7))
    return holidays


def is_us_market_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in us_market_holidays(day.year)


class _RequestGuard:
    def __init__(
        self,
        raw: dict[str, Any],
        *,
        collection_cycle_id: str | None = None,
        db_path: str | None = None,
        owner_id: str | None = None,
    ):
        configured_min_interval = max(0.0, float(raw.get("request_min_interval_seconds") if raw.get("request_min_interval_seconds") is not None else 0.15))
        self.local_throttle_enabled = _truthy(raw.get("request_local_throttle_enabled", True))
        self.min_interval = configured_min_interval if self.local_throttle_enabled else 0.0
        self.adaptive_enabled = _truthy(raw.get("request_adaptive_throttle_enabled", True))
        self.adaptive_max_interval = max(
            self.min_interval,
            min(10.0, float(raw.get("request_adaptive_max_interval_seconds") or 2.0)),
        )
        self.adaptive_increase_factor = max(
            1.1,
            min(4.0, float(raw.get("request_adaptive_increase_factor") or 2.0)),
        )
        self.adaptive_decay_factor = max(
            0.5,
            min(0.99, float(raw.get("request_adaptive_decay_factor") or 0.9)),
        )
        self.adaptive_decay_after_successes = max(
            1,
            min(100, int(raw.get("request_adaptive_decay_after_successes") or 20)),
        )
        self.adaptive_backoff = max(
            0.0,
            min(30.0, float(raw.get("request_adaptive_backoff_seconds") or 0.5)),
        )
        self._current_interval = self.min_interval
        self._success_streak = 0
        self.timeout = max(1.0, min(60.0, float(raw.get("request_timeout_seconds") or 12.0)))
        self.max_retries = max(0, min(5, int(raw.get("request_max_retries") or 2)))
        self.backoff = max(0.0, min(30.0, float(raw.get("request_backoff_seconds") or 0.5)))
        self.collection_cycle_id = str(collection_cycle_id or uuid.uuid4().hex)
        self.db_path = str(db_path or raw.get("db_path") or DEFAULT_DB_PATH)
        self.owner_id = str(
            owner_id
            or raw.get("owner_id")
            or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID")
            or os.getenv("X_MT_LOCAL_OWNER")
            or ""
        ).strip().lower() or None
        self.provider_name = str(
            raw.get("broker_provider")
            or raw.get("provider")
            or os.getenv("MULTITRADING_BROKER_PROVIDER")
            or ""
        ).strip() or None
        self.account_id = str(raw.get("account_id") or os.getenv("MULTITRADING_ACCOUNT_ID") or "").strip() or None
        self.request_context = str(raw.get("request_context") or "qqq_0dte_quote_collector").strip()
        self.shared_budget_context = "broker_market_data"
        shared_interval_raw = raw.get("request_shared_budget_interval_seconds")
        shared_interval = configured_min_interval if shared_interval_raw is None else max(0.0, float(shared_interval_raw))
        self.shared_budget = (
            SharedRequestBudget(
                path=str(raw.get("request_shared_budget_path") or DEFAULT_BUDGET_PATH),
                provider=self.provider_name,
                account_id=self.account_id,
                context=self.shared_budget_context,
                min_interval_seconds=shared_interval,
                lock_timeout_seconds=float(raw.get("request_shared_budget_lock_timeout_seconds") or 2.0),
            )
            if _truthy(raw.get("request_shared_budget_enabled", True))
            else None
        )
        self._lock = threading.Lock()
        self._last_request_at = 0.0
        self._pending_events: list[dict[str, Any]] = []
        self._last_success_by_label: dict[str, dict[str, Any]] = {}
        self.stats: dict[str, Any] = {
            "calls": 0,
            "successes": 0,
            "retries": 0,
            "timeouts": 0,
            "failures": 0,
            "rate_limited": 0,
            "rate_limit_wait_ms": 0.0,
            "local_throttle_wait_ms": 0.0,
            "queue_wait_ms_total": 0.0,
            "shared_budget_wait_ms": 0.0,
            "shared_budget_errors": 0,
            "provider_rate_limited": 0,
            "adaptive_interval_seconds": self._current_interval,
            "local_throttle_enabled": self.local_throttle_enabled,
            "adaptive_throttle_increases": 0,
            "adaptive_throttle_decays": 0,
            "adaptive_backoff_ms": 0.0,
            "duration_ms_total": 0.0,
            "duration_ms_max": 0.0,
            "last_error": None,
        }

    def _wait_rate_limit(self) -> float:
        waited = 0.0
        with self._lock:
            wait = self._current_interval - (time.monotonic() - self._last_request_at)
            if wait > 0:
                started = time.monotonic()
                time.sleep(wait)
                waited = max(0.0, time.monotonic() - started)
            self._last_request_at = time.monotonic()
        return waited * 1000.0

    def _on_provider_rate_limit(self) -> None:
        self.stats["provider_rate_limited"] += 1
        self._success_streak = 0
        if not self.adaptive_enabled:
            return
        previous = self._current_interval
        self._current_interval = min(
            self.adaptive_max_interval,
            max(self.min_interval, previous * self.adaptive_increase_factor or self.min_interval),
        )
        if self._current_interval > previous:
            self.stats["adaptive_throttle_increases"] += 1
        self.stats["adaptive_interval_seconds"] = round(self._current_interval, 6)

    def _on_success(self) -> None:
        self._success_streak += 1
        if not self.adaptive_enabled or self._success_streak < self.adaptive_decay_after_successes:
            return
        previous = self._current_interval
        self._current_interval = max(self.min_interval, previous * self.adaptive_decay_factor)
        self._success_streak = 0
        if self._current_interval < previous:
            self.stats["adaptive_throttle_decays"] += 1
        self.stats["adaptive_interval_seconds"] = round(self._current_interval, 6)

    @staticmethod
    def _is_provider_rate_limit_error(exc: Exception) -> bool:
        text = f"{type(exc).__name__}: {exc}".lower()
        return any(token in text for token in ("429", "rate limit", "too many request", "frequency", "throttl", "限流"))

    def _record_attempt(
        self,
        *,
        request_id: str,
        label: str,
        attempt: int,
        started_at: datetime,
        started_monotonic: float,
        rate_limit_wait_ms: float,
        shared_budget_wait_ms: float,
        queue_wait_ms: float,
        request_kind: str,
        request_priority: str,
        batch_size: int | None,
        response_rows: int | None,
        outcome: str,
        error: Exception | None = None,
    ) -> dict[str, Any]:
        finished_at = datetime.now(_UTC)
        duration_ms = max(0.0, (time.monotonic() - started_monotonic) * 1000.0)
        provider_limited = bool(error and self._is_provider_rate_limit_error(error))
        rate_limited = rate_limit_wait_ms >= 0.5 or provider_limited
        prior_attempts = [
            item for item in self._pending_events if item.get("request_id") == request_id
        ]
        event = {
            "request_id": request_id,
            "collection_cycle_id": self.collection_cycle_id,
            # Keep the short alias in JSON/event consumers while SQLite uses
            # the explicit collection_cycle_id column name.
            "cycle_id": self.collection_cycle_id,
            "owner_id": self.owner_id,
            "label": label,
            "attempt": attempt,
            "started_at_utc": started_at.isoformat(),
            "finished_at_utc": finished_at.isoformat(),
            "duration_ms": round(duration_ms, 3),
            "rate_limit_wait_ms": round(rate_limit_wait_ms, 3),
            "local_throttle_wait_ms": round(rate_limit_wait_ms, 3),
            "shared_budget_wait_ms": round(shared_budget_wait_ms, 3),
            "queue_wait_ms": round(queue_wait_ms, 3),
            "rate_limited": rate_limited,
            "local_throttle_wait": rate_limit_wait_ms >= 0.5,
            "provider_rate_limited": provider_limited,
            "provider_name": self.provider_name,
            "account_id": self.account_id,
            "request_context": self.request_context,
            "request_kind": request_kind,
            "request_priority": request_priority,
            "batch_size": batch_size,
            "response_rows": response_rows,
            "provider_status_code": getattr(error, "status_code", None) if error else None,
            "retry_count": max(0, attempt - 1),
            "timeout_count": sum(1 for item in prior_attempts if item.get("outcome") == "timeout"),
            "logical_rate_limit_wait_ms": round(
                rate_limit_wait_ms + sum(float(item.get("rate_limit_wait_ms") or 0.0) for item in prior_attempts), 3
            ),
            "outcome": outcome,
            "error_type": type(error).__name__ if error else None,
            "error": str(error) if error else None,
        }
        self._pending_events.append(event)
        self.stats["duration_ms_total"] = round(float(self.stats["duration_ms_total"]) + duration_ms, 3)
        self.stats["duration_ms_max"] = round(max(float(self.stats["duration_ms_max"]), duration_ms), 3)
        self.stats["rate_limit_wait_ms"] = round(float(self.stats["rate_limit_wait_ms"]) + rate_limit_wait_ms, 3)
        self.stats["local_throttle_wait_ms"] = round(
            float(self.stats["local_throttle_wait_ms"]) + rate_limit_wait_ms,
            3,
        )
        self.stats["queue_wait_ms_total"] = round(
            float(self.stats["queue_wait_ms_total"]) + queue_wait_ms,
            3,
        )
        self.stats["shared_budget_wait_ms"] = round(
            float(self.stats["shared_budget_wait_ms"]) + shared_budget_wait_ms,
            3,
        )
        if rate_limited:
            self.stats["rate_limited"] += 1
        if outcome == "success":
            self.stats["successes"] += 1
            self._last_success_by_label[label] = dict(event)
        return event

    def last_success(self, label: str) -> dict[str, Any] | None:
        item = self._last_success_by_label.get(str(label))
        return dict(item) if item else None

    def flush_events(self) -> int:
        pending = list(self._pending_events)
        if not pending:
            if self.shared_budget is not None:
                self.shared_budget.close()
            return 0
        inserted = record_request_events(pending, db_path=self.db_path, owner_id=self.owner_id)
        if inserted == len(pending):
            del self._pending_events[: len(pending)]
            if self.shared_budget is not None:
                self.shared_budget.close()
        return inserted

    @staticmethod
    def _request_kind(label: str) -> str:
        return str(label or "unknown").split(":", 1)[0].strip().lower() or "unknown"

    @staticmethod
    def _request_priority(label: str) -> str:
        text = str(label or "").lower()
        if any(token in text for token in ("priority", "position", "candidate", "intent")):
            return "critical"
        if any(token in text for token in ("depth", "quote", "underlying")):
            return "normal"
        return "background"

    def call(
        self,
        label: str,
        fn: Any,
        *,
        request_kind: str | None = None,
        request_priority: str | None = None,
        batch_size: int | None = None,
    ) -> Any:
        last_error: Exception | None = None
        request_id = uuid.uuid4().hex
        kind = str(request_kind or self._request_kind(label)).strip().lower() or "unknown"
        priority = str(request_priority or self._request_priority(label)).strip().lower() or "normal"
        for attempt in range(self.max_retries + 1):
            queued_at_monotonic = time.monotonic()
            started_at = datetime.now(_UTC)
            started_monotonic = time.monotonic()
            rate_limit_wait_ms = self._wait_rate_limit()
            shared_budget_wait_ms = 0.0
            if self.shared_budget is not None:
                budget_result = self.shared_budget.acquire()
                shared_budget_wait_ms = float(budget_result.get("wait_ms") or 0.0)
                if budget_result.get("error"):
                    self.stats["shared_budget_errors"] += 1
            queue_wait_ms = max(0.0, (time.monotonic() - queued_at_monotonic) * 1000.0)
            self.stats["calls"] += 1
            executor = ThreadPoolExecutor(max_workers=1)
            def guarded_call() -> Any:
                token = REQUEST_BUDGET_BYPASS.set(True)
                try:
                    return fn()
                finally:
                    REQUEST_BUDGET_BYPASS.reset(token)

            future = executor.submit(guarded_call)
            try:
                result = future.result(timeout=self.timeout)
                executor.shutdown(wait=False, cancel_futures=True)
                self._record_attempt(
                    request_id=request_id,
                    label=label,
                    attempt=attempt + 1,
                    started_at=started_at,
                    started_monotonic=started_monotonic,
                    rate_limit_wait_ms=rate_limit_wait_ms,
                    shared_budget_wait_ms=shared_budget_wait_ms,
                    queue_wait_ms=queue_wait_ms,
                    request_kind=kind,
                    request_priority=priority,
                    batch_size=batch_size,
                    response_rows=(len(result) if isinstance(result, (list, tuple, dict)) else None),
                    outcome="success",
                )
                self._on_success()
                return result
            except FuturesTimeoutError as exc:
                self.stats["timeouts"] += 1
                last_error = TimeoutError(f"{label}_timeout_{self.timeout:g}s")
                self._record_attempt(
                    request_id=request_id,
                    label=label,
                    attempt=attempt + 1,
                    started_at=started_at,
                    started_monotonic=started_monotonic,
                    rate_limit_wait_ms=rate_limit_wait_ms,
                    shared_budget_wait_ms=shared_budget_wait_ms,
                    queue_wait_ms=queue_wait_ms,
                    request_kind=kind,
                    request_priority=priority,
                    batch_size=batch_size,
                    response_rows=None,
                    outcome="timeout",
                    error=last_error,
                )
                future.cancel()
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception as exc:
                last_error = exc
                self.stats["last_error"] = f"{label}:{exc}"
                self._record_attempt(
                    request_id=request_id,
                    label=label,
                    attempt=attempt + 1,
                    started_at=started_at,
                    started_monotonic=started_monotonic,
                    rate_limit_wait_ms=rate_limit_wait_ms,
                    shared_budget_wait_ms=shared_budget_wait_ms,
                    queue_wait_ms=queue_wait_ms,
                    request_kind=kind,
                    request_priority=priority,
                    batch_size=batch_size,
                    response_rows=None,
                    outcome="error",
                    error=exc,
                )
                if self._is_provider_rate_limit_error(last_error):
                    self._on_provider_rate_limit()
                executor.shutdown(wait=False, cancel_futures=True)
            if attempt < self.max_retries:
                self.stats["retries"] += 1
                retry_sleep = self.backoff * (2**attempt)
                provider_limited_retry = bool(
                    last_error is not None and self._is_provider_rate_limit_error(last_error)
                )
                if provider_limited_retry:
                    retry_sleep = max(retry_sleep, self.adaptive_backoff, self._current_interval)
                if retry_sleep > 0:
                    time.sleep(retry_sleep)
                    if provider_limited_retry:
                        self.stats["adaptive_backoff_ms"] = round(
                            float(self.stats["adaptive_backoff_ms"]) + retry_sleep * 1000.0,
                            3,
                        )
        self.stats["failures"] += 1
        self.stats["last_error"] = f"{label}:{last_error}"
        raise last_error or RuntimeError(f"{label}_failed")


def _contract_key(underlying: str, expiry: date | str, right: str, strike: Any, option_symbol: str) -> str:
    expiry_text = expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry or "")[:10]
    try:
        strike_text = f"{float(strike):.4f}"
    except (TypeError, ValueError):
        strike_text = "0.0000"
    normalized_right = str(right or "").strip().upper()[:1]
    return f"{_normalize_underlying(underlying)}|{expiry_text}|{normalized_right}|{strike_text}|{str(option_symbol or '').strip().upper()}"


def standardize_contract(*, underlying: str, expiry: date | str, right: str, strike: Any, option_symbol: str) -> dict[str, Any]:
    normalized_underlying = _normalize_underlying(underlying)
    root = normalized_underlying.split(".", 1)[0]
    normalized_right = str(right or "").strip().upper()[:1]
    profile = product_profile(normalized_underlying)
    try:
        normalized_strike = round(float(strike), 4)
    except (TypeError, ValueError):
        normalized_strike = 0.0
    return {
        "contract_key": _contract_key(normalized_underlying, expiry, normalized_right, normalized_strike, option_symbol),
        "underlying": normalized_underlying,
        "root": root,
        "expiry": expiry.isoformat() if hasattr(expiry, "isoformat") else str(expiry or "")[:10],
        "right": normalized_right,
        "strike": normalized_strike,
        "option_symbol": str(option_symbol or "").strip().upper(),
        "product_class": profile["product_class"],
        "multiplier": int(profile["multiplier"]),
        "expiry_semantics": profile["expiry_semantics"],
    }


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: str = CONFIG_FILE) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            merged = _deep_merge(DEFAULT_CONFIG, data)
            if "underlyings" not in data and data.get("underlying"):
                merged["underlyings"] = [
                    {"underlying": _normalize_underlying(data.get("underlying")) or "QQQ.US", "enabled": True}
                ]
            return merged
    except Exception:
        pass
    _SINGLETON_WIN_MUTEX_HANDLE = None
    if _SINGLETON_POSIX_LOCK_FD is not None:
        try:
            import fcntl

            fcntl.flock(_SINGLETON_POSIX_LOCK_FD, fcntl.LOCK_UN)
            os.close(_SINGLETON_POSIX_LOCK_FD)
        except Exception:
            pass
        _SINGLETON_POSIX_LOCK_FD = None
    return dict(DEFAULT_CONFIG)


def _write_json_atomic(path: str, data: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
        f.write("\n")
    os.replace(tmp, path)


def _write_pid() -> None:
    parent = os.path.dirname(PID_FILE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))


def _remove_file(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def _remove_pid() -> None:
    _remove_file(PID_FILE)


def _should_stop() -> bool:
    return _stop.is_set() or os.path.exists(STOP_FILE)


def _append_event(event: dict[str, Any]) -> None:
    try:
        parent = os.path.dirname(EVENTS_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {"at": datetime.now(_UTC).isoformat(), **event}
        with open(EVENTS_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False, default=str))
            f.write("\n")
    except Exception:
        return


def _write_runtime(data: dict[str, Any], *, force: bool = False) -> None:
    global _LAST_RUNTIME_DIGEST, _LAST_RUNTIME_TS
    payload = {
        "updated_at": datetime.now(_UTC).isoformat(),
        "worker_running": True,
        "pid": os.getpid(),
        **data,
    }
    try:
        digest = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        digest = str(payload)
    now = time.time()
    if not force and digest == _LAST_RUNTIME_DIGEST and now - _LAST_RUNTIME_TS < 10.0:
        return
    _LAST_RUNTIME_DIGEST = digest
    _LAST_RUNTIME_TS = now
    _write_json_atomic(RUNTIME_FILE, payload)


def _acquire_process_singleton_or_exit() -> None:
    global _SINGLETON_WIN_MUTEX_HANDLE, _SINGLETON_POSIX_LOCK_FD
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.CreateMutexW(None, False, SINGLETON_MUTEX_NAME)
            if not handle:
                return
            wait = kernel32.WaitForSingleObject(handle, 0)
            if wait != 0:
                print("[qqq_0dte_quote_collector] mutex busy, exit 0.", file=sys.stderr)
                sys.exit(0)
            _SINGLETON_WIN_MUTEX_HANDLE = handle
            return
        except Exception:
            return
    try:
        import fcntl

        lock_parent = os.path.dirname(SINGLETON_LOCK_FILE)
        if lock_parent:
            os.makedirs(lock_parent, exist_ok=True)
        _SINGLETON_POSIX_LOCK_FD = os.open(SINGLETON_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(_SINGLETON_POSIX_LOCK_FD, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("[qqq_0dte_quote_collector] lock busy, exit 0.", file=sys.stderr)
        sys.exit(0)
    except Exception:
        return


def _release_process_singleton() -> None:
    global _SINGLETON_WIN_MUTEX_HANDLE, _SINGLETON_POSIX_LOCK_FD
    if os.name == "nt" and _SINGLETON_WIN_MUTEX_HANDLE:
        try:
            import ctypes

            ctypes.windll.kernel32.ReleaseMutex(_SINGLETON_WIN_MUTEX_HANDLE)
            ctypes.windll.kernel32.CloseHandle(_SINGLETON_WIN_MUTEX_HANDLE)
        except Exception:
            pass
        _SINGLETON_WIN_MUTEX_HANDLE = None
    if _SINGLETON_POSIX_LOCK_FD is not None:
        try:
            import fcntl

            fcntl.flock(_SINGLETON_POSIX_LOCK_FD, fcntl.LOCK_UN)
            os.close(_SINGLETON_POSIX_LOCK_FD)
        except Exception:
            pass
        _SINGLETON_POSIX_LOCK_FD = None


def request_usage_summary(raw: dict[str, Any] | None = None, *, now_et: datetime | None = None) -> dict[str, Any]:
    """Aggregate today's collector calls from the append-only event log."""
    cfg = raw if isinstance(raw, dict) else {}
    now = now_et or datetime.now(_UTC).astimezone(_ET)
    day = now.date().isoformat()
    calls = retries = failures = timeouts = 0
    try:
        with open(EVENTS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if not isinstance(item, dict) or str(item.get("event") or "") != "collect_once":
                    continue
                at = str(item.get("at") or item.get("last_loop_at") or "")
                if at[:10] != day:
                    continue
                stats = item.get("request_stats") if isinstance(item.get("request_stats"), dict) else {}
                calls += int(stats.get("calls") or 0)
                retries += int(stats.get("retries") or 0)
                failures += int(stats.get("failures") or 0)
                timeouts += int(stats.get("timeouts") or 0)
    except OSError:
        pass
    limit = max(0, int(float(cfg.get("request_quota_daily_limit") or 0)))
    cost_per = max(0.0, float(cfg.get("request_cost_per_request") or 0.0))
    usage_pct = (calls / limit) if limit > 0 else 0.0
    warn_pct = max(0.0, min(1.0, float(cfg.get("request_quota_warn_pct") or 0.70)))
    degrade_pct = max(warn_pct, min(1.0, float(cfg.get("request_quota_degrade_pct") or 0.85)))
    state = "unlimited"
    if limit > 0:
        state = "critical" if usage_pct >= 0.95 else "degraded" if usage_pct >= degrade_pct else "warning" if usage_pct >= warn_pct else "ok"
    return {
        "day_et": day,
        "calls": calls,
        "retries": retries,
        "failures": failures,
        "timeouts": timeouts,
        "daily_limit": limit,
        "usage_pct": round(usage_pct * 100.0, 2) if limit > 0 else None,
        "estimated_cost": round(calls * cost_per, 6),
        "state": state,
        "remaining": max(0, limit - calls) if limit > 0 else None,
    }


def apply_quota_degradation(raw: dict[str, Any], usage: dict[str, Any]) -> dict[str, Any]:
    """Keep core symbols collecting when a configured daily quota is near exhaustion."""
    if not isinstance(raw, dict) or not bool(raw.get("request_quota_enabled", True)):
        return raw
    if str(usage.get("state") or "") not in {"degraded", "critical"}:
        return raw
    core = {_normalize_underlying(x) for x in (raw.get("request_quota_core_underlyings") or []) if _normalize_underlying(x)}
    if not core:
        return raw
    items = normalize_underlyings(raw)
    degraded: list[str] = []
    kept: list[dict[str, Any]] = []
    for item in items:
        symbol = _normalize_underlying(item.get("underlying"))
        if bool(item.get("enabled", True)) and symbol not in core:
            kept.append({**item, "enabled": False, "quota_degraded": True})
            degraded.append(symbol)
        else:
            kept.append(item)
    out = dict(raw)
    out["underlyings"] = kept
    out["quota_degraded_underlyings"] = degraded
    return out
def _hhmm(value: Any, default: str) -> dt_time:
    raw = str(value or default).strip()
    try:
        h, m = [int(x) for x in raw.split(":", 1)]
        return dt_time(max(0, min(23, h)), max(0, min(59, m)))
    except Exception:
        h, m = [int(x) for x in default.split(":", 1)]
        return dt_time(h, m)


def is_collect_window(now_et: datetime, raw: dict[str, Any]) -> bool:
    if not bool(raw.get("enabled", True)):
        return False
    if not is_us_market_trading_day(now_et.date()):
        return False
    start = _hhmm(raw.get("collect_start_hhmm_et"), "09:25")
    end = _hhmm(raw.get("collect_end_hhmm_et"), "16:15")
    t = now_et.timetz().replace(tzinfo=None)
    return start <= t <= end if start <= end else (t >= start or t <= end)


def _next_window_hint(now_et: datetime, raw: dict[str, Any]) -> dict[str, Any]:
    start = _hhmm(raw.get("collect_start_hhmm_et"), "09:25")
    candidate = datetime.combine(now_et.date(), start, tzinfo=_ET)
    if candidate <= now_et:
        candidate += timedelta(days=1)
    while not is_us_market_trading_day(candidate.date()):
        candidate += timedelta(days=1)
    return {
        "now_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
        "collect_start_hhmm_et": start.strftime("%H:%M"),
        "collect_end_hhmm_et": _hhmm(raw.get("collect_end_hhmm_et"), "16:15").strftime("%H:%M"),
        "next_collect_start_et": candidate.strftime("%Y-%m-%d %H:%M:%S"),
        "seconds_until_next": max(0, int((candidate - now_et).total_seconds())),
    }


def _num(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        v = float(value)
        return v if math.isfinite(v) else None
    except Exception:
        return None


def _positive(value: Any) -> float | None:
    v = _num(value)
    return v if v is not None and v > 0 else None


def _selected_quote_coverage(
    rows: list[dict[str, Any]],
    selected_symbols: set[str],
    *,
    max_age_seconds: float,
    min_bid_size: float,
    min_ask_size: float,
) -> dict[str, Any]:
    """Evaluate the hard quote gate for the contracts the worker selected.

    The denominator is the selected-contract set, never the full chain. A
    direct depth receipt is used for age when available; otherwise the broker
    timestamp age is used. This keeps the gate aligned with executable
    bid/ask/size evidence and exposes missing rows explicitly.
    """
    wanted = {str(symbol or "").strip().upper() for symbol in selected_symbols if str(symbol or "").strip()}
    by_symbol = {str(row.get("option_symbol") or "").strip().upper(): row for row in rows if str(row.get("option_symbol") or "").strip()}
    age_ok = bid_ask_ok = size_ok = passed = 0
    missing: list[str] = []
    for symbol in sorted(wanted):
        row = by_symbol.get(symbol)
        if not row:
            missing.append(symbol)
            continue
        received = None
        observed = None
        try:
            received = datetime.fromisoformat(str(row.get("collector_received_ts_utc") or "").replace("Z", "+00:00"))
            observed = datetime.fromisoformat(str(row.get("quote_observed_at_utc") or "").replace("Z", "+00:00"))
            if received.tzinfo is None:
                received = None
            if observed and observed.tzinfo is None:
                observed = None
        except (TypeError, ValueError, OverflowError):
            received = observed = None
        age = _num(row.get("quote_age_seconds"))
        if str(row.get("quote_age_source") or "") == "depth_response_receipt" and received and observed:
            age = (received.astimezone(_UTC) - observed.astimezone(_UTC)).total_seconds()
        row_age_ok = age is not None and -PROVIDER_FUTURE_TOLERANCE_SECONDS <= age <= max_age_seconds and not row.get("stale")
        row_bid_ask_ok = (
            _positive(row.get("bid")) is not None
            and _positive(row.get("ask")) is not None
            and _positive(row.get("ask")) >= _positive(row.get("bid"))
        )
        row_size_ok = (_num(row.get("bid_size")) or 0.0) >= min_bid_size and (_num(row.get("ask_size")) or 0.0) >= min_ask_size
        age_ok += int(row_age_ok)
        bid_ask_ok += int(row_bid_ask_ok)
        size_ok += int(row_size_ok)
        passed += int(row_age_ok and row_bid_ask_ok and row_size_ok)
        if not (row_age_ok and row_bid_ask_ok and row_size_ok):
            missing.append(symbol)
    count = len(wanted)
    coverage = passed / count * 100.0 if count else None
    return {
        "selected_contract_count": count,
        "selected_quote_age_ok_count": age_ok,
        "selected_quote_bid_ask_ok_count": bid_ask_ok,
        "selected_quote_size_ok_count": size_ok,
        "selected_quote_gate_pass_count": passed,
        "selected_quote_gate_coverage_pct": round(coverage, 4) if coverage is not None else None,
        "selected_quote_gate_status": "ready" if count and passed == count else ("degraded" if passed else ("unknown" if not count else "blocked")),
        "selected_quote_gate_missing_symbols": missing[:100],
        "selected_quote_max_age_seconds": max_age_seconds,
        "selected_quote_min_bid_size": min_bid_size,
        "selected_quote_min_ask_size": min_ask_size,
    }


def _canonical_timezone_name(value: Any) -> str | None:
    """Return a supported IANA timezone name, or ``None`` when unknown."""
    raw = str(value or "").strip()
    if not raw or raw.lower() in {"auto", "unknown", "none", "null"}:
        return None
    aliases = {
        "utc": "UTC",
        "etc/utc": "UTC",
        "z": "UTC",
        "asia/shanghai": "Asia/Shanghai",
        "asia/chongqing": "Asia/Shanghai",
        "asia/beijing": "Asia/Shanghai",
        "beijing": "Asia/Shanghai",
        "cst": "Asia/Shanghai",
        "america/new_york": "America/New_York",
        "us/eastern": "America/New_York",
        "est": "America/New_York",
        "edt": "America/New_York",
    }
    name = aliases.get(raw.lower(), raw)
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return name


def _provider_quote_naive_timezone(raw: dict[str, Any] | None = None) -> tzinfo | None:
    """Resolve the timezone for timezone-less provider quote timestamps.

    The explicit collector environment variable wins, followed by the
    collector config.  ``QUOTE_TS_SOURCE_TZ`` remains a compatibility escape
    hatch used by the other Longbridge quote paths.  An explicitly unknown or
    invalid value returns ``None`` so the quote is blocked instead of silently
    guessing from the host machine timezone.
    """
    env_value = os.getenv(_PROVIDER_QUOTE_TIMEZONE_ENV)
    if env_value not in (None, ""):
        configured = env_value
    elif isinstance(raw, dict) and "provider_quote_timezone" in raw:
        configured = raw.get("provider_quote_timezone")
    else:
        configured = os.getenv("QUOTE_TS_SOURCE_TZ") or _DEFAULT_PROVIDER_QUOTE_TIMEZONE
    name = _canonical_timezone_name(configured)
    return ZoneInfo(name) if name else None


def _timezone_is_naive(value: datetime) -> bool:
    if value.tzinfo is None:
        return True
    try:
        return value.utcoffset() is None
    except (OverflowError, ValueError):
        return True


def _timestamp_utc_iso(value: Any, *, naive_timezone: Any = _TIMESTAMP_TIMEZONE_UNSET) -> str | None:
    """Normalize provider timestamps without confusing them with receipt time."""
    if value in (None, ""):
        return None
    parsed: datetime | None = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and math.isfinite(float(value)):
        seconds = float(value)
        if abs(seconds) > 100_000_000_000:
            seconds /= 1000.0
        try:
            parsed = datetime.fromtimestamp(seconds, tz=_UTC)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    if parsed is None:
        return None
    if _timezone_is_naive(parsed):
        # Generic callers (notably candlestick payloads whose schema declares
        # UTC) retain the historical UTC interpretation.  Option quote callers
        # pass an explicit broker timezone, or ``None`` to mark the timestamp
        # as unverified rather than guessing.
        if naive_timezone is _TIMESTAMP_TIMEZONE_UNSET:
            naive_timezone = _UTC
        if naive_timezone is None:
            return None
        parsed = parsed.replace(tzinfo=naive_timezone)
    return parsed.astimezone(_UTC).isoformat()


def _status_text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    name = getattr(value, "name", None)
    if name:
        return str(name)
    enum_value = getattr(value, "value", None)
    if enum_value not in (None, ""):
        return str(enum_value)
    return str(value)


def _provider_quote_age_seconds(received_at: datetime, provider_ts: Any) -> float | None:
    """Return signed provider age; negative values expose clock skew."""
    if provider_ts in (None, ""):
        return None
    try:
        provider_dt = datetime.fromisoformat(str(provider_ts).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if provider_dt.tzinfo is None:
        provider_dt = provider_dt.replace(tzinfo=_UTC)
    return (received_at.astimezone(_UTC) - provider_dt.astimezone(_UTC)).total_seconds()


def _quote_stale_reason(
    quote_source: str,
    provider_age_seconds: float | None,
    *,
    provider_timestamp_unknown: bool = False,
    provider_timestamp_missing: bool = False,
    max_age_seconds: float = 120.0,
) -> str | None:
    if quote_source == "missing":
        return "no_quote_or_last"
    if provider_timestamp_unknown:
        return "provider_timestamp_timezone_unknown"
    if provider_timestamp_missing:
        return "provider_timestamp_missing"
    if provider_age_seconds is not None and provider_age_seconds < -PROVIDER_FUTURE_TOLERANCE_SECONDS:
        return "provider_quote_time_in_future"
    if provider_age_seconds is not None and provider_age_seconds > max(1.0, float(max_age_seconds or 120.0)):
        return "provider_quote_age_exceeded"
    return None


def _get_any(obj: Any, *names: str) -> Any:
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj.get(name) not in (None, ""):
                return obj.get(name)
    for name in names:
        if hasattr(obj, name):
            val = getattr(obj, name)
            if val not in (None, ""):
                return val
    raw = getattr(obj, "raw", None)
    if isinstance(raw, dict):
        for name in names:
            if name in raw and raw.get(name) not in (None, ""):
                return raw.get(name)
    return None


def _raw_quote_json(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(obj, dict):
        src = obj
    else:
        src = getattr(obj, "__dict__", {}) if hasattr(obj, "__dict__") else {}
    if isinstance(src, dict):
        for key, value in src.items():
            if key.startswith("_"):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                out[key] = value
            elif hasattr(value, "isoformat"):
                out[key] = value.isoformat()
            else:
                text = str(value)
                if len(text) <= 200:
                    out[key] = text
    return out


def _quote_symbol(obj: Any, fallback: str) -> str:
    return str(_get_any(obj, "symbol", "security", "ticker") or fallback or "").strip().upper()


def _quote_snapshot_from_obj(
    obj: Any,
    fallback_symbol: str,
    *,
    naive_timezone: Any = _TIMESTAMP_TIMEZONE_UNSET,
) -> dict[str, Any]:
    provider_timestamp_raw = _get_any(obj, "timestamp", "quote_timestamp", "quote_time", "updated_at", "time")
    if naive_timezone is _TIMESTAMP_TIMEZONE_UNSET:
        naive_timezone = _provider_quote_naive_timezone()
    provider_timestamp = _timestamp_utc_iso(provider_timestamp_raw, naive_timezone=naive_timezone)
    if provider_timestamp_raw in (None, ""):
        provider_timestamp_status = "missing"
    elif provider_timestamp is None:
        provider_timestamp_status = "unverified"
    else:
        provider_timestamp_status = "parsed"
    raw_json = _raw_quote_json(obj)
    raw_json["collector_provider_timestamp"] = {
        "status": provider_timestamp_status,
        "naive_timezone": (
            getattr(naive_timezone, "key", None) or str(naive_timezone)
            if naive_timezone is not None and naive_timezone is not _TIMESTAMP_TIMEZONE_UNSET
            else None
        ),
        "policy": "provider_timestamp_preserved; receipt_is_separate_evidence",
    }
    return {
        "option_symbol": _quote_symbol(obj, fallback_symbol),
        "bid": _positive(_get_any(obj, "bid_price", "best_bid", "bid", "bid1", "bid_1")),
        "ask": _positive(_get_any(obj, "ask_price", "best_ask", "ask", "ask1", "ask_1")),
        "bid_size": _num(
            _get_any(
                obj,
                "bid_size",
                "bid_volume",
                "bid_qty",
                "bid_quantity",
                "best_bid_size",
                "best_bid_volume",
                "bid1_size",
                "bid_1_size",
                "bid1_volume",
                "bid_1_volume",
            )
        ),
        "ask_size": _num(
            _get_any(
                obj,
                "ask_size",
                "ask_volume",
                "ask_qty",
                "ask_quantity",
                "best_ask_size",
                "best_ask_volume",
                "ask1_size",
                "ask_1_size",
                "ask1_volume",
                "ask_1_volume",
            )
        ),
        "last": _positive(_get_any(obj, "last_done", "last", "latest_price", "price", "close")),
        "volume": _num(_get_any(obj, "volume", "turnover_volume")),
        "turnover": _num(_get_any(obj, "turnover", "turnover_amount", "amount")),
        "open_interest": _num(_get_any(obj, "open_interest", "openInterest", "oi")),
        "trade_status": _status_text(_get_any(obj, "trade_status", "status", "trading_status")),
        "provider_quote_ts_utc": provider_timestamp,
        # Keep this separate from a missing provider timestamp.  A malformed
        # or timezone-ambiguous timestamp must remain ineligible for PIT use.
        "provider_timestamp_timezone_unknown": bool(provider_timestamp_raw not in (None, "") and provider_timestamp is None),
        "provider_timestamp_missing": provider_timestamp_raw in (None, ""),
        "provider_timestamp_status": provider_timestamp_status,
        "contract_size": _num(_get_any(obj, "contract_size", "contract_multiplier", "multiplier")),
        "iv": _num(_get_any(obj, "iv", "implied_volatility", "impliedVolatility")),
        "delta": _num(_get_any(obj, "delta")),
        "gamma": _num(_get_any(obj, "gamma")),
        "theta": _num(_get_any(obj, "theta")),
        "vega": _num(_get_any(obj, "vega")),
        "raw_json": raw_json,
    }


def _first_depth_level(levels: Any) -> tuple[float | None, float | None]:
    if not levels:
        return None, None
    first = levels[0]
    price = _positive(_get_any(first, "price"))
    volume = _num(_get_any(first, "volume", "size", "qty", "quantity"))
    return price, volume


def _depth_bid_ask(
    quote_ctx: Any,
    symbol: str,
    *,
    request_guard: _RequestGuard | None = None,
    empty_retry_count: int = 0,
    retry_backoff_seconds: float = 0.25,
) -> dict[str, Any]:
    label = f"depth:{symbol}"
    attempts = max(0, min(3, int(empty_retry_count or 0)))
    delay = max(0.0, min(5.0, float(retry_backoff_seconds or 0.25)))
    dep: Any = None
    bid = ask = bid_size = ask_size = None
    evidence: dict[str, Any] | None = None
    for attempt in range(attempts + 1):
        dep = (
            request_guard.call(
                label,
                lambda: broker_service.get_depth(quote_ctx, symbol),
                request_kind="depth",
                request_priority="critical",
                batch_size=1,
            )
            if request_guard
            else broker_service.get_depth(quote_ctx, symbol)
        )
        bids = getattr(dep, "bid", None) or getattr(dep, "bids", None) or (dep.get("bid") if isinstance(dep, dict) else None) or (dep.get("bids") if isinstance(dep, dict) else None) or []
        asks = getattr(dep, "ask", None) or getattr(dep, "asks", None) or (dep.get("ask") if isinstance(dep, dict) else None) or (dep.get("asks") if isinstance(dep, dict) else None) or []
        bid, bid_size = _first_depth_level(bids)
        ask, ask_size = _first_depth_level(asks)
        evidence = request_guard.last_success(label) if request_guard else None
        if bid is not None and ask is not None and bid_size is not None and ask_size is not None:
            break
        if attempt < attempts and delay > 0:
            time.sleep(delay * (2**attempt))
    return {
        "bid": bid,
        "ask": ask,
        "bid_size": bid_size,
        "ask_size": ask_size,
        # Depth has no exchange timestamp in the Longbridge SDK. Record the
        # direct-response receipt separately from the provider quote timestamp.
        "_observed_at_utc": (evidence or {}).get("finished_at_utc") or datetime.now(_UTC).isoformat(),
        "_request_evidence": evidence,
        "_empty_retry_count": attempt,
    }


def _priority_evidence_tail(path: Path, *, max_bytes: int = 1024 * 1024) -> list[dict[str, Any]]:
    """Bound local evidence reads; truncated/partially written rows are ignored."""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            start = max(0, handle.tell() - max_bytes)
            handle.seek(start)
            if start:
                handle.readline()
            lines = handle.read().splitlines()
    except OSError:
        return []
    result = []
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(row, dict):
            result.append(row)
    return result


def _recent_worker_priority_symbols(
    raw: dict[str, Any],
    targets: list[dict[str, Any]],
    *,
    underlying: str,
    expiry: date,
    now_et: datetime,
) -> dict[str, str]:
    """Prioritize holdings, recent selections and today's fills using local evidence."""
    owner = str(raw.get("owner_id") or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID") or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", owner):
        return {}
    worker_kind = "qqq_0dte" if expiry == now_et.date() else "qqq_1dte"
    worker_root = Path(ROOT) / "data" / "owners" / owner / "worker_instances"
    if not worker_root.is_dir():
        return {}
    by_strike = {
        (round(float(target.get("strike") or 0.0), 4), str(target.get("right") or "").upper()):
        str(target.get("option_symbol") or "").upper()
        for target in targets
    }
    available = set(by_strike.values())
    priorities: dict[str, str] = {}
    now_utc = now_et.astimezone(_UTC)
    session_day = now_et.date().isoformat()

    def context_matches(row: dict[str, Any], *, require_owner: bool = False) -> bool:
        row_owner = str(row.get("owner_id") or "").strip().lower()
        if (require_owner or row_owner) and row_owner != owner:
            return False
        return all(
            not raw.get(key) or not row.get(key)
            or str(row[key]).strip() == str(raw[key]).strip()
            for key in ("account_id", "broker_provider")
        )

    def observed_time(row: dict[str, Any]) -> datetime | None:
        try:
            stamp = datetime.fromisoformat(str(row.get("at") or row.get("saved_at") or ""))
            return stamp.astimezone(_UTC) if stamp.tzinfo else None
        except (ValueError, TypeError):
            return None

    for worker_dir in worker_root.glob(f"{worker_kind}--qqq_live--*"):
        if not worker_dir.is_dir() or not worker_dir.resolve().is_relative_to(worker_root.resolve()):
            continue
        # New worker instances persist identity in instance.json; retain the
        # runtime.json path for older workers that also expose live state there.
        runtime: dict[str, Any] = {}
        for identity_path in (worker_dir / "instance.json", worker_dir / "runtime.json"):
            try:
                candidate = json.loads(identity_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(candidate, dict):
                runtime.update(candidate)
        if not isinstance(runtime, dict):
            continue
        if (
            not context_matches(runtime, require_owner=True)
            or (runtime.get("symbol") and not runtime.get("stock_pool") and _normalize_underlying(runtime.get("symbol")) != underlying)
            or (
                raw.get("account_id")
                and str(runtime.get("account_id") or "").strip() != str(raw["account_id"]).strip()
            )
        ):
            continue
        state_paths = {str(runtime.get("open_state_snapshot_path") or "")}
        snapshots = runtime.get("open_state_snapshots")
        if isinstance(snapshots, dict):
            snapshot = snapshots.get(underlying)
            if isinstance(snapshot, dict):
                state_paths.add(str(snapshot.get("path") or ""))
        for symbol_state in runtime.get("symbols_state") or []:
            if isinstance(symbol_state, dict) and _normalize_underlying(symbol_state.get("symbol")) == underlying:
                state_paths.add(str(symbol_state.get("open_state_snapshot_path") or ""))
        for state_name in sorted(state_paths):
            state_path = Path(state_name)
            if not state_name or not state_path.is_file() or not state_path.resolve().is_relative_to((Path(ROOT) / "data").resolve()):
                continue
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
                if not isinstance(state, dict):
                    raise ValueError("invalid open state")
                saved_at = datetime.fromisoformat(str(state.get("saved_at") or ""))
                if saved_at.tzinfo is None:
                    raise ValueError("open state missing timezone")
                age = (now_utc - saved_at.astimezone(_UTC)).total_seconds()
                if (
                    0 <= age <= 300
                    and context_matches(state, require_owner=True)
                    and _normalize_underlying(state.get("symbol")) == underlying
                    and str(state.get("session_date") or "") == now_et.date().isoformat()
                    and (
                        not raw.get("account_id")
                        or str(state.get("account_id") or "").strip() == str(raw["account_id"]).strip()
                    )
                ):
                    for symbol in state.get("required_symbols") or []:
                        normalized = str(symbol or "").strip().upper()
                        if normalized in available:
                            priorities[normalized] = "position"
            except (OSError, ValueError, TypeError):
                pass

        # A selected contract can leave the ATM window while it is held. Keep
        # every confirmed traded leg through the same session, including after
        # exit, so its quote path remains auditable without extra broker calls.
        for trade in _priority_evidence_tail(worker_dir / "execution_ledger.jsonl"):
            at = observed_time(trade)
            if at is None or at.astimezone(_ET).date().isoformat() != session_day or (at - now_utc).total_seconds() > 5:
                continue
            status = str(trade.get("order_status") or "").lower().replace("_", "").replace(" ", "")
            if not context_matches(trade) or trade.get("dry_run") or status not in {"filled", "partialfilled", "partiallyfilled"}:
                continue
            if (_num(trade.get("filled_quantity") or trade.get("filled_qty") or trade.get("contracts") or trade.get("quantity")) or 0) <= 0:
                continue
            symbol = str(trade.get("option_symbol") or trade.get("symbol") or "").strip().upper()
            if symbol in available:
                priorities.setdefault(symbol, "traded")

        for event in _priority_evidence_tail(worker_dir / "opportunity_event_tail.jsonl", max_bytes=512 * 1024)[:64]:
            at = observed_time(event)
            if at is None:
                continue
            age = (now_utc - at).total_seconds()
            if age < -5 or age > 180:
                continue
            if (
                event.get("event_stage") != "evaluated"
                or event.get("event_type") != "strategy_decision"
                or not context_matches(event, require_owner=True)
                or _normalize_underlying(event.get("symbol")) != underlying
                or str(event.get("session_date") or "") != now_et.date().isoformat()
            ):
                continue
            for intent in event.get("intents") or []:
                if not isinstance(intent, dict):
                    continue
                strike = _num(intent.get("strike"))
                right = str(intent.get("right") or "").strip().upper()
                right = {"CALL": "C", "PUT": "P"}.get(right, right)
                explicit_symbol = str(intent.get("option_symbol") or intent.get("symbol") or "").strip().upper()
                symbol = explicit_symbol if explicit_symbol in available else by_strike.get((round(strike, 4), right)) if strike is not None else None
                if symbol and priorities.get(symbol) != "position":
                    priorities[symbol] = "candidate"
    return priorities


def _persist_dte_contract_manifest(
    raw: dict[str, Any],
    *,
    session_date: date,
    expiry: date,
    dte: int,
    targets: list[dict[str, Any]],
    worker_priorities: dict[str, str] | None = None,
    core_symbols: set[str] | None = None,
    discovery_symbols: set[str] | None = None,
) -> dict[str, Any] | None:
    """Persist the collector's selected contract pool for this DTE/session.

    The pool is intentionally written before any quote quality is evaluated so
    a no-trade session still has an auditable denominator. Core contracts are
    explicitly marked and discovery rows can be replaced on each cycle.
    """
    owner = str(raw.get("owner_id") or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID") or os.getenv("X_MT_LOCAL_OWNER") or "").strip().lower()
    if not owner:
        return None
    contracts: list[dict[str, Any]] = []
    priority_map = worker_priorities or {}
    core_symbols = {str(item or "").strip().upper() for item in (core_symbols or set())}
    discovery_symbols = {str(item or "").strip().upper() for item in (discovery_symbols or set())}
    existing_frozen_at: dict[str, Any] = {}
    existing_worker_contracts: dict[str, dict[str, Any]] = {}
    try:
        existing = read_dte_contract_manifest(
            owner_id=owner,
            session_date=session_date.isoformat(),
            dte=dte,
            expiry=expiry.isoformat(),
            db_path=str(raw.get("db_path") or DEFAULT_DB_PATH),
        )
        for item in (existing or {}).get("contracts") or []:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("option_symbol") or "").strip().upper()
            if symbol and item.get("frozen_at"):
                existing_frozen_at[symbol] = item.get("frozen_at")
            scope = str(item.get("manifest_scope") or "").strip().lower()
            if symbol and scope == "worker" and symbol not in core_symbols:
                existing_worker_contracts[symbol] = dict(item)
    except (OSError, ValueError, RuntimeError):
        pass
    frozen_at_now = datetime.now(timezone.utc).isoformat()
    for target in targets:
        symbol = str(target.get("option_symbol") or "").strip().upper()
        right = str(target.get("right") or "").strip().upper()
        strike = _num(target.get("strike"))
        if not symbol or right not in {"C", "P"} or strike is None or strike <= 0:
            continue
        is_core = symbol in core_symbols
        scope = "core" if is_core else ("discovery" if symbol in discovery_symbols else "worker")
        reason = "strategy_core" if is_core else priority_map.get(symbol, "discovery_pool")
        contracts.append({
            "option_symbol": symbol,
            "right": right,
            "strike": strike,
            "reason": reason,
            "manifest_scope": scope,
            "is_core": is_core,
            "manifest_status": "frozen" if is_core else "active",
            "active_from": session_date.isoformat(),
            "frozen_at": (existing_frozen_at.get(symbol) or frozen_at_now) if is_core else None,
        })
    current_symbols = {str(item.get("option_symbol") or "").strip().upper() for item in contracts}
    # Keep dynamic Worker selections as an auditable union for the whole
    # session. The current cycle can expire a priority event, but the manifest
    # must still show which contracts the Worker actually selected earlier.
    for contract in contracts:
        symbol = str(contract.get("option_symbol") or "").strip().upper()
        if symbol in existing_worker_contracts and not bool(contract.get("is_core")):
            contract["manifest_scope"] = "worker"
            contract["reason"] = str(existing_worker_contracts[symbol].get("reason") or contract.get("reason") or "worker_selection")
    for symbol, item in existing_worker_contracts.items():
        if symbol in current_symbols:
            continue
        right = str(item.get("right") or "").strip().upper()
        strike = _num(item.get("strike"))
        if right not in {"C", "P"} or strike is None or strike <= 0:
            continue
        contracts.append({
            "option_symbol": symbol,
            "right": right,
            "strike": strike,
            "reason": str(item.get("reason") or "worker_selection"),
            "manifest_scope": "worker",
            "is_core": False,
            "manifest_status": "active",
            "active_from": item.get("active_from") or session_date.isoformat(),
            "frozen_at": None,
        })
        current_symbols.add(symbol)
    if not contracts:
        return None
    try:
        return upsert_dte_contract_manifest(
            owner_id=owner,
            session_date=session_date.isoformat(),
            dte=dte,
            expiry=expiry.isoformat(),
            contracts=contracts,
            expected_session_minutes=390,
            replace=True,
            manifest_scope="discovery",
            is_core=False,
            manifest_status="active",
            db_path=str(raw.get("db_path") or DEFAULT_DB_PATH),
        )
    except (OSError, ValueError, RuntimeError):
        return None


def _fresh_quote_depth_candidates(
    targets: list[dict[str, Any]],
    qmap: dict[str, dict[str, Any]],
    *,
    spot: float,
    at_utc: datetime,
    max_age_seconds: float,
    selected_max_age_seconds: float | None = None,
    selected_min_bid_size: float = 1.0,
    selected_min_ask_size: float = 1.0,
    strike_window: int,
    worker_priorities: dict[str, str] | None = None,
    strategy_core_symbols: set[str] | None = None,
) -> list[tuple[str, dict[str, Any], str, list[str]]]:
    """Return near-money contracts with executable-quote deficits.

    A normal chain pull can be old, clock-skewed, have an unverified timestamp,
    or omit a side/size.  Those conditions matter more than distant-chain
    coverage at the moment an option is considered, so reserve a bounded depth
    budget for them before broad fallback runs.
    """
    strikes = sorted({float(item.get("strike") or 0.0) for item in targets})
    if not strikes:
        return []
    atm_index = min(range(len(strikes)), key=lambda index: (abs(strikes[index] - spot), strikes[index]))
    window = max(0, int(strike_window))
    near_money = set(strikes[max(0, atm_index - window) : min(len(strikes), atm_index + window + 1)])
    severity = {
        "no_option_quote": 0,
        "missing_two_sided_quote": 1,
        "crossed_market": 2,
        "missing_quote_size": 3,
        "provider_timestamp_timezone_unknown": 4,
        "provider_quote_time_in_future": 5,
        "provider_timestamp_missing": 6,
        "provider_quote_age_exceeded": 7,
        "wide_spread": 8,
        "selected_refresh_due": 9,
    }
    worker_priorities = worker_priorities or {}
    strategy_core_symbols = {
        str(item or "").strip().upper() for item in (strategy_core_symbols or set())
    }
    candidates: list[tuple[int, int, float, float, str, dict[str, Any], str, list[str]]] = []
    for target in targets:
        symbol = str(target.get("option_symbol") or "").strip().upper()
        strike = float(target.get("strike") or 0.0)
        if not symbol or (strike not in near_money and symbol not in worker_priorities):
            continue
        snap = qmap.get(symbol)
        if not isinstance(snap, dict):
            snap = {
                "option_symbol": symbol,
                "quote_source": "missing",
                "provider_timestamp_missing": True,
                "raw_json": {"collector_provider_timestamp": {"status": "missing"}},
            }
            qmap[symbol] = snap
        bid = _positive(snap.get("bid"))
        ask = _positive(snap.get("ask"))
        bid_size = _num(snap.get("bid_size"))
        ask_size = _num(snap.get("ask_size"))
        deficits: list[str] = []
        if str(snap.get("quote_source") or "") == "missing" or (bid is None and ask is None and _positive(snap.get("last")) is None):
            deficits.append("no_option_quote")
        if bid is None or ask is None:
            deficits.append("missing_two_sided_quote")
        elif ask < bid:
            deficits.append("crossed_market")
        elif (ask - bid) / ((ask + bid) / 2.0) > 0.20:
            deficits.append("wide_spread")
        selected = symbol in worker_priorities or symbol in strategy_core_symbols
        min_bid_size = max(1.0, selected_min_bid_size) if selected else 1.0
        min_ask_size = max(1.0, selected_min_ask_size) if selected else 1.0
        if bid_size is None or ask_size is None or bid_size < min_bid_size or ask_size < min_ask_size:
            deficits.append("missing_quote_size")
        if bool(snap.get("provider_timestamp_timezone_unknown")):
            deficits.append("provider_timestamp_timezone_unknown")
        elif bool(snap.get("provider_timestamp_missing")) or snap.get("provider_quote_ts_utc") in (None, ""):
            deficits.append("provider_timestamp_missing")
        else:
            age = _provider_quote_age_seconds(at_utc, snap.get("provider_quote_ts_utc"))
            if age is None:
                deficits.append("provider_timestamp_timezone_unknown")
            elif age < -PROVIDER_FUTURE_TOLERANCE_SECONDS:
                deficits.append("provider_quote_time_in_future")
            elif age > (selected_max_age_seconds if selected and selected_max_age_seconds else max_age_seconds):
                deficits.append("provider_quote_age_exceeded")
        # Selected/held/recently traded contracts receive a direct depth
        # observation every poll even when the normal option quote happens to
        # look complete. This makes the age and bid/ask size minimums a real
        # coverage guarantee instead of a best-effort retry.
        if not deficits and selected:
            deficits.append("selected_refresh_due")
        if not deficits:
            continue
        primary = min(deficits, key=lambda value: (severity.get(value, 99), value))
        role = worker_priorities.get(symbol)
        if symbol in strategy_core_symbols and role is None:
            role = "strategy_core"
        role_rank = {
            "position": 0,
            "strategy_core_priority": 1,
            "strategy_core": 2,
            "candidate": 3,
            "traded": 4,
        }.get(role, 5)
        candidates.append((role_rank, severity.get(primary, 99), abs(strike - spot), strike, symbol, snap, primary, deficits))
    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))
    return [
        (symbol, snap, primary, deficits)
        for _role, _severity, _distance, _strike, symbol, snap, primary, deficits in candidates
    ]


def _apply_depth_snapshot(
    snap: dict[str, Any],
    depth: dict[str, Any],
    *,
    replace_existing: bool,
    priority_reason: str | None = None,
    depth_reason: str | None = None,
) -> tuple[bool, bool]:
    """Merge depth and return (any_component_updated, complete_depth_response).

    Only a complete same-response depth quote can become executable freshness
    evidence. Partial depth can still fill an otherwise missing field for
    diagnostics, but never creates a blended bid/ask/size observation.
    """
    original_provider_ts = snap.get("provider_quote_ts_utc")
    complete_depth = bool(
        _positive(depth.get("bid")) is not None
        and _positive(depth.get("ask")) is not None
        and _positive(depth.get("ask")) >= _positive(depth.get("bid"))
        and (_num(depth.get("bid_size")) or 0.0) >= 1.0
        and (_num(depth.get("ask_size")) or 0.0) >= 1.0
    )
    updated_components: list[str] = []
    if complete_depth:
        # Keep all four fields from a single direct depth response.  This is
        # intentionally an overwrite even for fallback: retaining one old
        # provider side would make a mixed quote look fresh.
        for field in ("bid", "ask", "bid_size", "ask_size"):
            snap[field] = depth[field]
            updated_components.append(field)
        snap["_bid_source"] = "priority_depth_bid" if priority_reason else "direct_depth_bid"
        snap["_ask_source"] = "priority_depth_ask" if priority_reason else "direct_depth_ask"
    else:
        # Partial depth has no executable timestamp. Preserve existing valid
        # provider values and only fill absent components for diagnostics.
        for field in ("bid", "ask", "bid_size", "ask_size"):
            value = depth.get(field)
            if value is None or snap.get(field) is not None:
                continue
            snap[field] = value
            updated_components.append(field)
            if field == "bid":
                snap["_bid_source"] = "priority_depth_bid" if priority_reason else "depth_bid"
            elif field == "ask":
                snap["_ask_source"] = "priority_depth_ask" if priority_reason else "depth_ask"
    updated = bool(updated_components)
    if (updated or depth_reason or priority_reason) and isinstance(depth.get("_request_evidence"), dict):
        snap["_request_evidence"] = depth["_request_evidence"]
    refresh_reason = priority_reason or depth_reason
    if refresh_reason:
        observed_at = str(depth.get("_observed_at_utc") or "") or None
        raw_json = snap.get("raw_json") if isinstance(snap.get("raw_json"), dict) else {}
        raw_json = dict(raw_json)
        outcome = COMPLETE_DEPTH_REFRESH_OUTCOME if complete_depth else "partial_refresh"
        raw_json["collector_depth_refresh"] = {
            "reason": refresh_reason,
            "outcome": outcome,
            "observed_at_utc": observed_at,
            "prior_provider_quote_ts_utc": original_provider_ts,
            "provider_timestamp_policy": "preserved_for_original_option_quote",
            "complete_same_response": complete_depth,
            "updated_components": updated_components,
        }
        snap["raw_json"] = raw_json
        snap["depth_refresh_reason"] = refresh_reason
        snap["depth_refresh_outcome"] = outcome
        if priority_reason:
            snap["priority_depth_refresh_reason"] = priority_reason
            snap["priority_depth_refresh_outcome"] = outcome
        if complete_depth:
            snap["quote_observed_at_utc"] = observed_at
            snap["quote_observation_source"] = (
                PRIORITY_DEPTH_OBSERVATION_SOURCE if priority_reason else DIRECT_DEPTH_OBSERVATION_SOURCE
            )
            snap["quote_source"] = "priority_depth_refresh" if priority_reason else "direct_depth_refresh"
        else:
            snap["quote_source"] = "priority_depth_refresh_partial" if priority_reason else "depth_fallback_partial"
    return updated, complete_depth


def _underlying_last(quote_ctx: Any, underlying: str, *, request_guard: _RequestGuard | None = None) -> float:
    rows = (
        request_guard.call(
            f"quote:{underlying}",
            lambda: broker_service.get_quotes(quote_ctx, [underlying]),
            request_kind="quote",
            batch_size=1,
        )
        if request_guard
        else broker_service.get_quotes(quote_ctx, [underlying])
    )
    if not rows:
        raise RuntimeError(f"underlying_quote_empty:{underlying}")
    last = _positive(_get_any(rows[0], "last_done", "last", "price", "close"))
    if last is None:
        raise RuntimeError(f"underlying_quote_last_unavailable:{underlying}")
    return float(last)


def _underlying_push_status() -> dict[str, Any]:
    with _UNDERLYING_PUSH_LOCK:
        status = dict(_UNDERLYING_PUSH_STATE)
    try:
        now = datetime.now(_UTC)
        status["daily_health"] = underlying_capture_daily_health(
            now.astimezone(_ET).date().isoformat(),
            root=Path(ROOT),
            now=now,
        )
    except Exception as exc:
        status["daily_health"] = {
            "status": "health_unavailable",
            "reason": f"{type(exc).__name__}: {exc}",
        }
    return status


def _underlying_candlestick_payload(symbol: str, candle: Any, *, received_at: datetime) -> dict[str, Any] | None:
    """Normalize one broker candlestick push into the frozen research capture schema."""
    stamp = _timestamp_utc_iso(_get_any(candle, "timestamp", "date", "time"))
    if not stamp:
        return None
    values = {
        "date": stamp,
        "open": _num(_get_any(candle, "open")),
        "high": _num(_get_any(candle, "high")),
        "low": _num(_get_any(candle, "low")),
        "close": _num(_get_any(candle, "close")),
        "volume": _num(_get_any(candle, "volume", "vol")),
    }
    if any(values[key] is None for key in ("open", "high", "low", "close", "volume")):
        return None
    return {
        "symbol": _normalize_underlying(symbol),
        "kline": "1m",
        "item_date_timezone": "UTC",
        "source": "longbridge_candlestick_push",
        "items": [{key: value for key, value in values.items()}],
        "_received_at": received_at,
    }


def _record_underlying_push_payload(payload: dict[str, Any]) -> None:
    received_at = payload.pop("_received_at", None) or datetime.now(_UTC)
    try:
        result = capture_underlying_payload(payload, root=Path(ROOT), now=received_at)
        added = int(result.get("added_bars") or 0)
        with _UNDERLYING_PUSH_LOCK:
            _UNDERLYING_PUSH_STATE["added_bars"] = int(_UNDERLYING_PUSH_STATE.get("added_bars") or 0) + added
            _UNDERLYING_PUSH_STATE["last_event_at"] = received_at.isoformat()
            _UNDERLYING_PUSH_STATE["last_error"] = None
    except Exception as exc:
        with _UNDERLYING_PUSH_LOCK:
            _UNDERLYING_PUSH_STATE["last_error"] = f"{type(exc).__name__}: {exc}"


def _ensure_underlying_minute_push(quote_ctx: Any, raw: dict[str, Any]) -> dict[str, Any]:
    """Subscribe QQQ 1m candlesticks on the existing quote context when supported.

    This is deliberately best-effort: providers without a candlestick push API
    continue using the option collector unchanged. No second broker context or
    per-minute history request is created here.
    """
    symbol = "QQQ.US"
    global _UNDERLYING_PUSH_CONTEXT_ID, _UNDERLYING_PUSH_CALLBACK
    set_callback = getattr(quote_ctx, "set_on_candlestick", None)
    subscribe = getattr(quote_ctx, "subscribe_candlesticks", None)
    if not callable(set_callback) or not callable(subscribe):
        with _UNDERLYING_PUSH_LOCK:
            _UNDERLYING_PUSH_CONTEXT_ID = None
            _UNDERLYING_PUSH_CALLBACK = None
            _UNDERLYING_PUSH_STATE.update(enabled=False, registered=False, last_error="provider_candlestick_push_unsupported")
        return _underlying_push_status()
    context_id = id(quote_ctx)
    with _UNDERLYING_PUSH_LOCK:
        if _UNDERLYING_PUSH_CONTEXT_ID == context_id and bool(_UNDERLYING_PUSH_STATE.get("registered")):
            return _underlying_push_status()

        def _on_candlestick(event_symbol: str, event: Any) -> None:
            candle = _get_any(event, "candlestick") or event
            explicitly_confirmed = _get_any(event, "is_confirmed")
            if explicitly_confirmed is False:
                return
            received_at = datetime.now(_UTC)
            payload = _underlying_candlestick_payload(event_symbol or symbol, candle, received_at=received_at)
            if payload is None:
                return
            with _UNDERLYING_PUSH_LOCK:
                _UNDERLYING_PUSH_STATE["confirmed_events"] = int(_UNDERLYING_PUSH_STATE.get("confirmed_events") or 0) + 1
            _record_underlying_push_payload(payload)

        try:
            from longbridge.openapi import Period, TradeSessions

            set_callback(_on_candlestick)
            try:
                # Longbridge's current SDK requires the trading-session scope.
                # Older adapters accepted the historical two-argument form.
                initial = subscribe(symbol, Period.Min_1, TradeSessions.Intraday)
            except TypeError:
                initial = subscribe(symbol, Period.Min_1)
            initial_rows = list(initial or [])
            initial_items = []
            received_at = datetime.now(_UTC)
            for candle in initial_rows:
                payload = _underlying_candlestick_payload(symbol, candle, received_at=received_at)
                if payload is not None:
                    initial_items.extend(payload["items"])
            _UNDERLYING_PUSH_CONTEXT_ID = context_id
            _UNDERLYING_PUSH_CALLBACK = _on_candlestick
            _UNDERLYING_PUSH_STATE.update(
                enabled=True,
                registered=True,
                symbol=symbol,
                period="1m",
                initial_bars=len(initial_items),
                last_error=None,
            )
            if initial_items:
                _record_underlying_push_payload(
                    {
                        "symbol": symbol,
                        "kline": "1m",
                        "item_date_timezone": "UTC",
                        "source": "longbridge_candlestick_push",
                        "items": initial_items,
                        "_received_at": received_at,
                    }
                )
        except Exception as exc:
            _UNDERLYING_PUSH_CONTEXT_ID = None
            _UNDERLYING_PUSH_CALLBACK = None
            _UNDERLYING_PUSH_STATE.update(enabled=False, registered=False, last_error=f"{type(exc).__name__}: {exc}")
        return _underlying_push_status()


def _today_expiry(expiries: list[Any], today_et: date) -> date | None:
    parsed = _parse_expiries(expiries)
    for item in parsed:
        if item == today_et:
            return item
    return None


def _parse_expiries(expiries: list[Any]) -> list[date]:
    parsed: list[date] = []
    for item in expiries or []:
        if isinstance(item, date):
            parsed.append(item)
            continue
        try:
            parsed.append(date.fromisoformat(str(item)[:10]))
        except Exception:
            continue
    return sorted(set(parsed))


def _int_list(value: Any, *, minimum: int = 0, maximum: int = 365) -> list[int]:
    raw = value if isinstance(value, list) else str(value or "").split(",")
    out: list[int] = []
    for item in raw:
        try:
            number = int(item)
        except (TypeError, ValueError):
            continue
        if minimum <= number <= maximum and number not in out:
            out.append(number)
    return sorted(out)


def select_expiries(
    expiries: list[Any],
    *,
    today_et: date,
    mode: Any = "zero_dte",
    selected_dtes: Any = None,
    expiry_days: Any = 7,
) -> tuple[list[date], str]:
    """Select a bounded, deterministic expiry set for one underlying.

    ``selected_dtes`` is ordinal over the provider's available expiries. This
    keeps 1DTE working across weekends and market holidays: the next available
    expiry after today's contract is still ordinal 1 even when its calendar
    date is several days away.
    """
    available = [item for item in _parse_expiries(expiries) if item >= today_et]
    normalized_mode = str(mode or "zero_dte").strip().lower()
    if normalized_mode not in {"zero_dte", "nearest", "selected_dtes", "all_within_days"}:
        normalized_mode = "zero_dte"
    if normalized_mode == "zero_dte":
        return ([today_et] if today_et in available else []), normalized_mode
    if normalized_mode == "nearest":
        return (available[:1], normalized_mode)
    if normalized_mode == "selected_dtes":
        wanted = set(_int_list(selected_dtes))
        return ([item for index, item in enumerate(available) if index in wanted][:10], normalized_mode)
    try:
        days = max(0, min(90, int(expiry_days or 7)))
    except (TypeError, ValueError):
        days = 7
    return ([item for item in available if (item - today_et).days <= days][:12], normalized_mode)


def _expiry_dte(expiry: date, available_expiries: list[Any] | None, today_et: date) -> int:
    """Return the collector's ordinal DTE for an expiry.

    The collector treats ``selected_dtes`` as an ordinal over the broker's
    available expiries. Keep that same meaning for budget partitioning so a
    weekend or market holiday does not move the 1DTE budget to a different
    contract. Fall back to calendar distance when the expiry is not present in
    the provider response (mostly useful for isolated replay callers).
    """
    parsed = [item for item in _parse_expiries(available_expiries or []) if item >= today_et]
    target = expiry if isinstance(expiry, date) else date.fromisoformat(str(expiry)[:10])
    if target in parsed:
        return max(0, parsed.index(target))
    return max(0, (target - today_et).days)


def _dte_key(value: Any) -> int | None:
    """Normalize ``0``, ``"0"`` and ``"0dte"`` config keys."""
    text = str(value or "").strip().lower()
    if text.endswith("dte"):
        text = text[:-3].strip()
    try:
        parsed = int(text)
    except (TypeError, ValueError):
        return None
    return parsed if 0 <= parsed <= 365 else None


def _dte_mapping_values(value: Any) -> dict[int, float]:
    """Read a numeric DTE mapping from either a nested or direct config."""
    source = value if isinstance(value, dict) else {}
    result: dict[int, float] = {}
    for key, raw_value in source.items():
        dte = _dte_key(key)
        if dte is None:
            continue
        if isinstance(raw_value, dict):
            raw_value = raw_value.get("value", raw_value.get("budget", raw_value.get("ratio")))
        try:
            number = float(raw_value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number) and number >= 0:
            result[dte] = number
    return result


def _strategy_core_settings(raw: dict[str, Any] | None, dte: int) -> dict[str, Any]:
    """Normalize the fixed strategy-core and rotating discovery settings."""
    configured = isinstance(raw, dict) and "strategy_core_manifest" in raw
    source = raw.get("strategy_core_manifest") if isinstance(raw, dict) else None
    if source is False:
        source = {"enabled": False}
    source = source if isinstance(source, dict) else {}
    # Direct/replay callers that pass a legacy partial config keep historical
    # behavior. The production loader always supplies this key from
    # DEFAULT_CONFIG, which enables the core pool by default there.
    enabled = bool(source.get("enabled", configured))
    try:
        minimum = max(1, min(32, int(source.get("min_size", 4))))
    except (TypeError, ValueError):
        minimum = 4
    try:
        maximum = max(minimum, min(32, int(source.get("max_size", 8))))
    except (TypeError, ValueError):
        maximum = max(minimum, 8)
    try:
        default_size = int(source.get("size", 6))
    except (TypeError, ValueError):
        default_size = 6
    by_dte = source.get("by_dte") if isinstance(source.get("by_dte"), dict) else {}
    configured = None
    for key, value in by_dte.items():
        if _dte_key(key) != int(dte):
            continue
        if isinstance(value, dict):
            value = value.get("size", value.get("core_size", value.get("value")))
        try:
            configured = int(value)
        except (TypeError, ValueError):
            configured = None
        break
    size = configured if configured is not None else default_size
    size = max(minimum, min(maximum, size))
    try:
        discovery_size = max(0, min(200, int(source.get("discovery_size", 24))))
    except (TypeError, ValueError):
        discovery_size = 24
    try:
        rotation_step = max(1, min(200, int(source.get("rotation_step", 4))))
    except (TypeError, ValueError):
        rotation_step = 4
    priority_source = source.get("priority_contracts")
    if not isinstance(priority_source, dict):
        priority_source = {}
    raw_priorities = priority_source.get(str(dte), priority_source.get(dte, []))
    if isinstance(raw_priorities, dict):
        raw_priorities = raw_priorities.get("contracts", raw_priorities.get("items", []))
    if isinstance(raw_priorities, (str, bytes)):
        raw_priorities = [raw_priorities]
    priority_contracts: list[dict[str, Any]] = []
    for item in raw_priorities if isinstance(raw_priorities, list) else []:
        if isinstance(item, str):
            text = item.strip().upper()
            right = text[:1] if text[:1] in {"C", "P"} else ""
            try:
                strike = float(text[1:] if right else "")
            except (TypeError, ValueError):
                continue
        elif isinstance(item, dict):
            right = {"CALL": "C", "PUT": "P"}.get(str(item.get("right") or "").strip().upper(), str(item.get("right") or "").strip().upper())
            try:
                strike = float(item.get("strike"))
            except (TypeError, ValueError):
                continue
        else:
            continue
        if right not in {"C", "P"} or not math.isfinite(strike) or strike <= 0:
            continue
        contract = {"right": right, "strike": round(strike, 4)}
        if contract not in priority_contracts:
            priority_contracts.append(contract)
    return {
        "enabled": enabled,
        "size": size if enabled else 0,
        "min_size": minimum,
        "max_size": maximum,
        "discovery_size": discovery_size,
        "rotation_step": rotation_step,
        "priority_contracts": priority_contracts,
    }


def _manifest_core_contracts(
    raw: dict[str, Any],
    *,
    session_date: date,
    dte: int,
    expiry: date,
) -> list[dict[str, Any]]:
    """Load the previously frozen core membership, if an owner has one."""
    owner = str(
        raw.get("owner_id")
        or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID")
        or os.getenv("X_MT_LOCAL_OWNER")
        or ""
    ).strip().lower()
    if not owner:
        return []
    try:
        manifest = read_dte_contract_manifest(
            owner_id=owner,
            session_date=session_date.isoformat(),
            dte=int(dte),
            expiry=expiry.isoformat(),
            db_path=str(raw.get("db_path") or DEFAULT_DB_PATH),
        )
    except (OSError, ValueError, RuntimeError):
        return []
    if not isinstance(manifest, dict):
        return []
    output: list[dict[str, Any]] = []
    for contract in manifest.get("contracts") or []:
        if not isinstance(contract, dict):
            continue
        scope = str(contract.get("manifest_scope") or "").strip().lower()
        reason = str(contract.get("reason") or "").strip().lower()
        if bool(contract.get("is_core")) or scope in {"core", "strategy_core"} or reason in {"core", "strategy_core", "strategy_core_manifest"}:
            output.append(contract)
    return output


def _select_strategy_core_targets(
    raw: dict[str, Any],
    targets: list[dict[str, Any]],
    *,
    worker_priorities: dict[str, str],
    spot: float,
    session_date: date,
    expiry: date,
    dte: int,
    now_et: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Return fixed core targets and a rotating discovery pool.

    Existing core symbols are retained while they remain in the chain. New
    sessions choose the nearest contracts deterministically, preferring live
    worker evidence. Discovery rows rotate by wall-clock slot and never enter
    the core membership.
    """
    settings = _strategy_core_settings(raw, dte)
    by_symbol = {
        str(item.get("option_symbol") or "").strip().upper(): item
        for item in targets
        if str(item.get("option_symbol") or "").strip()
    }
    if not settings["enabled"] or not by_symbol:
        return [], [], {**settings, "rotation_offset": 0, "existing_core_count": 0}
    existing = _manifest_core_contracts(
        raw,
        session_date=session_date,
        dte=dte,
        expiry=expiry,
    )
    existing_symbols = [
        str(item.get("option_symbol") or item.get("symbol") or "").strip().upper()
        for item in existing
        if str(item.get("option_symbol") or item.get("symbol") or "").strip().upper() in by_symbol
    ]
    priority_symbols: list[str] = []
    for priority in settings.get("priority_contracts") or []:
        right = str(priority.get("right") or "").strip().upper()
        try:
            strike = round(float(priority.get("strike")), 4)
        except (TypeError, ValueError):
            continue
        matches = [
            symbol
            for symbol, item in by_symbol.items()
            if str(item.get("right") or "").strip().upper() == right
            and round(float(item.get("strike") or 0.0), 4) == strike
        ]
        if matches and matches[0] not in priority_symbols:
            priority_symbols.append(matches[0])
    # Keep the old order for a frozen manifest. The fill candidates are
    # deterministic so the first cycle is reproducible across processes.
    role_rank = {"position": 0, "candidate": 1, "traded": 2, "strategy_core": 0}
    ordered = sorted(
        by_symbol.values(),
        key=lambda item: (
            role_rank.get(worker_priorities.get(str(item.get("option_symbol") or "").strip().upper()), 3),
            abs(float(item.get("strike") or 0.0) - float(spot)),
            str(item.get("right") or ""),
            str(item.get("option_symbol") or ""),
        ),
    )
    core_symbols: list[str] = []
    # A frozen manifest wins forever for the session. Priority contracts only
    # influence a new session or fill slots that a stale chain can no longer
    # provide; they must never silently replace an existing core member.
    for symbol in existing_symbols + priority_symbols + [str(item.get("option_symbol") or "").strip().upper() for item in ordered]:
        if symbol and symbol not in core_symbols:
            core_symbols.append(symbol)
        if len(core_symbols) >= settings["size"]:
            break
    core_targets = [by_symbol[symbol] for symbol in core_symbols if symbol in by_symbol]
    core_set = set(core_symbols)
    discovery_candidates = [item for item in ordered if str(item.get("option_symbol") or "").strip().upper() not in core_set]
    discovery_size = min(settings["discovery_size"], len(discovery_candidates))
    if discovery_candidates and discovery_size:
        slot = max(0, int(now_et.timestamp() // 60))
        offset = (slot * settings["rotation_step"]) % len(discovery_candidates)
        rotated = discovery_candidates[offset:] + discovery_candidates[:offset]
        discovery_targets = rotated[:discovery_size]
    else:
        offset = 0
        discovery_targets = []
    return core_targets, discovery_targets, {
        **settings,
        "rotation_offset": offset,
        "existing_core_count": len(existing_symbols),
        "priority_symbols": priority_symbols,
    }


def _allocate_dte_budgets(total: int, dtes: list[int], config: Any) -> dict[int, int]:
    """Allocate a bounded cycle budget without allowing DTE cross-consumption."""
    total = max(0, int(total or 0))
    dtes = sorted(set(max(0, int(item)) for item in dtes))
    if not dtes or total <= 0:
        return {dte: 0 for dte in dtes}
    cfg = config if isinstance(config, dict) else {}
    direct = {
        key: value
        for key, value in cfg.items()
        if _dte_key(key) is not None
    }
    explicit = _dte_mapping_values(cfg.get("budgets") or cfg.get("budget") or direct)
    explicit_mode = bool(explicit)
    ratios = _dte_mapping_values(cfg.get("ratios"))
    if explicit:
        values = {dte: explicit.get(dte, 0.0) for dte in dtes}
    elif ratios:
        ratio_total = sum(ratios.get(dte, 0.0) for dte in dtes)
        if ratio_total <= 0:
            values = {dte: total / len(dtes) for dte in dtes}
        else:
            values = {dte: total * ratios.get(dte, 0.0) / ratio_total for dte in dtes}
    else:
        values = {dte: total / len(dtes) for dte in dtes}
    # Explicit budgets are still bounded by the existing cycle cap. This keeps
    # the old request safety limit meaningful while preserving each DTE's
    # allocated share once the cycle starts.
    value_total = sum(max(0.0, values.get(dte, 0.0)) for dte in dtes)
    scaled_to_cycle_cap = False
    if value_total > total:
        scale = total / value_total
        values = {dte: values[dte] * scale for dte in dtes}
        scaled_to_cycle_cap = True
    floors = {dte: max(0, int(math.floor(values.get(dte, 0.0)))) for dte in dtes}
    remainder = max(0, total - sum(floors.values())) if (not explicit_mode or scaled_to_cycle_cap) else 0
    # Largest fractional shares receive the deterministic remainder. Ties are
    # resolved by DTE so the output is stable across cycles and processes.
    order = sorted(dtes, key=lambda dte: (-(values.get(dte, 0.0) - floors[dte]), dte))
    for dte in order[:remainder]:
        floors[dte] += 1
    return floors


def _build_dte_depth_budget(
    raw: dict[str, Any],
    *,
    selected_expiries: list[date],
    available_expiries: list[Any] | None,
    today_et: date,
) -> dict[str, Any]:
    """Create per-DTE budget state for one underlying collection cycle."""
    total = max(
        0,
        int(
            raw.get("depth_fallback_cycle_max_symbols_per_poll")
            or raw.get("depth_fallback_max_symbols_per_poll")
            or 0
        ),
    )
    expiry_dtes = {
        target.isoformat(): _expiry_dte(target, available_expiries, today_et)
        for target in selected_expiries
    }
    config = raw.get("dte_budget")
    enabled = bool(config is True or (isinstance(config, dict) and config.get("enabled", True)))
    selected_dtes = sorted(set(expiry_dtes.values()))
    allocations = _allocate_dte_budgets(total, selected_dtes, config if isinstance(config, dict) else {}) if enabled else {}
    core_required = {
        dte: int(_strategy_core_settings(raw, dte).get("size") or 0)
        for dte in selected_dtes
    }
    core_budget_rebalanced = False
    if enabled and allocations and total >= sum(core_required.values()):
        # Pull excess from a DTE with spare capacity when an explicit budget
        # would leave another DTE unable to refresh its fixed core.
        for dte in selected_dtes:
            deficit = max(0, core_required.get(dte, 0) - int(allocations.get(dte, 0)))
            while deficit:
                donors = sorted(
                    (
                        (int(allocations.get(other, 0)) - core_required.get(other, 0), other)
                        for other in selected_dtes
                        if other != dte and int(allocations.get(other, 0)) > core_required.get(other, 0)
                    ),
                    reverse=True,
                )
                if not donors or donors[0][0] <= 0:
                    break
                donor = donors[0][1]
                allocations[donor] -= 1
                allocations[dte] = int(allocations.get(dte, 0)) + 1
                deficit -= 1
                core_budget_rebalanced = True
    by_dte = {
        str(dte): {
            "dte": dte,
            "initial": int(allocations.get(dte, 0)),
            "remaining": int(allocations.get(dte, 0)),
            "attempted": 0,
            "strategy_core_required": core_required.get(dte, 0),
            "strategy_core_budget_shortfall": max(0, core_required.get(dte, 0) - int(allocations.get(dte, 0))),
        }
        for dte in selected_dtes
    }
    return {
        "remaining": total,
        "initial": total,
        "remaining_expiries": len(selected_expiries),
        "dte_budget_enabled": enabled,
        "strategy_core_budget_rebalanced": core_budget_rebalanced,
        "strategy_core_required": core_required,
        "expiry_dtes": expiry_dtes,
        "by_dte": by_dte,
    }


def _chain_rows(quote_ctx: Any, underlying: str, expiry: date, *, standard_only: bool, request_guard: _RequestGuard | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    chain = (
        request_guard.call(
            f"chain:{underlying}:{expiry.isoformat()}",
            lambda: broker_service.get_option_chain_by_date(quote_ctx, underlying, expiry),
            request_kind="chain",
            request_priority="background",
        )
        if request_guard
        else broker_service.get_option_chain_by_date(quote_ctx, underlying, expiry)
    )
    for item in chain:
        strike = _num(_get_any(item, "price", "strike", "strike_price"))
        if strike is None:
            continue
        standard = bool(_get_any(item, "standard", "is_standard") or False)
        if standard_only and not standard:
            continue
        call_symbol = str(_get_any(item, "call_symbol", "callSymbol") or "").strip().upper()
        put_symbol = str(_get_any(item, "put_symbol", "putSymbol") or "").strip().upper()
        if call_symbol and put_symbol and call_symbol == put_symbol:
            put_symbol = ""
        rows.append(
            {
                "expiry": expiry.isoformat(),
                "strike": float(strike),
                "call_symbol": call_symbol or None,
                "put_symbol": put_symbol or None,
                "standard": standard,
            }
        )
    rows.sort(key=lambda x: float(x["strike"]))
    return rows


def select_strike_rows(rows: list[dict[str, Any]], spot: float, window: int) -> list[dict[str, Any]]:
    if not rows:
        return []
    win = max(0, int(window))
    idx = min(range(len(rows)), key=lambda i: abs(float(rows[i]["strike"]) - float(spot)))
    lo = max(0, idx - win)
    hi = min(len(rows), idx + win + 1)
    return rows[lo:hi]


def _depth_broad_refresh_due(now_et: datetime, refresh_seconds: Any) -> bool:
    """Return whether the wall-clock slot should refresh the outer chain."""
    try:
        interval_minutes = max(1, int(round(float(refresh_seconds) / 60.0)))
    except (TypeError, ValueError):
        interval_minutes = 5
    minute_of_day = now_et.hour * 60 + now_et.minute
    return minute_of_day % interval_minutes == 0


def _target_contracts(rows: list[dict[str, Any]], raw: dict[str, Any], underlying: str) -> list[dict[str, Any]]:
    include_calls = bool(raw.get("include_calls", True))
    include_puts = bool(raw.get("include_puts", True))
    out: list[dict[str, Any]] = []
    for row in rows:
        base = {
            "underlying": underlying,
            "expiry": str(row.get("expiry") or ""),
            "strike": float(row.get("strike") or 0.0),
        }
        if include_calls and row.get("call_symbol"):
            out.append({**base, "right": "C", "option_symbol": str(row["call_symbol"]).upper()})
        if include_puts and row.get("put_symbol"):
            out.append({**base, "right": "P", "option_symbol": str(row["put_symbol"]).upper()})
    return out


def _quote_map(
    quote_ctx: Any,
    symbols: list[str],
    *,
    request_guard: _RequestGuard | None = None,
    provider_timestamp_timezone: Any = _TIMESTAMP_TIMEZONE_UNSET,
    fallback_enabled: bool = True,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not symbols:
        return out
    rows: list[Any] = []
    primary_label = f"option_quote:{len(symbols)}"
    try:
        rows = (
            request_guard.call(
                primary_label,
                lambda: broker_service.get_option_quotes(quote_ctx, symbols),
                request_kind="option_quote",
                request_priority="normal",
                batch_size=len(symbols),
            )
            if request_guard
            else broker_service.get_option_quotes(quote_ctx, symbols)
        )
    except Exception:
        rows = []
    for idx, row in enumerate(rows or []):
        fallback = symbols[idx] if idx < len(symbols) else ""
        snap = _quote_snapshot_from_obj(row, fallback, naive_timezone=provider_timestamp_timezone)
        if request_guard:
            snap["_request_evidence"] = request_guard.last_success(primary_label)
        sym = str(snap.get("option_symbol") or fallback).strip().upper()
        if sym:
            out[sym] = snap
    missing = [s for s in symbols if s not in out]
    if not fallback_enabled:
        return out
    if missing:
        fallback_label = f"quote_fallback:{len(missing)}"
        try:
            rows2 = (
                request_guard.call(
                    fallback_label,
                    lambda: broker_service.get_quotes(quote_ctx, missing),
                    request_kind="quote_fallback",
                    request_priority="normal",
                    batch_size=len(missing),
                )
                if request_guard
                else broker_service.get_quotes(quote_ctx, missing)
            )
        except Exception:
            rows2 = []
        for idx, row in enumerate(rows2 or []):
            fallback = missing[idx] if idx < len(missing) else ""
            snap = _quote_snapshot_from_obj(row, fallback, naive_timezone=provider_timestamp_timezone)
            if request_guard:
                snap["_request_evidence"] = request_guard.last_success(fallback_label)
            sym = str(snap.get("option_symbol") or fallback).strip().upper()
            if sym:
                snap["quote_source"] = "quote_fallback"
                out[sym] = snap
    return out


def _minute_floor(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def collect_once(
    raw: dict[str, Any],
    *,
    quote_ctx: Any,
    now_et: datetime | None = None,
    chain_cache: dict[str, Any] | None = None,
    expiry: date | None = None,
    available_expiries: list[Any] | None = None,
    request_guard: _RequestGuard | None = None,
    collection_cycle_id: str | None = None,
    depth_budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now_et = now_et or datetime.now(_UTC).astimezone(_ET)
    now_utc = now_et.astimezone(_UTC)
    underlying = _normalize_underlying(raw.get("underlying")) or "QQQ.US"
    guard = request_guard or _RequestGuard(
        raw,
        collection_cycle_id=collection_cycle_id,
        db_path=str(raw.get("db_path") or DEFAULT_DB_PATH),
    )
    spot = _underlying_last(quote_ctx, underlying, request_guard=guard)
    expiries = available_expiries if available_expiries is not None else guard.call(
        f"expiries:{underlying}", lambda: broker_service.get_option_chain_expiry_dates(quote_ctx, underlying)
    )
    target_expiry = expiry or _today_expiry(expiries, now_et.date())
    if target_expiry is None:
        return {
            "status": "idle_no_matching_expiry",
            "underlying": underlying,
            "underlying_price": spot,
            "today_et": now_et.date().isoformat(),
            "expiries": [x.isoformat() if hasattr(x, "isoformat") else str(x) for x in expiries or []],
            "inserted": 0,
            "symbols_collected": 0,
            "request_stats": dict(guard.stats),
        }
    standard_only = bool(raw.get("standard_only", False))
    cache_key = f"{underlying}:{target_expiry.isoformat()}:{int(standard_only)}"
    refresh_seconds = max(30.0, float(raw.get("chain_refresh_seconds") or 300))
    rows: list[dict[str, Any]]
    cache_hit = False
    if (
        isinstance(chain_cache, dict)
        and chain_cache.get("key") == cache_key
        and isinstance(chain_cache.get("rows"), list)
        and (time.time() - float(chain_cache.get("loaded_at") or 0.0)) < refresh_seconds
    ):
        rows = list(chain_cache.get("rows") or [])
        cache_hit = True
    else:
        rows = _chain_rows(
            quote_ctx,
            underlying,
            target_expiry,
            standard_only=standard_only,
            request_guard=guard,
        )
        if isinstance(chain_cache, dict):
            chain_label = f"chain:{underlying}:{target_expiry.isoformat()}"
            chain_version = int(chain_cache.get("snapshot_version") or 0) + 1
            chain_snapshot = record_chain_snapshot(
                collection_cycle_id=guard.collection_cycle_id,
                owner_id=guard.owner_id,
                underlying=underlying,
                expiry=target_expiry.isoformat(),
                rows=rows,
                cache_key=cache_key,
                snapshot_version=chain_version,
                standard_only=standard_only,
                source_request_id=(guard.last_success(chain_label) or {}).get("request_id"),
                db_path=guard.db_path,
            )
            chain_cache.clear()
            chain_cache.update(
                {
                    "key": cache_key,
                    "rows": list(rows),
                    "loaded_at": time.time(),
                    "expiry": target_expiry.isoformat(),
                    "underlying": underlying,
                    "snapshot_version": chain_snapshot.get("snapshot_version") or chain_version,
                    "chain_snapshot_id": chain_snapshot.get("chain_snapshot_id"),
                }
            )
    chain_snapshot_id = str((chain_cache or {}).get("chain_snapshot_id") or "") or None
    chain_snapshot_version = int((chain_cache or {}).get("snapshot_version") or 0) or None
    full_chain = _truthy(raw.get("full_chain", False))
    selected_rows = rows if full_chain else select_strike_rows(rows, spot, max(0, int(raw.get("strike_window") or 15)))
    targets = _target_contracts(selected_rows, raw, underlying)
    expiry_dte = _expiry_dte(target_expiry, available_expiries, now_et.date())
    chain_targets = _target_contracts(rows, raw, underlying)
    worker_priorities: dict[str, str] = {}
    queued_depth_requests: list[dict[str, Any]] = []
    if _truthy(raw.get("fallback_depth", True)) and _truthy(raw.get("fresh_quote_depth_refresh_enabled", True)):
        worker_priorities = _recent_worker_priority_symbols(
            raw, chain_targets, underlying=underlying, expiry=target_expiry, now_et=now_et,
        )
        if guard.owner_id:
            queued_depth_requests = pending_depth_requests(
                db_path=guard.db_path,
                owner_id=guard.owner_id,
                underlying=underlying,
                expiry=target_expiry.isoformat(),
                limit=100,
            )
            chain_symbols = {
                str(target.get("option_symbol") or "").strip().upper()
                for target in chain_targets
            }
            for request in queued_depth_requests:
                symbol = str(request.get("option_symbol") or "").strip().upper()
                if symbol and symbol in chain_symbols:
                    worker_priorities[symbol] = "candidate_request"
    core_targets, discovery_targets, core_meta = _select_strategy_core_targets(
        raw,
        chain_targets,
        worker_priorities=worker_priorities,
        spot=spot,
        session_date=now_et.date(),
        expiry=target_expiry,
        dte=expiry_dte,
        now_et=now_et,
    )
    core_symbols = {
        str(item.get("option_symbol") or "").strip().upper()
        for item in core_targets
        if str(item.get("option_symbol") or "").strip()
    }
    core_priority_symbols = {
        str(symbol or "").strip().upper()
        for symbol in (core_meta.get("priority_symbols") or [])
        if str(symbol or "").strip().upper() in core_symbols
    }
    discovery_symbols = {
        str(item.get("option_symbol") or "").strip().upper()
        for item in discovery_targets
        if str(item.get("option_symbol") or "").strip()
    }
    # The fixed strategy core is a first-class selected lane. Mark it as a
    # worker priority so every poll schedules a direct depth observation even
    # when the batched option quote already looks complete.
    for symbol in core_symbols:
        worker_priorities.setdefault(symbol, "strategy_core")
    for symbol in core_priority_symbols:
        if worker_priorities.get(symbol) not in {"position", "candidate_request"}:
            worker_priorities[symbol] = "strategy_core_priority"
    included = {str(target.get("option_symbol") or "").upper() for target in targets}
    # Discovery rows are persisted for rotating breadth diagnostics. Keep
    # them out of the minute quote request set; the selected window and fixed
    # core already provide the live refresh coverage.
    target_pool = core_targets
    targets.extend(
        target for target in target_pool + chain_targets
        if str(target.get("option_symbol") or "").upper() in (core_symbols | set(worker_priorities))
        and str(target.get("option_symbol") or "").upper() not in included
    )
    for target in targets:
        target.update(
            standardize_contract(
                underlying=underlying,
                expiry=str(target.get("expiry") or target_expiry.isoformat()),
                right=str(target.get("right") or ""),
                strike=target.get("strike"),
                option_symbol=str(target.get("option_symbol") or ""),
            )
        )
    symbols = [str(x["option_symbol"]) for x in targets if str(x.get("option_symbol") or "").strip()]
    provider_quote_timezone = _provider_quote_naive_timezone(raw)
    qmap = _quote_map(
        quote_ctx,
        symbols,
        request_guard=guard,
        provider_timestamp_timezone=provider_quote_timezone,
        fallback_enabled=_truthy(raw.get("option_quote_fallback_enabled", True)),
    )
    risk_free_rate = _num(raw.get("greeks_risk_free_rate"))
    dividend_yield = _num(raw.get("greeks_dividend_yield"))
    if risk_free_rate is None:
        risk_free_rate = 0.04
    if dividend_yield is None:
        dividend_yield = 0.005
    configured_depth_budget = max(
        0,
        int(
            raw.get("depth_fallback_cycle_max_symbols_per_poll")
            or raw.get("depth_fallback_max_symbols_per_poll")
            or 0
        ),
    )
    dte_budget_entry: dict[str, Any] | None = None
    dte_budget_enabled = False
    if isinstance(depth_budget, dict):
        dte_budget_enabled = bool(depth_budget.get("dte_budget_enabled"))
        if dte_budget_enabled:
            dte_budget_entry = (depth_budget.get("by_dte") or {}).get(str(expiry_dte)
            ) if isinstance(depth_budget.get("by_dte"), dict) else None
            # A configured DTE owns its allocation for the whole cycle. An
            # unknown DTE receives no depth calls instead of borrowing from
            # 0DTE or 1DTE.
            depth_left = max(0, int((dte_budget_entry or {}).get("remaining") or 0))
            dte_budget_reserved = max(0, int((dte_budget_entry or {}).get("initial") or 0))
        else:
            remaining_expiries = max(1, int(depth_budget.get("remaining_expiries") or 1))
            remaining_budget = max(0, int(depth_budget.get("remaining") or 0))
            # Preserve the historical fair-share behavior for old configs.
            depth_left = min(remaining_budget, (remaining_budget + remaining_expiries - 1) // remaining_expiries)
            dte_budget_reserved = depth_left
    else:
        depth_left = configured_depth_budget
        dte_budget_reserved = depth_left
    use_depth = _truthy(raw.get("fallback_depth", True)) and depth_left > 0
    depth_mode = str(raw.get("depth_fallback_mode") or DEFAULT_CONFIG["depth_fallback_mode"]).strip().lower()
    if depth_mode not in {"legacy", "tiered"}:
        depth_mode = str(DEFAULT_CONFIG["depth_fallback_mode"])
    try:
        depth_broad_refresh_seconds = max(
            60.0,
            min(3600.0, float(raw.get("depth_fallback_broad_refresh_seconds") or DEFAULT_CONFIG["depth_fallback_broad_refresh_seconds"])),
        )
    except (TypeError, ValueError):
        depth_broad_refresh_seconds = float(DEFAULT_CONFIG["depth_fallback_broad_refresh_seconds"])
    try:
        depth_hot_strike_window = max(
            0,
            min(20, int(raw.get("depth_fallback_hot_strike_window", DEFAULT_CONFIG["depth_fallback_hot_strike_window"]))),
        )
    except (TypeError, ValueError):
        depth_hot_strike_window = int(DEFAULT_CONFIG["depth_fallback_hot_strike_window"])
    try:
        depth_hot_max_symbols = max(
            0,
            min(100, int(raw.get("depth_fallback_hot_max_symbols_per_poll", DEFAULT_CONFIG["depth_fallback_hot_max_symbols_per_poll"]))),
        )
    except (TypeError, ValueError):
        depth_hot_max_symbols = int(DEFAULT_CONFIG["depth_fallback_hot_max_symbols_per_poll"])
    try:
        depth_selected_min_symbols = max(
            0,
            min(100, int(raw.get("depth_fallback_selected_min_symbols_per_poll", DEFAULT_CONFIG["depth_fallback_selected_min_symbols_per_poll"]))),
        )
    except (TypeError, ValueError):
        depth_selected_min_symbols = int(DEFAULT_CONFIG["depth_fallback_selected_min_symbols_per_poll"])
    depth_broad_refresh_due = depth_mode == "legacy" or _depth_broad_refresh_due(now_et, depth_broad_refresh_seconds)
    hot_targets = _target_contracts(
        select_strike_rows(rows, spot, depth_hot_strike_window),
        raw,
        underlying,
    )
    hot_symbols = {
        str(item.get("option_symbol") or "").strip().upper()
        for item in hot_targets
        if str(item.get("option_symbol") or "").strip()
    }
    # A configured strategy core is a hard live-data requirement. It keeps
    # receiving direct depth even when the optional broad freshness pass is
    # disabled; legacy callers without a core config retain their setting.
    freshness_refresh_enabled = use_depth and (
        _truthy(raw.get("fresh_quote_depth_refresh_enabled", True)) or bool(core_symbols)
    )
    selected_priority_pool = (set(worker_priorities) | core_symbols | hot_symbols) & set(symbols)
    manifest_symbols = core_symbols | discovery_symbols | set(worker_priorities)
    if not manifest_symbols:
        manifest_symbols = hot_symbols or {
        str(item.get("option_symbol") or "").strip().upper()
        for item in targets
        if str(item.get("option_symbol") or "").strip()
        }
    manifest_targets = list(targets)
    manifest_target_symbols = {
        str(item.get("option_symbol") or "").strip().upper() for item in manifest_targets
    }
    for item in discovery_targets:
        symbol = str(item.get("option_symbol") or "").strip().upper()
        if symbol and symbol not in manifest_target_symbols:
            manifest_targets.append(item)
            manifest_target_symbols.add(symbol)
    manifest = _persist_dte_contract_manifest(
        raw,
        session_date=now_et.date(),
        expiry=target_expiry,
        dte=expiry_dte,
        targets=[
            item
            for item in manifest_targets
            if str(item.get("option_symbol") or "").strip().upper() in manifest_symbols
        ],
        worker_priorities=worker_priorities,
        core_symbols=core_symbols,
        discovery_symbols=discovery_symbols,
    )
    try:
        selected_quote_max_age = max(
            1.0,
            min(90.0, float(raw.get("selected_quote_max_age_seconds") or 60.0)),
        )
    except (TypeError, ValueError):
        selected_quote_max_age = 60.0
    try:
        selected_quote_min_bid_size = max(1.0, float(raw.get("selected_quote_min_bid_size") or 1.0))
    except (TypeError, ValueError):
        selected_quote_min_bid_size = 1.0
    try:
        selected_quote_min_ask_size = max(1.0, float(raw.get("selected_quote_min_ask_size") or 1.0))
    except (TypeError, ValueError):
        selected_quote_min_ask_size = 1.0
    depth_schedule = {
        "mode": depth_mode,
        "stage": "broad" if depth_broad_refresh_due else "hot",
        "broad_refresh_due": bool(depth_broad_refresh_due),
        "broad_refresh_seconds": depth_broad_refresh_seconds,
        "hot_strike_window": depth_hot_strike_window,
        "hot_max_symbols_per_poll": depth_hot_max_symbols,
        "selected_min_symbols_per_poll": depth_selected_min_symbols,
        "selected_quote_max_age_seconds": selected_quote_max_age,
        "selected_quote_min_bid_size": selected_quote_min_bid_size,
        "selected_quote_min_ask_size": selected_quote_min_ask_size,
        "selected_priority_demand": len(worker_priorities),
        "selected_priority_pool_symbols": len(selected_priority_pool),
        "budget_scope": "collection_cycle" if isinstance(depth_budget, dict) else "expiry",
        "dte": expiry_dte,
        "dte_budget_enabled": dte_budget_enabled,
        "dte_budget_initial": dte_budget_reserved,
        "dte_budget_reserved": dte_budget_reserved,
        "strategy_core_enabled": bool(core_meta.get("enabled")),
        "strategy_core_size": int(core_meta.get("size") or 0),
        "strategy_core_symbols": sorted(core_symbols),
        "strategy_core_priority_symbols": sorted(core_priority_symbols),
        "strategy_core_priority_attempted": 0,
        "strategy_core_priority_complete": 0,
        "strategy_core_contract_count": len(core_symbols),
        "strategy_core_budget_required": len(core_symbols),
        "strategy_core_budget_shortfall": max(0, len(core_symbols) - depth_left),
        "strategy_core_attempted": 0,
        "strategy_core_complete": 0,
        "strategy_core_deferred": 0,
        "strategy_core_existing_count": int(core_meta.get("existing_core_count") or 0),
        "strategy_core_rotation_offset": int(core_meta.get("rotation_offset") or 0),
        "strategy_core_partial_retry_enabled": _truthy(raw.get("strategy_core_partial_retry_enabled", True)),
        "strategy_core_partial_retry_count": max(0, min(2, int(raw.get("strategy_core_partial_retry_count") or 1))),
        "strategy_core_partial_retry_attempted": 0,
        "strategy_core_partial_retry_recovered": 0,
        "strategy_core_partial_retry_partial": 0,
        "strategy_core_partial_retry_failed": 0,
        "strategy_core_gap_retry_attempted": 0,
        "strategy_core_gap_retry_recovered": 0,
        "strategy_core_gap_retry_failed": 0,
        "strategy_core_gap_retry_enabled": _truthy(raw.get("strategy_core_gap_retry_enabled", True)),
        "strategy_core_gap_retry_count": max(0, min(2, int(raw.get("strategy_core_gap_retry_count") or 1))),
        "discovery_pool_size": int(core_meta.get("discovery_size") or 0),
        "discovery_pool_symbols": sorted(discovery_symbols),
        "discovery_pool_contract_count": len(discovery_symbols),
        "manifest_id": manifest.get("manifest_id") if isinstance(manifest, dict) else None,
        "manifest_contract_count": len(manifest.get("contracts") or []) if isinstance(manifest, dict) else 0,
        "budget_initial": depth_left,
        "budget_reserved": dte_budget_reserved,
        "hot_symbols": len(hot_symbols),
        "deferred_symbols": 0,
        "priority_attempted": 0,
        "fallback_attempted": 0,
        "worker_priority_symbols": len(worker_priorities),
        "worker_priority_attempted": 0,
        "worker_priority_complete": 0,
        "worker_priority_roles": {
            role: sum(value == role for value in worker_priorities.values())
            for role in ("position", "candidate", "traded")
        },
        "candidate_request_count": sum(
            value == "candidate_request" for value in worker_priorities.values()
        ),
        "worker_priority_contracts": dict(worker_priorities),
        "candidate_depth_queue": {
            "pending_loaded": len(queued_depth_requests),
            "matched_symbols": sum(
                1
                for item in queued_depth_requests
                if worker_priorities.get(str(item.get("option_symbol") or "").strip().upper())
                == "candidate_request"
            ),
            "claimed": 0,
            "completed": 0,
            "partial": 0,
            "failed": 0,
        },
        "worker_priority_deferred": 0,
        "selected_reserved_budget": 0,
        "selected_priority_attempted": 0,
        "selected_priority_complete": 0,
        "priority_pool_symbols": 0,
        "priority_pool_with_size": 0,
        "priority_pool_executable": 0,
        "selected_priority_demand": 0,
        "selected_contract_count": 0,
        "selected_quote_age_ok_count": 0,
        "selected_quote_bid_ask_ok_count": 0,
        "selected_quote_size_ok_count": 0,
        "selected_quote_gate_pass_count": 0,
        "selected_quote_gate_coverage_pct": None,
        "selected_quote_gate_missing_symbols": [],
        "selected_quote_gate_status": "unknown",
        "selected_quote_max_age_seconds": None,
        "selected_quote_min_bid_size": None,
        "selected_quote_min_ask_size": None,
    }
    for role in ("strategy_core_priority", "strategy_core", "candidate_request"):
        count = sum(value == role for value in worker_priorities.values())
        if count:
            depth_schedule["worker_priority_roles"][role] = count
    # Keep direct-depth eligibility at or below the daily research gate (90s)
    # so this collector-side recovery cannot relax the review's freshness rule.
    freshness_refresh_max_age_seconds = min(
        90.0,
        max(1.0, _num(raw.get("fresh_quote_depth_refresh_max_age_seconds")) or 60.0),
    )
    try:
        freshness_refresh_strike_window = max(
            0,
            int(raw.get("fresh_quote_depth_refresh_strike_window", DEFAULT_CONFIG["fresh_quote_depth_refresh_strike_window"])),
        )
    except (TypeError, ValueError):
        freshness_refresh_strike_window = int(DEFAULT_CONFIG["fresh_quote_depth_refresh_strike_window"])
    try:
        freshness_refresh_max_symbols = max(
            0,
            int(raw.get("fresh_quote_depth_refresh_max_symbols_per_poll", DEFAULT_CONFIG["fresh_quote_depth_refresh_max_symbols_per_poll"])),
        )
    except (TypeError, ValueError):
        freshness_refresh_max_symbols = int(DEFAULT_CONFIG["fresh_quote_depth_refresh_max_symbols_per_poll"])
    # A configured refresh cap must not truncate the actual selected set. The
    # cycle budget still caps the final number of broker calls.
    freshness_refresh_max_symbols = min(
        100,
        max(freshness_refresh_max_symbols, len(worker_priorities)),
    )
    freshness_refresh = {
        "enabled": freshness_refresh_enabled,
        "max_age_seconds": freshness_refresh_max_age_seconds,
        "strike_window": freshness_refresh_strike_window,
        "max_symbols_per_poll": freshness_refresh_max_symbols,
        "eligible_symbols": 0,
        "attempted": 0,
        "refreshed": 0,
        "two_sided_refreshed": 0,
        "complete_depth_responses": 0,
        "partial_depth_responses": 0,
        "failed": 0,
        "skipped_due_to_budget": 0,
        "attempted_symbols": [],
        "candidate_reason_counts": {},
        "core_retry_attempted": 0,
        "core_retry_recovered": 0,
        "core_retry_partial": 0,
        "core_retry_failed": 0,
    }
    minute = _minute_floor(now_et)
    rows_to_store: list[dict[str, Any]] = []
    depth_errors = 0
    depth_schedule["hot_budget"] = min(depth_left, depth_hot_max_symbols) if not depth_broad_refresh_due else None
    hot_fallback_left = int(depth_schedule["hot_budget"] or 0)
    depth_attempted_symbols: set[str] = set()
    depth_request_by_symbol = {
        str(item.get("option_symbol") or "").strip().upper(): item
        for item in queued_depth_requests
        if str(item.get("option_symbol") or "").strip().upper() in worker_priorities
    }
    claimed_request_ids: set[str] = set()
    depth_request_results: list[dict[str, Any]] = []
    if freshness_refresh_enabled and freshness_refresh_max_symbols > 0:
        depth_schedule["worker_priority_symbols"] = len(worker_priorities)
        candidates = _fresh_quote_depth_candidates(
            targets,
            qmap,
            spot=spot,
            at_utc=now_utc,
            max_age_seconds=freshness_refresh_max_age_seconds,
            selected_max_age_seconds=selected_quote_max_age,
            selected_min_bid_size=selected_quote_min_bid_size,
            selected_min_ask_size=selected_quote_min_ask_size,
            strike_window=freshness_refresh_strike_window,
            worker_priorities=worker_priorities,
            strategy_core_symbols=core_symbols,
        )
        freshness_refresh["eligible_symbols"] = len(candidates)
        for _symbol, _snap, _primary_reason, deficits in candidates:
            for reason in deficits:
                counts = freshness_refresh["candidate_reason_counts"]
                counts[reason] = int(counts.get(reason) or 0) + 1
        selected_candidates = [
            item for item in candidates if item[0] in selected_priority_pool
        ]
        other_candidates = [
            item for item in candidates if item[0] not in selected_priority_pool
        ]
        # Dynamic reservation: the configured floor remains a minimum, while
        # the fixed strategy core is always first in the selected queue.
        selected_reservation = max(
            depth_selected_min_symbols,
            len(worker_priorities),
            len(core_symbols),
        )
        selected_budget = min(
            depth_left,
            selected_reservation,
            freshness_refresh_max_symbols,
            len(selected_candidates),
        )
        depth_schedule["selected_reserved_budget"] = selected_budget
        selected_candidates.sort(
            key=lambda item: (
                0 if worker_priorities.get(item[0]) == "position" else (
                    1 if worker_priorities.get(item[0]) == "strategy_core_priority" else (
                        2 if worker_priorities.get(item[0]) in {"candidate", "candidate_request"} else (
                            3 if worker_priorities.get(item[0]) == "traded" else (
                                4 if item[0] in core_symbols else 5
                            )
                        )
                    )
                ),
                item[2],
            )
        )
        ordered_candidates = selected_candidates + other_candidates
        refresh_budget = min(depth_left, max(freshness_refresh_max_symbols, selected_budget))
        freshness_refresh["skipped_due_to_budget"] = max(0, len(candidates) - refresh_budget)
        depth_schedule["worker_priority_deferred"] = sum(
            symbol in worker_priorities for symbol, *_ in ordered_candidates[refresh_budget:]
        )
        depth_schedule["strategy_core_deferred"] = sum(
            symbol in core_symbols for symbol, *_ in ordered_candidates[refresh_budget:]
        )
        for index, (symbol, snap, priority_reason, _deficits) in enumerate(ordered_candidates[:refresh_budget]):
            depth_left -= 1
            depth_attempted_symbols.add(symbol)
            depth_schedule["priority_attempted"] += 1
            if symbol in core_symbols:
                depth_schedule["strategy_core_attempted"] += 1
            if symbol in core_priority_symbols:
                depth_schedule["strategy_core_priority_attempted"] += 1
            if index < selected_budget:
                depth_schedule["selected_priority_attempted"] += 1
            freshness_refresh["attempted"] += 1
            freshness_refresh["attempted_symbols"].append(symbol)
            if symbol in worker_priorities:
                depth_schedule["worker_priority_attempted"] += 1
            request = depth_request_by_symbol.get(symbol)
            request_id = str(request.get("request_id") or "") if request else ""
            if request_id and request_id not in claimed_request_ids:
                depth_schedule["candidate_depth_queue"]["claimed"] += claim_depth_requests(
                    [request_id],
                    collection_cycle_id=guard.collection_cycle_id,
                    db_path=guard.db_path,
                )
                claimed_request_ids.add(request_id)
            try:
                depth = _depth_bid_ask(
                    quote_ctx,
                    symbol,
                    request_guard=guard,
                    empty_retry_count=max(0, min(3, int(raw.get("depth_empty_retry_count") or 2))),
                    retry_backoff_seconds=max(0.0, float(raw.get("depth_empty_retry_backoff_seconds") or 0.25)),
                )
                updated, two_sided = _apply_depth_snapshot(
                    snap,
                    depth,
                    replace_existing=True,
                    priority_reason=priority_reason,
                    depth_reason=priority_reason,
                )
                # Partial core depth is the exact failure mode that caused
                # scattered P717/P718/P719 minute gaps. Retry the same symbol
                # immediately so a transient one-sided response does not
                # become a full-minute coverage hole.
                core_retry_count = max(
                    0,
                    min(2, int(raw.get("strategy_core_partial_retry_count") or 1)),
                ) if _truthy(raw.get("strategy_core_partial_retry_enabled", True)) else 0
                for retry_index in range(core_retry_count):
                    if two_sided or symbol not in core_symbols:
                        break
                    retry_delay = max(
                        0.0,
                        min(2.0, float(raw.get("strategy_core_partial_retry_backoff_seconds") or 0.1)),
                    )
                    if retry_delay > 0:
                        time.sleep(retry_delay * (retry_index + 1))
                    freshness_refresh["core_retry_attempted"] += 1
                    depth_schedule["strategy_core_partial_retry_attempted"] += 1
                    try:
                        retry_depth = _depth_bid_ask(
                            quote_ctx,
                            symbol,
                            request_guard=guard,
                            empty_retry_count=max(0, min(3, int(raw.get("depth_empty_retry_count") or 2))),
                            retry_backoff_seconds=max(0.0, float(raw.get("depth_empty_retry_backoff_seconds") or 0.25)),
                        )
                        retry_updated, retry_two_sided = _apply_depth_snapshot(
                            snap,
                            retry_depth,
                            replace_existing=True,
                            priority_reason=priority_reason,
                            depth_reason=priority_reason,
                        )
                        updated = bool(updated or retry_updated)
                        two_sided = bool(retry_two_sided)
                        if two_sided:
                            freshness_refresh["core_retry_recovered"] += 1
                            depth_schedule["strategy_core_partial_retry_recovered"] += 1
                        else:
                            freshness_refresh["core_retry_partial"] += 1
                            depth_schedule["strategy_core_partial_retry_partial"] += 1
                    except Exception:
                        freshness_refresh["core_retry_failed"] += 1
                        depth_schedule["strategy_core_partial_retry_failed"] += 1
                if updated:
                    freshness_refresh["refreshed"] += 1
                if two_sided:
                    freshness_refresh["two_sided_refreshed"] += 1
                    freshness_refresh["complete_depth_responses"] += 1
                    if index < selected_budget:
                        depth_schedule["selected_priority_complete"] += 1
                    if symbol in worker_priorities:
                        depth_schedule["worker_priority_complete"] += 1
                    if symbol in core_symbols:
                        depth_schedule["strategy_core_complete"] += 1
                    if symbol in core_priority_symbols:
                        depth_schedule["strategy_core_priority_complete"] += 1
                    request = depth_request_by_symbol.get(symbol)
                    if request:
                        depth_request_results.append({"request_id": request.get("request_id"), "status": "complete"})
                        depth_schedule["candidate_depth_queue"]["completed"] += 1
                else:
                    freshness_refresh["partial_depth_responses"] += 1
                    request = depth_request_by_symbol.get(symbol)
                    if request:
                        depth_request_results.append({"request_id": request.get("request_id"), "status": "partial", "error": "partial_depth"})
                        depth_schedule["candidate_depth_queue"]["partial"] += 1
            except Exception:
                recovered = False
                gap_retry_count = max(
                    0,
                    min(2, int(raw.get("strategy_core_gap_retry_count") or 1)),
                ) if symbol in core_symbols and _truthy(raw.get("strategy_core_gap_retry_enabled", True)) else 0
                for retry_index in range(gap_retry_count):
                    retry_delay = max(
                        0.0,
                        min(2.0, float(raw.get("strategy_core_gap_retry_backoff_seconds") or 0.1)),
                    )
                    if retry_delay > 0:
                        time.sleep(retry_delay * (retry_index + 1))
                    depth_schedule["strategy_core_gap_retry_attempted"] += 1
                    try:
                        retry_depth = _depth_bid_ask(
                            quote_ctx,
                            symbol,
                            request_guard=guard,
                            empty_retry_count=max(0, min(3, int(raw.get("depth_empty_retry_count") or 2))),
                            retry_backoff_seconds=max(0.0, float(raw.get("depth_empty_retry_backoff_seconds") or 0.25)),
                        )
                        retry_updated, retry_two_sided = _apply_depth_snapshot(
                            snap,
                            retry_depth,
                            replace_existing=True,
                            priority_reason=priority_reason,
                            depth_reason=priority_reason,
                        )
                        if retry_updated:
                            freshness_refresh["refreshed"] += 1
                        if retry_two_sided:
                            recovered = True
                            freshness_refresh["two_sided_refreshed"] += 1
                            freshness_refresh["complete_depth_responses"] += 1
                            depth_schedule["strategy_core_gap_retry_recovered"] += 1
                            if symbol in core_priority_symbols:
                                depth_schedule["strategy_core_priority_complete"] += 1
                            depth_schedule["strategy_core_complete"] += 1
                            request = depth_request_by_symbol.get(symbol)
                            if request:
                                depth_request_results.append({"request_id": request.get("request_id"), "status": "complete"})
                                depth_schedule["candidate_depth_queue"]["completed"] += 1
                            break
                    except Exception:
                        continue
                if not recovered:
                    depth_schedule["strategy_core_gap_retry_failed"] += 1 if gap_retry_count else 0
                    depth_errors += 1
                    freshness_refresh["failed"] += 1
                    request = depth_request_by_symbol.get(symbol)
                    if request:
                        depth_request_results.append({"request_id": request.get("request_id"), "status": "failed", "error": "depth_request_failed"})
                        depth_schedule["candidate_depth_queue"]["failed"] += 1
    if depth_request_results:
        finish_depth_requests(depth_request_results, db_path=guard.db_path)
    if not depth_broad_refresh_due:
        hot_fallback_left = max(0, hot_fallback_left - depth_schedule["priority_attempted"])
    for target in targets:
        sym = str(target.get("option_symbol") or "").strip().upper()
        snap = dict(qmap.get(sym) or {})
        greek_names = ("delta", "gamma", "theta", "vega")
        provider_greek_count = sum(snap.get(key) is not None for key in greek_names)
        provider_greeks = provider_greek_count == len(greek_names)
        bid_source = str(snap.get("_bid_source") or ("option_quote_bid" if snap.get("bid") is not None else ""))
        ask_source = str(snap.get("_ask_source") or ("option_quote_ask" if snap.get("ask") is not None else ""))
        current_bid = _positive(snap.get("bid"))
        current_ask = _positive(snap.get("ask"))
        current_bid_size = _num(snap.get("bid_size"))
        current_ask_size = _num(snap.get("ask_size"))
        needs_depth = bool(
            current_bid is None
            or current_ask is None
            or (current_bid is not None and current_ask is not None and current_ask < current_bid)
            or current_bid_size is None
            or current_ask_size is None
            or current_bid_size < 1
            or current_ask_size < 1
        )
        allow_broad_depth = depth_broad_refresh_due or sym in hot_symbols and hot_fallback_left > 0
        if use_depth and needs_depth and depth_left > 0 and sym not in depth_attempted_symbols and allow_broad_depth:
            depth_left -= 1
            if not depth_broad_refresh_due and sym in hot_symbols:
                hot_fallback_left -= 1
            depth_attempted_symbols.add(sym)
            depth_schedule["fallback_attempted"] += 1
            try:
                depth = _depth_bid_ask(
                    quote_ctx,
                    sym,
                    request_guard=guard,
                    empty_retry_count=max(0, min(3, int(raw.get("depth_empty_retry_count") or 2))),
                    retry_backoff_seconds=max(0.0, float(raw.get("depth_empty_retry_backoff_seconds") or 0.25)),
                )
                _apply_depth_snapshot(
                    snap,
                    depth,
                    replace_existing=False,
                    depth_reason="fallback_missing_quote_components",
                )
                bid_source = str(snap.get("_bid_source") or bid_source)
                ask_source = str(snap.get("_ask_source") or ask_source)
            except Exception:
                depth_errors += 1
        elif (
            use_depth
            and needs_depth
            and sym not in depth_attempted_symbols
            and depth_mode == "tiered"
            and not depth_broad_refresh_due
        ):
            depth_schedule["deferred_symbols"] += 1
        quote_source = str(snap.get("quote_source") or "option_quote")
        if snap.get("bid") is None and snap.get("ask") is None and snap.get("last") is None:
            quote_source = "missing"
        computed_greeks = False
        if not provider_greeks:
            computed_greeks = black_scholes_greeks(
                spot=spot,
                strike=target.get("strike"),
                volatility=snap.get("iv"),
                right=target.get("right"),
                as_of=now_et,
                expiry=target.get("expiry") or target_expiry.isoformat(),
                risk_free_rate=risk_free_rate,
                dividend_yield=dividend_yield,
            )
            if computed_greeks:
                for greek_name, greek_value in computed_greeks.items():
                    if snap.get(greek_name) is None:
                        snap[greek_name] = greek_value
        has_greeks = all(snap.get(key) is not None for key in ("delta", "gamma", "theta", "vega"))
        if provider_greeks:
            greek_source = "provider"
        elif computed_greeks and has_greeks:
            greek_source = "mixed" if provider_greek_count else "model"
        elif provider_greek_count:
            greek_source = "partial"
        else:
            greek_source = None
        # The loop timestamp is the start of the request cycle.  Record the
        # actual per-row receipt time after quote/depth calls so a slow broker
        # response cannot make an old quote look fresher than it was.
        row_received_at = datetime.now(_UTC)
        # Unit/replay callers may intentionally supply a historical ``now_et``.
        # Keep those fixtures deterministic while live runs retain the actual
        # per-row receipt clock.
        requested_at = now_et.astimezone(_UTC)
        historical_replay = abs((row_received_at - requested_at).total_seconds()) > 86400
        if historical_replay:
            row_received_at = requested_at
        row_received_et = row_received_at.astimezone(_ET)
        row_minute = _minute_floor(row_received_et)
        collector_received_ts = row_received_at.isoformat()
        provider_ts = snap.get("provider_quote_ts_utc")
        quote_age_seconds = _provider_quote_age_seconds(row_received_at, provider_ts)
        quote_observed_at = str(snap.get("quote_observed_at_utc") or provider_ts or collector_received_ts)
        quote_observation_source = str(
            snap.get("quote_observation_source")
            or ("provider_quote_timestamp" if provider_ts else "collector_receipt_unverified")
        )
        if historical_replay and quote_observation_source in {
            PRIORITY_DEPTH_OBSERVATION_SOURCE,
            DIRECT_DEPTH_OBSERVATION_SOURCE,
        }:
            # RequestGuard records its wall clock. Replay callers instead use
            # their supplied session clock as the observation receipt time.
            quote_observed_at = collector_received_ts
        if (
            quote_observation_source in {PRIORITY_DEPTH_OBSERVATION_SOURCE, DIRECT_DEPTH_OBSERVATION_SOURCE}
            and str(snap.get("depth_refresh_outcome") or snap.get("priority_depth_refresh_outcome") or "")
            == COMPLETE_DEPTH_REFRESH_OUTCOME
        ):
            # A direct depth response supersedes bid/ask only. Its receipt is
            # explicit evidence of the executable observation, while the old
            # provider quote timestamp remains stored for the other fields.
            observed_age_seconds = _provider_quote_age_seconds(row_received_at, quote_observed_at)
            stale_reason = _quote_stale_reason(
                quote_source,
                observed_age_seconds,
                max_age_seconds=freshness_refresh_max_age_seconds,
            )
        else:
            stale_reason = _quote_stale_reason(
                quote_source,
                quote_age_seconds,
                provider_timestamp_unknown=bool(snap.get("provider_timestamp_timezone_unknown")),
                provider_timestamp_missing=bool(snap.get("provider_timestamp_missing")),
            )
        quote_age_source = (
            "depth_response_receipt"
            if quote_observation_source in {PRIORITY_DEPTH_OBSERVATION_SOURCE, DIRECT_DEPTH_OBSERVATION_SOURCE}
            and str(snap.get("depth_refresh_outcome") or snap.get("priority_depth_refresh_outcome") or "")
            == COMPLETE_DEPTH_REFRESH_OUTCOME
            else ("provider_timestamp" if provider_ts else "collector_receipt_unverified")
        )
        if stale_reason == "provider_quote_time_in_future":
            quote_quality_status = "future_timestamp"
        elif stale_reason:
            quote_quality_status = "stale_or_unverified"
        elif (
            _positive(snap.get("bid")) is not None
            and _positive(snap.get("ask")) is not None
            and (_num(snap.get("bid_size")) or 0.0) >= 1.0
            and (_num(snap.get("ask_size")) or 0.0) >= 1.0
        ):
            quote_quality_status = "executable"
        else:
            quote_quality_status = "partial"
        request_evidence = snap.get("_request_evidence") if isinstance(snap.get("_request_evidence"), dict) else {}
        rows_to_store.append(
            {
                "ts_utc": row_received_at.isoformat(),
                "ts_et": row_received_et.isoformat(),
                "minute_et": row_minute.isoformat(),
                "underlying": underlying,
                "underlying_price": spot,
                "option_symbol": sym,
                "contract_key": str(target.get("contract_key") or ""),
                "product_class": str(target.get("product_class") or ""),
                "multiplier": int(target.get("multiplier") or 100),
                "expiry": str(target.get("expiry") or target_expiry.isoformat()),
                "right": str(target.get("right") or ""),
                "strike": float(target.get("strike") or 0.0),
                "bid": snap.get("bid"),
                "ask": snap.get("ask"),
                "last": snap.get("last"),
                "bid_size": snap.get("bid_size"),
                "ask_size": snap.get("ask_size"),
                "volume": snap.get("volume"),
                "open_interest": snap.get("open_interest"),
                "iv": snap.get("iv"),
                "delta": snap.get("delta"),
                "gamma": snap.get("gamma"),
                "theta": snap.get("theta"),
                "vega": snap.get("vega"),
                "provider_quote_ts_utc": provider_ts,
                "provider_timestamp_timezone": (
                    getattr(provider_quote_timezone, "key", None)
                    or str(provider_quote_timezone)
                    if provider_quote_timezone is not None
                    else None
                ),
                "provider_timestamp_status": snap.get("provider_timestamp_status"),
                "provider_timestamp_timezone_unknown": bool(snap.get("provider_timestamp_timezone_unknown")),
                "provider_timestamp_missing": bool(snap.get("provider_timestamp_missing")),
                "provider_clock_offset_seconds": (
                    round(-float(quote_age_seconds), 6)
                    if quote_age_seconds is not None and quote_age_seconds < 0
                    else None
                ),
                "collector_received_ts_utc": collector_received_ts,
                "quote_age_seconds": quote_age_seconds,
                "quote_age_source": quote_age_source,
                "quote_quality_status": quote_quality_status,
                "quote_observed_at_utc": quote_observed_at,
                "quote_observation_source": quote_observation_source,
                "depth_refresh_reason": snap.get("depth_refresh_reason"),
                "depth_refresh_outcome": snap.get("depth_refresh_outcome"),
                "priority_depth_refresh_reason": snap.get("priority_depth_refresh_reason"),
                "priority_depth_refresh_outcome": snap.get("priority_depth_refresh_outcome"),
                "trade_status": snap.get("trade_status"),
                "turnover": snap.get("turnover"),
                "contract_size": snap.get("contract_size") or target.get("multiplier"),
                "greek_source": greek_source,
                "quote_source": quote_source,
                "bid_source": bid_source,
                "ask_source": ask_source,
                # This applies to the executable bid/ask observation. Original
                # provider quote age remains separately retained above.
                "stale": bool(stale_reason),
                "stale_reason": stale_reason,
                "raw_json": snap.get("raw_json") if isinstance(snap.get("raw_json"), dict) else None,
                "collection_cycle_id": guard.collection_cycle_id,
                "request_id": request_evidence.get("request_id"),
                "request_attempt": request_evidence.get("attempt"),
                "request_duration_ms": request_evidence.get("duration_ms"),
                "request_retry_count": int(request_evidence.get("retry_count") or 0),
                "request_timeout_count": int(request_evidence.get("timeout_count") or 0),
                "request_rate_limit_wait_ms": float(request_evidence.get("logical_rate_limit_wait_ms") or request_evidence.get("rate_limit_wait_ms") or 0.0),
                "request_rate_limited": bool(request_evidence.get("rate_limited")),
                "request_priority": request_evidence.get("request_priority"),
                "request_kind": request_evidence.get("request_kind"),
                "request_batch_size": request_evidence.get("batch_size"),
                "chain_snapshot_id": chain_snapshot_id,
                "chain_snapshot_version": chain_snapshot_version,
            }
        )
    priority_pool = (hot_symbols | set(worker_priorities) | core_symbols) & set(symbols)
    priority_rows = [row for row in rows_to_store if row["option_symbol"] in priority_pool]
    depth_schedule["priority_pool_symbols"] = len(priority_rows)
    worker_rows = [row for row in rows_to_store if row["option_symbol"] in worker_priorities]
    depth_schedule["worker_priority_executable"] = sum(
        row.get("quote_quality_status") == "executable"
        and row["ask"] >= row["bid"]
        and (row["ask"] - row["bid"]) / ((row["ask"] + row["bid"]) / 2.0) <= 0.20
        for row in worker_rows
    )
    depth_schedule["priority_pool_with_size"] = sum(
        1 for row in priority_rows
        if _positive(row.get("bid")) is not None
        and _positive(row.get("ask")) is not None
        and _positive(row.get("ask")) >= _positive(row.get("bid"))
        and (_num(row.get("bid_size")) or 0.0) >= 1.0
        and (_num(row.get("ask_size")) or 0.0) >= 1.0
    )
    depth_schedule["priority_pool_executable"] = sum(
        1 for row in priority_rows
        if _positive(row.get("bid")) is not None
        and _positive(row.get("ask")) is not None
        and _positive(row.get("ask")) >= _positive(row.get("bid"))
        and (_num(row.get("bid_size")) or 0.0) >= 1.0
        and (_num(row.get("ask_size")) or 0.0) >= 1.0
        and not row.get("stale")
        and (_positive(row.get("ask")) - _positive(row.get("bid")))
        / ((_positive(row.get("ask")) + _positive(row.get("bid"))) / 2.0) <= 0.20
    )
    depth_schedule.update(
        _selected_quote_coverage(
            rows_to_store,
            set(worker_priorities) | core_symbols,
            max_age_seconds=selected_quote_max_age,
            min_bid_size=selected_quote_min_bid_size,
            min_ask_size=selected_quote_min_ask_size,
        )
    )
    store = insert_quote_snapshots(rows_to_store, db_path=str(raw.get("db_path") or DEFAULT_DB_PATH))
    used_depth_budget = depth_schedule["priority_attempted"] + depth_schedule["fallback_attempted"]
    if isinstance(depth_budget, dict):
        depth_budget["remaining"] = max(0, int(depth_budget.get("remaining") or 0) - used_depth_budget)
        depth_budget["remaining_expiries"] = max(0, int(depth_budget.get("remaining_expiries") or 1) - 1)
        if dte_budget_enabled and dte_budget_entry is not None:
            dte_budget_entry["remaining"] = max(0, int(dte_budget_entry.get("remaining") or 0) - used_depth_budget)
            dte_budget_entry["attempted"] = int(dte_budget_entry.get("attempted") or 0) + used_depth_budget
            depth_schedule["dte_budget_remaining"] = dte_budget_entry["remaining"]
            depth_schedule["dte_budget_attempted"] = dte_budget_entry["attempted"]
        else:
            depth_schedule["dte_budget_remaining"] = depth_schedule["budget_initial"] - used_depth_budget
            depth_schedule["dte_budget_attempted"] = used_depth_budget
        depth_schedule["budget_remaining"] = depth_schedule["dte_budget_remaining"]
        depth_schedule["dte_budgets"] = {
            str(expiry_dte): {
                "dte": expiry_dte,
                "initial": int(depth_schedule.get("dte_budget_initial") or 0),
                "remaining": int(depth_schedule.get("dte_budget_remaining") or 0),
                "attempted": int(depth_schedule.get("dte_budget_attempted") or 0),
                "strategy_core_required": int(depth_schedule.get("strategy_core_budget_required") or 0),
                "strategy_core_budget_shortfall": int(depth_schedule.get("strategy_core_budget_shortfall") or 0),
            }
        }
    else:
        depth_schedule["dte_budget_remaining"] = max(0, depth_schedule["budget_initial"] - used_depth_budget)
        depth_schedule["dte_budget_attempted"] = used_depth_budget
        depth_schedule["dte_budgets"] = {
            str(expiry_dte): {
                "dte": expiry_dte,
                "initial": int(depth_schedule.get("dte_budget_initial") or 0),
                "remaining": int(depth_schedule.get("dte_budget_remaining") or 0),
                "attempted": int(depth_schedule.get("dte_budget_attempted") or 0),
                "strategy_core_required": int(depth_schedule.get("strategy_core_budget_required") or 0),
                "strategy_core_budget_shortfall": int(depth_schedule.get("strategy_core_budget_shortfall") or 0),
            }
        }
    real_bid_ask = sum(1 for row in rows_to_store if row.get("bid") is not None and row.get("ask") is not None)
    with_size = sum(
        1
        for row in rows_to_store
        if row.get("bid") is not None
        and row.get("ask") is not None
        and (_num(row.get("bid_size")) or 0.0) >= 1.0
        and (_num(row.get("ask_size")) or 0.0) >= 1.0
    )
    priced_symbols = sum(
        1
        for row in rows_to_store
        if row.get("bid") is not None or row.get("ask") is not None or row.get("last") is not None
    )
    observation_health = {
        "provider_timestamped_symbols": sum(1 for row in rows_to_store if row.get("provider_quote_ts_utc")),
        "provider_timestamp_missing_symbols": sum(
            1 for row in rows_to_store if not row.get("provider_quote_ts_utc")
        ),
        "provider_timestamp_unverified_symbols": sum(
            1 for row in rows_to_store if row.get("stale_reason") == "provider_timestamp_timezone_unknown"
        ),
        "provider_future_symbols": sum(
            1
            for row in rows_to_store
            if (_num(row.get("quote_age_seconds")) or 0.0) < -PROVIDER_FUTURE_TOLERANCE_SECONDS
        ),
        "priority_depth_observed_symbols": sum(
            1 for row in rows_to_store if row.get("quote_observation_source") == PRIORITY_DEPTH_OBSERVATION_SOURCE
        ),
        "direct_depth_observed_symbols": sum(
            1 for row in rows_to_store if row.get("quote_observation_source") == DIRECT_DEPTH_OBSERVATION_SOURCE
        ),
        "complete_depth_symbols": sum(
            1
            for row in rows_to_store
            if str(row.get("depth_refresh_outcome") or row.get("priority_depth_refresh_outcome") or "")
            == COMPLETE_DEPTH_REFRESH_OUTCOME
        ),
        "partial_depth_symbols": sum(
            1
            for row in rows_to_store
            if str(row.get("depth_refresh_outcome") or row.get("priority_depth_refresh_outcome") or "")
            == "partial_refresh"
        ),
    }
    return {
        "status": "ok",
        "underlying": underlying,
        "underlying_price": spot,
        "expiry": target_expiry.isoformat(),
        "spot": spot,
        "full_chain": full_chain,
        "strike_window": max(0, int(raw.get("strike_window") or 15)),
        "chain_strikes": len(rows),
        "chain_cache_hit": cache_hit,
        "selected_strikes": len(selected_rows),
        "symbols_targeted": len(targets),
        "symbols_collected": len(rows_to_store),
        "real_bid_ask_symbols": real_bid_ask,
        "with_size_symbols": with_size,
        "priced_symbols": priced_symbols,
        "missing_symbols": max(0, len(rows_to_store) - priced_symbols),
        "depth_errors": depth_errors,
        "depth_schedule": depth_schedule,
        "fresh_quote_depth_refresh": freshness_refresh,
        "quote_observation_health": observation_health,
        "minute_et": minute.isoformat(),
        "db": store,
        "request_stats": dict(guard.stats),
        "collection_cycle_id": guard.collection_cycle_id,
        "chain_snapshot_id": chain_snapshot_id,
        "chain_snapshot_version": chain_snapshot_version,
    }


def _aggregate_refresh_health(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize bounded depth recovery across expiries without losing reasons."""
    numeric = (
        "eligible_symbols",
        "attempted",
        "refreshed",
        "two_sided_refreshed",
        "complete_depth_responses",
        "partial_depth_responses",
        "failed",
        "skipped_due_to_budget",
        "core_retry_attempted",
        "core_retry_recovered",
        "core_retry_partial",
        "core_retry_failed",
    )
    output: dict[str, Any] = {key: 0 for key in numeric}
    output.update({"enabled": False, "attempted_symbols": [], "candidate_reason_counts": {}})
    for row in rows:
        summary = row.get("fresh_quote_depth_refresh") if isinstance(row, dict) else None
        if not isinstance(summary, dict):
            continue
        output["enabled"] = bool(output["enabled"] or summary.get("enabled"))
        for key in numeric:
            output[key] += int(summary.get(key) or 0)
        for symbol in summary.get("attempted_symbols") or []:
            normalized = str(symbol or "").strip().upper()
            if normalized and normalized not in output["attempted_symbols"]:
                output["attempted_symbols"].append(normalized)
        for reason, count in (summary.get("candidate_reason_counts") or {}).items():
            output["candidate_reason_counts"][str(reason)] = int(
                output["candidate_reason_counts"].get(str(reason)) or 0
            ) + int(count or 0)
    output["attempted_symbols"] = output["attempted_symbols"][:100]
    return output


def _aggregate_observation_health(rows: list[dict[str, Any]]) -> dict[str, int]:
    keys = (
        "provider_timestamped_symbols",
        "provider_timestamp_missing_symbols",
        "provider_timestamp_unverified_symbols",
        "provider_future_symbols",
        "priority_depth_observed_symbols",
        "direct_depth_observed_symbols",
        "complete_depth_symbols",
        "partial_depth_symbols",
    )
    output = {key: 0 for key in keys}
    for row in rows:
        summary = row.get("quote_observation_health") if isinstance(row, dict) else None
        if not isinstance(summary, dict):
            continue
        for key in keys:
            output[key] += int(summary.get(key) or 0)
    return output


def _aggregate_depth_schedule(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Expose tiered-depth coverage at the universe level for runtime UI."""
    output: dict[str, Any] = {
        "mode": None,
        "stage": None,
        "dte": None,
        "dtes": [],
        "dte_budget_enabled": False,
        "dte_budget_initial": 0,
        "dte_budget_reserved": 0,
        "dte_budget_remaining": 0,
        "dte_budget_attempted": 0,
        "dte_budgets": {},
        "strategy_core_enabled": False,
        "strategy_core_size": 0,
        "strategy_core_contract_count": 0,
        "strategy_core_budget_required": 0,
        "strategy_core_budget_shortfall": 0,
        "strategy_core_attempted": 0,
        "strategy_core_complete": 0,
        "strategy_core_deferred": 0,
        "strategy_core_partial_retry_attempted": 0,
        "strategy_core_partial_retry_recovered": 0,
        "strategy_core_partial_retry_partial": 0,
        "strategy_core_partial_retry_failed": 0,
        "strategy_core_gap_retry_attempted": 0,
        "strategy_core_gap_retry_recovered": 0,
        "strategy_core_gap_retry_failed": 0,
        "strategy_core_priority_attempted": 0,
        "strategy_core_priority_complete": 0,
        "strategy_core_existing_count": 0,
        "strategy_core_rotation_offsets": {},
        "strategy_core_symbols": [],
        "strategy_core_priority_symbols": [],
        "discovery_pool_size": 0,
        "discovery_pool_contract_count": 0,
        "discovery_pool_symbols": [],
        "budget_initial": 0,
        "budget_reserved": 0,
        "budget_remaining": 0,
        "broad_refresh_due": False,
        "broad_refresh_seconds": None,
        "hot_symbols": 0,
        "deferred_symbols": 0,
        "selected_min_symbols_per_poll": 0,
        "selected_priority_pool_symbols": 0,
        "selected_reserved_budget": 0,
        "selected_priority_attempted": 0,
        "selected_priority_complete": 0,
        "priority_attempted": 0,
        "fallback_attempted": 0,
        "worker_priority_symbols": 0,
        "worker_priority_attempted": 0,
        "worker_priority_complete": 0,
        "worker_priority_executable": 0,
        "worker_priority_deferred": 0,
        "worker_priority_roles": {},
        "worker_priority_contracts": {},
        "priority_pool_symbols": 0,
        "priority_pool_with_size": 0,
        "priority_pool_executable": 0,
        "selected_priority_demand": 0,
        "selected_contract_count": 0,
        "selected_quote_age_ok_count": 0,
        "selected_quote_bid_ask_ok_count": 0,
        "selected_quote_size_ok_count": 0,
        "selected_quote_gate_pass_count": 0,
        "selected_quote_gate_coverage_pct": None,
        "selected_quote_gate_missing_symbols": [],
        "selected_quote_gate_status": "unknown",
        "selected_quote_max_age_seconds": None,
        "selected_quote_min_bid_size": None,
        "selected_quote_min_ask_size": None,
        "expiry_count": 0,
    }
    for row in rows:
        summary = row.get("depth_schedule") if isinstance(row, dict) else None
        if not isinstance(summary, dict):
            continue
        output["expiry_count"] += 1
        output["mode"] = output["mode"] or summary.get("mode")
        output["stage"] = output["stage"] or summary.get("stage")
        summary_dtes = summary.get("dtes") if isinstance(summary.get("dtes"), list) else []
        current_dte = summary.get("dte")
        if current_dte is not None:
            try:
                current_dte = int(current_dte)
            except (TypeError, ValueError):
                current_dte = None
        for value in summary_dtes or ([current_dte] if current_dte is not None else []):
            try:
                dte_value = int(value)
            except (TypeError, ValueError):
                continue
            if dte_value not in output["dtes"]:
                output["dtes"].append(dte_value)
        output["dte_budget_enabled"] = bool(output["dte_budget_enabled"] or summary.get("dte_budget_enabled"))
        output["dte_budget_initial"] += int(summary.get("dte_budget_initial") or 0)
        output["dte_budget_reserved"] += int(summary.get("dte_budget_reserved") or 0)
        output["dte_budget_remaining"] += int(summary.get("dte_budget_remaining") or 0)
        output["dte_budget_attempted"] += int(summary.get("dte_budget_attempted") or 0)
        output["strategy_core_enabled"] = bool(output["strategy_core_enabled"] or summary.get("strategy_core_enabled"))
        output["strategy_core_size"] += int(summary.get("strategy_core_size") or 0)
        output["strategy_core_contract_count"] += int(summary.get("strategy_core_contract_count") or 0)
        output["strategy_core_budget_required"] += int(summary.get("strategy_core_budget_required") or 0)
        output["strategy_core_budget_shortfall"] += int(summary.get("strategy_core_budget_shortfall") or 0)
        output["strategy_core_attempted"] += int(summary.get("strategy_core_attempted") or 0)
        output["strategy_core_complete"] += int(summary.get("strategy_core_complete") or 0)
        output["strategy_core_deferred"] += int(summary.get("strategy_core_deferred") or 0)
        output["strategy_core_partial_retry_attempted"] += int(summary.get("strategy_core_partial_retry_attempted") or 0)
        output["strategy_core_partial_retry_recovered"] += int(summary.get("strategy_core_partial_retry_recovered") or 0)
        output["strategy_core_partial_retry_partial"] += int(summary.get("strategy_core_partial_retry_partial") or 0)
        output["strategy_core_partial_retry_failed"] += int(summary.get("strategy_core_partial_retry_failed") or 0)
        output["strategy_core_gap_retry_attempted"] += int(summary.get("strategy_core_gap_retry_attempted") or 0)
        output["strategy_core_gap_retry_recovered"] += int(summary.get("strategy_core_gap_retry_recovered") or 0)
        output["strategy_core_gap_retry_failed"] += int(summary.get("strategy_core_gap_retry_failed") or 0)
        output["strategy_core_priority_attempted"] += int(summary.get("strategy_core_priority_attempted") or 0)
        output["strategy_core_priority_complete"] += int(summary.get("strategy_core_priority_complete") or 0)
        output["strategy_core_existing_count"] += int(summary.get("strategy_core_existing_count") or 0)
        current_core = summary.get("dte")
        if current_core is not None and summary.get("strategy_core_rotation_offset") is not None:
            output["strategy_core_rotation_offsets"][str(current_core)] = int(summary.get("strategy_core_rotation_offset") or 0)
        for symbol in summary.get("strategy_core_symbols") or []:
            symbol = str(symbol or "").strip().upper()
            if symbol and symbol not in output["strategy_core_symbols"]:
                output["strategy_core_symbols"].append(symbol)
        for symbol in summary.get("strategy_core_priority_symbols") or []:
            symbol = str(symbol or "").strip().upper()
            if symbol and symbol not in output["strategy_core_priority_symbols"]:
                output["strategy_core_priority_symbols"].append(symbol)
        output["discovery_pool_size"] += int(summary.get("discovery_pool_size") or 0)
        output["discovery_pool_contract_count"] += int(summary.get("discovery_pool_contract_count") or 0)
        for symbol in summary.get("discovery_pool_symbols") or []:
            symbol = str(symbol or "").strip().upper()
            if symbol and symbol not in output["discovery_pool_symbols"]:
                output["discovery_pool_symbols"].append(symbol)
        output["budget_initial"] += int(summary.get("budget_initial") or 0)
        output["budget_reserved"] += int(summary.get("budget_reserved") or 0)
        output["budget_remaining"] += int(summary.get("budget_remaining") or 0)
        summary_buckets = summary.get("dte_budgets") if isinstance(summary.get("dte_budgets"), dict) else {}
        if summary_buckets:
            for key, value in summary_buckets.items():
                if not isinstance(value, dict):
                    continue
                bucket = output["dte_budgets"].setdefault(
                    str(key),
                    {
                        "dte": int(value.get("dte") or key),
                        "initial": 0,
                        "remaining": 0,
                        "attempted": 0,
                        "strategy_core_required": 0,
                        "strategy_core_budget_shortfall": 0,
                    },
                )
                bucket["initial"] += int(value.get("initial") or 0)
                bucket["remaining"] += int(value.get("remaining") or 0)
                bucket["attempted"] += int(value.get("attempted") or 0)
                bucket["strategy_core_required"] += int(value.get("strategy_core_required") or 0)
                bucket["strategy_core_budget_shortfall"] += int(value.get("strategy_core_budget_shortfall") or 0)
        elif current_dte is not None:
            bucket = output["dte_budgets"].setdefault(
                str(current_dte),
                {
                    "dte": current_dte,
                    "initial": 0,
                    "remaining": 0,
                    "attempted": 0,
                    "strategy_core_required": 0,
                    "strategy_core_budget_shortfall": 0,
                },
            )
            bucket["initial"] += int(summary.get("dte_budget_initial") or 0)
            bucket["remaining"] += int(summary.get("dte_budget_remaining") or 0)
            bucket["attempted"] += int(summary.get("dte_budget_attempted") or 0)
            bucket["strategy_core_required"] += int(summary.get("strategy_core_budget_required") or 0)
            bucket["strategy_core_budget_shortfall"] += int(summary.get("strategy_core_budget_shortfall") or 0)
        output["broad_refresh_due"] = bool(output["broad_refresh_due"] or summary.get("broad_refresh_due"))
        if output["broad_refresh_seconds"] is None:
            output["broad_refresh_seconds"] = summary.get("broad_refresh_seconds")
        output["hot_symbols"] += int(summary.get("hot_symbols") or 0)
        output["deferred_symbols"] += int(summary.get("deferred_symbols") or 0)
        output["selected_min_symbols_per_poll"] += int(summary.get("selected_min_symbols_per_poll") or 0)
        output["selected_priority_pool_symbols"] += int(summary.get("selected_priority_pool_symbols") or 0)
        output["selected_reserved_budget"] += int(summary.get("selected_reserved_budget") or 0)
        output["selected_priority_attempted"] += int(summary.get("selected_priority_attempted") or 0)
        output["selected_priority_complete"] += int(summary.get("selected_priority_complete") or 0)
        output["priority_attempted"] += int(summary.get("priority_attempted") or 0)
        output["fallback_attempted"] += int(summary.get("fallback_attempted") or 0)
        output["worker_priority_symbols"] += int(summary.get("worker_priority_symbols") or 0)
        output["worker_priority_attempted"] += int(summary.get("worker_priority_attempted") or 0)
        output["worker_priority_complete"] += int(summary.get("worker_priority_complete") or 0)
        output["worker_priority_executable"] += int(summary.get("worker_priority_executable") or 0)
        output["worker_priority_deferred"] += int(summary.get("worker_priority_deferred") or 0)
        for role, count in (summary.get("worker_priority_roles") or {}).items():
            output["worker_priority_roles"][role] = output["worker_priority_roles"].get(role, 0) + int(count or 0)
        output["worker_priority_contracts"].update(summary.get("worker_priority_contracts") or {})
        output["priority_pool_symbols"] += int(summary.get("priority_pool_symbols") or 0)
        output["priority_pool_with_size"] += int(summary.get("priority_pool_with_size") or 0)
        output["priority_pool_executable"] += int(summary.get("priority_pool_executable") or 0)
        output["selected_priority_demand"] += int(summary.get("selected_priority_demand") or 0)
        output["selected_contract_count"] += int(summary.get("selected_contract_count") or 0)
        output["selected_quote_age_ok_count"] += int(summary.get("selected_quote_age_ok_count") or 0)
        output["selected_quote_bid_ask_ok_count"] += int(summary.get("selected_quote_bid_ask_ok_count") or 0)
        output["selected_quote_size_ok_count"] += int(summary.get("selected_quote_size_ok_count") or 0)
        output["selected_quote_gate_pass_count"] += int(summary.get("selected_quote_gate_pass_count") or 0)
        output["selected_quote_gate_missing_symbols"].extend(summary.get("selected_quote_gate_missing_symbols") or [])
        if summary.get("selected_quote_gate_coverage_pct") is not None:
            values = output.setdefault("_selected_quote_gate_coverages", [])
            values.append(float(summary["selected_quote_gate_coverage_pct"]))
        for key in ("selected_quote_max_age_seconds", "selected_quote_min_bid_size", "selected_quote_min_ask_size"):
            if output.get(key) is None and summary.get(key) is not None:
                output[key] = summary[key]
    coverages = output.pop("_selected_quote_gate_coverages", [])
    output["dtes"] = sorted(output["dtes"])
    if len(output["dtes"]) == 1:
        output["dte"] = output["dtes"][0]
    if coverages:
        output["selected_quote_gate_coverage_pct"] = round(sum(coverages) / len(coverages), 4)
    if output["selected_contract_count"]:
        output["selected_quote_gate_status"] = "ready" if output["selected_quote_gate_pass_count"] >= output["selected_contract_count"] else ("degraded" if output["selected_quote_gate_pass_count"] else "blocked")
    output["selected_quote_gate_missing_symbols"] = sorted(set(output["selected_quote_gate_missing_symbols"]))[:100]
    return output


def collect_universe_once(
    raw: dict[str, Any],
    *,
    quote_ctx: Any,
    now_et: datetime | None = None,
    chain_caches: dict[str, dict[str, Any]] | None = None,
    collection_cycle_id: str | None = None,
) -> dict[str, Any]:
    """Collect each enabled underlying independently in one scheduler pass."""
    now_et = now_et or datetime.now(_UTC).astimezone(_ET)
    caches = chain_caches if isinstance(chain_caches, dict) else {}
    owner_id = str(raw.get("owner_id") or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID") or os.getenv("X_MT_LOCAL_OWNER") or "").strip().lower() or None
    db_path = str(raw.get("db_path") or DEFAULT_DB_PATH)
    cycle_id = begin_collection_cycle(
        db_path=db_path,
        collection_cycle_id=collection_cycle_id,
        owner_id=owner_id,
        started_at_utc=now_et.astimezone(_UTC),
        started_at_et=now_et,
    )
    configured = normalize_underlyings(raw)
    enabled = [item for item in configured if bool(item.get("enabled", True))]
    results: list[dict[str, Any]] = []
    for item in enabled:
        symbol = str(item.get("underlying") or "").strip().upper()
        per_symbol = {**raw, **item, "underlying": symbol}
        request_guard = _RequestGuard(
            per_symbol,
            collection_cycle_id=cycle_id,
            db_path=db_path,
            owner_id=owner_id,
        )
        try:
            expiries = request_guard.call(
                f"expiries:{symbol}",
                lambda: broker_service.get_option_chain_expiry_dates(quote_ctx, symbol),
                request_kind="expiries",
                request_priority="background",
            )
            selected_expiries, expiry_mode = select_expiries(
                expiries,
                today_et=now_et.date(),
                mode=per_symbol.get("expiry_mode"),
                selected_dtes=per_symbol.get("selected_dtes"),
                expiry_days=per_symbol.get("expiry_days"),
            )
            if not selected_expiries:
                results.append(
                    {
                        "status": "idle_no_matching_expiry",
                        "underlying": symbol,
                        "expiry_mode": expiry_mode,
                        "available_expiries": [item.isoformat() for item in _parse_expiries(expiries)],
                        "expiry_dates": [],
                        "symbols_targeted": 0,
                        "symbols_collected": 0,
                        "request_stats": dict(request_guard.stats),
                    }
                )
                request_guard.flush_events()
                continue

            expiry_results: list[dict[str, Any]] = []
            depth_budget = _build_dte_depth_budget(
                per_symbol,
                selected_expiries=selected_expiries,
                available_expiries=expiries,
                today_et=now_et.date(),
            )
            for target_expiry in selected_expiries:
                try:
                    expiry_results.append(
                        collect_once(
                            per_symbol,
                            quote_ctx=quote_ctx,
                            now_et=now_et,
                            chain_cache=caches.setdefault(f"{symbol}:{target_expiry.isoformat()}", {}),
                            expiry=target_expiry,
                            available_expiries=expiries,
                            request_guard=request_guard,
                            collection_cycle_id=cycle_id,
                            depth_budget=depth_budget,
                        )
                    )
                except Exception as exc:
                    expiry_results.append(
                        {
                            "status": "error",
                            "underlying": symbol,
                            "expiry": target_expiry.isoformat(),
                            "error": str(exc),
                        }
                    )
            completed = [row for row in expiry_results if row.get("status") == "ok"]
            failed = [row for row in expiry_results if row.get("status") == "error"]
            result = {
                "status": "error" if failed and not completed else ("partial_error" if failed else "ok"),
                "underlying": symbol,
                "expiry_mode": expiry_mode,
                "expiry_dates": [item.isoformat() for item in selected_expiries],
                "expiry_results": expiry_results,
                "underlying_price": next((row.get("underlying_price") for row in completed if row.get("underlying_price") is not None), None),
                "symbols_targeted": sum(int(row.get("symbols_targeted") or 0) for row in expiry_results),
                "symbols_collected": sum(int(row.get("symbols_collected") or 0) for row in expiry_results),
                "real_bid_ask_symbols": sum(int(row.get("real_bid_ask_symbols") or 0) for row in expiry_results),
                "priced_symbols": sum(int(row.get("priced_symbols") or 0) for row in expiry_results),
                "missing_symbols": sum(int(row.get("missing_symbols") or 0) for row in expiry_results),
                "fresh_quote_depth_refresh": _aggregate_refresh_health(expiry_results),
                "depth_schedule": _aggregate_depth_schedule(expiry_results),
                "quote_observation_health": _aggregate_observation_health(expiry_results),
                "request_stats": dict(request_guard.stats),
            }
            if failed:
                result["error"] = "; ".join(str(row.get("error") or "collection_failed") for row in failed[:3])
            results.append(result)
            request_guard.flush_events()
        except Exception as exc:
            request_guard.flush_events()
            results.append({"status": "error", "underlying": symbol, "error": str(exc), "request_stats": dict(request_guard.stats)})

    collected = [row for row in results if row.get("status") == "ok"]
    errors = [row for row in results if row.get("status") in {"error", "partial_error"}]
    idle = [row for row in results if str(row.get("status") or "").startswith("idle_")]
    request_stats = {
        key: sum(int((row.get("request_stats") or {}).get(key) or 0) for row in results)
        for key in ("calls", "successes", "retries", "timeouts", "failures", "rate_limited")
    }
    request_stats["rate_limit_wait_ms"] = round(sum(float((row.get("request_stats") or {}).get("rate_limit_wait_ms") or 0.0) for row in results), 3)
    request_stats["local_throttle_wait_ms"] = round(sum(float((row.get("request_stats") or {}).get("local_throttle_wait_ms") or 0.0) for row in results), 3)
    request_stats["queue_wait_ms_total"] = round(sum(float((row.get("request_stats") or {}).get("queue_wait_ms_total") or 0.0) for row in results), 3)
    request_stats["shared_budget_wait_ms"] = round(sum(float((row.get("request_stats") or {}).get("shared_budget_wait_ms") or 0.0) for row in results), 3)
    request_stats["shared_budget_errors"] = sum(int((row.get("request_stats") or {}).get("shared_budget_errors") or 0) for row in results)
    request_stats["provider_rate_limited"] = sum(int((row.get("request_stats") or {}).get("provider_rate_limited") or 0) for row in results)
    request_stats["adaptive_throttle_increases"] = sum(int((row.get("request_stats") or {}).get("adaptive_throttle_increases") or 0) for row in results)
    request_stats["adaptive_throttle_decays"] = sum(int((row.get("request_stats") or {}).get("adaptive_throttle_decays") or 0) for row in results)
    request_stats["adaptive_backoff_ms"] = round(sum(float((row.get("request_stats") or {}).get("adaptive_backoff_ms") or 0.0) for row in results), 3)
    request_stats["adaptive_interval_seconds"] = max(
        (float((row.get("request_stats") or {}).get("adaptive_interval_seconds") or 0.0) for row in results),
        default=0.0,
    )
    request_stats["duration_ms_total"] = round(sum(float((row.get("request_stats") or {}).get("duration_ms_total") or 0.0) for row in results), 3)
    request_stats["duration_ms_max"] = round(max((float((row.get("request_stats") or {}).get("duration_ms_max") or 0.0) for row in results), default=0.0), 3)
    request_errors = [
        str((row.get("request_stats") or {}).get("last_error") or "")
        for row in results
        if (row.get("request_stats") or {}).get("last_error")
    ]
    request_stats["last_error"] = request_errors[-1] if request_errors else None
    chain_snapshot_ids = []
    for row in results:
        for expiry_result in row.get("expiry_results") or []:
            sid = expiry_result.get("chain_snapshot_id")
            if sid and sid not in chain_snapshot_ids:
                chain_snapshot_ids.append(sid)
    result = {
        "status": "error" if errors and not collected and not idle else ("partial_error" if errors else "ok"),
        "configured_underlyings": len(configured),
        "enabled_underlyings": len(enabled),
        "collected_underlyings": len(collected),
        "idle_underlyings": len(idle),
        "error_underlyings": len(errors),
        "symbols_targeted": sum(int(row.get("symbols_targeted") or 0) for row in results),
        "symbols_collected": sum(int(row.get("symbols_collected") or 0) for row in results),
        "real_bid_ask_symbols": sum(int(row.get("real_bid_ask_symbols") or 0) for row in results),
        "priced_symbols": sum(int(row.get("priced_symbols") or 0) for row in results),
        "missing_symbols": sum(int(row.get("missing_symbols") or 0) for row in results),
        "fresh_quote_depth_refresh": _aggregate_refresh_health(results),
        "depth_schedule": _aggregate_depth_schedule(results),
        "quote_observation_health": _aggregate_observation_health(results),
        "request_stats": request_stats,
        "collection_cycle_id": cycle_id,
        "chain_snapshot_ids": chain_snapshot_ids,
        "underlying_results": results,
    }
    finalize_collection_cycle(cycle_id, result, db_path=db_path, owner_id=owner_id)
    return result


def _collector_route(raw: dict[str, Any]) -> tuple[str | None, str | None, Any, str, str]:
    owner = str(os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID") or raw.get("owner_id") or os.getenv("X_MT_LOCAL_OWNER") or "").strip().lower() or None
    explicit_account_id = str(
        os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_ACCOUNT_ID") or raw.get("account_id") or ""
    ).strip() or None
    route = resolve_account_routing(owner)
    market_route = explicit_account_id or route.market_data_account
    route_source = "collector_account_override" if explicit_account_id else market_route
    return owner, explicit_account_id, route, market_route, route_source


def _persisted_account_provider(owner_id: str | None, account_id: str | None) -> str | None:
    """Read account metadata without requiring DPAPI credentials.

    Collector workers run in a separate process. On Windows that process may
    not be able to unprotect credentials that were created by the API process,
    but the persisted broker provider is still safe to use for selecting the
    documented Longbridge user-env fallback.
    """
    owner = str(owner_id or "").strip().lower()
    account = str(account_id or "").strip()
    if not owner or not account:
        return None
    path = Path(ROOT) / "data" / "accounts" / f"{quote(owner, safe='')}.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    rows = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, dict) or str(row.get("account_id") or "").strip() != account:
            continue
        provider = str(row.get("broker_provider") or "").strip().lower()
        return provider or None
    return None


def _safe_endpoint(value: Any) -> str | None:
    """Return an endpoint without query strings or embedded userinfo."""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        if not parsed.scheme or not hostname:
            return raw.split("?", 1)[0].split("#", 1)[0].rstrip("/") or None
        host = hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            port = parsed.port
        except ValueError:
            port = None
        netloc = f"{host}:{port}" if port else host
        return urlunsplit((parsed.scheme, netloc, parsed.path.rstrip("/"), "", ""))
    except Exception:
        return raw.split("?", 1)[0].split("#", 1)[0].rstrip("/") or None


def _longbridge_sdk_version() -> str | None:
    try:
        return package_version("longbridge")
    except PackageNotFoundError:
        return None
    except Exception:
        return None


def _print_quote_context_diagnostics(context: dict[str, Any]) -> None:
    """Print route and SDK diagnostics without credentials or URL query data."""
    global _LAST_QUOTE_CONTEXT_DIAGNOSTIC_KEY
    broker_provider = str(context.get("broker_provider") or "").strip().lower() or None
    is_longbridge = broker_provider in {"longbridge", "longport"}
    payload = {
        "owner_id": context.get("owner_id"),
        "account_id": context.get("account_id"),
        "broker_provider": broker_provider,
        "market_data_account": context.get("market_data_account"),
        "market_data_source": context.get("market_data_source"),
        "sdk_package": "longbridge" if is_longbridge else None,
        "sdk_version": _longbridge_sdk_version() if is_longbridge else None,
        "http_endpoint": _safe_endpoint(LONGBRIDGE_HTTP_URL) if is_longbridge else None,
        "quote_websocket_endpoint": _safe_endpoint(LONGBRIDGE_QUOTE_WS_URL) if is_longbridge else None,
    }
    key = tuple(payload.values())
    if key == _LAST_QUOTE_CONTEXT_DIAGNOSTIC_KEY:
        return
    _LAST_QUOTE_CONTEXT_DIAGNOSTIC_KEY = key
    print(
        "[qqq_0dte_quote_collector] quote_context "
        + json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str),
        flush=True,
    )


def _return_quote_context(
    quote_ctx: Any,
    account_id: str,
    context: dict[str, Any],
) -> tuple[Any, str, dict[str, Any]]:
    _print_quote_context_diagnostics(context)
    return quote_ctx, account_id, context


def _ensure_quote_context(raw: dict[str, Any]) -> tuple[Any, str, dict[str, Any]]:
    owner, explicit_account_id, route, market_route, route_source = _collector_route(raw)
    registry = get_account_registry()

    if market_route == MARKET_DATA_LONGBRIDGE and not explicit_account_id:
        info = get_global_longbridge_quote_context(owner)
        if info is None:
            raise RuntimeError("market_data_longbridge_credentials_required")
        context = {
            "owner_id": owner,
            "account_id": MARKET_DATA_LONGBRIDGE,
            "broker_provider": "longbridge",
            "market_data_account": MARKET_DATA_LONGBRIDGE,
            "market_data_source": str(getattr(info, "source", "longbridge_global") or "longbridge_global"),
        }
        return _return_quote_context(info.quote_ctx, MARKET_DATA_LONGBRIDGE, context)

    if market_route == MARKET_DATA_PUBLIC and not explicit_account_id:
        raise RuntimeError("market_data_public_unsupported_for_option_collector")

    account_id = route.execution_account_id if market_route == MARKET_DATA_EXECUTION else market_route
    try:
        qctx, _tctx, aid = registry.ensure_contexts(
            account_id,
            owner_id=owner,
            allow_non_default=True,
            allow_manual_reconnect=True,
        )
    except TypeError as exc:
        # Keep lightweight registry doubles and older integrations compatible.
        error_text = str(exc)
        if not any(name in error_text for name in ("allow_non_default", "allow_manual_reconnect")):
            raise
        if "allow_manual_reconnect" in error_text and "allow_non_default" not in error_text:
            qctx, _tctx, aid = registry.ensure_contexts(
                account_id,
                owner_id=owner,
                allow_non_default=True,
            )
        else:
            qctx, _tctx, aid = registry.ensure_contexts(account_id, owner_id=owner)
    except Exception as exc:
        # A spawned worker can be unable to decrypt DPAPI-backed account
        # records even though the API process has the same account loaded.
        # For a persisted Longbridge account, use the owner-scoped user-env
        # credentials through the read-only global quote context. This keeps
        # the market-data route intact and never creates a trade context.
        if "account_not_found" not in str(exc).lower():
            raise
        provider = _persisted_account_provider(owner, account_id)
        if provider not in {"longbridge", "longport"}:
            raise
        info = get_global_longbridge_quote_context(owner)
        if info is None:
            raise
        context = {
            "owner_id": owner,
            "account_id": account_id,
            "broker_provider": "longbridge",
            "market_data_account": market_route,
            "market_data_source": f"{str(getattr(info, 'source', 'longbridge_global') or 'longbridge_global')}:account_fallback",
        }
        return _return_quote_context(info.quote_ctx, str(account_id), context)
    broker = None
    try:
        rec = registry.get_account_record(aid, owner_id=owner)
        broker = str(getattr(rec, "broker_provider", "") or "").strip().lower() or None
    except Exception:
        broker = None
    if not broker:
        broker = str(os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_BROKER_PROVIDER") or raw.get("broker_provider") or "").strip().lower() or None
    context = {
        "owner_id": owner,
        "account_id": aid,
        "broker_provider": broker,
        "market_data_account": market_route,
        "market_data_source": route_source,
    }
    return _return_quote_context(qctx, aid, context)


def _sleep_seconds(raw: dict[str, Any], now_et: datetime) -> float:
    poll = max(5.0, float(raw.get("poll_seconds") or 60))
    if poll >= 60:
        next_minute = (now_et + timedelta(minutes=1)).replace(second=0, microsecond=0)
        return max(1.0, min(poll, (next_minute - now_et).total_seconds()))
    return poll


def run_loop(config_path: str = CONFIG_FILE) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    _write_pid()
    _append_event({"event": "collector_started", "config_path": config_path, "pid": os.getpid()})
    raw = load_config(config_path)
    last_error = ""
    chain_caches: dict[str, dict[str, Any]] = {}
    while not _should_stop():
        loop_started_perf = time.perf_counter()
        loop_started = datetime.now(_UTC)
        now_et = loop_started.astimezone(_ET)
        active_context: dict[str, Any] = {}
        collector_timings_ms: dict[str, float] = {}
        collection_started_perf: float | None = None
        summary_started_perf: float | None = None
        try:
            raw = load_config(config_path)
            if not is_collect_window(now_et, raw):
                status = {
                    "status": "idle_outside_collect_window",
                    "collector": "qqq_0dte_quote_collector",
                    "last_error": last_error or None,
                    "provider_quote_timezone": str(raw.get("provider_quote_timezone") or "") or None,
                    "scheduler": _next_window_hint(now_et, raw),
                    # Keep the local minute-capture health visible before the
                    # next session and after the collection window closes.
                    "underlying_minute_capture": _underlying_push_status(),
                    "db_summary": quote_store_summary(str(raw.get("db_path") or DEFAULT_DB_PATH), day_et=now_et.date().isoformat()),
                    "owner_id": str(raw.get("owner_id") or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID") or os.getenv("X_MT_LOCAL_OWNER") or "").strip().lower() or None,
                    "account_id": str(raw.get("account_id") or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_ACCOUNT_ID") or "").strip() or None,
                    "broker_provider": str(raw.get("broker_provider") or "").strip().lower() or None,
                    "request_usage": request_usage_summary(raw, now_et=now_et),
                }
                try:
                    route_owner, explicit_account_id, route, market_route, route_source = _collector_route(raw)
                    status.update(
                        {
                            "owner_id": route_owner,
                            "market_data_account": market_route,
                            "market_data_source": route_source,
                            "account_id": explicit_account_id
                            or (route.execution_account_id if market_route == MARKET_DATA_EXECUTION else market_route),
                        }
                    )
                except Exception:
                    pass
                _write_runtime(status)
            else:
                qctx, account_id, context = _ensure_quote_context(raw)
                active_context = dict(context)
                underlying_capture = _ensure_underlying_minute_push(qctx, raw)
                usage_before = request_usage_summary(raw, now_et=now_et)
                effective_raw = apply_quota_degradation(raw, usage_before)
                effective_raw["account_id"] = account_id
                effective_raw["broker_provider"] = context["broker_provider"]
                collection_started_perf = time.perf_counter()
                result = collect_universe_once(effective_raw, quote_ctx=qctx, now_et=now_et, chain_caches=chain_caches)
                collector_timings_ms["collection"] = round((time.perf_counter() - collection_started_perf) * 1000.0, 3)
                last_error = ""
                usage = request_usage_summary(raw, now_et=now_et)
                summary_started_perf = time.perf_counter()
                try:
                    db_summary = quote_store_summary(
                        str(raw.get("db_path") or DEFAULT_DB_PATH),
                        day_et=now_et.date().isoformat(),
                    )
                finally:
                    collector_timings_ms["daily_summary"] = round((time.perf_counter() - summary_started_perf) * 1000.0, 3)
                status = {
                    "collector": "qqq_0dte_quote_collector",
                    "last_loop_at": loop_started.isoformat(),
                    "loop_duration_seconds": round(time.perf_counter() - loop_started_perf, 3),
                    "provider_quote_timezone": str(raw.get("provider_quote_timezone") or "") or None,
                    **context,
                    "account_id": account_id,
                    **result,
                    "underlying_minute_capture": underlying_capture,
                    "request_usage": usage,
                    "quota_degraded_underlyings": effective_raw.get("quota_degraded_underlyings") or [],
                    "db_summary": db_summary,
                    "collector_timings_ms": dict(collector_timings_ms),
                }
                runtime_write_started = time.perf_counter()
                _write_runtime(status, force=True)
                collector_timings_ms["runtime_status_write"] = round((time.perf_counter() - runtime_write_started) * 1000.0, 3)
                _append_event({
                    "event": "collect_once",
                    **{k: v for k, v in result.items() if k not in {"db"}},
                    "collector_timings_ms": {
                        **collector_timings_ms,
                        "loop_before_event_write": round((time.perf_counter() - loop_started_perf) * 1000.0, 3),
                    },
                })
        except Exception as e:
            last_error = str(e)
            if collection_started_perf is not None and "collection" not in collector_timings_ms:
                collector_timings_ms["collection"] = round((time.perf_counter() - collection_started_perf) * 1000.0, 3)
            if summary_started_perf is not None and "daily_summary" not in collector_timings_ms:
                collector_timings_ms["daily_summary"] = round((time.perf_counter() - summary_started_perf) * 1000.0, 3)
            if not active_context:
                try:
                    route_owner, explicit_account_id, route, market_route, route_source = _collector_route(raw)
                    active_context = {
                        "owner_id": route_owner,
                        "account_id": explicit_account_id
                        or (route.execution_account_id if market_route == MARKET_DATA_EXECUTION else market_route),
                        "broker_provider": "longbridge"
                        if market_route == MARKET_DATA_LONGBRIDGE
                        else str(raw.get("broker_provider") or "").strip().lower() or None,
                        "market_data_account": market_route,
                        "market_data_source": route_source,
                    }
                except Exception:
                    pass
            if is_broker_connect_error(e):
                try:
                    account_id = str(
                        active_context.get("account_id")
                        or raw.get("account_id")
                        or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_ACCOUNT_ID")
                        or ""
                    ).strip() or None
                    owner = str(
                        active_context.get("owner_id")
                        or raw.get("owner_id")
                        or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID")
                        or os.getenv("X_MT_LOCAL_OWNER")
                        or ""
                    ).strip().lower() or None
                    if account_id and account_id != MARKET_DATA_LONGBRIDGE:
                        get_account_registry().mark_broker_connect_error(e, account_id=account_id, owner_id=owner)
                except Exception:
                    pass
            payload = {
                "status": "error",
                "collector": "qqq_0dte_quote_collector",
                "error": last_error,
                "last_loop_at": loop_started.isoformat(),
                "provider_quote_timezone": str(raw.get("provider_quote_timezone") or "") or None,
                "underlying_minute_capture": _underlying_push_status(),
                "owner_id": str(
                    active_context.get("owner_id")
                    or raw.get("owner_id")
                    or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID")
                    or os.getenv("X_MT_LOCAL_OWNER")
                    or ""
                ).strip().lower() or None,
                "account_id": str(
                    active_context.get("account_id")
                    or raw.get("account_id")
                    or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_ACCOUNT_ID")
                    or ""
                ).strip() or None,
                "broker_provider": str(
                    active_context.get("broker_provider")
                    or raw.get("broker_provider")
                    or ""
                ).strip().lower() or None,
                "market_data_account": active_context.get("market_data_account"),
                "market_data_source": active_context.get("market_data_source"),
                "collector_timings_ms": dict(collector_timings_ms),
            }
            runtime_write_started = time.perf_counter()
            _write_runtime(payload, force=True)
            collector_timings_ms["runtime_status_write"] = round((time.perf_counter() - runtime_write_started) * 1000.0, 3)
            _append_event({
                "event": "collector_error",
                "error": last_error,
                "collector_timings_ms": {
                    **collector_timings_ms,
                    "loop_before_event_write": round((time.perf_counter() - loop_started_perf) * 1000.0, 3),
                },
            })
        end = time.monotonic() + _sleep_seconds(raw, datetime.now(_UTC).astimezone(_ET))
        while time.monotonic() < end and not _should_stop():
            time.sleep(min(1.0, max(0.1, end - time.monotonic())))
    _append_event({"event": "collector_stopped", "pid": os.getpid()})
    _remove_pid()
    _remove_file(STOP_FILE)
    _remove_file(RUNTIME_FILE)


def _parse_worker_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the QQQ 0DTE quote collector worker.")
    parser.add_argument("--config", dest="config_path", default="", help="collector config path")
    parser.add_argument("--owner-id", dest="owner_id", default="", help="owner scope for broker context")
    # The watchdog includes this marker so process discovery can prove that a
    # process belongs to the same owner-scoped runtime directory. The state
    # directory itself is supplied through the environment before import.
    parser.add_argument("--state-dir", dest="state_dir", default="", help=argparse.SUPPRESS)
    args, _unknown = parser.parse_known_args(argv)
    return args


def main() -> None:
    args = _parse_worker_args()
    if args.owner_id:
        os.environ["QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID"] = str(args.owner_id).strip().lower()
        os.environ["X_MT_LOCAL_OWNER"] = str(args.owner_id).strip().lower()
    if args.state_dir:
        configured_state_dir = os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR") or ""
        if not configured_state_dir or os.path.normcase(os.path.abspath(configured_state_dir)) != os.path.normcase(os.path.abspath(args.state_dir)):
            print("[qqq_0dte_quote_collector] state-dir does not match the inherited runtime scope.", file=sys.stderr)
            raise SystemExit(2)
    _acquire_process_singleton_or_exit()
    path = args.config_path or os.getenv("QQQ_0DTE_QUOTE_COLLECTOR_CONFIG") or CONFIG_FILE
    try:
        run_loop(path)
    finally:
        _release_process_singleton()


if __name__ == "__main__":
    main()
