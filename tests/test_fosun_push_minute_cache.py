from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from api.services.fosun_push_minute_cache import (
    FosunPushMinuteCache,
    _ConnectionState,
    parse_fosun_minute_payload,
)
from mcp_server.backtest_engine import Bar


def _today_et() -> tuple[str, int]:
    day = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York")).date()
    return day.isoformat(), int(day.strftime("%Y%m%d"))


class TestFosunPushMinuteCache(unittest.TestCase):
    def test_parse_minute_payload_scales_price_and_uses_utc_naive_time(self):
        bars = parse_fosun_minute_payload(
            "QQQ.US",
            "min",
            {
                "basic": {"date": 20260611, "pClose": 6936900, "power": 4},
                "minuteQuote": [
                    {"time": 930, "price": 6941200, "vol": 100, "avg": 6940000},
                    {"time": 931, "price": 6945000, "vol": 80, "avg": 6943000},
                ],
            },
        )

        self.assertEqual(2, len(bars))
        self.assertEqual(datetime(2026, 6, 11, 13, 30), bars[0].date)
        self.assertAlmostEqual(694.12, bars[0].close)
        self.assertAlmostEqual(693.69, bars[0].open)
        self.assertAlmostEqual(694.50, bars[1].close)
        self.assertAlmostEqual(694.12, bars[1].open)

    def test_handle_push_frame_updates_and_persists_cache(self):
        _day_iso, day_int = _today_et()
        with tempfile.TemporaryDirectory() as tmp:
            cache = FosunPushMinuteCache(cache_dir=tmp, ws_url="ws://127.0.0.1/unused")
            updated = cache.handle_push_frame(
                {
                    "topic": "pmin",
                    "items": [
                        {
                            "code": "usQQQ",
                            "msg": {
                                "basic": {"date": day_int, "pClose": 6936900, "power": 4},
                                "minutes": [{"time": 900, "price": 6940000, "vol": 20}],
                            },
                        }
                    ],
                }
            )

            self.assertEqual(1, updated)
            bars = cache.get_bars("QQQ.US", days=1)
            self.assertEqual(1, len(bars))
            self.assertAlmostEqual(694.0, bars[0].close)

            cache2 = FosunPushMinuteCache(cache_dir=tmp, ws_url="ws://127.0.0.1/unused")
            self.assertEqual(1, len(cache2.get_bars("QQQ.US", days=1)))

    def test_update_same_minute_keeps_original_open_and_updates_close(self):
        _day_iso, day_int = _today_et()
        parsed = parse_fosun_minute_payload(
            "QQQ.US",
            "min",
            {"basic": {"date": day_int, "pClose": 6930000, "power": 4}, "minutes": [{"time": 930, "price": 6940000, "vol": 10}]},
        )
        self.assertEqual(1, len(parsed))
        dt = parsed[0].date
        with tempfile.TemporaryDirectory() as tmp:
            cache = FosunPushMinuteCache(cache_dir=tmp, ws_url="ws://127.0.0.1/unused")
            cache.update_bars(
                symbol="QQQ.US",
                bars=[Bar(date=dt, open=693.0, high=694.0, low=693.0, close=694.0, volume=10)],
            )
            cache.update_bars(
                symbol="QQQ.US",
                bars=[Bar(date=dt, open=694.0, high=695.0, low=692.5, close=692.8, volume=12)],
            )

            bars = cache.get_bars("QQQ.US", days=1)
            self.assertEqual(1, len(bars))
            self.assertAlmostEqual(693.0, bars[0].open)
            self.assertAlmostEqual(695.0, bars[0].high)
            self.assertAlmostEqual(692.5, bars[0].low)
            self.assertAlmostEqual(692.8, bars[0].close)
            self.assertAlmostEqual(12.0, bars[0].volume)

    def test_status_marks_all_denied_subscription_as_not_subscribed(self):
        class _DummyClient:
            pass

        cache = FosunPushMinuteCache(cache_dir="unused", ws_url="ws://127.0.0.1/unused")
        cache._connections[("alice:123", "QQQ.US")] = _ConnectionState(
            account_key="alice:123",
            symbol="QQQ.US",
            code="usQQQ",
            client=_DummyClient(),
            topics=("pmin", "min", "min_nt"),
            client_identity=1,
        )
        state = cache._connections[("alice:123", "QQQ.US")]
        state.subscribed = True
        state.sub_rep = [
            {"topic": "pmin", "denied": ["usQQQ"]},
            {"topic": "min", "denied": ["usQQQ"]},
            {"topic": "min_nt", "denied": ["usQQQ"]},
        ]
        status = cache.status(account_key="alice:123", symbol="QQQ.US")
        self.assertFalse(status["subscribed"])
        self.assertTrue(status["subscription_denied"])
        self.assertEqual(["usQQQ"], status["subscription_denied_codes"])


def test_qqq_status_display_uses_latest_fosun_push_bar(monkeypatch):
    from api import main as main_mod

    class _Cache:
        def get_bars(self, symbol, days=1):
            assert symbol == "QQQ.US"
            return [
                Bar(
                    date=datetime(2026, 6, 23, 4, 1),
                    open=737.95,
                    high=738.1,
                    low=737.5,
                    close=728.29,
                    volume=100,
                )
            ]

    monkeypatch.setattr(main_mod, "get_fosun_push_minute_cache", lambda: _Cache())
    runtime = {
        "symbol": "QQQ.US",
        "broker_provider": "fosun",
        "bars_today": 1,
        "last_bar": "2026-06-22T20:00:00+00:00",
        "bars_source": "broker_sdk_fresh+fosun_push_minute_cache",
        "realtime_quote": {"available": True, "last": 737.95, "prev_close": 737.95, "change_basis_price": 737.95},
    }

    out = main_mod._overlay_fosun_push_runtime_display(runtime, {"broker_provider": "fosun"})

    assert out["bars_today"] == 1
    assert out["last_bar"] == "2026-06-23T04:01:00+00:00"
    assert out["realtime_quote"]["last"] == 728.29
    assert out["realtime_quote"]["quote_kline_overlay"] is True
    assert out["realtime_quote"]["change_pct"] == round((728.29 - 737.95) / 737.95 * 100.0, 4)


if __name__ == "__main__":
    unittest.main()
