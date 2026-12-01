from __future__ import annotations

from datetime import datetime, timezone

from api.services.qqq_0dte_quote_store import connect, insert_quote_snapshots, upsert_dte_contract_manifest
from api.services.qqq_daily_research_quality import build_collection_health, build_dte_selected_contract_coverage, execution_fee_quality


DAY = "2026-09-17"


def _market_quality(*, rows: int = 1) -> dict:
    return {
        "status": "complete",
        "warnings": [],
        "quote_row_count": rows,
        "valid_quote_row_count": rows,
        "valid_quote_pct": 100.0 if rows else None,
        "valid_quote_pct_scope": "quote_rows_only_not_minute_or_contract_coverage",
        "quote_minutes_any_contract": rows,
        "contract_count": rows,
        "expected_session_minutes": 390,
        "per_selected_contract": [],
        "point_in_time_status": "recorded_timestamps",
    }


def _quote() -> dict:
    return {
        "ts_utc": "2026-09-17T13:30:05+00:00",
        "ts_et": "2026-09-17T09:30:05-04:00",
        "minute_et": "2026-09-17T09:30:00-04:00",
        "underlying": "QQQ.US",
        "underlying_price": 700.0,
        "option_symbol": "QQQ260917C700000.US",
        "expiry": DAY,
        "right": "C",
        "strike": 700.0,
        "bid": 1.0,
        "ask": 1.04,
        "bid_size": 2,
        "ask_size": 3,
        "quote_source": "provider",
        "provider_quote_ts_utc": "2026-09-17T13:30:01+00:00",
        "collector_received_ts_utc": "2026-09-17T13:30:05+00:00",
    }


def test_selected_dte_coverage_resolves_strike_right_specs(tmp_path):
    db = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    quote = _quote()
    quote["option_symbol"] = "QQQ260918C700000.US"
    quote["expiry"] = "2026-09-18"
    quote["strike"] = 700.0
    quote["right"] = "C"
    insert_quote_snapshots([quote], db_path=str(db))

    result = build_dte_selected_contract_coverage(
        tmp_path,
        DAY,
        [{"dte": 1, "selected_contract_symbols": [], "selected_contract_specs": [{"strike": 700, "right": "C"}]}],
    )

    one = result["by_dte"]["1"]
    assert one["selected_contract_count"] == 1
    assert one["selected_contracts"][0]["option_symbol"] == "QQQ260918C700000.US"


def test_selected_dte_coverage_excludes_opening_warmup_from_gate(tmp_path):
    db = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    warmup = _quote()
    regular = {**warmup, "ts_utc": "2026-09-17T13:35:05+00:00", "ts_et": "2026-09-17T09:35:05-04:00", "minute_et": "2026-09-17T09:35:00-04:00"}
    insert_quote_snapshots([warmup, regular], db_path=str(db))

    result = build_dte_selected_contract_coverage(
        tmp_path,
        DAY,
        [{"dte": 0, "selected_contract_symbols": [warmup["option_symbol"]]}],
    )

    zero = result["by_dte"]["0"]
    contract = zero["selected_contracts"][0]
    assert zero["expected_session_minutes"] == 385
    assert zero["full_session_expected_minutes"] == 390
    assert zero["warmup_minutes"] == 5
    assert zero["warmup_excluded_from_quality"] is True
    assert zero["quality_scope"] == "regular_session_excluding_opening_warmup"
    assert contract["full_session_valid_minutes"] == 2
    assert contract["valid_minutes"] == 1
    assert contract["warmup_valid_minutes"] == 1


def test_authoritative_core_manifest_is_denominator_and_worker_events_are_evidence(tmp_path):
    db = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    core_symbol = "QQQ260917C700000.US"
    upsert_dte_contract_manifest(
        owner_id="alice",
        session_date=DAY,
        dte=0,
        expiry=DAY,
        contracts=[{
            "option_symbol": core_symbol,
            "right": "C",
            "strike": 700,
            "reason": "strategy_core",
        }],
        manifest_scope="core",
        is_core=True,
        manifest_status="frozen",
        active_from=DAY,
        db_path=str(db),
    )

    result = build_dte_selected_contract_coverage(
        tmp_path,
        DAY,
        [{"dte": 0, "selected_contract_symbols": ["QQQ260917P690000.US"]}],
        owner_id="alice",
    )
    zero = result["by_dte"]["0"]
    assert zero["source"] == "strategy_manifest"
    assert zero["coverage_scope"] == "strategy_manifest_contracts"
    assert zero["manifest_authoritative"] is True
    assert zero["manifest_status"] == "frozen"
    assert zero["manifest_scope"] == "core"
    assert zero["selected_contract_count"] == 1
    assert zero["selected_contracts"][0]["option_symbol"] == core_symbol
    assert zero["worker_evidence"]["selected_contract_symbols"] == ["QQQ260917P690000.US"]


def test_shared_sqlite_cycles_require_exact_owner_and_accept_utc_columns(tmp_path):
    db = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    with connect(str(db)) as conn:
        conn.executemany(
            """INSERT INTO collector_collection_cycles
               (collection_cycle_id, owner_id, started_at_utc, finished_at_utc, status, request_calls)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                ("legacy", None, "2026-09-17T13:25:00+00:00", "2026-09-17T13:25:02+00:00", "ok", 1),
                ("other", "bob", "2026-09-17T13:26:00+00:00", "2026-09-17T13:26:02+00:00", "ok", 2),
            ],
        )
        conn.commit()

    unknown = build_collection_health(tmp_path, "alice", DAY, market_quality=_market_quality())
    cycle = unknown["collection_cycles"]
    assert cycle["status"] == "unknown"
    assert cycle["cycle_count"] == 0
    assert cycle["unscoped_cycle_rows"] == 1

    with connect(str(db)) as conn:
        conn.execute(
            """INSERT INTO collector_collection_cycles
               (collection_cycle_id, owner_id, started_at_utc, finished_at_utc, status,
                request_calls, request_retries, request_timeouts, request_failures)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("alice-cycle", "alice", "2026-09-17T13:27:00+00:00", "2026-09-17T13:27:03+00:00", "ok", 4, 1, 0, 0),
        )
        conn.commit()

    scoped = build_collection_health(tmp_path, "alice", DAY, market_quality=_market_quality())["collection_cycles"]
    assert scoped["status"] == "ready"
    assert scoped["scope"] == "owner_scoped"
    assert scoped["cycle_count"] == 1
    assert scoped["request_calls"] == 4
    assert scoped["request_retries"] == 1


def test_shared_sqlite_cycle_uses_finished_timestamp_for_session_attribution(tmp_path):
    db = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    with connect(str(db)) as conn:
        conn.execute(
            """INSERT INTO collector_collection_cycles
               (collection_cycle_id, owner_id, started_at_utc, finished_at_utc, status)
               VALUES (?, ?, ?, ?, ?)""",
            ("late-finish", "alice", "2026-09-16T23:59:59+00:00", "2026-09-17T13:25:02+00:00", "ok"),
        )
        conn.commit()

    cycle = build_collection_health(tmp_path, "alice", DAY, market_quality=_market_quality())["collection_cycles"]

    assert cycle["status"] == "ready"
    assert cycle["cycle_count"] == 1


def test_quote_freshness_is_verified_from_provider_and_receipt_timestamps(tmp_path):
    db = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    insert_quote_snapshots([_quote()], str(db))

    quotes = build_collection_health(tmp_path, "alice", DAY, market_quality=_market_quality())["option_quotes"]

    assert quotes["coverage_status"] == "ready"
    assert quotes["status"] == "ready"
    assert quotes["freshness_status"] == "verified"
    assert quotes["provider_timestamped_rows"] == 1
    assert quotes["provider_future_rows"] == 0
    assert quotes["executable_row_count"] == 1
    assert quotes["executable_quote_pct"] == 100.0


def test_priority_depth_receipt_is_explicit_freshness_evidence(tmp_path):
    db = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    row = _quote()
    row.update(
        {
            "provider_quote_ts_utc": "2026-09-17T13:20:00+00:00",
            "quote_age_seconds": 605.0,
            "quote_observed_at_utc": "2026-09-17T13:30:05+00:00",
            "quote_observation_source": "priority_depth_request_receipt",
            "priority_depth_refresh_reason": "provider_quote_age_exceeded",
            "priority_depth_refresh_outcome": "two_sided_refreshed",
            "stale": False,
            "stale_reason": None,
        }
    )
    insert_quote_snapshots([row], str(db))

    quotes = build_collection_health(tmp_path, "alice", DAY, market_quality=_market_quality())["option_quotes"]

    assert quotes["freshness_status"] == "verified"
    assert quotes["provider_timestamped_rows"] == 1
    assert quotes["priority_depth_observed_rows"] == 1
    assert quotes["freshness_evidence_rows"] == 1


def test_unverified_quote_freshness_degrades_quality_instead_of_assuming_health(tmp_path):
    db = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    row = _quote()
    row.pop("provider_quote_ts_utc")
    insert_quote_snapshots([row], str(db))

    health = build_collection_health(tmp_path, "alice", DAY, market_quality=_market_quality())

    assert health["option_quotes"]["coverage_status"] == "ready"
    assert health["option_quotes"]["status"] == "degraded"
    assert health["option_quotes"]["freshness_status"] == "degraded"
    assert "option_quote_freshness_degraded" in health["reasons"]


def test_daily_quality_uses_selected_opportunity_coverage_over_full_chain_rows(tmp_path):
    market_quality = {
        **_market_quality(rows=100),
        "valid_quote_pct": 20.0,
        "valid_quote_pct_scope": "quote_rows_only_not_minute_or_contract_coverage",
        "selected_opportunity_count": 10,
        "entry_opportunity_count": 10,
        "selected_executable_opportunity_count": 9,
        "selected_executable_quote_pct": 90.0,
        "per_selected_contract": [
            {
                "option_symbol": "QQQ260917C00700000.US",
                "valid_quote_minutes": 20,
                "expected_session_minutes": 390,
            }
        ],
    }

    health = build_collection_health(tmp_path, "alice", DAY, market_quality=market_quality)
    quotes = health["option_quotes"]

    assert quotes["status"] == "ready"
    assert quotes["coverage_status"] == "ready"
    assert quotes["breadth_status"] == "blocked"
    assert quotes["valid_quote_pct"] == 20.0
    assert quotes["selected_opportunity_count"] == 10
    assert quotes["selected_executable_quote_pct"] == 90.0
    assert quotes["selected_quote_coverage_scope"] == "all_entry_eligible_opportunity_slots_including_missing_contracts"


def test_daily_quality_blocks_when_selected_opportunity_quotes_are_unavailable(tmp_path):
    market_quality = {
        **_market_quality(rows=100),
        "valid_quote_pct": 90.0,
        "selected_opportunity_count": 10,
        "selected_executable_opportunity_count": 2,
        "selected_executable_quote_pct": 20.0,
    }

    health = build_collection_health(tmp_path, "alice", DAY, market_quality=market_quality)

    assert health["option_quotes"]["status"] == "blocked"
    assert health["option_quotes"]["breadth_status"] == "ready"
    assert health["option_quotes"]["selected_executable_quote_pct"] == 20.0


def test_execution_fee_quality_distinguishes_missing_and_unsupported_currency():
    result = execution_fee_quality(
        {
            "fills": [
                {"fill_id": "known", "fee_amount": 0.65, "fee_currency": "USD", "fee_status": "known"},
                {"fill_id": "missing", "fee_status": "missing"},
                {"fill_id": "eur", "fee_amount": 0.5, "fee_currency": "EUR", "fee_status": "currency_unsupported"},
            ]
        }
    )

    assert result == {
        "status": "partial",
        "confirmed_fill_count": 3,
        "known_fee_fill_count": 1,
        "missing_fee_fill_count": 1,
        "unsupported_currency_fill_count": 1,
        "fee_coverage_pct": 33.3333,
        "net_pnl_eligible": False,
        "source": "execution_summary",
    }


def test_fee_quality_from_execution_summary_is_exposed_as_daily_reason(tmp_path):
    executions = {
        "fills": [{"fill_id": "missing", "fee_status": "missing"}],
        "fee_quality": {
            "status": "missing",
            "confirmed_fill_count": 1,
            "known_fee_fill_count": 0,
            "missing_fee_fill_count": 1,
            "unsupported_currency_fill_count": 0,
        },
    }

    health = build_collection_health(tmp_path, "alice", DAY, market_quality=_market_quality(rows=0), executions=executions)

    assert health["execution_fees"]["status"] == "missing"
    assert health["execution_fees"]["net_pnl_eligible"] is False
    assert "execution_fee_data_missing" in health["reasons"]
