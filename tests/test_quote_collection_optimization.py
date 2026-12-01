from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from api import qqq_0dte_quote_collector_worker as collector
from api.qqq_0dte_live_worker import _enqueue_entry_depth_requests, _evaluate_entry_legs_quality
from api.services.qqq_0dte_quote_store import (
    depth_request_summary,
    enqueue_depth_requests,
    finish_depth_requests,
    insert_quote_snapshots,
    pending_depth_requests,
    quote_data_quality,
    claim_depth_requests,
)


def test_depth_request_queue_is_deduplicated_and_auditable(tmp_path: Path) -> None:
    db_path = str(tmp_path / "queue.sqlite3")
    request = {
        "owner_id": "Alice",
        "underlying": "QQQ.US",
        "expiry": "2026-10-16",
        "option_symbol": "QQQ261016C00600000.US",
        "leg_role": "call",
        "priority": 1000,
        "request_reason": "entry_candidate",
    }

    first = enqueue_depth_requests([request], db_path=db_path)
    second = enqueue_depth_requests([request], db_path=db_path)

    assert first["inserted"] == 1
    assert second["inserted"] == 0
    assert second["deduplicated"] == 1
    pending = pending_depth_requests(db_path=db_path, owner_id="alice", underlying="QQQ.US", expiry="2026-10-16")
    assert len(pending) == 1

    request_id = pending[0]["request_id"]
    assert claim_depth_requests([request_id], collection_cycle_id="cycle-1", db_path=db_path) == 1
    assert finish_depth_requests(
        [{"request_id": request_id, "status": "complete"}],
        db_path=db_path,
    ) == 1

    summary = depth_request_summary(db_path=db_path, owner_id="alice")
    assert summary["total"] == 1
    assert summary["complete"] == 1
    assert summary["completion_pct"] == 100.0


def test_entry_depth_requests_publish_only_buy_legs(tmp_path: Path) -> None:
    db_path = str(tmp_path / "entry-queue.sqlite3")
    result = _enqueue_entry_depth_requests(
        {
            "legs": [
                {"symbol": "QQQ261016C00600000.US", "side": "buy", "contracts": 1},
                {"symbol": "QQQ261016P00595000.US", "side": "sell", "contracts": 1},
            ]
        },
        {
            "owner_id": "alice",
            "account_id": "paper",
            "db_path": db_path,
        },
    )

    assert result["inserted"] == 1
    rows = pending_depth_requests(db_path=db_path, owner_id="alice")
    assert [row["option_symbol"] for row in rows] == ["QQQ261016C00600000.US"]
    assert rows[0]["priority"] == 1000


def test_depth_retry_recovers_from_incomplete_first_response(monkeypatch) -> None:
    responses = iter(
        [
            {"bids": [{"price": 1.0}], "asks": []},
            {"bids": [{"price": 1.0, "volume": 3}], "asks": [{"price": 1.2, "volume": 4}]},
        ]
    )
    calls: list[str] = []

    def fake_depth(_context, symbol):
        calls.append(symbol)
        return next(responses)

    monkeypatch.setattr(collector.broker_service, "get_depth", fake_depth)

    result = collector._depth_bid_ask(
        object(),
        "QQQ261016C00600000.US",
        empty_retry_count=1,
        retry_backoff_seconds=0,
    )

    assert calls == ["QQQ261016C00600000.US", "QQQ261016C00600000.US"]
    assert result["bid"] == 1.0
    assert result["ask"] == 1.2
    assert result["bid_size"] == 3.0
    assert result["ask_size"] == 4.0
    assert result["_empty_retry_count"] == 1


def test_candidate_leg_quality_reports_each_blocked_leg() -> None:
    result = _evaluate_entry_legs_quality(
        [
            {"symbol": "QQQ261016C00600000.US", "blocks": []},
            {"symbol": "QQQ261016P00595000.US", "blocks": ["fresh_depth_bid_ask_unavailable"]},
        ]
    )

    assert result["status"] == "blocked"
    assert result["eligible"] is False
    assert result["leg_count"] == 2
    assert result["blocked_leg_count"] == 1
    assert result["blocks"] == ["QQQ261016P00595000.US:fresh_depth_bid_ask_unavailable"]


def test_quality_splits_analysis_execution_and_contract_minute_coverage(tmp_path: Path) -> None:
    db_path = str(tmp_path / "quality.sqlite3")
    rows = []
    symbols = ["QQQ261016C00600000.US", "QQQ261016P00595000.US"]
    minutes = {
        symbols[0]: ["09:30", "09:31", "09:32"],
        symbols[1]: ["09:30", "09:32"],
    }
    for symbol, minute_values in minutes.items():
        right = "C" if "C" in symbol[7:14] else "P"
        for minute in minute_values:
            ts = f"2026-10-16T13:{minute[3:]}:00+00:00"
            rows.append(
                {
                    "ts_utc": ts,
                    "ts_et": f"2026-10-16T{minute}:00-04:00",
                    "minute_et": f"2026-10-16T{minute}:00-04:00",
                    "underlying": "QQQ.US",
                    "underlying_price": 600.0,
                    "option_symbol": symbol,
                    "expiry": "2026-10-16",
                    "right": right,
                    "strike": 600.0 if right == "C" else 595.0,
                    "bid": 1.0,
                    "ask": 1.1,
                    "open_interest": 100.0,
                    "iv": 0.25,
                    "delta": 0.5,
                    "gamma": 0.1,
                    "theta": -0.1,
                    "vega": 0.2,
                }
            )
    assert insert_quote_snapshots(rows, db_path=db_path)["inserted"] == len(rows)

    quality = quote_data_quality(
        db_path,
        day_et="2026-10-16",
        underlying="QQQ.US",
        expiry="2026-10-16",
        as_of=datetime(2026, 10, 16, 13, 33, tzinfo=timezone.utc),
    )

    assert quality["analysis_score"] == 100.0
    assert quality["execution_score"] < quality["analysis_score"]
    assert quality["intraday_expected_row_count"] == 6
    assert quality["intraday_contract_min_coverage_pct"] == 66.7
    assert quality["historical_score"] == 83.3
