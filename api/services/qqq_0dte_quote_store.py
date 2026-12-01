from __future__ import annotations

import json
import hashlib
import math
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable


ROOT = os.path.abspath(
    os.getenv("MULTITRADING_ROOT")
    or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
DEFAULT_DATA_DIR = os.path.join(ROOT, "data", "option_quotes")
DEFAULT_DB_PATH = os.path.join(DEFAULT_DATA_DIR, "multi_underlying_0dte_quotes.sqlite3")
LEGACY_DB_PATH = os.path.join(DEFAULT_DATA_DIR, "qqq_0dte_quotes.sqlite3")

# A small offset is expected when a provider timestamp and the local collector
# clock cross a second boundary. Larger negative ages remain a data-quality
# failure. Collection, live quality checks and replay import this one value.
PROVIDER_FUTURE_TOLERANCE_SECONDS = 2.0
PRIORITY_DEPTH_OBSERVATION_SOURCE = "priority_depth_request_receipt"
DIRECT_DEPTH_OBSERVATION_SOURCE = "direct_depth_request_receipt"
COMPLETE_DEPTH_REFRESH_OUTCOME = "two_sided_refreshed"


def _db_path(path: str | None = None) -> str:
    if path:
        resolved = os.path.abspath(path)
        # Existing deployments may still pass the old default explicitly.
        # Keep that path readable during the filename migration.
        if os.path.basename(resolved).lower() == os.path.basename(LEGACY_DB_PATH).lower() and not os.path.exists(resolved):
            return os.path.abspath(DEFAULT_DB_PATH)
        return resolved
    if not os.path.exists(DEFAULT_DB_PATH) and os.path.exists(LEGACY_DB_PATH):
        return os.path.abspath(LEGACY_DB_PATH)
    return os.path.abspath(DEFAULT_DB_PATH)


def connect(path: str | None = None) -> sqlite3.Connection:
    db = _db_path(path)
    parent = os.path.dirname(db)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    init_db(conn)
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS option_quote_snapshots (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts_utc TEXT NOT NULL,
          ts_et TEXT NOT NULL,
          minute_et TEXT NOT NULL,
          underlying TEXT NOT NULL,
          underlying_price REAL,
          option_symbol TEXT NOT NULL,
          contract_key TEXT,
          product_class TEXT,
          multiplier INTEGER,
          expiry TEXT NOT NULL,
          right TEXT NOT NULL,
          strike REAL NOT NULL,
          bid REAL,
          ask REAL,
          last REAL,
          mid REAL,
          bid_size REAL,
          ask_size REAL,
          volume REAL,
          open_interest REAL,
          iv REAL,
          delta REAL,
          gamma REAL,
          theta REAL,
          vega REAL,
          quote_source TEXT,
          bid_source TEXT,
          ask_source TEXT,
          stale INTEGER NOT NULL DEFAULT 0,
          provider_quote_ts_utc TEXT,
          provider_timestamp_timezone TEXT,
          provider_timestamp_status TEXT,
          provider_timestamp_timezone_unknown INTEGER NOT NULL DEFAULT 0,
          provider_timestamp_missing INTEGER NOT NULL DEFAULT 0,
          provider_clock_offset_seconds REAL,
          collector_received_ts_utc TEXT,
          quote_age_seconds REAL,
          quote_age_source TEXT,
          quote_quality_status TEXT,
          quote_observed_at_utc TEXT,
          quote_observation_source TEXT,
          depth_refresh_reason TEXT,
          depth_refresh_outcome TEXT,
          priority_depth_refresh_reason TEXT,
          priority_depth_refresh_outcome TEXT,
          trade_status TEXT,
          turnover REAL,
          contract_size REAL,
          greek_source TEXT,
          stale_reason TEXT,
          collection_cycle_id TEXT,
          request_id TEXT,
          request_attempt INTEGER,
          request_duration_ms REAL,
          request_retry_count INTEGER,
          request_timeout_count INTEGER,
          request_rate_limit_wait_ms REAL,
          request_rate_limited INTEGER NOT NULL DEFAULT 0,
          request_priority TEXT,
          request_kind TEXT,
          request_batch_size INTEGER,
          chain_snapshot_id TEXT,
          chain_snapshot_version INTEGER,
          raw_json TEXT,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(ts_utc, option_symbol)
        );

        CREATE INDEX IF NOT EXISTS idx_option_quote_snapshots_minute
          ON option_quote_snapshots(minute_et, underlying);
        CREATE INDEX IF NOT EXISTS idx_option_quote_snapshots_symbol
          ON option_quote_snapshots(option_symbol, ts_utc);
        CREATE INDEX IF NOT EXISTS idx_option_quote_snapshots_expiry
          ON option_quote_snapshots(expiry, right, strike);
        CREATE TABLE IF NOT EXISTS collector_collection_cycles (
          collection_cycle_id TEXT PRIMARY KEY,
          owner_id TEXT,
          started_at_utc TEXT NOT NULL,
          started_at_et TEXT,
          finished_at_utc TEXT,
          status TEXT NOT NULL DEFAULT 'running',
          configured_underlyings INTEGER,
          enabled_underlyings INTEGER,
          collected_underlyings INTEGER,
          idle_underlyings INTEGER,
          error_underlyings INTEGER,
          symbols_targeted INTEGER,
          symbols_collected INTEGER,
          real_bid_ask_symbols INTEGER,
          priced_symbols INTEGER,
          missing_symbols INTEGER,
          request_calls INTEGER NOT NULL DEFAULT 0,
          request_successes INTEGER NOT NULL DEFAULT 0,
          request_retries INTEGER NOT NULL DEFAULT 0,
          request_timeouts INTEGER NOT NULL DEFAULT 0,
          request_failures INTEGER NOT NULL DEFAULT 0,
          request_rate_limited INTEGER NOT NULL DEFAULT 0,
          request_provider_rate_limited INTEGER NOT NULL DEFAULT 0,
          request_local_throttle_wait_ms REAL NOT NULL DEFAULT 0,
          request_queue_wait_ms_total REAL NOT NULL DEFAULT 0,
          request_rate_limit_wait_ms REAL NOT NULL DEFAULT 0,
          request_duration_ms_total REAL NOT NULL DEFAULT 0,
          request_duration_ms_max REAL NOT NULL DEFAULT 0,
          chain_snapshot_ids_json TEXT,
          health_json TEXT,
          error TEXT,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_collector_cycles_started
          ON collector_collection_cycles(started_at_utc, status);

        CREATE TABLE IF NOT EXISTS collector_request_events (
          request_id TEXT NOT NULL,
          attempt INTEGER NOT NULL,
          collection_cycle_id TEXT NOT NULL,
          owner_id TEXT,
          label TEXT NOT NULL,
          started_at_utc TEXT NOT NULL,
          finished_at_utc TEXT NOT NULL,
          duration_ms REAL NOT NULL,
          rate_limit_wait_ms REAL NOT NULL DEFAULT 0,
          local_throttle_wait_ms REAL NOT NULL DEFAULT 0,
          shared_budget_wait_ms REAL NOT NULL DEFAULT 0,
          queue_wait_ms REAL NOT NULL DEFAULT 0,
          outcome TEXT NOT NULL,
          rate_limited INTEGER NOT NULL DEFAULT 0,
          provider_rate_limited INTEGER NOT NULL DEFAULT 0,
          provider_name TEXT,
          account_id TEXT,
          request_context TEXT,
          request_kind TEXT,
          request_priority TEXT,
          batch_size INTEGER,
          response_rows INTEGER,
          provider_status_code INTEGER,
          retry_count INTEGER NOT NULL DEFAULT 0,
          timeout_count INTEGER NOT NULL DEFAULT 0,
          error_type TEXT,
          error TEXT,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (request_id, attempt)
        );

        CREATE INDEX IF NOT EXISTS idx_collector_request_cycle
          ON collector_request_events(collection_cycle_id, started_at_utc);
        CREATE INDEX IF NOT EXISTS idx_collector_request_label
          ON collector_request_events(label, outcome);

        CREATE TABLE IF NOT EXISTS collector_chain_snapshots (
          chain_snapshot_id TEXT PRIMARY KEY,
          collection_cycle_id TEXT NOT NULL,
          owner_id TEXT,
          snapshot_version INTEGER NOT NULL,
          cache_key TEXT NOT NULL,
          underlying TEXT NOT NULL,
          expiry TEXT NOT NULL,
          standard_only INTEGER NOT NULL DEFAULT 0,
          loaded_at_utc TEXT NOT NULL,
          row_count INTEGER NOT NULL DEFAULT 0,
          content_sha256 TEXT NOT NULL,
          source_request_id TEXT,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          UNIQUE(owner_id, cache_key, snapshot_version)
        );

        CREATE INDEX IF NOT EXISTS idx_collector_chain_cache
          ON collector_chain_snapshots(cache_key, snapshot_version);
        CREATE INDEX IF NOT EXISTS idx_collector_chain_cycle
          ON collector_chain_snapshots(collection_cycle_id, loaded_at_utc);

        CREATE TABLE IF NOT EXISTS collector_depth_requests (
          request_id TEXT PRIMARY KEY,
          owner_id TEXT,
          account_id TEXT,
          broker_provider TEXT,
          underlying TEXT NOT NULL,
          expiry TEXT NOT NULL,
          option_symbol TEXT NOT NULL,
          leg_role TEXT,
          priority INTEGER NOT NULL DEFAULT 100,
          request_reason TEXT NOT NULL,
          requested_at_utc TEXT NOT NULL,
          deadline_at_utc TEXT,
          status TEXT NOT NULL DEFAULT 'pending',
          attempt_count INTEGER NOT NULL DEFAULT 0,
          collection_cycle_id TEXT,
          fulfilled_at_utc TEXT,
          last_error TEXT,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_depth_requests_pending
          ON collector_depth_requests(owner_id, underlying, expiry, status, priority, requested_at_utc);
        CREATE INDEX IF NOT EXISTS idx_depth_requests_symbol
          ON collector_depth_requests(owner_id, option_symbol, requested_at_utc);

        CREATE TABLE IF NOT EXISTS option_minute_bars (
          minute_et TEXT NOT NULL,
          option_symbol TEXT NOT NULL,
          underlying TEXT NOT NULL,
          expiry TEXT NOT NULL,
          right TEXT NOT NULL,
          strike REAL NOT NULL,
          underlying_open REAL,
          underlying_high REAL,
          underlying_low REAL,
          underlying_close REAL,
          last_open REAL,
          last_high REAL,
          last_low REAL,
          last_close REAL,
          bid_open REAL,
          bid_high REAL,
          bid_low REAL,
          bid_close REAL,
          ask_open REAL,
          ask_high REAL,
          ask_low REAL,
          ask_close REAL,
          mid_open REAL,
          mid_high REAL,
          mid_low REAL,
          mid_close REAL,
          volume REAL,
          open_interest REAL,
          samples INTEGER NOT NULL DEFAULT 0,
          real_bid_ask_samples INTEGER NOT NULL DEFAULT 0,
          first_ts_utc TEXT NOT NULL,
          last_ts_utc TEXT NOT NULL,
          quote_source TEXT,
          stale INTEGER NOT NULL DEFAULT 0,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (minute_et, option_symbol)
        );

        CREATE INDEX IF NOT EXISTS idx_option_minute_bars_symbol
          ON option_minute_bars(option_symbol, minute_et);
        CREATE INDEX IF NOT EXISTS idx_option_minute_bars_expiry
          ON option_minute_bars(expiry, right, strike);

        CREATE TABLE IF NOT EXISTS dte_contract_manifests (
          manifest_id TEXT NOT NULL,
          owner_id TEXT NOT NULL,
          session_date TEXT NOT NULL,
          dte INTEGER NOT NULL,
          expiry TEXT NOT NULL,
          option_symbol TEXT NOT NULL,
          right TEXT NOT NULL,
          strike REAL NOT NULL,
          reason TEXT NOT NULL,
          expected_session_minutes INTEGER NOT NULL DEFAULT 390,
          manifest_scope TEXT NOT NULL DEFAULT 'discovery',
          is_core INTEGER NOT NULL DEFAULT 0,
          manifest_status TEXT NOT NULL DEFAULT 'active',
          active_from TEXT,
          active_until TEXT,
          frozen_at TEXT,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY (manifest_id, option_symbol),
          UNIQUE(owner_id, session_date, dte, expiry, option_symbol)
        );

        CREATE INDEX IF NOT EXISTS idx_dte_manifest_scope
          ON dte_contract_manifests(owner_id, session_date, dte, expiry);
        CREATE INDEX IF NOT EXISTS idx_dte_manifest_symbol
          ON dte_contract_manifests(option_symbol, session_date);
        """
    )
    for column, definition in (
        ("contract_key", "TEXT"),
        ("product_class", "TEXT"),
        ("multiplier", "INTEGER"),
        ("provider_quote_ts_utc", "TEXT"),
        ("provider_timestamp_timezone", "TEXT"),
        ("provider_timestamp_status", "TEXT"),
        ("provider_timestamp_timezone_unknown", "INTEGER NOT NULL DEFAULT 0"),
        ("provider_timestamp_missing", "INTEGER NOT NULL DEFAULT 0"),
        ("provider_clock_offset_seconds", "REAL"),
        ("collector_received_ts_utc", "TEXT"),
        ("quote_age_seconds", "REAL"),
        ("quote_age_source", "TEXT"),
        ("quote_quality_status", "TEXT"),
        ("quote_observed_at_utc", "TEXT"),
        ("quote_observation_source", "TEXT"),
        ("depth_refresh_reason", "TEXT"),
        ("depth_refresh_outcome", "TEXT"),
        ("priority_depth_refresh_reason", "TEXT"),
        ("priority_depth_refresh_outcome", "TEXT"),
        ("trade_status", "TEXT"),
        ("turnover", "REAL"),
        ("contract_size", "REAL"),
        ("greek_source", "TEXT"),
        ("stale_reason", "TEXT"),
        ("collection_cycle_id", "TEXT"),
        ("request_id", "TEXT"),
        ("request_attempt", "INTEGER"),
        ("request_duration_ms", "REAL"),
        ("request_retry_count", "INTEGER"),
        ("request_timeout_count", "INTEGER"),
        ("request_rate_limit_wait_ms", "REAL"),
        ("request_rate_limited", "INTEGER NOT NULL DEFAULT 0"),
        ("request_priority", "TEXT"),
        ("request_kind", "TEXT"),
        ("request_batch_size", "INTEGER"),
        ("chain_snapshot_id", "TEXT"),
        ("chain_snapshot_version", "INTEGER"),
    ):
        try:
            conn.execute(f"ALTER TABLE option_quote_snapshots ADD COLUMN {column} {definition}")
        except sqlite3.OperationalError:
            pass
    for table in (
        "collector_collection_cycles",
        "collector_request_events",
        "collector_chain_snapshots",
    ):
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN owner_id TEXT")
        except sqlite3.OperationalError:
            pass
    for column, definition in (
        ("request_provider_rate_limited", "INTEGER NOT NULL DEFAULT 0"),
        ("request_local_throttle_wait_ms", "REAL NOT NULL DEFAULT 0"),
        ("request_queue_wait_ms_total", "REAL NOT NULL DEFAULT 0"),
    ):
        try:
            conn.execute(f"ALTER TABLE collector_collection_cycles ADD COLUMN {column} {definition}")
        except sqlite3.OperationalError:
            pass
    for column, definition in (
        ("local_throttle_wait_ms", "REAL NOT NULL DEFAULT 0"),
        ("shared_budget_wait_ms", "REAL NOT NULL DEFAULT 0"),
        ("queue_wait_ms", "REAL NOT NULL DEFAULT 0"),
        ("provider_rate_limited", "INTEGER NOT NULL DEFAULT 0"),
        ("provider_name", "TEXT"),
        ("account_id", "TEXT"),
        ("request_context", "TEXT"),
        ("request_kind", "TEXT"),
        ("request_priority", "TEXT"),
        ("batch_size", "INTEGER"),
        ("response_rows", "INTEGER"),
        ("provider_status_code", "INTEGER"),
        ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
        ("timeout_count", "INTEGER NOT NULL DEFAULT 0"),
    ):
        try:
            conn.execute(f"ALTER TABLE collector_request_events ADD COLUMN {column} {definition}")
        except sqlite3.OperationalError:
            pass
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_collector_cycles_owner_started "
        "ON collector_collection_cycles(owner_id, started_at_utc)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_collector_requests_owner_cycle "
        "ON collector_request_events(owner_id, collection_cycle_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_collector_chain_owner_cycle "
        "ON collector_chain_snapshots(owner_id, collection_cycle_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_depth_requests_owner_status "
        "ON collector_depth_requests(owner_id, status, requested_at_utc)"
    )
    # This index depends on columns added to pre-existing quote stores above.
    # Creating it after the ALTER loop keeps older SQLite files readable while
    # still indexing newly written telemetry references.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_option_quote_snapshots_cycle "
        "ON option_quote_snapshots(collection_cycle_id, chain_snapshot_id)"
    )
    # The manifest table was introduced after the quote store went into
    # production.  CREATE IF NOT EXISTS above handles new and existing files;
    # this additive check also keeps partially migrated files readable.
    manifest_columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(dte_contract_manifests)").fetchall()
    }
    for column, definition in (
        ("manifest_id", "TEXT"),
        ("owner_id", "TEXT"),
        ("session_date", "TEXT"),
        ("dte", "INTEGER"),
        ("expiry", "TEXT"),
        ("option_symbol", "TEXT"),
        ("right", "TEXT"),
        ("strike", "REAL"),
        ("reason", "TEXT"),
        ("expected_session_minutes", "INTEGER NOT NULL DEFAULT 390"),
        ("manifest_scope", "TEXT NOT NULL DEFAULT 'discovery'"),
        ("is_core", "INTEGER NOT NULL DEFAULT 0"),
        ("manifest_status", "TEXT NOT NULL DEFAULT 'active'"),
        ("active_from", "TEXT"),
        ("active_until", "TEXT"),
        ("frozen_at", "TEXT"),
        ("created_at", "TEXT"),
        ("updated_at", "TEXT"),
    ):
        if column not in manifest_columns:
            try:
                conn.execute(f"ALTER TABLE dte_contract_manifests ADD COLUMN {column} {definition}")
            except sqlite3.OperationalError:
                # A concurrent initializer may have added the column first.
                pass
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dte_manifest_scope "
        "ON dte_contract_manifests(owner_id, session_date, dte, expiry)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dte_manifest_symbol "
        "ON dte_contract_manifests(option_symbol, session_date)"
    )
    conn.commit()


def _normalize_manifest_owner(owner_id: Any) -> str:
    owner = str(owner_id or "").strip().lower()
    if not owner:
        raise ValueError("owner_id is required")
    return owner


def _normalize_manifest_scope(
    *, owner_id: Any, session_date: Any, dte: Any, expiry: Any
) -> tuple[str, str, int, str]:
    owner = _normalize_manifest_owner(owner_id)
    session = str(session_date or "").strip()
    if not session:
        raise ValueError("session_date is required")
    try:
        parsed_session = date.fromisoformat(session)
    except (TypeError, ValueError) as exc:
        raise ValueError("session_date must be YYYY-MM-DD") from exc
    normalized_session = parsed_session.isoformat()
    try:
        normalized_dte = int(dte)
    except (TypeError, ValueError) as exc:
        raise ValueError("dte must be an integer") from exc
    if normalized_dte < 0:
        raise ValueError("dte must be non-negative")
    normalized_expiry = str(expiry or "").strip()
    if not normalized_expiry:
        raise ValueError("expiry is required")
    return owner, normalized_session, normalized_dte, normalized_expiry


def _manifest_id_for_scope(owner_id: str, session_date: str, dte: int, expiry: str) -> str:
    scope = f"{owner_id}|{session_date}|{int(dte)}|{expiry}"
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24]
    return f"dte_manifest_{digest}"


def _normalize_manifest_contract(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError("contracts must contain objects")
    symbol = str(item.get("option_symbol") or item.get("symbol") or "").strip()
    if not symbol:
        raise ValueError("option_symbol is required")
    right = str(item.get("right") or "").strip().upper()
    if right not in {"C", "P"}:
        raise ValueError(f"right must be C or P for {symbol}")
    try:
        strike = float(item.get("strike"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"strike must be numeric for {symbol}") from exc
    if not math.isfinite(strike) or strike <= 0:
        raise ValueError(f"strike must be positive for {symbol}")
    reason = str(item.get("reason") or "").strip()
    if not reason:
        raise ValueError(f"reason is required for {symbol}")
    raw_core = item.get("is_core", False)
    if isinstance(raw_core, str):
        normalized_core = raw_core.strip().lower() in {"1", "true", "yes", "y", "core", "strategy_core"}
    else:
        normalized_core = bool(raw_core)
    return {
        "option_symbol": symbol,
        "right": right,
        "strike": strike,
        "reason": reason,
        "manifest_scope": str(item.get("manifest_scope") or "").strip().lower() or None,
        "is_core": normalized_core,
        "manifest_status": str(item.get("manifest_status") or item.get("status") or "").strip().lower() or None,
        "active_from": item.get("active_from"),
        "active_until": item.get("active_until"),
        "frozen_at": item.get("frozen_at"),
    }


def _normalize_manifest_status(value: Any) -> str:
    status = str(value or "active").strip().lower()
    if status not in {"draft", "active", "frozen", "published", "superseded", "retired"}:
        raise ValueError("manifest_status must be draft, active, frozen, published, superseded, or retired")
    return status


def _normalize_manifest_scope_name(value: Any) -> str:
    scope = str(value or "discovery").strip().lower()
    if scope not in {"discovery", "core", "strategy_core", "worker", "legacy"}:
        raise ValueError("manifest_scope must be discovery, core, strategy_core, worker, or legacy")
    return scope


def _normalize_manifest_timestamp(value: Any, field: str) -> str | None:
    if value in (None, ""):
        return None
    raw = str(value).strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be an ISO date or datetime") from exc
    if parsed.tzinfo is None:
        return parsed.date().isoformat() if "T" not in raw else parsed.isoformat()
    return parsed.astimezone(timezone.utc).isoformat()


def upsert_dte_contract_manifest(
    *,
    owner_id: str,
    session_date: str,
    dte: int,
    expiry: str,
    contracts: Iterable[dict[str, Any]],
    expected_session_minutes: int = 390,
    manifest_id: str | None = None,
    replace: bool = True,
    manifest_scope: str = "discovery",
    is_core: bool = False,
    manifest_status: str = "active",
    active_from: Any = None,
    active_until: Any = None,
    frozen_at: Any = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """Upsert the selected contracts for one owner/session/DTE/expiry scope.

    A stable manifest id makes repeated collector writes idempotent.  With the
    default ``replace=True``, the supplied list is the complete membership for
    the scope, so a contract no longer selected is removed atomically.
    """
    owner, session, normalized_dte, normalized_expiry = _normalize_manifest_scope(
        owner_id=owner_id, session_date=session_date, dte=dte, expiry=expiry
    )
    try:
        expected_minutes = int(expected_session_minutes)
    except (TypeError, ValueError) as exc:
        raise ValueError("expected_session_minutes must be an integer") from exc
    if expected_minutes <= 0:
        raise ValueError("expected_session_minutes must be positive")
    normalized_scope = _normalize_manifest_scope_name(manifest_scope)
    normalized_core = bool(is_core) or normalized_scope in {"core", "strategy_core"}
    normalized_status = _normalize_manifest_status(manifest_status)
    normalized_active_from = _normalize_manifest_timestamp(active_from, "active_from")
    normalized_active_until = _normalize_manifest_timestamp(active_until, "active_until")
    normalized_frozen_at = _normalize_manifest_timestamp(frozen_at, "frozen_at")
    normalized_contracts = [_normalize_manifest_contract(item) for item in contracts]
    by_symbol: dict[str, dict[str, Any]] = {}
    for contract in normalized_contracts:
        by_symbol[contract["option_symbol"]] = contract
    normalized_contracts = [by_symbol[symbol] for symbol in sorted(by_symbol)]
    stable_id = str(manifest_id or "").strip() or _manifest_id_for_scope(
        owner, session, normalized_dte, normalized_expiry
    )
    for contract in normalized_contracts:
        contract["manifest_scope"] = _normalize_manifest_scope_name(
            contract.get("manifest_scope") or normalized_scope
        )
        contract["is_core"] = bool(contract.get("is_core") or normalized_core or contract["manifest_scope"] in {"core", "strategy_core"})
        contract["manifest_status"] = _normalize_manifest_status(
            contract.get("manifest_status") or normalized_status
        )
        contract["active_from"] = _normalize_manifest_timestamp(
            contract.get("active_from") or normalized_active_from, "active_from"
        )
        contract["active_until"] = _normalize_manifest_timestamp(
            contract.get("active_until") or normalized_active_until, "active_until"
        )
        contract["frozen_at"] = _normalize_manifest_timestamp(
            contract.get("frozen_at") or normalized_frozen_at, "frozen_at"
        )
    now = datetime.now(timezone.utc).isoformat()
    with closing(connect(db_path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if replace:
            conn.execute(
                "DELETE FROM dte_contract_manifests "
                "WHERE owner_id = ? AND session_date = ? AND dte = ? AND expiry = ?",
                (owner, session, normalized_dte, normalized_expiry),
            )
        for contract in normalized_contracts:
            conn.execute(
                """
                INSERT INTO dte_contract_manifests (
                  manifest_id, owner_id, session_date, dte, expiry,
                  option_symbol, right, strike, reason,
                  expected_session_minutes, manifest_scope, is_core, manifest_status,
                  active_from, active_until, frozen_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(owner_id, session_date, dte, expiry, option_symbol)
                DO UPDATE SET
                  manifest_id = excluded.manifest_id,
                  right = excluded.right,
                  strike = excluded.strike,
                  reason = excluded.reason,
                  expected_session_minutes = excluded.expected_session_minutes,
                  manifest_scope = excluded.manifest_scope,
                  is_core = excluded.is_core,
                  manifest_status = excluded.manifest_status,
                  active_from = excluded.active_from,
                  active_until = excluded.active_until,
                  frozen_at = excluded.frozen_at,
                  updated_at = excluded.updated_at
                """,
                (
                    stable_id,
                    owner,
                    session,
                    normalized_dte,
                    normalized_expiry,
                    contract["option_symbol"],
                    contract["right"],
                    contract["strike"],
                    contract["reason"],
                    expected_minutes,
                    contract["manifest_scope"],
                    int(contract["is_core"]),
                    contract["manifest_status"],
                    contract["active_from"],
                    contract["active_until"],
                    contract["frozen_at"],
                    now,
                    now,
                ),
            )
        conn.commit()
    return read_dte_contract_manifest(
        owner_id=owner,
        session_date=session,
        dte=normalized_dte,
        expiry=normalized_expiry,
        db_path=db_path,
    ) or {
        "manifest_id": stable_id,
        "owner_id": owner,
        "session_date": session,
        "dte": normalized_dte,
        "expiry": normalized_expiry,
        "expected_session_minutes": expected_minutes,
        "manifest_scope": normalized_scope,
        "is_core": normalized_core,
        "manifest_status": normalized_status,
        "contracts": [],
    }


def read_dte_contract_manifest(
    *,
    owner_id: str,
    session_date: str,
    dte: int,
    expiry: str,
    manifest_ids: Iterable[str] | None = None,
    db_path: str | None = None,
) -> dict[str, Any] | None:
    """Read one complete manifest, returning ``None`` when it does not exist."""
    owner, session, normalized_dte, normalized_expiry = _normalize_manifest_scope(
        owner_id=owner_id, session_date=session_date, dte=dte, expiry=expiry
    )
    raw_manifest_ids = [manifest_ids] if isinstance(manifest_ids, (str, bytes)) else (manifest_ids or [])
    normalized_ids = sorted({str(value).strip() for value in raw_manifest_ids if str(value).strip()})
    if manifest_ids is not None and not normalized_ids:
        return None
    clauses = ["owner_id = ?", "session_date = ?", "dte = ?", "expiry = ?"]
    params: list[Any] = [owner, session, normalized_dte, normalized_expiry]
    if normalized_ids:
        clauses.append("manifest_id IN ({})".format(",".join("?" for _ in normalized_ids)))
        params.extend(normalized_ids)
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            f"""
            SELECT manifest_id, owner_id, session_date, dte, expiry,
                   option_symbol, right, strike, reason,
                   expected_session_minutes, manifest_scope, is_core,
                   manifest_status, active_from, active_until, frozen_at,
                   created_at, updated_at
            FROM dte_contract_manifests
            WHERE {' AND '.join(clauses)}
            ORDER BY option_symbol
            """,
            tuple(params),
        ).fetchall()
    if not rows:
        return None
    first = rows[0]
    ids = sorted({str(row["manifest_id"]) for row in rows if row["manifest_id"]})
    scopes = sorted({str(row["manifest_scope"] or "discovery").strip().lower() for row in rows})
    statuses = sorted({str(row["manifest_status"] or "active").strip().lower() for row in rows})
    core_rows = [
        row for row in rows
        if bool(row["is_core"]) or str(row["manifest_scope"] or "").strip().lower() in {"core", "strategy_core"}
    ]
    core_contracts = [
        {
            "option_symbol": str(row["option_symbol"]),
            "right": str(row["right"]),
            "strike": float(row["strike"]),
            "reason": str(row["reason"]),
            "manifest_id": str(row["manifest_id"]),
            "expiry": str(row["expiry"]),
            "manifest_scope": str(row["manifest_scope"] or "discovery"),
            "is_core": bool(row["is_core"]),
            "manifest_status": str(row["manifest_status"] or "active"),
        }
        for row in rows
        if bool(row["is_core"]) or str(row["manifest_scope"] or "").strip().lower() in {"core", "strategy_core"}
    ]
    primary_rows = core_rows or list(rows)
    primary_scopes = sorted({str(row["manifest_scope"] or "discovery").strip().lower() for row in primary_rows})
    primary_statuses = sorted({str(row["manifest_status"] or "active").strip().lower() for row in primary_rows})
    status_rank = {"frozen": 0, "published": 1, "active": 2, "draft": 3, "superseded": 4, "retired": 5}
    primary_status = min(primary_statuses, key=lambda value: (status_rank.get(value, 99), value)) if primary_statuses else None
    primary_scope = "core" if core_rows else (primary_scopes[0] if len(primary_scopes) == 1 else None)
    primary_active_from = next((row["active_from"] for row in primary_rows if row["active_from"]), None)
    primary_active_until = next((row["active_until"] for row in primary_rows if row["active_until"]), None)
    primary_frozen_at = next((row["frozen_at"] for row in primary_rows if row["frozen_at"]), None)
    contracts: list[dict[str, Any]] = []
    worker_contracts: list[dict[str, Any]] = []
    for row in rows:
        contract = {
            "option_symbol": str(row["option_symbol"]),
            "right": str(row["right"]),
            "strike": float(row["strike"]),
            "reason": str(row["reason"]),
        }
        scope = str(row["manifest_scope"] or "discovery").strip().lower()
        status = str(row["manifest_status"] or "active").strip().lower()
        if bool(row["is_core"]) or scope != "discovery" or status != "active" or any(row[field] for field in ("active_from", "active_until", "frozen_at")):
            contract.update({
                "manifest_id": str(row["manifest_id"]),
                "expiry": str(row["expiry"]),
                "manifest_scope": scope,
                "is_core": bool(row["is_core"]),
                "manifest_status": status,
                "active_from": row["active_from"],
                "active_until": row["active_until"],
                "frozen_at": row["frozen_at"],
            })
        contracts.append(contract)
        if str(row["manifest_scope"] or "").strip().lower() == "worker":
            worker_contracts.append(contract)
    return {
        "manifest_id": str(first["manifest_id"]),
        "manifest_ids": ids,
        "owner_id": str(first["owner_id"]),
        "session_date": str(first["session_date"]),
        "dte": int(first["dte"]),
        "expiry": str(first["expiry"]),
        "expected_session_minutes": int(first["expected_session_minutes"] or 390),
        # Mixed core/discovery manifests expose the executable core as the
        # primary status. The complete row list remains available below.
        "manifest_scope": primary_scope,
        "is_core": bool(core_contracts),
        "manifest_status": primary_status,
        "authoritative": bool(core_contracts) or bool(set(statuses) & {"frozen", "published"}),
        "active_from": primary_active_from,
        "active_until": primary_active_until,
        "frozen_at": primary_frozen_at,
        "created_at": first["created_at"],
        "updated_at": first["updated_at"],
        "contracts": contracts,
        "core_contracts": core_contracts,
        "worker_contracts": worker_contracts,
    }


def list_dte_contract_manifests(
    *,
    owner_id: str | None = None,
    session_date: str | None = None,
    dte: int | None = None,
    expiry: str | None = None,
    manifest_ids: Iterable[str] | None = None,
    manifest_scope: str | None = None,
    is_core: bool | None = None,
    manifest_status: str | None = None,
    db_path: str | None = None,
) -> list[dict[str, Any]]:
    """List manifests grouped by owner/session/DTE/expiry."""
    clauses: list[str] = []
    params: list[Any] = []
    if owner_id is not None:
        clauses.append("owner_id = ?")
        params.append(_normalize_manifest_owner(owner_id))
    if session_date is not None:
        session = str(session_date).strip()
        try:
            session = date.fromisoformat(session).isoformat()
        except (TypeError, ValueError) as exc:
            raise ValueError("session_date must be YYYY-MM-DD") from exc
        clauses.append("session_date = ?")
        params.append(session)
    if dte is not None:
        try:
            normalized_dte = int(dte)
        except (TypeError, ValueError) as exc:
            raise ValueError("dte must be an integer") from exc
        if normalized_dte < 0:
            raise ValueError("dte must be non-negative")
        clauses.append("dte = ?")
        params.append(normalized_dte)
    if expiry is not None:
        normalized_expiry = str(expiry).strip()
        if not normalized_expiry:
            raise ValueError("expiry must not be empty")
        clauses.append("expiry = ?")
        params.append(normalized_expiry)
    if manifest_ids is not None:
        raw_manifest_ids = [manifest_ids] if isinstance(manifest_ids, (str, bytes)) else manifest_ids
        normalized_ids = sorted({str(value).strip() for value in raw_manifest_ids if str(value).strip()})
        if not normalized_ids:
            return []
        clauses.append("manifest_id IN ({})".format(",".join("?" for _ in normalized_ids)))
        params.extend(normalized_ids)
    if manifest_scope is not None:
        clauses.append("manifest_scope = ?")
        params.append(_normalize_manifest_scope_name(manifest_scope))
    if is_core is not None:
        clauses.append("is_core = ?")
        params.append(int(bool(is_core)))
    if manifest_status is not None:
        clauses.append("manifest_status = ?")
        params.append(_normalize_manifest_status(manifest_status))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with closing(connect(db_path)) as conn:
        rows = conn.execute(
            f"""
            SELECT manifest_id, owner_id, session_date, dte, expiry,
                   option_symbol, right, strike, reason,
                   expected_session_minutes, manifest_scope, is_core,
                   manifest_status, active_from, active_until, frozen_at,
                   created_at, updated_at
            FROM dte_contract_manifests
            {where}
            ORDER BY session_date DESC, dte, expiry, option_symbol
            """,
            tuple(params),
        ).fetchall()
    grouped: dict[tuple[str, str, int, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row["owner_id"]), str(row["session_date"]), int(row["dte"]), str(row["expiry"]))
        manifest = grouped.setdefault(
            key,
            {
                "manifest_id": str(row["manifest_id"]),
                "owner_id": key[0],
                "session_date": key[1],
                "dte": key[2],
                "expiry": key[3],
                "expected_session_minutes": int(row["expected_session_minutes"] or 390),
                "manifest_scope": str(row["manifest_scope"] or "discovery"),
                "is_core": bool(row["is_core"]),
                "manifest_status": str(row["manifest_status"] or "active"),
                "authoritative": bool(row["is_core"]) or str(row["manifest_scope"] or "").strip().lower() in {"core", "strategy_core"} or str(row["manifest_status"] or "").strip().lower() in {"frozen", "published"},
                "active_from": row["active_from"],
                "active_until": row["active_until"],
                "frozen_at": row["frozen_at"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "contracts": [],
                "core_contracts": [],
                "worker_contracts": [],
            },
        )
        contract = {
            "option_symbol": str(row["option_symbol"]),
            "right": str(row["right"]),
            "strike": float(row["strike"]),
            "reason": str(row["reason"]),
        }
        scope = str(row["manifest_scope"] or "discovery").strip().lower()
        status = str(row["manifest_status"] or "active").strip().lower()
        if bool(row["is_core"]) or scope != "discovery" or status != "active" or any(row[field] for field in ("active_from", "active_until", "frozen_at")):
            contract.update({
                "manifest_id": str(row["manifest_id"]),
                "expiry": str(row["expiry"]),
                "manifest_scope": scope,
                "is_core": bool(row["is_core"]),
                "manifest_status": status,
                "active_from": row["active_from"],
                "active_until": row["active_until"],
                "frozen_at": row["frozen_at"],
            })
        manifest["contracts"].append(contract)
        manifest["authoritative"] = bool(manifest["authoritative"] or bool(row["is_core"]) or str(row["manifest_scope"] or "").strip().lower() in {"core", "strategy_core"} or str(row["manifest_status"] or "").strip().lower() in {"frozen", "published"})
        if bool(row["is_core"]) or str(row["manifest_scope"] or "").strip().lower() in {"core", "strategy_core"}:
            manifest.setdefault("core_contracts", []).append(manifest["contracts"][-1])
        if str(row["manifest_scope"] or "").strip().lower() == "worker":
            manifest.setdefault("worker_contracts", []).append(manifest["contracts"][-1])
    return list(grouped.values())


def load_dte_contract_manifest(
    root: str | os.PathLike[str] | None,
    owner_id: str,
    session_date: str,
    dte: int,
    expiry: str | None = None,
    manifest_ids: Iterable[str] | None = None,
) -> dict[str, Any] | None:
    """Load a manifest using a project root, for report/replay callers.

    ``root`` may be a project directory or an explicit SQLite path.  When no
    expiry is supplied, all expiry manifests for the scope are returned under
    ``manifests`` and their contracts are flattened into ``contracts``.
    """
    root_value = os.fspath(root) if root is not None else ROOT
    if os.path.isfile(root_value):
        db_path = root_value
    else:
        db_path = os.path.join(root_value, "data", "option_quotes", os.path.basename(DEFAULT_DB_PATH))
    if expiry is not None:
        return read_dte_contract_manifest(
            owner_id=owner_id,
            session_date=session_date,
            dte=dte,
            expiry=expiry,
            manifest_ids=manifest_ids,
            db_path=db_path,
        )
    manifests = list_dte_contract_manifests(
        owner_id=owner_id,
        session_date=session_date,
        dte=dte,
        manifest_ids=manifest_ids,
        db_path=db_path,
    )
    if not manifests:
        return None
    contracts: list[dict[str, Any]] = []
    core_contracts: list[dict[str, Any]] = []
    worker_contracts: list[dict[str, Any]] = []
    for manifest in manifests:
        contracts.extend(
            {
                **contract,
                "manifest_id": manifest["manifest_id"],
                "expiry": manifest["expiry"],
            }
            for contract in manifest.get("contracts", [])
        )
        core_contracts.extend(
            {
                **contract,
                "manifest_id": manifest["manifest_id"],
                "expiry": manifest["expiry"],
            }
            for contract in manifest.get("core_contracts", [])
        )
        worker_contracts.extend(
            {
                **contract,
                "manifest_id": manifest["manifest_id"],
                "expiry": manifest["expiry"],
            }
            for contract in manifest.get("worker_contracts", [])
        )
    first = manifests[0]
    ids = sorted({str(item.get("manifest_id")) for item in manifests if item.get("manifest_id")})
    expiries = sorted({str(item.get("expiry")) for item in manifests if item.get("expiry")})
    expected_minutes = sorted({int(item.get("expected_session_minutes") or 390) for item in manifests})
    scopes = sorted({str(item.get("manifest_scope") or "discovery") for item in manifests})
    statuses = sorted({str(item.get("manifest_status") or "active") for item in manifests})
    active_from_values = sorted({str(item.get("active_from")) for item in manifests if item.get("active_from")})
    active_until_values = sorted({str(item.get("active_until")) for item in manifests if item.get("active_until")})
    frozen_at_values = sorted({str(item.get("frozen_at")) for item in manifests if item.get("frozen_at")})
    core_statuses = sorted({str(item.get("manifest_status") or "active").strip().lower() for item in core_contracts})
    core_frozen_values = sorted({str(item.get("frozen_at")) for item in core_contracts if item.get("frozen_at")})
    primary_scope = "core" if core_contracts else (scopes[0] if len(scopes) == 1 else None)
    status_rank = {"frozen": 0, "published": 1, "active": 2, "draft": 3, "superseded": 4, "retired": 5}
    primary_statuses = core_statuses or statuses
    primary_status = min(primary_statuses, key=lambda value: (status_rank.get(value, 99), value)) if primary_statuses else None
    primary_active_from = active_from_values[0] if core_contracts and active_from_values else (active_from_values[0] if len(active_from_values) == 1 else None)
    primary_active_until = active_until_values[0] if len(active_until_values) == 1 else None
    primary_frozen_at = core_frozen_values[0] if core_frozen_values else (frozen_at_values[0] if len(frozen_at_values) == 1 else None)
    return {
        "manifest_id": ids[0] if len(ids) == 1 else None,
        "manifest_ids": ids,
        "owner_id": first["owner_id"],
        "session_date": first["session_date"],
        "dte": first["dte"],
        "expiry": expiries[0] if len(expiries) == 1 else None,
        "expected_session_minutes": expected_minutes[0] if len(expected_minutes) == 1 else None,
        "manifest_scope": primary_scope,
        "is_core": bool(core_contracts),
        "manifest_status": primary_status,
        "authoritative": bool(core_contracts) or any(bool(item.get("authoritative")) for item in manifests),
        "active_from": primary_active_from,
        "active_until": primary_active_until,
        "frozen_at": primary_frozen_at,
        "manifests": manifests,
        "contracts": contracts,
        "core_contracts": core_contracts,
        "worker_contracts": worker_contracts,
    }


def enqueue_depth_requests(
    requests: Iterable[dict[str, Any]],
    *,
    db_path: str | None = None,
    dedupe_seconds: float = 10.0,
) -> dict[str, Any]:
    """Persist candidate depth work without coupling workers to the collector process."""
    items = [item for item in requests if isinstance(item, dict)]
    if not items:
        return {"inserted": 0, "deduplicated": 0, "request_ids": []}
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=max(0.0, float(dedupe_seconds)))).isoformat()
    inserted = 0
    deduplicated = 0
    request_ids: list[str] = []
    with closing(connect(db_path)) as conn:
        for item in items:
            owner = str(item.get("owner_id") or "").strip().lower() or None
            symbol = str(item.get("option_symbol") or item.get("symbol") or "").strip().upper()
            underlying = str(item.get("underlying") or "").strip().upper()
            expiry = str(item.get("expiry") or item.get("expiry_date") or "").strip()[:10]
            reason = str(item.get("request_reason") or "entry_candidate").strip() or "entry_candidate"
            if not symbol or not underlying or not expiry:
                continue
            active = conn.execute(
                """
                SELECT request_id FROM collector_depth_requests
                WHERE COALESCE(owner_id, '') = COALESCE(?, '')
                  AND option_symbol = ? AND expiry = ?
                  AND status IN ('pending', 'claimed')
                  AND requested_at_utc >= ?
                ORDER BY requested_at_utc DESC LIMIT 1
                """,
                (owner, symbol, expiry, cutoff),
            ).fetchone()
            if active:
                request_ids.append(str(active[0]))
                deduplicated += 1
                continue
            request_id = str(item.get("request_id") or uuid.uuid4().hex)
            conn.execute(
                """
                INSERT INTO collector_depth_requests
                  (request_id, owner_id, account_id, broker_provider, underlying, expiry,
                   option_symbol, leg_role, priority, request_reason, requested_at_utc,
                   deadline_at_utc, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                """,
                (
                    request_id,
                    owner,
                    str(item.get("account_id") or "").strip() or None,
                    str(item.get("broker_provider") or "").strip().lower() or None,
                    underlying,
                    expiry,
                    symbol,
                    str(item.get("leg_role") or "").strip().lower() or None,
                    max(0, int(item.get("priority") or 100)),
                    reason,
                    str(item.get("requested_at_utc") or now.isoformat()),
                    str(item.get("deadline_at_utc") or "").strip() or None,
                ),
            )
            request_ids.append(request_id)
            inserted += 1
        conn.commit()
    return {"inserted": inserted, "deduplicated": deduplicated, "request_ids": request_ids}


def pending_depth_requests(
    *,
    db_path: str | None = None,
    owner_id: str | None = None,
    underlying: str | None = None,
    expiry: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Return unclaimed candidate work for the next collection cycle."""
    clauses = ["status = 'pending'"]
    params: list[Any] = []
    owner = str(owner_id or "").strip().lower()
    if owner:
        clauses.append("owner_id = ?")
        params.append(owner)
    if underlying:
        clauses.append("UPPER(underlying) = ?")
        params.append(str(underlying).strip().upper())
    if expiry:
        clauses.append("expiry = ?")
        params.append(str(expiry).strip()[:10])
    sql = (
        "SELECT * FROM collector_depth_requests WHERE "
        + " AND ".join(clauses)
        + " ORDER BY priority DESC, requested_at_utc ASC LIMIT ?"
    )
    params.append(max(1, min(500, int(limit or 100))))
    with closing(connect(db_path)) as conn:
        return [dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]


def claim_depth_requests(
    request_ids: Iterable[str],
    *,
    collection_cycle_id: str,
    db_path: str | None = None,
) -> int:
    ids = [str(item or "").strip() for item in request_ids if str(item or "").strip()]
    if not ids:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    placeholders = ",".join("?" for _ in ids)
    with closing(connect(db_path)) as conn:
        cur = conn.execute(
            f"""
            UPDATE collector_depth_requests
            SET status = 'claimed', collection_cycle_id = ?,
                attempt_count = attempt_count + 1, updated_at = ?
            WHERE request_id IN ({placeholders}) AND status = 'pending'
            """,
            (str(collection_cycle_id), now, *ids),
        )
        conn.commit()
        return int(cur.rowcount or 0)


def finish_depth_requests(
    results: Iterable[dict[str, Any]],
    *,
    db_path: str | None = None,
) -> int:
    items = [item for item in results if isinstance(item, dict) and str(item.get("request_id") or "").strip()]
    if not items:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    changed = 0
    with closing(connect(db_path)) as conn:
        for item in items:
            status = str(item.get("status") or "failed").strip().lower()
            if status not in {"complete", "partial", "failed", "expired"}:
                status = "failed"
            cur = conn.execute(
                """
                UPDATE collector_depth_requests
                SET status = ?, fulfilled_at_utc = ?, last_error = ?, updated_at = ?
                WHERE request_id = ? AND status IN ('pending', 'claimed')
                """,
                (
                    status,
                    now if status == "complete" else None,
                    str(item.get("error") or "").strip() or None,
                    now,
                    str(item.get("request_id")),
                ),
            )
            changed += int(cur.rowcount or 0)
        conn.commit()
    return changed


def depth_request_summary(
    *,
    db_path: str | None = None,
    owner_id: str | None = None,
    day_et: str | None = None,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    owner = str(owner_id or "").strip().lower()
    if owner:
        clauses.append("owner_id = ?")
        params.append(owner)
    if day_et:
        clauses.append("substr(requested_at_utc, 1, 10) = ?")
        params.append(str(day_et)[:10])
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with closing(connect(db_path)) as conn:
        rows = [dict(row) for row in conn.execute(
            f"SELECT status, COUNT(*) AS count FROM collector_depth_requests{where} GROUP BY status",
            tuple(params),
        ).fetchall()]
    counts = {str(row["status"]): int(row["count"] or 0) for row in rows}
    total = sum(counts.values())
    complete = counts.get("complete", 0)
    return {
        "total": total,
        "pending": counts.get("pending", 0),
        "claimed": counts.get("claimed", 0),
        "complete": complete,
        "partial": counts.get("partial", 0),
        "failed": counts.get("failed", 0),
        "expired": counts.get("expired", 0),
        "completion_pct": round(100.0 * complete / total, 1) if total else None,
    }


def _num(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        v = float(value)
        return v if v == v else None
    except Exception:
        return None


def _bar_value(prefix: str, row: dict[str, Any]) -> tuple[Any, Any, Any, Any]:
    value = _num(row.get(prefix))
    return value, value, value, value


def _mid(row: dict[str, Any]) -> float | None:
    bid = _num(row.get("bid"))
    ask = _num(row.get("ask"))
    if bid is not None and ask is not None and bid > 0 and ask > 0:
        return round((bid + ask) / 2.0, 6)
    return _num(row.get("mid"))


def insert_quote_snapshots(rows: Iterable[dict[str, Any]], db_path: str | None = None) -> dict[str, Any]:
    items = [dict(r) for r in rows if isinstance(r, dict)]
    if not items:
        return {"inserted": 0, "bars_upserted": 0, "db_path": _db_path(db_path)}
    with closing(connect(db_path)) as conn:
        inserted = 0
        for row in items:
            mid = _mid(row)
            raw_json = row.get("raw_json")
            if raw_json is not None and not isinstance(raw_json, str):
                raw_json = json.dumps(raw_json, ensure_ascii=False, default=str)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO option_quote_snapshots (
                  ts_utc, ts_et, minute_et, underlying, underlying_price,
                  option_symbol, contract_key, product_class, multiplier, expiry, right, strike,
                  bid, ask, last, mid, bid_size, ask_size, volume, open_interest,
                  iv, delta, gamma, theta, vega,
                  quote_source, bid_source, ask_source, stale,
                  provider_quote_ts_utc, provider_timestamp_timezone, provider_timestamp_status,
                  provider_timestamp_timezone_unknown, provider_timestamp_missing, provider_clock_offset_seconds,
                  collector_received_ts_utc, quote_age_seconds, quote_age_source, quote_quality_status,
                  quote_observed_at_utc, quote_observation_source, depth_refresh_reason, depth_refresh_outcome,
                  priority_depth_refresh_reason, priority_depth_refresh_outcome,
                  trade_status, turnover, contract_size, greek_source, stale_reason, raw_json
                  ,collection_cycle_id, request_id, request_attempt, request_duration_ms,
                  request_retry_count, request_timeout_count, request_rate_limit_wait_ms,
                  request_rate_limited, request_priority, request_kind, request_batch_size,
                  chain_snapshot_id, chain_snapshot_version
                ) VALUES (
                   ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                   ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                   ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                   ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                   ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                   ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                   ?, ?, ?, ?
                )
                """,
                (
                    str(row.get("ts_utc") or ""),
                    str(row.get("ts_et") or ""),
                    str(row.get("minute_et") or ""),
                    str(row.get("underlying") or ""),
                    _num(row.get("underlying_price")),
                    str(row.get("option_symbol") or ""),
                    str(row.get("contract_key") or ""),
                    str(row.get("product_class") or ""),
                    int(row.get("multiplier") or 100),
                    str(row.get("expiry") or ""),
                    str(row.get("right") or ""),
                    _num(row.get("strike")),
                    _num(row.get("bid")),
                    _num(row.get("ask")),
                    _num(row.get("last")),
                    mid,
                    _num(row.get("bid_size")),
                    _num(row.get("ask_size")),
                    _num(row.get("volume")),
                    _num(row.get("open_interest")),
                    _num(row.get("iv")),
                    _num(row.get("delta")),
                    _num(row.get("gamma")),
                    _num(row.get("theta")),
                    _num(row.get("vega")),
                    str(row.get("quote_source") or ""),
                    str(row.get("bid_source") or ""),
                    str(row.get("ask_source") or ""),
                    1 if row.get("stale") else 0,
                    str(row.get("provider_quote_ts_utc") or "") or None,
                    str(row.get("provider_timestamp_timezone") or "") or None,
                    str(row.get("provider_timestamp_status") or "") or None,
                    1 if row.get("provider_timestamp_timezone_unknown") else 0,
                    1 if row.get("provider_timestamp_missing") else 0,
                    _num(row.get("provider_clock_offset_seconds")),
                    str(row.get("collector_received_ts_utc") or "") or None,
                    _num(row.get("quote_age_seconds")),
                    str(row.get("quote_age_source") or "") or None,
                    str(row.get("quote_quality_status") or "") or None,
                    str(row.get("quote_observed_at_utc") or "") or None,
                    str(row.get("quote_observation_source") or "") or None,
                    str(row.get("depth_refresh_reason") or "") or None,
                    str(row.get("depth_refresh_outcome") or "") or None,
                    str(row.get("priority_depth_refresh_reason") or "") or None,
                    str(row.get("priority_depth_refresh_outcome") or "") or None,
                    str(row.get("trade_status") or "") or None,
                    _num(row.get("turnover")),
                    _num(row.get("contract_size")),
                    str(row.get("greek_source") or "") or None,
                    str(row.get("stale_reason") or "") or None,
                    raw_json,
                    str(row.get("collection_cycle_id") or "") or None,
                    str(row.get("request_id") or "") or None,
                    int(row.get("request_attempt") or 0) or None,
                    _num(row.get("request_duration_ms")),
                    int(row.get("request_retry_count") or 0),
                    int(row.get("request_timeout_count") or 0),
                    _num(row.get("request_rate_limit_wait_ms")),
                    1 if row.get("request_rate_limited") else 0,
                    str(row.get("request_priority") or "") or None,
                    str(row.get("request_kind") or "") or None,
                    int(row.get("request_batch_size") or 0) or None,
                    str(row.get("chain_snapshot_id") or "") or None,
                    int(row.get("chain_snapshot_version") or 0) or None,
                ),
            )
            inserted += int(cur.rowcount or 0)
            _upsert_minute_bar(conn, row, mid)
        conn.commit()
    return {"inserted": inserted, "bars_upserted": len(items), "db_path": _db_path(db_path)}


def _telemetry_owner(owner_id: Any) -> str | None:
    value = str(owner_id or "").strip().lower()
    return value or None


def _telemetry_now(value: Any = None) -> str:
    if isinstance(value, datetime):
        parsed = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    if value not in (None, ""):
        text = str(value).strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            parsed = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat()
        except ValueError:
            return text
    return datetime.now(timezone.utc).isoformat()


def _telemetry_local_time(value: Any) -> str | None:
    """Keep the caller's offset so ET calendar-day filtering remains correct."""
    if isinstance(value, datetime):
        parsed = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return parsed.isoformat()
    text = str(value or "").strip()
    return text or None


def begin_collection_cycle(
    *,
    db_path: str | None = None,
    collection_cycle_id: str | None = None,
    owner_id: str | None = None,
    started_at_utc: Any = None,
    started_at_et: Any = None,
) -> str:
    """Create an auditable cycle row without making telemetry mandatory."""
    cycle_id = str(collection_cycle_id or uuid.uuid4().hex)
    started = _telemetry_now(started_at_utc)
    et = _telemetry_local_time(started_at_et)
    try:
        with closing(connect(db_path)) as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO collector_collection_cycles
                  (collection_cycle_id, owner_id, started_at_utc, started_at_et, status)
                VALUES (?, ?, ?, ?, 'running')
                """,
                (cycle_id, _telemetry_owner(owner_id), started, et),
            )
            conn.commit()
    except Exception:
        # A telemetry outage must never stop quote collection.
        pass
    return cycle_id


def record_request_events(
    events: Iterable[dict[str, Any]],
    *,
    db_path: str | None = None,
    owner_id: str | None = None,
) -> int:
    items = [dict(item) for item in events if isinstance(item, dict) and item.get("request_id")]
    if not items:
        return 0
    inserted = 0
    try:
        with closing(connect(db_path)) as conn:
            for item in items:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO collector_request_events
                      (request_id, attempt, collection_cycle_id, owner_id, label,
                       started_at_utc, finished_at_utc, duration_ms, rate_limit_wait_ms,
                       local_throttle_wait_ms, shared_budget_wait_ms, queue_wait_ms, outcome, rate_limited,
                       provider_rate_limited, provider_name, account_id, request_context,
                       request_kind, request_priority, batch_size, response_rows,
                       provider_status_code, retry_count, timeout_count, error_type, error)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(item.get("request_id")),
                        int(item.get("attempt") or 1),
                        str(item.get("collection_cycle_id") or item.get("cycle_id") or ""),
                        _telemetry_owner(item.get("owner_id") or owner_id),
                        str(item.get("label") or "unknown"),
                        str(item.get("started_at_utc") or _telemetry_now()),
                        str(item.get("finished_at_utc") or _telemetry_now()),
                        float(item.get("duration_ms") or 0.0),
                        float(item.get("rate_limit_wait_ms") or 0.0),
                        float(item.get("local_throttle_wait_ms") or 0.0),
                        float(item.get("shared_budget_wait_ms") or 0.0),
                        float(item.get("queue_wait_ms") or 0.0),
                        str(item.get("outcome") or "error"),
                        1 if item.get("rate_limited") else 0,
                        1 if item.get("provider_rate_limited") else 0,
                        str(item.get("provider_name") or "") or None,
                        str(item.get("account_id") or "") or None,
                        str(item.get("request_context") or "") or None,
                        str(item.get("request_kind") or "") or None,
                        str(item.get("request_priority") or "") or None,
                        int(item.get("batch_size") or 0) or None,
                        int(item.get("response_rows") or 0) or None,
                        int(item.get("provider_status_code") or 0) or None,
                        int(item.get("retry_count") or 0),
                        int(item.get("timeout_count") or 0),
                        str(item.get("error_type") or "") or None,
                        str(item.get("error") or "") or None,
                    ),
                )
                inserted += int(cur.rowcount or 0)
            conn.commit()
    except Exception:
        return inserted
    return inserted


def record_chain_snapshot(
    *,
    collection_cycle_id: str,
    underlying: str,
    expiry: str,
    rows: Iterable[dict[str, Any]],
    cache_key: str,
    snapshot_version: int,
    standard_only: bool = False,
    loaded_at_utc: Any = None,
    source_request_id: str | None = None,
    owner_id: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    normalized_rows = [dict(row) for row in rows if isinstance(row, dict)]
    canonical = json.dumps(normalized_rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    content_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    owner = _telemetry_owner(owner_id)
    requested_version = max(1, int(snapshot_version or 1))
    version = requested_version
    try:
        with closing(connect(db_path)) as conn:
            if owner:
                existing = conn.execute(
                    "SELECT * FROM collector_chain_snapshots WHERE owner_id = ? AND cache_key = ? AND snapshot_version = ?",
                    (owner, str(cache_key or ""), requested_version),
                ).fetchone()
                maximum = conn.execute(
                    "SELECT MAX(snapshot_version) AS value FROM collector_chain_snapshots WHERE owner_id = ? AND cache_key = ?",
                    (owner, str(cache_key or "")),
                ).fetchone()
            else:
                existing = conn.execute(
                    "SELECT * FROM collector_chain_snapshots WHERE owner_id IS NULL AND cache_key = ? AND snapshot_version = ?",
                    (str(cache_key or ""), requested_version),
                ).fetchone()
                maximum = conn.execute(
                    "SELECT MAX(snapshot_version) AS value FROM collector_chain_snapshots WHERE owner_id IS NULL AND cache_key = ?",
                    (str(cache_key or ""),),
                ).fetchone()
            if (
                existing
                and str(existing["content_sha256"] or "") == content_sha256
                and str(existing["collection_cycle_id"] or "") == str(collection_cycle_id or "")
            ):
                return dict(existing)
            if existing:
                version = max(requested_version, int((maximum or {})["value"] or 0) + 1)
    except Exception:
        version = requested_version
    snapshot_id = hashlib.sha256(
        f"{owner or ''}|{cache_key}|{version}|{content_sha256}".encode("utf-8")
    ).hexdigest()[:32]
    payload = {
        "chain_snapshot_id": snapshot_id,
        "collection_cycle_id": str(collection_cycle_id or ""),
        "owner_id": owner,
        "snapshot_version": version,
        "cache_key": str(cache_key or ""),
        "underlying": str(underlying or "").upper(),
        "expiry": str(expiry or ""),
        "standard_only": 1 if standard_only else 0,
        "loaded_at_utc": _telemetry_now(loaded_at_utc),
        "row_count": len(normalized_rows),
        "content_sha256": content_sha256,
        "source_request_id": str(source_request_id or "") or None,
    }
    try:
        with closing(connect(db_path)) as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO collector_chain_snapshots
                  (chain_snapshot_id, collection_cycle_id, owner_id, snapshot_version,
                   cache_key, underlying, expiry, standard_only, loaded_at_utc,
                   row_count, content_sha256, source_request_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                tuple(payload[key] for key in (
                    "chain_snapshot_id", "collection_cycle_id", "owner_id", "snapshot_version",
                    "cache_key", "underlying", "expiry", "standard_only", "loaded_at_utc",
                    "row_count", "content_sha256", "source_request_id",
                )),
            )
            conn.commit()
    except Exception:
        pass
    return payload


def finalize_collection_cycle(
    collection_cycle_id: str,
    result: dict[str, Any] | None = None,
    *,
    db_path: str | None = None,
    owner_id: str | None = None,
    finished_at_utc: Any = None,
    error: str | None = None,
) -> bool:
    result = result if isinstance(result, dict) else {}
    stats = result.get("request_stats") if isinstance(result.get("request_stats"), dict) else {}
    chains = result.get("chain_snapshot_ids") if isinstance(result.get("chain_snapshot_ids"), list) else []
    health = {
        "status": result.get("status"),
        "missing_symbols": result.get("missing_symbols"),
        "fresh_quote_depth_refresh": result.get("fresh_quote_depth_refresh") or {},
        "depth_schedule": result.get("depth_schedule") or {},
        "quote_observation_health": result.get("quote_observation_health") or {},
        "request_adaptive": {
            key: stats.get(key)
            for key in (
                "local_throttle_wait_ms",
                "queue_wait_ms_total",
                "shared_budget_wait_ms",
                "shared_budget_errors",
                "provider_rate_limited",
                "adaptive_interval_seconds",
                "adaptive_throttle_increases",
                "adaptive_throttle_decays",
                "adaptive_backoff_ms",
            )
            if key in stats
        },
        "underlying_results": result.get("underlying_results") or [],
    }
    fields = (
        "finished_at_utc = ?, status = ?, configured_underlyings = ?, enabled_underlyings = ?,"
        " collected_underlyings = ?, idle_underlyings = ?, error_underlyings = ?, symbols_targeted = ?,"
        " symbols_collected = ?, real_bid_ask_symbols = ?, priced_symbols = ?, missing_symbols = ?,"
        " request_calls = ?, request_successes = ?, request_retries = ?, request_timeouts = ?,"
        " request_failures = ?, request_rate_limited = ?, request_provider_rate_limited = ?,"
        " request_local_throttle_wait_ms = ?, request_queue_wait_ms_total = ?, request_rate_limit_wait_ms = ?,"
        " request_duration_ms_total = ?, request_duration_ms_max = ?, chain_snapshot_ids_json = ?,"
        " health_json = ?, error = ?, updated_at = ?"
    )
    calls = int(stats.get("calls") or 0)
    retries = int(stats.get("retries") or 0)
    timeouts = int(stats.get("timeouts") or 0)
    failures = int(stats.get("failures") or 0)
    rate_limited = int(stats.get("rate_limited") or 0)
    provider_rate_limited = int(stats.get("provider_rate_limited") or 0)
    local_throttle_wait_ms = float(stats.get("local_throttle_wait_ms") or 0.0)
    queue_wait_ms_total = float(stats.get("queue_wait_ms_total") or 0.0)
    wait_ms = float(stats.get("rate_limit_wait_ms") or 0.0)
    duration_total = float(stats.get("duration_ms_total") or 0.0)
    duration_max = float(stats.get("duration_ms_max") or 0.0)
    status = str(result.get("status") or ("error" if error else "ok"))
    now = _telemetry_now(finished_at_utc)
    owner = _telemetry_owner(owner_id)
    owner_clause = "owner_id = ?" if owner else "owner_id IS NULL"
    owner_params: tuple[Any, ...] = (owner,) if owner else ()
    try:
        with closing(connect(db_path)) as conn:
            cur = conn.execute(
                f"UPDATE collector_collection_cycles SET {fields} WHERE collection_cycle_id = ? AND {owner_clause}",
                (
                    now, status, result.get("configured_underlyings"), result.get("enabled_underlyings"),
                    result.get("collected_underlyings"), result.get("idle_underlyings"), result.get("error_underlyings"),
                    result.get("symbols_targeted"), result.get("symbols_collected"), result.get("real_bid_ask_symbols"),
                    result.get("priced_symbols"), result.get("missing_symbols"), calls, max(0, calls - failures),
                    retries, timeouts, failures, rate_limited, provider_rate_limited,
                    local_throttle_wait_ms, queue_wait_ms_total, wait_ms, duration_total, duration_max,
                    json.dumps(chains, ensure_ascii=False), json.dumps(health, ensure_ascii=False, default=str),
                    str(error or result.get("error") or "") or None, now, str(collection_cycle_id), *owner_params,
                ),
            )
            conn.commit()
            return bool(cur.rowcount)
    except Exception:
        return False


def _collector_health_summary(cycles: list[dict[str, Any]], requests: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize returned owner-scoped telemetry without inventing uptime."""
    chronological = sorted(
        cycles,
        key=lambda row: _parse_timestamp(row.get("started_at_utc")) or datetime.min.replace(tzinfo=timezone.utc),
    )
    starts = [
        _parse_timestamp(row.get("started_at_utc"))
        for row in chronological
        if _parse_timestamp(row.get("started_at_utc")) is not None
    ]
    gaps = [
        (later - earlier).total_seconds()
        for earlier, later in zip(starts, starts[1:])
        if later >= earlier
    ]
    successful = sum(1 for row in chronological if str(row.get("status") or "") == "ok")
    partial = sum(1 for row in chronological if str(row.get("status") or "") == "partial_error")
    failed = sum(1 for row in chronological if str(row.get("status") or "") == "error")
    current_failure_streak = max_failure_streak = current = 0
    last_success_at: datetime | None = None
    for row in chronological:
        if str(row.get("status") or "") == "ok":
            current = 0
            last_success_at = _parse_timestamp(row.get("finished_at_utc") or row.get("started_at_utc"))
        elif str(row.get("status") or "") in {"error", "partial_error"}:
            current += 1
            max_failure_streak = max(max_failure_streak, current)
    current_failure_streak = current
    durations = [_num(row.get("duration_ms")) for row in requests]
    finite_durations = [value for value in durations if value is not None and value >= 0]
    request_failures = sum(1 for row in requests if str(row.get("outcome") or "") != "success")
    refresh_keys = (
        "eligible_symbols",
        "attempted",
        "refreshed",
        "two_sided_refreshed",
        "complete_depth_responses",
        "partial_depth_responses",
        "failed",
        "skipped_due_to_budget",
    )
    refresh = {key: 0 for key in refresh_keys}
    refresh_reasons: dict[str, int] = {}
    for row in cycles:
        try:
            health = json.loads(row.get("health_json") or "{}")
        except (TypeError, ValueError):
            health = {}
        item = health.get("fresh_quote_depth_refresh") if isinstance(health, dict) else None
        if not isinstance(item, dict):
            continue
        for key in refresh_keys:
            refresh[key] += int(item.get(key) or 0)
        for reason, count in (item.get("candidate_reason_counts") or {}).items():
            refresh_reasons[str(reason)] = int(refresh_reasons.get(str(reason)) or 0) + int(count or 0)
    refresh["candidate_reason_counts"] = refresh_reasons
    candidate_queue = {
        "pending_loaded": 0,
        "matched_symbols": 0,
        "claimed": 0,
        "completed": 0,
        "partial": 0,
        "failed": 0,
    }
    for row in cycles:
        try:
            health = json.loads(row.get("health_json") or "{}")
        except (TypeError, ValueError):
            health = {}
        item = health.get("depth_schedule", {}).get("candidate_depth_queue") if isinstance(health, dict) else None
        if not isinstance(item, dict):
            continue
        for key in candidate_queue:
            candidate_queue[key] += int(item.get(key) or 0)
    return {
        "scope_cycles_returned": len(cycles),
        "cycle_count": len(cycles),
        "successful_cycles": successful,
        "partial_cycles": partial,
        "failed_cycles": failed,
        "first_cycle_at": starts[0].isoformat() if starts else None,
        "last_cycle_at": starts[-1].isoformat() if starts else None,
        "last_success_at": last_success_at.isoformat() if last_success_at else None,
        "max_cycle_gap_seconds": round(max(gaps), 3) if gaps else None,
        "current_consecutive_failed_cycles": current_failure_streak,
        "max_consecutive_failed_cycles": max_failure_streak,
        "request_count": len(requests),
        "request_failure_rate_pct": round(100.0 * request_failures / len(requests), 3) if requests else None,
        "request_duration_p50_ms": round(_percentile(finite_durations, 0.5), 3) if finite_durations else None,
        "request_duration_p95_ms": round(_percentile(finite_durations, 0.95), 3) if finite_durations else None,
        "priority_depth_refresh": refresh,
        "candidate_depth_queue": candidate_queue,
    }


def collector_telemetry_summary(
    db_path: str | None = None,
    *,
    day_et: str | None = None,
    owner_id: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Return cycle/request/chain evidence for operations and daily research."""
    owner = _telemetry_owner(owner_id)
    clauses: list[str] = []
    params: list[Any] = []
    if day_et:
        clauses.append("substr(COALESCE(started_at_et, started_at_utc), 1, 10) = ?")
        params.append(str(day_et))
    if owner:
        clauses.append("owner_id = ?")
        params.append(owner)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    try:
        with closing(connect(db_path)) as conn:
            cycles = [dict(row) for row in conn.execute(
                f"SELECT * FROM collector_collection_cycles{where} ORDER BY started_at_utc DESC LIMIT ?",
                (*params, max(1, min(500, int(limit or 20)))),
            ).fetchall()]
            cycle_ids = [str(row.get("collection_cycle_id")) for row in cycles]
            requests: list[dict[str, Any]] = []
            chains: list[dict[str, Any]] = []
            if cycle_ids:
                placeholders = ",".join("?" for _ in cycle_ids)
                child_owner_clause = " AND owner_id = ?" if owner else ""
                child_owner_params: tuple[Any, ...] = (owner,) if owner else ()
                requests = [dict(row) for row in conn.execute(
                    f"SELECT * FROM collector_request_events WHERE collection_cycle_id IN ({placeholders}){child_owner_clause} ORDER BY started_at_utc DESC LIMIT ?",
                    (*cycle_ids, *child_owner_params, max(1, min(2000, int(limit or 20) * 20))),
                ).fetchall()]
                chains = [dict(row) for row in conn.execute(
                    f"SELECT * FROM collector_chain_snapshots WHERE collection_cycle_id IN ({placeholders}){child_owner_clause} ORDER BY loaded_at_utc DESC LIMIT ?",
                    (*cycle_ids, *child_owner_params, max(1, min(1000, int(limit or 20) * 5))),
                ).fetchall()]
        return {
            "ok": True,
            "day_et": day_et,
            "owner_id": owner,
            "cycles": cycles,
            "collection_cycles": cycles,
            "requests": requests,
            "chain_snapshots": chains,
            "health_summary": _collector_health_summary(cycles, requests),
            "candidate_depth_queue": depth_request_summary(db_path=db_path, owner_id=owner, day_et=day_et),
        }
    except Exception as exc:
        return {"ok": False, "day_et": day_et, "owner_id": owner, "cycles": [], "collection_cycles": [], "requests": [], "chain_snapshots": [], "error": str(exc)}


def _upsert_minute_bar(conn: sqlite3.Connection, row: dict[str, Any], mid: float | None) -> None:
    underlying_vals = _bar_value("underlying_price", row)
    last_vals = _bar_value("last", row)
    bid_vals = _bar_value("bid", row)
    ask_vals = _bar_value("ask", row)
    mid_vals = (mid, mid, mid, mid)
    has_bid_ask = 1 if _num(row.get("bid")) is not None and _num(row.get("ask")) is not None else 0
    conn.execute(
        """
        INSERT INTO option_minute_bars (
          minute_et, option_symbol, underlying, expiry, right, strike,
          underlying_open, underlying_high, underlying_low, underlying_close,
          last_open, last_high, last_low, last_close,
          bid_open, bid_high, bid_low, bid_close,
          ask_open, ask_high, ask_low, ask_close,
          mid_open, mid_high, mid_low, mid_close,
          volume, open_interest, samples, real_bid_ask_samples,
          first_ts_utc, last_ts_utc, quote_source, stale
        ) VALUES (
          ?, ?, ?, ?, ?, ?,
          ?, ?, ?, ?,
          ?, ?, ?, ?,
          ?, ?, ?, ?,
          ?, ?, ?, ?,
          ?, ?, ?, ?,
          ?, ?, 1, ?,
          ?, ?, ?, ?
        )
        ON CONFLICT(minute_et, option_symbol) DO UPDATE SET
          underlying_high = CASE
            WHEN excluded.underlying_high IS NULL THEN option_minute_bars.underlying_high
            WHEN option_minute_bars.underlying_high IS NULL THEN excluded.underlying_high
            ELSE MAX(option_minute_bars.underlying_high, excluded.underlying_high)
          END,
          underlying_low = CASE
            WHEN excluded.underlying_low IS NULL THEN option_minute_bars.underlying_low
            WHEN option_minute_bars.underlying_low IS NULL THEN excluded.underlying_low
            ELSE MIN(option_minute_bars.underlying_low, excluded.underlying_low)
          END,
          underlying_close = COALESCE(excluded.underlying_close, option_minute_bars.underlying_close),
          last_high = CASE
            WHEN excluded.last_high IS NULL THEN option_minute_bars.last_high
            WHEN option_minute_bars.last_high IS NULL THEN excluded.last_high
            ELSE MAX(option_minute_bars.last_high, excluded.last_high)
          END,
          last_low = CASE
            WHEN excluded.last_low IS NULL THEN option_minute_bars.last_low
            WHEN option_minute_bars.last_low IS NULL THEN excluded.last_low
            ELSE MIN(option_minute_bars.last_low, excluded.last_low)
          END,
          last_close = COALESCE(excluded.last_close, option_minute_bars.last_close),
          bid_high = CASE
            WHEN excluded.bid_high IS NULL THEN option_minute_bars.bid_high
            WHEN option_minute_bars.bid_high IS NULL THEN excluded.bid_high
            ELSE MAX(option_minute_bars.bid_high, excluded.bid_high)
          END,
          bid_low = CASE
            WHEN excluded.bid_low IS NULL THEN option_minute_bars.bid_low
            WHEN option_minute_bars.bid_low IS NULL THEN excluded.bid_low
            ELSE MIN(option_minute_bars.bid_low, excluded.bid_low)
          END,
          bid_close = COALESCE(excluded.bid_close, option_minute_bars.bid_close),
          ask_high = CASE
            WHEN excluded.ask_high IS NULL THEN option_minute_bars.ask_high
            WHEN option_minute_bars.ask_high IS NULL THEN excluded.ask_high
            ELSE MAX(option_minute_bars.ask_high, excluded.ask_high)
          END,
          ask_low = CASE
            WHEN excluded.ask_low IS NULL THEN option_minute_bars.ask_low
            WHEN option_minute_bars.ask_low IS NULL THEN excluded.ask_low
            ELSE MIN(option_minute_bars.ask_low, excluded.ask_low)
          END,
          ask_close = COALESCE(excluded.ask_close, option_minute_bars.ask_close),
          mid_high = CASE
            WHEN excluded.mid_high IS NULL THEN option_minute_bars.mid_high
            WHEN option_minute_bars.mid_high IS NULL THEN excluded.mid_high
            ELSE MAX(option_minute_bars.mid_high, excluded.mid_high)
          END,
          mid_low = CASE
            WHEN excluded.mid_low IS NULL THEN option_minute_bars.mid_low
            WHEN option_minute_bars.mid_low IS NULL THEN excluded.mid_low
            ELSE MIN(option_minute_bars.mid_low, excluded.mid_low)
          END,
          mid_close = COALESCE(excluded.mid_close, option_minute_bars.mid_close),
          volume = COALESCE(excluded.volume, option_minute_bars.volume),
          open_interest = COALESCE(excluded.open_interest, option_minute_bars.open_interest),
          samples = option_minute_bars.samples + 1,
          real_bid_ask_samples = option_minute_bars.real_bid_ask_samples + excluded.real_bid_ask_samples,
          last_ts_utc = excluded.last_ts_utc,
          quote_source = excluded.quote_source,
          stale = CASE WHEN excluded.stale > option_minute_bars.stale THEN excluded.stale ELSE option_minute_bars.stale END,
          updated_at = CURRENT_TIMESTAMP
        """,
        (
            str(row.get("minute_et") or ""),
            str(row.get("option_symbol") or ""),
            str(row.get("underlying") or ""),
            str(row.get("expiry") or ""),
            str(row.get("right") or ""),
            _num(row.get("strike")),
            *underlying_vals,
            *last_vals,
            *bid_vals,
            *ask_vals,
            *mid_vals,
            _num(row.get("volume")),
            _num(row.get("open_interest")),
            has_bid_ask,
            str(row.get("ts_utc") or ""),
            str(row.get("ts_utc") or ""),
            str(row.get("quote_source") or ""),
            1 if row.get("stale") else 0,
        ),
    )


def quote_store_summary(
    db_path: str | None = None,
    day_et: str | None = None,
    underlying: str | None = None,
) -> dict[str, Any]:
    db = _db_path(db_path)
    if not os.path.exists(db):
        return {
            "ok": True,
            "db_path": db,
            "exists": False,
            "day_et": day_et or date.today().isoformat(),
            "snapshots": 0,
            "minute_bars": 0,
            "symbols": 0,
        }
    day = str(day_et or date.today().isoformat())
    normalized_underlying = str(underlying or "").strip().upper()
    try:
        normalized_day = date.fromisoformat(day)
    except ValueError:
        # Preserve the legacy behavior for malformed dates. Normal ISO dates
        # use an indexed range below instead of applying substr() to every row.
        where = "substr(minute_et, 1, 10) = ?"
        params: tuple[Any, ...] = (day,)
    else:
        day_start = f"{normalized_day.isoformat()}T"
        day_end = f"{(normalized_day + timedelta(days=1)).isoformat()}T"
        where = "minute_et >= ? AND minute_et < ?"
        params = (day_start, day_end)
    if normalized_underlying:
        where += " AND UPPER(underlying) = ?"
        params = (*params, normalized_underlying)
    with closing(connect(db)) as conn:
        snap = conn.execute(
            f"SELECT COUNT(*) AS n, COUNT(DISTINCT option_symbol) AS symbols, MAX(ts_utc) AS latest_ts_utc, MAX(ts_et) AS latest_ts_et FROM option_quote_snapshots WHERE {where}",
            params,
        ).fetchone()
        bars = conn.execute(
            f"SELECT COUNT(*) AS n, COUNT(DISTINCT option_symbol) AS symbols, MAX(minute_et) AS latest_minute_et FROM option_minute_bars WHERE {where}",
            params,
        ).fetchone()
        latest = conn.execute(
            f"""
            SELECT minute_et, option_symbol, underlying, expiry, right, strike,
                   bid_close AS bid, ask_close AS ask, last_close AS last,
                   mid_close AS mid, samples
            FROM option_minute_bars
            WHERE {where}
            ORDER BY minute_et DESC, option_symbol ASC
            LIMIT 20
            """,
            params,
        ).fetchall()
    return {
        "ok": True,
        "db_path": db,
        "exists": True,
        "day_et": day,
        "underlying": normalized_underlying or None,
        "snapshots": int((snap or {}).get("n", 0) if isinstance(snap, dict) else snap["n"]),
        "minute_bars": int((bars or {}).get("n", 0) if isinstance(bars, dict) else bars["n"]),
        "symbols": int(max((snap["symbols"] if snap else 0) or 0, (bars["symbols"] if bars else 0) or 0)),
        "latest_ts_utc": (snap["latest_ts_utc"] if snap else None),
        "latest_ts_et": (snap["latest_ts_et"] if snap else None),
        "latest_minute_et": (bars["latest_minute_et"] if bars else None),
        "latest_rows": [dict(x) for x in latest],
    }


def _parse_timestamp(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _uses_priority_depth_observation(row: dict[str, Any]) -> bool:
    return (
        str(row.get("quote_observation_source") or "") == PRIORITY_DEPTH_OBSERVATION_SOURCE
        and str(row.get("priority_depth_refresh_outcome") or "") == COMPLETE_DEPTH_REFRESH_OUTCOME
    )


def _has_complete_depth_quote(row: dict[str, Any]) -> bool:
    bid = _num(row.get("bid"))
    ask = _num(row.get("ask"))
    bid_size = _num(row.get("bid_size"))
    ask_size = _num(row.get("ask_size"))
    return bool(
        bid is not None
        and ask is not None
        and bid > 0
        and ask >= bid
        and bid_size is not None
        and ask_size is not None
        and bid_size >= 1
        and ask_size >= 1
    )


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    position = (len(ordered) - 1) * max(0.0, min(1.0, float(percentile)))
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def uses_verified_depth_observation(row: dict[str, Any]) -> bool:
    """Return whether one complete depth response proves executable freshness.

    The original provider timestamp remains diagnostic evidence.  A receipt can
    only establish freshness when the same depth response supplied a valid
    two-sided quote and both displayed sizes.  Partial or mixed-source rows
    deliberately fall back to the provider timestamp.
    """
    source = str(row.get("quote_observation_source") or "")
    if source == PRIORITY_DEPTH_OBSERVATION_SOURCE:
        outcome = str(row.get("priority_depth_refresh_outcome") or row.get("depth_refresh_outcome") or "")
    elif source == DIRECT_DEPTH_OBSERVATION_SOURCE:
        outcome = str(row.get("depth_refresh_outcome") or "")
    else:
        return False
    return outcome == COMPLETE_DEPTH_REFRESH_OUTCOME and _has_complete_depth_quote(row)


def quote_data_quality(
    db_path: str | None = None,
    *,
    day_et: str | None = None,
    underlying: str | None = None,
    expiry: str | None = None,
    as_of: datetime | None = None,
    max_age_seconds: float = 180.0,
    future_tolerance_seconds: float = PROVIDER_FUTURE_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Assess the latest quote per contract without treating quality as a trade signal."""
    db = _db_path(db_path)
    day = str(day_et or date.today().isoformat())
    normalized_underlying = str(underlying or "").strip().upper()
    normalized_expiry = str(expiry or "").strip() or None
    now = as_of or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    freshness_window = max(1.0, float(max_age_seconds or 180.0))
    future_tolerance = max(0.0, min(10.0, float(future_tolerance_seconds or 0.0)))
    base = {
        "ok": True,
        "db_path": db,
        "exists": os.path.exists(db),
        "day_et": day,
        "underlying": normalized_underlying or None,
        "expiry": normalized_expiry,
        "as_of": now.isoformat(),
        "max_age_seconds": freshness_window,
        "provider_future_tolerance_seconds": future_tolerance,
    }
    if not os.path.exists(db):
        return {
            **base,
            "status": "blocked",
            "quality_score": 0.0,
            "analysis_score": 0.0,
            "execution_score": 0.0,
            "transport_score": 0.0,
            "historical_score": 0.0,
            "total_contracts": 0,
            "reasons": ["db_missing"],
        }

    where = ["substr(minute_et, 1, 10) = ?"]
    params: list[Any] = [day]
    if normalized_underlying:
        where.append("UPPER(underlying) = ?")
        params.append(normalized_underlying)
    if normalized_expiry:
        where.append("expiry = ?")
        params.append(normalized_expiry)
    if as_of is not None:
        where.append("ts_utc <= ?")
        params.append(now.astimezone(timezone.utc).isoformat())
    filter_sql = " AND ".join(where)
    with closing(connect(db)) as conn:
        rows = conn.execute(
            f"""
            SELECT q.*
            FROM option_quote_snapshots q
            INNER JOIN (
              SELECT option_symbol, MAX(id) AS latest_id
              FROM option_quote_snapshots
              WHERE {filter_sql}
              GROUP BY option_symbol
            ) latest ON latest.latest_id = q.id
            ORDER BY q.option_symbol
            """,
            tuple(params),
        ).fetchall()
        minute_row = conn.execute(
            f"SELECT COUNT(DISTINCT minute_et) AS coverage_minutes, MIN(minute_et) AS first_minute_et, MAX(minute_et) AS latest_minute_et FROM option_quote_snapshots WHERE {filter_sql}",
            tuple(params),
        ).fetchone()
        intraday_params = list(params)
        intraday_filter = filter_sql
        intraday_row = conn.execute(
            f"""
            SELECT
              COUNT(*) AS row_count,
              COUNT(DISTINCT option_symbol) AS row_contract_count,
              COUNT(DISTINCT minute_et) AS row_minute_count,
              SUM(CASE WHEN bid > 0 AND ask >= bid AND bid_size >= 1 AND ask_size >= 1
                         AND COALESCE(stale, 0) = 0 AND COALESCE(stale_reason, '') = '' THEN 1 ELSE 0 END) AS executable_row_count,
              SUM(CASE WHEN stale_reason = 'provider_quote_time_in_future' THEN 1 ELSE 0 END) AS provider_future_row_count,
              SUM(CASE WHEN quote_quality_status = 'future_timestamp' THEN 1 ELSE 0 END) AS future_quality_row_count
            FROM option_quote_snapshots
            WHERE {intraday_filter}
            """,
            tuple(intraday_params),
        ).fetchone()
        intraday_contract_rows = conn.execute(
            f"""
            SELECT option_symbol, COUNT(DISTINCT minute_et) AS observed_minutes,
                   MIN(minute_et) AS first_minute_et, MAX(minute_et) AS latest_minute_et
            FROM option_quote_snapshots
            WHERE {intraday_filter}
            GROUP BY option_symbol
            """,
            tuple(intraday_params),
        ).fetchall()
        intraday_minutes = [
            str(row[0])
            for row in conn.execute(
                f"SELECT DISTINCT minute_et FROM option_quote_snapshots WHERE {intraday_filter} ORDER BY minute_et",
                tuple(intraday_params),
            ).fetchall()
        ]
        cycle_row = conn.execute(
            """
            SELECT
              COUNT(*) AS cycle_count,
              SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS successful_cycles,
              SUM(CASE WHEN status = 'partial_error' THEN 1 ELSE 0 END) AS partial_cycles,
              SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS failed_cycles,
              COALESCE(SUM(request_calls), 0) AS request_calls,
              COALESCE(SUM(request_retries), 0) AS request_retries,
              COALESCE(SUM(request_timeouts), 0) AS request_timeouts,
              COALESCE(SUM(request_failures), 0) AS request_failures,
              COALESCE(SUM(request_provider_rate_limited), 0) AS provider_rate_limited,
              COALESCE(SUM(request_local_throttle_wait_ms), 0) AS local_throttle_wait_ms,
              COALESCE(SUM(request_queue_wait_ms_total), 0) AS queue_wait_ms_total
            FROM collector_collection_cycles
            WHERE substr(COALESCE(started_at_et, started_at_utc), 1, 10) = ?
            """,
            (day,),
        ).fetchone()

    total = len(rows)
    if not total:
        return {
            **base,
            "status": "blocked",
            "quality_score": 0.0,
            "analysis_score": 0.0,
            "execution_score": 0.0,
            "transport_score": 0.0,
            "historical_score": 0.0,
            "total_contracts": 0,
            "coverage_minutes": 0,
            "reasons": ["no_snapshots"],
        }

    bid_ask = 0
    with_size = 0
    oi = 0
    iv = 0
    greeks = 0
    stale = 0
    provider_stale = 0
    provider_stale_executable = 0
    provider_timestamped = 0
    provider_timestamp_missing = 0
    provider_timestamp_unverified = 0
    provider_future = 0
    provider_future_within_tolerance = 0
    provider_future_executable = 0
    priority_depth_observed = 0
    priority_depth_stale = 0
    priority_depth_future = 0
    direct_depth_observed = 0
    direct_depth_stale = 0
    direct_depth_future = 0
    provider_age_values: list[float] = []
    provider_future_offset_values: list[float] = []
    wide_spread = 0
    latest_at: datetime | None = None
    provider_latest_at: datetime | None = None
    executable_latest_at: datetime | None = None
    for raw in rows:
        row = dict(raw)
        bid = _num(row.get("bid"))
        ask = _num(row.get("ask"))
        last = _num(row.get("last"))
        if bid is not None and ask is not None and bid > 0 and ask >= bid:
            bid_ask += 1
            if (_num(row.get("bid_size")) or 0.0) >= 1.0 and (_num(row.get("ask_size")) or 0.0) >= 1.0:
                with_size += 1
            mid = (bid + ask) / 2.0
            if mid > 0 and (ask - bid) / mid > 0.25:
                wide_spread += 1
        if _num(row.get("open_interest")) is not None and float(row["open_interest"]) > 0:
            oi += 1
        current_iv = _num(row.get("iv"))
        if current_iv is not None and 0.001 <= current_iv <= 5.0:
            iv += 1
        delta = _num(row.get("delta"))
        gamma = _num(row.get("gamma"))
        theta = _num(row.get("theta"))
        vega = _num(row.get("vega"))
        if all(value is not None for value in (delta, gamma, theta, vega)) and gamma is not None and gamma >= 0:
            greeks += 1
        provider_timestamp = _parse_timestamp(row.get("provider_quote_ts_utc"))
        priority_depth = _uses_priority_depth_observation(row)
        verified_depth = uses_verified_depth_observation(row)
        direct_depth = (
            verified_depth
            and str(row.get("quote_observation_source") or "") == DIRECT_DEPTH_OBSERVATION_SOURCE
        )
        # Recompute age at the quality-check time whenever the provider gave us
        # a timestamp.  The stored age describes collection time and becomes
        # stale as the database is inspected later.
        provider_age = _num(row.get("quote_age_seconds"))
        if provider_timestamp is not None:
            provider_age = (now.astimezone(timezone.utc) - provider_timestamp.astimezone(timezone.utc)).total_seconds()
        if provider_age is not None:
            provider_timestamped += 1
            provider_age_values.append(max(0.0, provider_age))
            if provider_age < -future_tolerance:
                provider_future_offset_values.append(abs(provider_age))
                provider_future += 1
            elif provider_age < 0:
                provider_future_within_tolerance += 1
            if provider_age < -future_tolerance or provider_age > freshness_window:
                provider_stale += 1
        elif row.get("provider_quote_ts_utc") in (None, ""):
            provider_timestamp_missing += 1
            raw_json = row.get("raw_json")
            try:
                raw_meta = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
            except (TypeError, ValueError):
                raw_meta = None
            timestamp_meta = raw_meta.get("collector_provider_timestamp") if isinstance(raw_meta, dict) else {}
            if isinstance(timestamp_meta, dict) and timestamp_meta.get("status") == "unverified":
                provider_timestamp_unverified += 1
        executable_timestamp = provider_timestamp
        executable_stale = False
        executable_future = False
        if verified_depth:
            if priority_depth:
                priority_depth_observed += 1
            elif direct_depth:
                direct_depth_observed += 1
            observed = _parse_timestamp(row.get("quote_observed_at_utc"))
            executable_timestamp = observed
            if observed is None:
                executable_stale = True
            else:
                observed_age = (now.astimezone(timezone.utc) - observed.astimezone(timezone.utc)).total_seconds()
                if observed_age < -future_tolerance:
                    if priority_depth:
                        priority_depth_future += 1
                    elif direct_depth:
                        direct_depth_future += 1
                    executable_future = True
                    executable_stale = True
                elif observed_age > freshness_window:
                    executable_stale = True
            if executable_stale:
                if priority_depth:
                    priority_depth_stale += 1
                elif direct_depth:
                    direct_depth_stale += 1
        elif provider_age is not None and (provider_age < -future_tolerance or provider_age > freshness_window):
            executable_stale = True
            provider_stale_executable += 1
            if provider_age < -future_tolerance:
                provider_future_executable += 1
                executable_future = True
        if (
            bool(row.get("stale"))
            or bool(row.get("stale_reason"))
            or executable_stale
            or (bid is None and ask is None and last is None)
        ):
            stale += 1
        timestamp = _parse_timestamp(row.get("collector_received_ts_utc") or row.get("ts_et") or row.get("ts_utc"))
        if timestamp is not None and (latest_at is None or timestamp > latest_at):
            latest_at = timestamp
        if provider_timestamp is not None and (provider_latest_at is None or provider_timestamp > provider_latest_at):
            provider_latest_at = provider_timestamp
        if executable_timestamp is not None and (executable_latest_at is None or executable_timestamp > executable_latest_at):
            executable_latest_at = executable_timestamp

    latest_age = None if latest_at is None else max(0.0, (now.astimezone(timezone.utc) - latest_at.astimezone(timezone.utc)).total_seconds())
    provider_latest_age = None if provider_latest_at is None else (now.astimezone(timezone.utc) - provider_latest_at.astimezone(timezone.utc)).total_seconds()
    executable_latest_age = None if executable_latest_at is None else (now.astimezone(timezone.utc) - executable_latest_at.astimezone(timezone.utc)).total_seconds()
    collector_freshness = 0.0 if latest_age is None else max(0.0, min(1.0, 1.0 - latest_age / freshness_window))
    executable_freshness = (
        0.0
        if executable_latest_age is None or executable_latest_age < -future_tolerance
        else max(0.0, min(1.0, 1.0 - max(0.0, executable_latest_age) / freshness_window))
    )
    freshness = min(collector_freshness, executable_freshness) if executable_latest_at is not None else collector_freshness
    ratios = {
        "bid_ask_coverage_pct": 100.0 * bid_ask / total,
        "with_size_coverage_pct": 100.0 * with_size / total,
        "open_interest_coverage_pct": 100.0 * oi / total,
        "iv_coverage_pct": 100.0 * iv / total,
        "greeks_coverage_pct": 100.0 * greeks / total,
        "stale_contracts_pct": 100.0 * stale / total,
        "wide_spread_contracts_pct": 100.0 * wide_spread / total,
    }
    quality_score = (
        35.0 * bid_ask / total
        + 20.0 * oi / total
        + 15.0 * iv / total
        + 20.0 * greeks / total
        + 10.0 * freshness
    )
    reasons: list[str] = []
    if latest_age is None or latest_age > freshness_window:
        reasons.append("stale_quotes")
    if provider_stale_executable:
        reasons.append("stale_provider_quotes")
    if provider_future_executable:
        reasons.extend(["provider_quote_time_in_future", "provider_clock_skew"])
    if priority_depth_stale:
        reasons.append("stale_priority_depth_observations")
    if priority_depth_future:
        reasons.append("priority_depth_observation_time_in_future")
    if direct_depth_stale:
        reasons.append("stale_direct_depth_observations")
    if direct_depth_future:
        reasons.append("direct_depth_observation_time_in_future")
    if bid_ask / total < 0.8:
        reasons.append("thin_two_sided_quotes")
    if with_size / total < 0.8:
        reasons.append("missing_quote_size")
    if oi / total < 0.6:
        reasons.append("missing_open_interest")
    if iv / total < 0.6:
        reasons.append("missing_iv")
    if greeks / total < 0.6:
        reasons.append("missing_greeks")
    if wide_spread / total > 0.25:
        reasons.append("wide_spreads")
    if (
        latest_age is None
        or latest_age > freshness_window * 3
        or executable_future
        or (executable_latest_age is not None and executable_latest_age > freshness_window * 3)
        or bid_ask / total < 0.5
        or with_size / total < 0.5
    ):
        status = "blocked"
    elif quality_score < 80.0 or reasons:
        status = "degraded"
    else:
        status = "ready"
    minute = dict(minute_row) if minute_row else {}
    intraday = dict(intraday_row) if intraday_row else {}
    transport = dict(cycle_row) if cycle_row else {}
    intraday_row_count = int(intraday.get("row_count") or 0)
    intraday_executable_rows = int(intraday.get("executable_row_count") or 0)
    expected_intraday_rows = 0
    contract_coverage_values: list[float] = []
    all_minutes = list(intraday_minutes)
    for contract in intraday_contract_rows:
        observed = int(contract["observed_minutes"] or 0)
        first_minute = str(contract["first_minute_et"] or "")
        latest_minute = str(contract["latest_minute_et"] or "")
        active_minutes = sum(first_minute <= value <= latest_minute for value in all_minutes) if first_minute and latest_minute else observed
        expected_for_contract = max(observed, active_minutes)
        expected_intraday_rows += expected_for_contract
        if expected_for_contract:
            contract_coverage_values.append(100.0 * observed / expected_for_contract)
    if not expected_intraday_rows:
        expected_intraday_rows = max(0, total * int(minute.get("coverage_minutes") or 0))
    row_coverage_pct = (
        100.0 * intraday_row_count / expected_intraday_rows
        if expected_intraday_rows
        else 0.0
    )
    executable_row_coverage_pct = (
        100.0 * intraday_executable_rows / expected_intraday_rows
        if expected_intraday_rows
        else 0.0
    )
    contract_min_coverage_pct = min(contract_coverage_values) if contract_coverage_values else None
    transport_cycles = int(transport.get("cycle_count") or 0)
    transport_failures = int(transport.get("request_failures") or 0) + int(transport.get("request_timeouts") or 0)
    provider_rate_limited = int(transport.get("provider_rate_limited") or 0)
    if not transport_cycles:
        transport_status = "unknown"
    elif transport_failures or provider_rate_limited:
        transport_status = "degraded"
    else:
        transport_status = "ready"
    if not expected_intraday_rows:
        coverage_status = "unknown"
    elif row_coverage_pct < 50.0:
        coverage_status = "blocked"
    elif row_coverage_pct < 95.0:
        coverage_status = "degraded"
    else:
        coverage_status = "ready"
    if not total:
        executable_status = "blocked"
    elif with_size / total < 0.5 or bid_ask / total < 0.5:
        executable_status = "blocked"
    elif with_size / total < 0.8 or bid_ask / total < 0.8 or executable_row_coverage_pct < 80.0:
        executable_status = "degraded"
    else:
        executable_status = "ready"
    if provider_future_executable or priority_depth_future or direct_depth_future:
        point_in_time_status = "blocked"
    elif provider_timestamp_missing or provider_timestamp_unverified or provider_stale_executable:
        point_in_time_status = "degraded"
    else:
        point_in_time_status = "ready"
    analysis_score = 100.0 * (
        0.40 * oi / total
        + 0.30 * iv / total
        + 0.30 * greeks / total
    )
    execution_score = 100.0 * (
        0.30 * bid_ask / total
        + 0.25 * with_size / total
        + 0.20 * freshness
        + 0.25 * min(1.0, executable_row_coverage_pct / 80.0)
    )
    transport_score = (
        100.0 * max(0.0, float(transport.get("successful_cycles") or 0.0)) / transport_cycles
        if transport_cycles
        else 0.0
    )
    historical_score = max(0.0, min(100.0, row_coverage_pct))
    return {
        **base,
        "status": status,
        "quality_score": round(quality_score, 1),
        "analysis_score": round(analysis_score, 1),
        "execution_score": round(execution_score, 1),
        "transport_score": round(transport_score, 1),
        "historical_score": round(historical_score, 1),
        "total_contracts": total,
        "two_sided_contracts": bid_ask,
        "with_size_contracts": with_size,
        "open_interest_contracts": oi,
        "iv_contracts": iv,
        "greeks_contracts": greeks,
        "stale_contracts": stale,
        "provider_timestamped_contracts": provider_timestamped,
        "provider_timestamp_missing_contracts": provider_timestamp_missing,
        "provider_timestamp_unverified_contracts": provider_timestamp_unverified,
        "provider_stale_contracts": provider_stale,
        "provider_stale_executable_contracts": provider_stale_executable,
        "provider_future_contracts": provider_future,
        "provider_future_within_tolerance_contracts": provider_future_within_tolerance,
        "provider_future_executable_contracts": provider_future_executable,
        "provider_clock_skew_contracts": provider_future,
        "provider_clock_skew_within_tolerance_contracts": provider_future_within_tolerance,
        "provider_clock_skew_exceeded_contracts": provider_future,
        "priority_depth_observed_contracts": priority_depth_observed,
        "priority_depth_complete_contracts": priority_depth_observed,
        "priority_depth_executable_contracts": priority_depth_observed,
        "priority_depth_full_refresh_contracts": priority_depth_observed,
        "priority_depth_stale_contracts": priority_depth_stale,
        "priority_depth_future_contracts": priority_depth_future,
        "direct_depth_observed_contracts": direct_depth_observed,
        "direct_depth_stale_contracts": direct_depth_stale,
        "direct_depth_future_contracts": direct_depth_future,
        "verified_depth_observed_contracts": priority_depth_observed + direct_depth_observed,
        "provider_age_p50_seconds": round(_percentile(provider_age_values, 0.5), 3) if provider_age_values else None,
        "provider_age_p95_seconds": round(_percentile(provider_age_values, 0.95), 3) if provider_age_values else None,
        "provider_clock_offset_p50_seconds": round(_percentile(provider_future_offset_values, 0.5), 3) if provider_future_offset_values else None,
        "provider_clock_offset_p95_seconds": round(_percentile(provider_future_offset_values, 0.95), 3) if provider_future_offset_values else None,
        "wide_spread_contracts": wide_spread,
        "latest_ts_et": latest_at.isoformat() if latest_at else None,
        "latest_age_seconds": round(latest_age, 1) if latest_age is not None else None,
        "provider_latest_ts_utc": provider_latest_at.isoformat() if provider_latest_at else None,
        "provider_latest_age_seconds": round(provider_latest_age, 1) if provider_latest_age is not None else None,
        "executable_latest_ts_utc": executable_latest_at.isoformat() if executable_latest_at else None,
        "executable_latest_age_seconds": round(executable_latest_age, 1) if executable_latest_age is not None else None,
        "coverage_minutes": int(minute.get("coverage_minutes") or 0),
        "intraday_row_count": intraday_row_count,
        "intraday_executable_row_count": intraday_executable_rows,
        "intraday_expected_row_count": expected_intraday_rows,
        "intraday_row_coverage_pct": round(row_coverage_pct, 1),
        "intraday_executable_row_coverage_pct": round(executable_row_coverage_pct, 1),
        "intraday_contract_min_coverage_pct": round(contract_min_coverage_pct, 1) if contract_min_coverage_pct is not None else None,
        "intraday_contract_count": int(intraday.get("row_contract_count") or 0),
        "intraday_minute_count": int(intraday.get("row_minute_count") or 0),
        "intraday_provider_future_rows": int(intraday.get("provider_future_row_count") or 0),
        "intraday_future_quality_rows": int(intraday.get("future_quality_row_count") or 0),
        "quality_layers": {
            "transport": {
                "status": transport_status,
                "cycles": transport_cycles,
                "request_failures": transport_failures,
                "provider_rate_limited": provider_rate_limited,
            },
            "intraday_coverage": {
                "status": coverage_status,
                "row_coverage_pct": round(row_coverage_pct, 1),
                "executable_row_coverage_pct": round(executable_row_coverage_pct, 1),
                "contract_min_coverage_pct": round(contract_min_coverage_pct, 1) if contract_min_coverage_pct is not None else None,
                "expected_rows": expected_intraday_rows,
                "observed_rows": intraday_row_count,
            },
            "point_in_time": {
                "status": point_in_time_status,
                "provider_future_contracts": provider_future,
                "provider_timestamp_missing_contracts": provider_timestamp_missing,
                "provider_timestamp_unverified_contracts": provider_timestamp_unverified,
            },
            "executable_quotes": {
                "status": executable_status,
                "execution_score": round(execution_score, 1),
                "two_sided_coverage_pct": round(100.0 * bid_ask / total, 1),
                "with_size_coverage_pct": round(100.0 * with_size / total, 1),
                "stale_contracts_pct": round(100.0 * stale / total, 1),
            },
        },
        "transport": {
            "cycle_count": int(transport.get("cycle_count") or 0),
            "successful_cycles": int(transport.get("successful_cycles") or 0),
            "partial_cycles": int(transport.get("partial_cycles") or 0),
            "failed_cycles": int(transport.get("failed_cycles") or 0),
            "request_calls": int(transport.get("request_calls") or 0),
            "request_retries": int(transport.get("request_retries") or 0),
            "request_timeouts": int(transport.get("request_timeouts") or 0),
            "request_failures": int(transport.get("request_failures") or 0),
            "provider_rate_limited": int(transport.get("provider_rate_limited") or 0),
            "local_throttle_wait_ms": round(float(transport.get("local_throttle_wait_ms") or 0.0), 1),
            "queue_wait_ms_total": round(float(transport.get("queue_wait_ms_total") or 0.0), 1),
        },
        "first_minute_et": minute.get("first_minute_et"),
        "latest_minute_et": minute.get("latest_minute_et"),
        "reasons": reasons,
        **{key: round(value, 1) for key, value in ratios.items()},
    }


def _snapshot_filter(
    *,
    day_et: str | None,
    underlying: str | None,
    expiry: str | None,
    option_symbol: str | None = None,
    as_of: datetime | None = None,
) -> tuple[str, list[Any], str]:
    day = str(day_et or "").strip()
    clauses = []
    params: list[Any] = []
    if day:
        clauses.append("substr(ts_et, 1, 10) = ?")
        params.append(day)
    normalized_underlying = str(underlying or "").strip().upper()
    if normalized_underlying:
        clauses.append("UPPER(underlying) = ?")
        params.append(normalized_underlying)
    normalized_expiry = str(expiry or "").strip()
    if normalized_expiry:
        clauses.append("expiry = ?")
        params.append(normalized_expiry)
    normalized_symbol = str(option_symbol or "").strip().upper()
    if normalized_symbol:
        clauses.append("UPPER(option_symbol) = ?")
        params.append(normalized_symbol)
    if as_of is not None:
        target = as_of if as_of.tzinfo is not None else as_of.replace(tzinfo=timezone.utc)
        clauses.append("ts_utc <= ?")
        params.append(target.astimezone(timezone.utc).isoformat())
    return " AND ".join(clauses) or "1 = 1", params, normalized_underlying


def query_quote_snapshots(
    db_path: str | None = None,
    *,
    day_et: str | None = None,
    underlying: str | None = None,
    expiry: str | None = None,
    option_symbol: str | None = None,
    as_of: datetime | None = None,
    limit: int = 500,
    offset: int = 0,
) -> dict[str, Any]:
    """Return raw snapshots for research, bounded to protect the local API."""
    db = _db_path(db_path)
    if not os.path.exists(db):
        return {"ok": True, "exists": False, "db_path": db, "rows": [], "count": 0}
    where, params, normalized_underlying = _snapshot_filter(
        day_et=day_et,
        underlying=underlying,
        expiry=expiry,
        option_symbol=option_symbol,
        as_of=as_of,
    )
    safe_limit = max(1, min(5000, int(limit or 500)))
    safe_offset = max(0, int(offset or 0))
    with closing(connect(db)) as conn:
        rows = conn.execute(
            f"SELECT * FROM option_quote_snapshots WHERE {where} ORDER BY ts_et ASC, option_symbol ASC LIMIT ? OFFSET ?",
            (*params, safe_limit, safe_offset),
        ).fetchall()
    return {
        "ok": True,
        "exists": True,
        "db_path": db,
        "day_et": day_et,
        "underlying": normalized_underlying or None,
        "expiry": str(expiry or "").strip() or None,
        "option_symbol": str(option_symbol or "").strip().upper() or None,
        "as_of": as_of.isoformat() if as_of else None,
        "limit": safe_limit,
        "offset": safe_offset,
        "rows": [dict(row) for row in rows],
        "count": len(rows),
    }


def _latest_snapshot_rows(
    db: str,
    *,
    day_et: str | None,
    underlying: str | None,
    expiry: str | None,
    as_of: datetime | None,
) -> list[dict[str, Any]]:
    where, params, _ = _snapshot_filter(
        day_et=day_et,
        underlying=underlying,
        expiry=expiry,
        as_of=as_of,
    )
    with closing(connect(db)) as conn:
        rows = conn.execute(
            f"""
            SELECT q.*
            FROM option_quote_snapshots q
            INNER JOIN (
              SELECT option_symbol, MAX(id) AS latest_id
              FROM option_quote_snapshots
              WHERE {where}
              GROUP BY option_symbol
            ) latest ON latest.latest_id = q.id
            ORDER BY q.option_symbol ASC
            """,
            tuple(params),
        ).fetchall()
    return [dict(row) for row in rows]


def _chain_metrics_from_rows(rows: list[dict[str, Any]], *, underlying: str | None = None, expiry: str | None = None) -> dict[str, Any]:
    latest_by_symbol: dict[str, dict[str, Any]] = {}
    for row in rows:
        symbol = str(row.get("option_symbol") or "").strip().upper()
        if symbol:
            latest_by_symbol[symbol] = dict(row)
    latest = list(latest_by_symbol.values())
    valid_iv = [float(row["iv"]) for row in latest if _num(row.get("iv")) is not None and 0.001 <= float(row["iv"]) <= 5.0]
    call_iv = [float(row["iv"]) for row in latest if str(row.get("right") or "").upper() == "C" and _num(row.get("iv")) is not None]
    put_iv = [float(row["iv"]) for row in latest if str(row.get("right") or "").upper() == "P" and _num(row.get("iv")) is not None]
    greek_values: dict[str, list[float]] = {key: [] for key in ("delta", "gamma", "theta", "vega")}
    for row in latest:
        for key in greek_values:
            value = _num(row.get(key))
            if value is not None and math.isfinite(value):
                greek_values[key].append(float(value))
    prices = [_num(row.get("underlying_price")) for row in latest]
    spot = next((value for value in prices if value is not None and value > 0), None)
    atm_row = None
    if spot is not None:
        with_strike = [row for row in latest if _num(row.get("strike")) is not None]
        if with_strike:
            atm_row = min(with_strike, key=lambda row: abs(float(row["strike"]) - spot))
    call_oi = sum(max(0.0, float(_num(row.get("open_interest")) or 0.0)) for row in latest if str(row.get("right") or "").upper() == "C")
    put_oi = sum(max(0.0, float(_num(row.get("open_interest")) or 0.0)) for row in latest if str(row.get("right") or "").upper() == "P")
    call_volume = sum(max(0.0, float(_num(row.get("volume")) or 0.0)) for row in latest if str(row.get("right") or "").upper() == "C")
    put_volume = sum(max(0.0, float(_num(row.get("volume")) or 0.0)) for row in latest if str(row.get("right") or "").upper() == "P")
    mean = lambda values: round(sum(values) / len(values), 6) if values else None
    call_iv_mean = mean(call_iv)
    put_iv_mean = mean(put_iv)
    return {
        "ok": True,
        "underlying": str(underlying or "").strip().upper() or None,
        "expiry": str(expiry or "").strip() or None,
        "chain_contracts": len(latest),
        "spot": round(float(spot), 6) if spot is not None else None,
        "atm_strike": _num(atm_row.get("strike")) if atm_row else None,
        "atm_iv": _num(atm_row.get("iv")) if atm_row else None,
        "iv_mean": mean(valid_iv),
        "iv_min": min(valid_iv) if valid_iv else None,
        "iv_max": max(valid_iv) if valid_iv else None,
        "call_iv_mean": call_iv_mean,
        "put_iv_mean": put_iv_mean,
        "put_call_iv_skew": round(put_iv_mean - call_iv_mean, 6) if put_iv_mean is not None and call_iv_mean is not None else None,
        "delta_mean": mean(greek_values["delta"]),
        "gamma_mean": mean(greek_values["gamma"]),
        "theta_mean": mean(greek_values["theta"]),
        "vega_mean": mean(greek_values["vega"]),
        "call_open_interest": round(call_oi, 4),
        "put_open_interest": round(put_oi, 4),
        "put_call_open_interest_ratio": round(put_oi / call_oi, 6) if call_oi > 0 else None,
        "call_volume": round(call_volume, 4),
        "put_volume": round(put_volume, 4),
    }


def quote_chain_metrics(
    db_path: str | None = None,
    *,
    day_et: str | None = None,
    underlying: str | None = None,
    expiry: str | None = None,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    """Summarize the latest available chain snapshot at or before ``as_of``."""
    db = _db_path(db_path)
    if not os.path.exists(db):
        return {"ok": True, "status": "blocked", "reason": "db_missing", "rows": 0}
    rows = _latest_snapshot_rows(db, day_et=day_et, underlying=underlying, expiry=expiry, as_of=as_of)
    metrics = _chain_metrics_from_rows(rows, underlying=underlying, expiry=expiry)
    metrics["status"] = "ready" if metrics["chain_contracts"] else "blocked"
    metrics["as_of"] = as_of.isoformat() if as_of else None
    metrics["source_rows"] = len(rows)
    return metrics


def replay_quote_chain(
    db_path: str | None = None,
    *,
    as_of: datetime,
    underlying: str,
    expiry: str | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """Reconstruct one historical chain from the latest quote per contract before a timestamp."""
    target = as_of if as_of.tzinfo is not None else as_of.replace(tzinfo=timezone.utc)
    db = _db_path(db_path)
    history_exists = os.path.exists(db)
    rows = _latest_snapshot_rows(
        db,
        day_et=target.date().isoformat(),
        underlying=underlying,
        expiry=expiry,
        as_of=target,
    ) if history_exists else []
    rows = rows[: max(1, min(5000, int(limit or 500)))]
    return {
        "ok": True,
        "status": "ready" if rows else "blocked",
        "reason": "ok" if rows else ("db_missing" if not history_exists else "no_rows_before_as_of"),
        "as_of": target.isoformat(),
        "underlying": str(underlying or "").strip().upper(),
        "expiry": str(expiry or "").strip() or None,
        "rows": rows,
        "count": len(rows),
        "metrics": _chain_metrics_from_rows(rows, underlying=underlying, expiry=expiry),
    }
