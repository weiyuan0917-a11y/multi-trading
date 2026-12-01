import json
from datetime import datetime

from api.services.qqq_daily_research_capture import capture_underlying_payload, underlying_capture_daily_health


def test_capture_retains_first_completed_observation_and_ignores_future(tmp_path):
    payload = {"symbol": "QQQ.US", "kline": "1m", "item_date_timezone": "UTC", "source": "broker_sdk_fresh", "items": [
        {"date": "2026-09-17T13:30:00", "open": 700, "high": 702, "low": 699, "close": 701, "volume": 1000},
        {"date": "2026-09-17T13:31:00", "open": 701, "high": 703, "low": 700, "close": 702, "volume": 1100},
    ]}
    now = datetime.fromisoformat("2026-09-17T13:31:10+00:00")
    result = capture_underlying_payload(payload, root=tmp_path, now=now)
    assert result["added_bars"] == 1
    path = tmp_path / "data" / "qqq_0dte" / "underlying_research" / "2026-09-17.json"
    captured = json.loads(path.read_text())
    assert captured["items"][0]["first_received_at"] == now.isoformat()
    payload["items"][0]["close"] = 700.5
    later = datetime.fromisoformat("2026-09-17T13:32:10+00:00")
    capture_underlying_payload(payload, root=tmp_path, now=later)
    captured = json.loads(path.read_text())
    assert len(captured["items"]) == 2
    assert captured["items"][0]["close"] == 701
    assert captured["items"][0]["first_received_at"] == now.isoformat()


def test_capture_rejects_unknown_timezone_wrong_symbol_and_bad_prices(tmp_path):
    payload = {"symbol": "QQQ.US", "kline": "1m", "items": []}
    assert capture_underlying_payload(payload, root=tmp_path)["status"] == "timezone_unverified"
    payload.update(symbol="SPY.US", item_date_timezone="UTC")
    assert capture_underlying_payload(payload, root=tmp_path)["status"] == "not_applicable"
    payload.update(symbol="QQQ.US", items=[{"date": "2026-09-17T13:30:00Z", "open": 700, "high": 699, "low": 698, "close": 700, "volume": 100}])
    result = capture_underlying_payload(payload, root=tmp_path, now=datetime.fromisoformat("2026-09-17T14:00:00+00:00"))
    assert result["added_bars"] == 0
    assert not (tmp_path / "data").exists()


def test_capture_respects_half_day_and_after_hours(tmp_path):
    row = {"open": 700, "high": 701, "low": 699, "close": 700, "volume": 100}
    payload = {"symbol": "QQQ.US", "kline": "1m", "item_date_timezone": "UTC", "items": [
        {"date": "2026-11-27T17:59:00Z", **row},
        {"date": "2026-11-27T18:00:00Z", **row},
    ]}
    result = capture_underlying_payload(payload, root=tmp_path, now=datetime.fromisoformat("2026-11-27T18:20:00+00:00"))
    assert result["added_bars"] == 1


def test_existing_market_endpoint_captures_verified_gateway_payload(tmp_path, monkeypatch):
    from api import main
    from api.services import qqq_daily_research_capture as capture

    payload = {"symbol": "QQQ.US", "kline": "1m", "item_date_timezone": "UTC", "items": [{"date": "2026-09-17T13:30:00", "open": 700, "high": 701, "low": 699, "close": 700, "volume": 100}]}
    monkeypatch.setattr(main, "ROOT", str(tmp_path))
    monkeypatch.setattr(main, "_gateway_get_json", lambda *a, **kw: payload)
    monkeypatch.setattr(main, "_effective_market_owner_id", lambda owner: "alice")
    monkeypatch.setattr(main, "_optional_request_owner_id", lambda *a: "alice")
    monkeypatch.setattr(main, "_merge_fosun_push_today_bars_if_available", lambda **kw: (kw["base_bars"], {}))
    calls = []
    monkeypatch.setattr(capture, "capture_underlying_payload", lambda data, **kw: calls.append(data))
    result = main.internal_longport_history_bars("QQQ.US", account_id=None, days=1, kline="1m", priority=None, fresh=False, authorization=None, x_api_key=None, x_local_owner=None)
    assert result["items"] == payload["items"]
    assert len(calls) == 1
    assert calls[0]["item_date_timezone"] == "UTC"


def test_underlying_capture_daily_health_reports_missing_and_gap(tmp_path):
    payload = {
        "symbol": "QQQ.US",
        "kline": "1m",
        "item_date_timezone": "UTC",
        "items": [
            {"date": "2026-09-17T13:30:00Z", "open": 700, "high": 701, "low": 699, "close": 700, "volume": 100},
            {"date": "2026-09-17T13:32:00Z", "open": 702, "high": 703, "low": 701, "close": 702, "volume": 120},
        ],
    }
    capture_underlying_payload(payload, root=tmp_path, now=datetime.fromisoformat("2026-09-17T13:33:10+00:00"))

    health = underlying_capture_daily_health(
        "2026-09-17",
        root=tmp_path,
        now=datetime.fromisoformat("2026-09-17T13:33:10+00:00"),
        late_after_seconds=180,
    )

    assert health["status"] == "partial"
    assert health["expected_bars"] == 3
    assert health["observed_bars"] == 2
    assert health["missing_bars"] == 1
    assert health["max_gap_minutes"] == 1
    assert health["late_bars"] == 0


def test_underlying_capture_daily_health_counts_late_receipt(tmp_path):
    payload = {
        "symbol": "QQQ.US",
        "kline": "1m",
        "item_date_timezone": "UTC",
        "items": [{"date": "2026-09-17T13:30:00Z", "open": 700, "high": 701, "low": 699, "close": 700, "volume": 100}],
    }
    capture_underlying_payload(payload, root=tmp_path, now=datetime.fromisoformat("2026-09-17T13:35:00+00:00"))

    health = underlying_capture_daily_health(
        "2026-09-17",
        root=tmp_path,
        now=datetime.fromisoformat("2026-09-17T13:35:00+00:00"),
    )

    assert health["status"] == "partial"
    assert health["expected_bars"] == 5
    assert health["observed_bars"] == 1
    assert health["missing_bars"] == 4
    assert health["max_gap_minutes"] == 4
    assert health["late_bars"] == 1
    assert health["max_lateness_seconds"] == 240.0
