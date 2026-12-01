from __future__ import annotations

from datetime import datetime
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo


collector = import_module("cloud.qqq_0dte_collector.app")


def test_quote_payload_preserves_selected_session_and_quote_timestamp() -> None:
    quote = SimpleNamespace(
        last_done=700.0,
        prev_close=699.0,
        timestamp=datetime(2026, 8, 14, 16, 0, tzinfo=ZoneInfo("America/New_York")),
        post_market_quote=SimpleNamespace(
            last_done=701.5,
            timestamp=datetime(2026, 8, 14, 17, 12, tzinfo=ZoneInfo("America/New_York")),
        ),
        pre_market_quote=None,
        overnight_quote=None,
    )

    payload = collector._quote_to_payload(
        "QQQ.US",
        quote,
        now_et=datetime(2026, 8, 14, 17, 30, tzinfo=ZoneInfo("America/New_York")),
    )

    assert payload["last"] == 701.5
    assert payload["price_type"] == "post_market"
    assert payload["quote_timestamp"].startswith("2026-08-14T17:12:00")
    assert payload["updated_at"] == payload["quote_timestamp"]
    assert payload["polled_at"]


def test_quote_payload_uses_regular_quote_on_weekend() -> None:
    quote = SimpleNamespace(
        last_done=700.0,
        prev_close=699.0,
        timestamp=datetime(2026, 8, 14, 16, 0, tzinfo=ZoneInfo("America/New_York")),
        post_market_quote=SimpleNamespace(last_done=701.5),
        pre_market_quote=SimpleNamespace(last_done=702.0),
        overnight_quote=SimpleNamespace(last_done=703.0),
    )

    payload = collector._quote_to_payload(
        "QQQ.US",
        quote,
        now_et=datetime(2026, 8, 16, 4, 0, tzinfo=ZoneInfo("America/New_York")),
    )

    assert payload["last"] == 700.0
    assert payload["price_type"] == "regular"


def test_cache_status_uses_file_metadata_without_parsing_payloads(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "klines").mkdir()
    (tmp_path / "option_klines").mkdir()
    (tmp_path / "klines" / "QQQ_US__1m__d180.json").write_text("not-json", encoding="utf-8")
    (tmp_path / "option_klines" / "2026-08-14__QQQ_US__0dte__1m.json").write_text("not-json", encoding="utf-8")
    monkeypatch.setattr(collector, "DATA_DIR", tmp_path)

    payload = collector.cache_status()

    assert payload["files"][0]["symbol"] == "QQQ.US"
    assert payload["files"][0]["days"] == 180
    assert payload["option_files"][0]["underlying"] == "QQQ.US"
    assert payload["option_files"][0]["kline"] == "1m"
