from __future__ import annotations

from datetime import datetime

from cloud.qqq_0dte_collector import app


def test_fixed_pool_keeps_earlier_contracts(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(app, "OPTION_POOL_MAX_SYMBOLS", 4)
    first = app._update_option_pool(
        underlying="QQQ.US",
        expiry="2026-07-24",
        selected_rows=[{"strike": 700, "call_symbol": "QQQ260724C700000.US", "put_symbol": "QQQ260724P700000.US"}],
        now_et=datetime(2026, 7, 24, 10, 0, tzinfo=app.ET),
    )
    second = app._update_option_pool(
        underlying="QQQ.US",
        expiry="2026-07-24",
        selected_rows=[{"strike": 710, "call_symbol": "QQQ260724C710000.US", "put_symbol": "QQQ260724P710000.US"}],
        now_et=datetime(2026, 7, 24, 11, 0, tzinfo=app.ET),
    )

    assert len(first["symbols"]) == 2
    assert set(second["symbols"]) == {
        "QQQ260724C700000.US",
        "QQQ260724P700000.US",
        "QQQ260724C710000.US",
        "QQQ260724P710000.US",
    }


def test_quality_report_marks_minute_gap_and_keeps_quote_source(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(app, "OPTION_GAP_MAX_MINUTES", 2)
    expiry = "2026-07-24"
    option_symbol = "QQQ260724C700000.US"
    app._update_option_pool(
        underlying="QQQ.US",
        expiry=expiry,
        selected_rows=[{"strike": 700, "call_symbol": option_symbol, "put_symbol": ""}],
        now_et=datetime(2026, 7, 24, 10, 0, tzinfo=app.ET),
    )
    app._merge_option_1m_bars(
        underlying="QQQ.US",
        expiry=expiry,
        snapshot_at_et="2026-07-24T10:00:10-04:00",
        quote_items=[{"symbol": option_symbol, "mark": 1.2, "bid": 1.1, "ask": 1.3, "mid": 1.2, "last_done": 1.2, "volume": 2, "source": "longbridge_push_quote"}],
    )
    app._merge_option_1m_bars(
        underlying="QQQ.US",
        expiry=expiry,
        snapshot_at_et="2026-07-24T10:04:10-04:00",
        quote_items=[{"symbol": option_symbol, "mark": 1.1, "bid": 1.0, "ask": 1.2, "mid": 1.1, "last_done": 1.1, "volume": 3, "source": "longbridge_option_quote_poll"}],
    )

    report = app._option_quality_report(
        underlying="QQQ.US",
        expiry=expiry,
        now_et=datetime(2026, 7, 24, 10, 5, tzinfo=app.ET),
    )
    rows = (app._read_json(app._option_kline_path("QQQ.US", expiry)) or {})["symbols"][option_symbol]

    assert report["incomplete_stream_count"] == 1
    assert report["max_gap_minutes"] == 3
    assert rows[0]["source"] == "longbridge_push_quote"
    assert rows[-1]["source"] == "longbridge_option_quote_poll"


def test_push_subscription_uses_sdk_4_compatible_signature(monkeypatch) -> None:
    class FakeQuoteContext:
        def __init__(self) -> None:
            self.calls = []

        def set_on_quote(self, _callback) -> None:
            return None

        def set_on_candlestick(self, _callback) -> None:
            return None

        def subscribe(self, symbols, sub_types) -> None:
            self.calls.append((symbols, sub_types))

    fake = FakeQuoteContext()
    monkeypatch.setattr(app, "_option_push_callbacks_bound", False)
    monkeypatch.setattr(app, "_option_push_subscribed", set())
    monkeypatch.setattr(app, "OPTION_PUSH_ENABLED", True)
    monkeypatch.setattr(app, "OPTION_PUSH_CANDLESTICK_ENABLED", False)

    result = app._ensure_option_push_subscriptions(fake, ["QQQ260728C680000.US"])

    assert result["error"] is None
    assert fake.calls and fake.calls[0][0] == ["QQQ260728C680000.US"]
