from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from api.services.qqq_0dte_quote_store import (
    begin_collection_cycle,
    collector_telemetry_summary,
    finalize_collection_cycle,
    insert_quote_snapshots,
    quote_data_quality,
    record_chain_snapshot,
    record_request_events,
)


def test_collector_telemetry_is_owner_scoped_and_quotes_keep_provenance(tmp_path: Path) -> None:
    db_path = str(tmp_path / "collector-telemetry.sqlite3")
    started_utc = datetime(2026, 9, 18, 13, 25, tzinfo=timezone.utc)
    started_et = datetime(2026, 9, 18, 9, 25, tzinfo=ZoneInfo("America/New_York"))

    cycle_id = begin_collection_cycle(
        db_path=db_path,
        collection_cycle_id="cycle-alice",
        owner_id="ALICE",
        started_at_utc=started_utc,
        started_at_et=started_et,
    )
    begin_collection_cycle(
        db_path=db_path,
        collection_cycle_id="cycle-bob",
        owner_id="bob",
        started_at_utc=started_utc,
        started_at_et=started_et,
    )
    assert record_request_events(
        [
            {
                "request_id": "request-1",
                "cycle_id": cycle_id,
                "owner_id": "alice",
                "label": "option_quote",
                "attempt": 2,
                "started_at_utc": "2026-09-18T13:25:01+00:00",
                "finished_at_utc": "2026-09-18T13:25:01.125000+00:00",
                "duration_ms": 125.0,
                "rate_limit_wait_ms": 10.0,
                "rate_limited": True,
                "outcome": "success",
            }
        ],
        db_path=db_path,
        owner_id="alice",
    ) == 1
    chain = record_chain_snapshot(
        db_path=db_path,
        collection_cycle_id=cycle_id,
        owner_id="alice",
        underlying="QQQ.US",
        expiry="2026-09-18",
        rows=[{"call_symbol": "QQQ260918C00500000.US", "price": 500.0}],
        cache_key="QQQ.US|2026-09-18|standard",
        snapshot_version=1,
        standard_only=True,
        loaded_at_utc="2026-09-18T13:25:00+00:00",
        source_request_id="request-chain",
    )

    inserted = insert_quote_snapshots(
        [
            {
                "ts_utc": "2026-09-18T13:25:02+00:00",
                "ts_et": "2026-09-18T09:25:02-04:00",
                "minute_et": "2026-09-18T09:25:00-04:00",
                "underlying": "QQQ.US",
                "underlying_price": 500.0,
                "option_symbol": "QQQ260918C00500000.US",
                "expiry": "2026-09-18",
                "right": "C",
                "strike": 500.0,
                "bid": 1.0,
                "ask": 1.1,
                "collection_cycle_id": cycle_id,
                "request_id": "request-1",
                "request_attempt": 2,
                "request_duration_ms": 125.0,
                "request_retry_count": 1,
                "request_timeout_count": 1,
                "request_rate_limit_wait_ms": 10.0,
                "request_rate_limited": True,
                "chain_snapshot_id": chain["chain_snapshot_id"],
                "chain_snapshot_version": chain["snapshot_version"],
            }
        ],
        db_path=db_path,
    )
    assert inserted["inserted"] == 1
    assert finalize_collection_cycle(
        cycle_id,
        {
            "status": "ok",
            "symbols_targeted": 1,
            "symbols_collected": 1,
            "request_stats": {
                "calls": 2,
                "successes": 1,
                "retries": 1,
                "timeouts": 1,
                "failures": 0,
                "rate_limited": 1,
                "rate_limit_wait_ms": 10.0,
                "duration_ms_total": 200.0,
                "duration_ms_max": 125.0,
            },
            "chain_snapshot_ids": [chain["chain_snapshot_id"]],
        },
        db_path=db_path,
        owner_id="ALICE",
        finished_at_utc="2026-09-18T13:25:03+00:00",
    )

    summary = collector_telemetry_summary(
        db_path,
        day_et="2026-09-18",
        owner_id="ALICE",
    )
    assert summary["ok"] is True
    assert [item["collection_cycle_id"] for item in summary["collection_cycles"]] == [cycle_id]
    assert summary["collection_cycles"][0]["started_at_utc"] == "2026-09-18T13:25:00+00:00"
    assert summary["collection_cycles"][0]["started_at_et"] == "2026-09-18T09:25:00-04:00"
    assert summary["collection_cycles"][0]["finished_at_utc"] == "2026-09-18T13:25:03+00:00"
    assert summary["requests"][0]["collection_cycle_id"] == cycle_id
    assert summary["requests"][0]["outcome"] == "success"
    assert summary["requests"][0]["owner_id"] == "alice"
    assert summary["chain_snapshots"][0]["owner_id"] == "alice"
    assert summary["chain_snapshots"][0]["standard_only"] == 1
    health = summary["health_summary"]
    assert health["cycle_count"] == 1
    assert health["successful_cycles"] == 1
    assert health["request_duration_p50_ms"] == 125.0
    assert health["request_duration_p95_ms"] == 125.0
    assert health["priority_depth_refresh"]["attempted"] == 0

    with sqlite3.connect(db_path) as conn:
        quote = conn.execute(
            """
            SELECT collection_cycle_id, request_id, request_attempt,
                   chain_snapshot_id, chain_snapshot_version
            FROM option_quote_snapshots
            """
        ).fetchone()
    assert quote == (cycle_id, "request-1", 2, chain["chain_snapshot_id"], 1)


def test_old_quote_store_is_migrated_before_telemetry_index_creation(tmp_path: Path) -> None:
    db_path = tmp_path / "old-quotes.sqlite3"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE option_quote_snapshots (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              ts_utc TEXT NOT NULL,
              ts_et TEXT NOT NULL,
              minute_et TEXT NOT NULL,
              underlying TEXT NOT NULL,
              underlying_price REAL,
              option_symbol TEXT NOT NULL,
              expiry TEXT NOT NULL,
              right TEXT NOT NULL,
              strike REAL NOT NULL,
              bid REAL,
              ask REAL,
              last REAL,
              bid_size REAL,
              ask_size REAL,
              open_interest REAL,
              iv REAL,
              delta REAL,
              gamma REAL,
              theta REAL,
              vega REAL,
              quote_source TEXT,
              stale INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
              UNIQUE(ts_utc, option_symbol)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO option_quote_snapshots (
              ts_utc, ts_et, minute_et, underlying, underlying_price,
              option_symbol, expiry, right, strike, bid, ask, last,
              bid_size, ask_size, open_interest, iv, delta, gamma, theta, vega,
              quote_source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "2026-09-18T13:25:00+00:00",
                "2026-09-18T09:25:00-04:00",
                "2026-09-18T09:25:00-04:00",
                "QQQ.US",
                500.0,
                "QQQ260918C00500000.US",
                "2026-09-18",
                "C",
                500.0,
                1.0,
                1.1,
                1.05,
                2.0,
                2.0,
                10.0,
                0.2,
                0.5,
                0.1,
                -0.1,
                0.2,
                "legacy",
            ),
        )
        conn.commit()

    result = quote_data_quality(
        str(db_path),
        day_et="2026-09-18",
        underlying="QQQ.US",
        expiry="2026-09-18",
    )
    assert result["exists"] is True
    assert result["total_contracts"] == 1
    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(option_quote_snapshots)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(option_quote_snapshots)")}
    assert "collection_cycle_id" in columns
    assert "chain_snapshot_id" in columns
    assert "depth_refresh_reason" in columns
    assert "depth_refresh_outcome" in columns
    assert "idx_option_quote_snapshots_cycle" in indexes
