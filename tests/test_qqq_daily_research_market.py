from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from api import qqq_0dte_live_worker as worker
from api.services.qqq_0dte_quote_store import insert_quote_snapshots
from api.services.qqq_daily_research_market import build_market_research
from api.services.qqq_0dte_opportunity_events import make_market_snapshot_id
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig

NY = ZoneInfo("America/New_York")
DAY = "2026-09-01"


def stamp(clock: str, day: str = DAY) -> datetime:
    return datetime.fromisoformat(day + "T" + clock).replace(tzinfo=NY)


def quote(clock: str, *, right="C", strike=100, day=DAY, **overrides) -> dict:
    at = stamp(clock, day)
    row = {"ts_utc": at.astimezone(timezone.utc).isoformat(), "ts_et": at.isoformat(), "minute_et": at.replace(second=0, microsecond=0).isoformat(), "underlying": "QQQ.US", "underlying_price": 100.0, "option_symbol": f"QQQ{day.replace('-', '')}{right}{strike}", "expiry": day, "right": right, "strike": strike, "bid": 1.0, "ask": 1.04, "bid_size": 5, "ask_size": 5, "iv": 0.2, "quote_source": "option_quote", "bid_source": "option_quote_bid", "ask_source": "option_quote_ask", "multiplier": 100, "stale": 0}
    row.update(overrides)
    return row


def save_quotes(root: Path, rows: list[dict]) -> None:
    insert_quote_snapshots(rows, str(root / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"))


def path_quotes(*, right="C", day=DAY, bid=1.0) -> list[dict]:
    start = stamp("09:35:00", day)
    return [quote((start + timedelta(minutes=index)).strftime("%H:%M:%S"), right=right, day=day, bid=bid, ask=bid + 0.04) for index in range(16)]


def save_bars(root: Path, rows: list[dict]) -> Path:
    path = root / "data" / "klines" / "QQQ_US__1m__d1.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"meta": {"symbol": "QQQ.US", "item_date_timezone": "UTC"}, "items": rows}), encoding="utf-8")
    return path


def bar(clock: str, *, day=DAY, price=100, volume=10) -> dict:
    return {"date": stamp(clock, day).astimezone(timezone.utc).isoformat(), "open": price, "high": price + 1, "low": price - 1, "close": price, "volume": volume}


def test_missing_data_preserves_fixed_grid_and_does_not_create_inputs(tmp_path):
    report = build_market_research(tmp_path, DAY)
    assert report["market"]["status"] == "missing"
    assert len(report["feature_snapshots"]) == 78
    assert len(report["opportunities"]) == 156
    assert all(row["quote_estimated_net_pnl_usd"] is None for row in report["opportunities"])
    assert report["opportunities"][-1]["reasons"] == ["insufficient_regular_session_horizon"]
    assert list(tmp_path.iterdir()) == []


def test_market_snapshot_id_is_shared_by_feature_and_call_put_samples(tmp_path):
    report = build_market_research(tmp_path, DAY)
    feature = report["feature_snapshots"][0]
    expected = make_market_snapshot_id(
        session_date=DAY,
        symbol="QQQ.US",
        bar_utc=stamp("09:35:00").astimezone(timezone.utc).isoformat(),
    )
    assert feature["market_snapshot_id"] == expected
    assert [sample["market_snapshot_id"] for sample in report["opportunities"][:2]] == [expected, expected]


def test_worker_completed_bar_matches_the_following_daily_observation_snapshot(tmp_path):
    report = build_market_research(tmp_path, DAY)
    worker_ids = worker._opportunity_identity_fields(
        symbol="QQQ.US",
        session_date=DAY,
        # `Bar.date` is the 09:34 ET bar open, and its completed observation
        # is the 09:35 ET daily-research boundary.
        bar_dt=stamp("09:34:00").astimezone(timezone.utc),
        cfg=Qqq0dteConfig(symbol="QQQ.US", assume_bars_timezone="UTC"),
        strategy_variant="gamma_pro",
    )
    assert worker_ids["market_snapshot_id"] == report["feature_snapshots"][0]["market_snapshot_id"]


def test_features_use_completed_bars_and_previous_session_same_time_volume(tmp_path):
    start = stamp("09:30:00")
    rows = [bar((start + timedelta(minutes=index)).strftime("%H:%M:%S")) for index in range(16)]
    rows += [bar((start + timedelta(minutes=index)).strftime("%H:%M:%S"), day="2026-08-31", volume=5) for index in range(16)]
    rows.append(bar("15:59:00", day="2026-08-31", price=80))
    save_bars(tmp_path, rows)
    before = build_market_research(tmp_path, DAY)["feature_snapshots"][0]
    assert before["known_at"] == stamp("09:35:00").isoformat()
    assert before["underlying_completed_bars"] == 5
    assert before["gap_pct"] == 25
    assert before["relative_volume"] == 2
    assert before["vwap_deviation_pct"] == 0
    assert before["opening_range_position"] is None
    # A giant move in the current, unfinished bar cannot enter the 09:35 feature.
    rows[5] = bar("09:35:00", price=1000, volume=100000)
    save_bars(tmp_path, rows)
    after = build_market_research(tmp_path, DAY)["feature_snapshots"][0]
    assert after == before
    later = build_market_research(tmp_path, DAY)["feature_snapshots"][2]
    assert later["opening_range_position"] is not None


def test_strict_expiry_underlying_regular_session_and_timestamp_filters(tmp_path):
    valid = quote("09:35:00")
    rows = [valid,
            quote("09:35:00", underlying="SPY.US", option_symbol="SPY"),
            quote("09:35:00", expiry="2026-09-02", option_symbol="QQQ_NEXT_DAY"),
            quote("16:00:00"), quote("09:29:59"),
            quote("09:36:00", ts_utc="2026-09-01T13:36:00", option_symbol="NAIVE"),
            quote("09:37:00", ts_et=stamp("09:30:00").isoformat(), option_symbol="INCONSISTENT")]
    save_quotes(tmp_path, rows)
    report = build_market_research(tmp_path, DAY)
    assert report["data_quality"]["quote_row_count"] == 1
    assert report["data_quality"]["contract_count"] == 1
    assert report["sources"][0]["rejected_counts"] == {"outside_regular_session": 2, "invalid_or_naive_timestamp": 1, "inconsistent_timestamp_metadata": 1}
    assert report["opportunities"][0]["option_symbol"] == valid["option_symbol"]


def test_quote_outcome_uses_ask_bid_costs_retains_losers_and_no_same_bar_high(tmp_path):
    rows = path_quotes()
    # Entry spread itself cannot become an exit; outcome starts strictly later.
    rows[0]["last"] = 999
    rows[0]["mid"] = 999
    rows.append(quote("09:51:00", bid=100, ask=100.04))
    save_quotes(tmp_path, rows)
    report = build_market_research(tmp_path, DAY)
    sample = report["opportunities"][0]
    assert sample["status"] == "estimated"
    assert sample["quote_estimated_net_pnl_usd"] == pytest.approx(-7.3)
    assert sample["quote_estimated_mfe_usd"] == pytest.approx(-7.3)
    assert sample["quote_estimated_mae_usd"] == pytest.approx(-7.3)
    assert sample["observed_window_upper_bound_usd"] == pytest.approx(-7.3)
    assert sample["exit_quote"]["quote_at"] == stamp("09:50:00").astimezone(timezone.utc).isoformat()
    assert sample["path_quality"]["valid_quote_count"] == 15
    assert report["feature_snapshots"][0]["atm_iv"] is None
    assert report["feature_snapshots"][0]["atm_iv_raw_by_right"]["C"]["value"] == .2
    assert "provenance" in report["feature_snapshots"][0]["missing_reasons"]["atm_iv"]


def test_quote_public_exposes_provider_timestamp_and_greek_source(tmp_path):
    rows = path_quotes()
    rows[0].update(
        {
            "provider_quote_ts_utc": stamp("09:34:58").astimezone(timezone.utc).isoformat(),
            "collector_received_ts_utc": stamp("09:35:02").astimezone(timezone.utc).isoformat(),
            "quote_age_seconds": 4.0,
            "greek_source": "mixed",
            "trade_status": "Normal",
            "contract_size": 100,
        }
    )
    rows.append(quote("09:51:00", bid=100, ask=100.04))
    save_quotes(tmp_path, rows)

    entry = build_market_research(tmp_path, DAY)["opportunities"][0]["entry_quote"]

    assert entry["provider_quote_at"] == rows[0]["provider_quote_ts_utc"]
    assert entry["collector_received_at"] == rows[0]["collector_received_ts_utc"]
    assert entry["provider_quote_age_seconds"] == 4.0
    assert entry["greeks_provenance"] == "mixed"
    assert entry["trade_status"] == "Normal"
    assert entry["contract_size"] == 100.0


def test_priority_depth_receipt_can_verify_bid_ask_without_rewriting_provider_time(tmp_path):
    rows = path_quotes()
    for row in rows:
        observed = datetime.fromisoformat(row["ts_utc"])
        row.update(
            {
                "quote_source": "priority_depth_refresh",
                "bid_source": "priority_depth_bid",
                "ask_source": "priority_depth_ask",
                "provider_quote_ts_utc": (observed - timedelta(minutes=5)).isoformat(),
                "quote_age_seconds": 300.0,
                "quote_observed_at_utc": observed.isoformat(),
                "quote_observation_source": "priority_depth_request_receipt",
                "priority_depth_refresh_reason": "provider_quote_age_exceeded",
                "priority_depth_refresh_outcome": "two_sided_refreshed",
                "stale": 0,
            }
        )
    save_quotes(tmp_path, rows)

    sample = build_market_research(tmp_path, DAY)["opportunities"][0]

    assert sample["status"] == "estimated"
    assert sample["entry_quote"]["provider_quote_age_seconds"] == 300.0
    assert sample["entry_quote"]["quote_observation_source"] == "priority_depth_request_receipt"
    assert sample["entry_quote"]["priority_depth_refresh_outcome"] == "two_sided_refreshed"


def test_complete_fallback_depth_receipt_can_verify_bid_ask_without_rewriting_provider_time(tmp_path):
    rows = path_quotes()
    for row in rows:
        observed = datetime.fromisoformat(row["ts_utc"])
        row.update(
            {
                "quote_source": "direct_depth_refresh",
                "bid_source": "direct_depth_bid",
                "ask_source": "direct_depth_ask",
                "provider_quote_ts_utc": (observed - timedelta(minutes=5)).isoformat(),
                "quote_age_seconds": 300.0,
                "quote_observed_at_utc": observed.isoformat(),
                "quote_observation_source": "direct_depth_request_receipt",
                "depth_refresh_reason": "fallback_missing_quote_components",
                "depth_refresh_outcome": "two_sided_refreshed",
                "stale": 0,
            }
        )
    save_quotes(tmp_path, rows)

    sample = build_market_research(tmp_path, DAY)["opportunities"][0]

    assert sample["status"] == "estimated"
    assert sample["entry_quote"]["provider_quote_age_seconds"] == 300.0
    assert sample["entry_quote"]["quote_observation_source"] == "direct_depth_request_receipt"
    assert sample["entry_quote"]["depth_refresh_outcome"] == "two_sided_refreshed"


def test_partial_priority_depth_refresh_does_not_bypass_provider_freshness(tmp_path):
    rows = path_quotes()
    rows[0].update(
        {
            "quote_source": "priority_depth_refresh",
            "provider_quote_ts_utc": stamp("09:30:00").astimezone(timezone.utc).isoformat(),
            "quote_age_seconds": 300.0,
            "quote_observed_at_utc": stamp("09:35:00").astimezone(timezone.utc).isoformat(),
            "quote_observation_source": "priority_depth_request_receipt",
            "priority_depth_refresh_outcome": "partial_refresh",
            "stale": 0,
        }
    )
    save_quotes(tmp_path, rows)

    sample = build_market_research(tmp_path, DAY)["opportunities"][0]

    assert sample["status"] == "rejected"
    assert "provider_quote_age_exceeded" in sample["reasons"]


def test_future_contract_never_changes_selection_and_no_coverage_cherry_picking(tmp_path):
    rows = [quote("09:35:00", strike=101)]
    rows += [quote(f"09:{minute:02d}:00", strike=100, bid=10, ask=10.1) for minute in range(36, 51)]
    save_quotes(tmp_path, rows)
    sample = build_market_research(tmp_path, DAY)["opportunities"][0]
    assert sample["strike"] == 101
    assert sample["status"] == "unavailable"
    assert sample["reasons"] == ["future_contract_quotes_missing"]


def test_aggregate_minutes_cannot_hide_selected_contract_gaps(tmp_path):
    rows = [quote("09:35:00"), quote("09:50:00")]
    rows += [quote(f"09:{minute:02d}:00", strike=104) for minute in range(35, 51)]
    save_quotes(tmp_path, rows)
    report = build_market_research(tmp_path, DAY)
    sample = report["opportunities"][0]
    assert report["data_quality"]["quote_minutes_any_contract"] == 16
    assert sample["status"] == "unavailable"
    assert sample["reasons"] == ["selected_contract_path_gap"]
    assert sample["quote_estimated_net_pnl_usd"] is None
    assert sample["path_quality"]["max_valid_quote_gap_seconds"] == 900
    assert report["data_quality"]["per_selected_contract"][0]["valid_quote_minutes"] == 2


@pytest.mark.parametrize("overrides,reason", [
    ({"bid": None, "last": 4, "mid": 4}, "missing_positive_bid_ask"),
    ({"ask": .01, "bid": .009}, "premium_below_minimum"),
    ({"bid": 1, "ask": 2}, "spread_too_wide"),
    ({"bid": 2, "ask": 1}, "crossed_market"),
    ({"ask_size": None}, "insufficient_or_missing_quote_size"),
    ({"stale": 1}, "quote_stale_or_staleness_unknown"),
    ({"bid_source": ""}, "bid_ask_provenance_missing"),
    ({"multiplier": 10}, "standard_multiplier_unverified"),
])
def test_entry_quality_filters_fail_closed(tmp_path, overrides, reason):
    rows = path_quotes()
    rows[0].update(overrides)
    save_quotes(tmp_path, rows)
    # Retain another fresh spot when the selected contract is explicitly stale.
    save_bars(tmp_path, [bar("09:34:00")])
    sample = build_market_research(tmp_path, DAY)["opportunities"][0]
    assert sample["status"] == "rejected"
    assert reason in sample["reasons"]
    assert sample["quote_estimated_net_pnl_usd"] is None


def test_invalid_latest_exit_is_not_replaced_by_earlier_valid_quote(tmp_path):
    rows = path_quotes()
    rows[-1]["bid"] = None
    save_quotes(tmp_path, rows)
    sample = build_market_research(tmp_path, DAY)["opportunities"][0]
    assert sample["status"] == "unavailable"
    assert "exit_missing_positive_bid_ask" in sample["reasons"]


def test_early_close_and_non_trading_session_bound_grid(tmp_path):
    report = build_market_research(tmp_path, "2026-11-27")
    assert report["market"]["expected_minutes"] == 210
    assert len(report["feature_snapshots"]) == 42
    assert len(report["opportunities"]) == 84
    assert report["feature_snapshots"][-1]["known_at"] == "2026-11-27T13:00:00-05:00"
    holiday = build_market_research(tmp_path, "2026-11-26")
    assert holiday["market"]["status"] == "non_trading_session"
    assert holiday["opportunities"] == []


def test_source_fingerprint_tracks_quote_revision_and_read_is_deterministic(tmp_path):
    save_quotes(tmp_path, path_quotes())
    first = build_market_research(tmp_path, DAY)
    again = build_market_research(tmp_path, DAY)
    assert first == again
    save_quotes(tmp_path, [quote("10:01:00")])
    changed = build_market_research(tmp_path, DAY)
    assert changed["sources"][0]["sha256"] != first["sources"][0]["sha256"]
    assert changed["feature_snapshots"][0] == first["feature_snapshots"][0]


def test_daily_midnight_date_markers_cannot_leak_current_day_close(tmp_path):
    save_bars(tmp_path, [bar("09:30:00")])
    daily = tmp_path / "data" / "klines" / "QQQ_US__1d__d1.json"
    daily.write_text(json.dumps({"meta": {"symbol": "QQQ.US", "item_date_timezone": "UTC"}, "items": [
        {"date": "2026-08-31T00:00:00", "close": 80},
        {"date": "2026-09-01T00:00:00", "close": 1000},
    ]}), encoding="utf-8")
    report = build_market_research(tmp_path, DAY)
    assert report["market"]["previous_close"] == 80
    assert report["feature_snapshots"][0]["gap_pct"] == 25


def save_capture(root: Path, rows: list[dict], *, day=DAY, received_at=None, delay_seconds=0) -> Path:
    captured = []
    for row in rows:
        at = datetime.fromisoformat(row["date"])
        captured.append({**row, "first_received_at": received_at or (at + timedelta(minutes=1, seconds=delay_seconds)).isoformat(), "source": "normalized_market_reader"})
    path = root / "data" / "qqq_0dte" / "underlying_research" / (day + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"meta": {"symbol": "QQQ.US", "kline": "1m", "item_date_timezone": "UTC", "observation_policy": "first_completed_observation"}, "items": captured}), encoding="utf-8")
    return path


def test_frozen_underlying_inputs_take_precedence_and_retain_receipt_provenance(tmp_path):
    rows = [bar(f"09:{minute:02d}:00", price=100) for minute in range(30, 35)]
    save_capture(tmp_path, rows)
    # A newer mutable cache revision cannot overwrite captured observations.
    save_bars(tmp_path, [bar(f"09:{minute:02d}:00", price=1000) for minute in range(30, 35)])
    save_capture(tmp_path, [bar("15:59:00", day="2026-08-31", price=80)], day="2026-08-31")
    report = build_market_research(tmp_path, DAY)
    feature = report["feature_snapshots"][0]
    assert feature["spot"] == 100
    assert feature["gap_pct"] == 25
    assert feature["underlying_input_provenance"]["recorded_receipt_bar_count"] == 5
    assert feature["underlying_input_provenance"]["first_received_at"] == stamp("09:35:00").astimezone(timezone.utc).isoformat()
    sources = [source for source in report["sources"] if source["kind"] == "underlying_first_observation_capture"]
    assert len(sources) == 2
    assert sources[0]["observation_policy"] == "first_completed_observation"
    assert sources[0]["rows_with_receipt_timestamp"] == 5
    assert sources[0]["first_received_at_max"] == stamp("09:35:00").astimezone(timezone.utc).isoformat()


def test_end_of_day_captured_bars_cannot_backdate_feature_availability(tmp_path):
    rows = [bar(f"09:{minute:02d}:00") for minute in range(30, 35)]
    rows.append(bar("15:59:00", price=110))
    save_capture(tmp_path, rows, received_at=stamp("16:20:00").isoformat())
    save_bars(tmp_path, rows)
    report = build_market_research(tmp_path, DAY)
    early = report["feature_snapshots"][0]
    assert early["underlying_completed_bars"] == 0
    assert early["spot"] is None
    assert early["vwap_deviation_pct"] is None
    assert early["underlying_input_provenance"]["excluded_not_yet_received_bar_count"] == 5
    assert early["missing_reasons"]["underlying_receipt"] == "completed_bars_not_yet_received_at_snapshot"
    # Posthoc market summary can still show the observed closing value.
    assert report["market"]["close"] == 110


def test_previous_day_backfill_is_not_available_before_first_receipt(tmp_path):
    current = [bar(f"09:{minute:02d}:00") for minute in range(30, 35)]
    prior = [bar(f"09:{minute:02d}:00", day="2026-08-31", volume=5) for minute in range(30, 35)]
    prior.append(bar("15:59:00", day="2026-08-31", price=80))
    save_capture(tmp_path, current)
    save_capture(tmp_path, prior, day="2026-08-31", received_at=stamp("10:00:00").isoformat())
    report = build_market_research(tmp_path, DAY)
    early = report["feature_snapshots"][0]
    assert report["market"]["previous_close"] == 80
    assert early["gap_pct"] is None
    assert early["relative_volume"] is None


def test_immediate_entry_bid_mark_is_included_in_adverse_excursion(tmp_path):
    rows = path_quotes(bid=1.5)
    rows[0].update(bid=1.0, ask=1.04)
    save_quotes(tmp_path, rows)
    sample = build_market_research(tmp_path, DAY)["opportunities"][0]
    assert sample["status"] == "estimated"
    assert sample["quote_estimated_net_pnl_usd"] == pytest.approx(42.7)
    assert sample["quote_estimated_mfe_usd"] == pytest.approx(42.7)
    assert sample["quote_estimated_mae_usd"] == pytest.approx(-7.3)


def test_small_receipt_delay_uses_recent_complete_prefix_and_same_prior_cutoff(tmp_path):
    current = [bar(f"09:{minute:02d}:00") for minute in range(30, 40)]
    prior = [bar(f"09:{minute:02d}:00", day="2026-08-31", volume=5) for minute in range(30, 40)]
    # Neither the not-yet-received current minute nor the corresponding later
    # prior-session minute can enter the 09:35 sample's 09:34 cutoff.
    current[4] = bar("09:34:00", price=1000, volume=100000)
    prior[4] = bar("09:34:00", day="2026-08-31", volume=100000)
    save_capture(tmp_path, current, delay_seconds=3)
    save_capture(tmp_path, prior, day="2026-08-31", delay_seconds=3)
    sample = build_market_research(tmp_path, DAY)["feature_snapshots"][0]
    assert sample["known_at"] == stamp("09:35:00").isoformat()
    assert sample["underlying_feature_cutoff_at"] == stamp("09:34:00").isoformat()
    assert sample["underlying_data_age_seconds"] == 60
    assert sample["underlying_completed_bars"] == 4
    assert sample["underlying_feature_expected_bars"] == 4
    assert sample["underlying_contiguous_prefix_complete"] is True
    assert sample["spot"] == 100
    assert sample["vwap_deviation_pct"] == 0
    assert sample["relative_volume"] == 2
    assert sample["underlying_input_provenance"]["first_received_at"] == stamp("09:34:03").astimezone(timezone.utc).isoformat()


@pytest.mark.parametrize("missing_day", [DAY, "2026-08-31"])
def test_recent_cutoff_cannot_hide_internal_prefix_gap(tmp_path, missing_day):
    current = [bar(f"09:{minute:02d}:00") for minute in range(30, 40) if not (missing_day == DAY and minute == 32)]
    prior = [bar(f"09:{minute:02d}:00", day="2026-08-31", volume=5) for minute in range(30, 40) if not (missing_day == "2026-08-31" and minute == 32)]
    save_capture(tmp_path, current, delay_seconds=3)
    save_capture(tmp_path, prior, day="2026-08-31", delay_seconds=3)
    sample = build_market_research(tmp_path, DAY)["feature_snapshots"][0]
    assert sample["underlying_data_age_seconds"] == 60
    assert sample["relative_volume"] is None
    if missing_day == DAY:
        assert sample["underlying_contiguous_prefix_complete"] is False
        assert sample["vwap_deviation_pct"] is None
        assert sample["realized_volatility_pct"] is None
    else:
        assert sample["underlying_contiguous_prefix_complete"] is True
        assert sample["vwap_deviation_pct"] == 0


def test_complete_but_stale_prefix_is_not_used(tmp_path):
    current = [bar(f"09:{minute:02d}:00") for minute in range(30, 34)]
    save_capture(tmp_path, current, delay_seconds=3)
    sample = build_market_research(tmp_path, DAY)["feature_snapshots"][1]
    assert sample["known_at"] == stamp("09:40:00").isoformat()
    assert sample["underlying_feature_cutoff_at"] == stamp("09:34:00").isoformat()
    assert sample["underlying_data_age_seconds"] == 360
    assert sample["underlying_contiguous_prefix_complete"] is False
    assert sample["spot"] is None
    assert sample["vwap_deviation_pct"] is None
    assert sample["relative_volume"] is None
    assert sample["missing_reasons"]["underlying_data_age"] == "underlying_feature_cutoff_stale"
