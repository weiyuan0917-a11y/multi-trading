import os
import io
import sys
import threading
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP_DIR = os.path.join(ROOT, "mcp_server")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)

from api import auto_trader_worker as worker
from api import main
from api.auto_trader import AutoTraderService


class TestAutoTraderQuoteFreshness(unittest.TestCase):
    def setUp(self):
        with main._AUTO_TRADER_PUBLIC_QUOTE_CACHE_LOCK:
            main._AUTO_TRADER_PUBLIC_QUOTE_CACHE.clear()
            main._AUTO_TRADER_PUBLIC_QUOTE_INFLIGHT.clear()

    def tearDown(self):
        with main._AUTO_TRADER_PUBLIC_QUOTE_CACHE_LOCK:
            main._AUTO_TRADER_PUBLIC_QUOTE_CACHE.clear()
            main._AUTO_TRADER_PUBLIC_QUOTE_INFLIGHT.clear()

    def test_worker_treats_gateway_http_500_as_unknown_submission(self):
        error = urllib.error.HTTPError(
            "http://127.0.0.1/trade/order",
            500,
            "server error",
            {},
            io.BytesIO(b'{"error":"internal"}'),
        )
        with patch("urllib.request.urlopen", side_effect=error):
            ok, result = worker._api_post_json("/trade/order", {"symbol": "AAPL.US"})

        self.assertFalse(ok)
        self.assertTrue(result["transport_error"])
        self.assertEqual("unknown", result["submission_outcome"])

    def test_fresh_timestamp_is_accepted_for_current_session(self):
        now_et = datetime.now(timezone.utc).astimezone(worker._ET)
        price_type = worker._session_kind_et(now_et)

        ts, age = worker._fresh_quote_timestamp(now_et.isoformat(), price_type)

        self.assertIsNotNone(ts)
        self.assertIsNotNone(age)
        self.assertLess(abs(float(age)), 5.0)

    def test_missing_and_stale_timestamps_are_rejected(self):
        now_et = datetime.now(timezone.utc).astimezone(worker._ET)
        price_type = worker._session_kind_et(now_et)

        missing, _ = worker._fresh_quote_timestamp(None, price_type)
        stale, stale_age = worker._fresh_quote_timestamp(
            (now_et - timedelta(seconds=worker._QUOTE_MAX_AGE_SECONDS + 5)).isoformat(),
            price_type,
        )

        self.assertIsNone(missing)
        self.assertIsNone(stale)
        self.assertGreater(float(stale_age), worker._QUOTE_MAX_AGE_SECONDS)

    def test_proxy_quote_without_timestamp_fails_closed(self):
        with patch.object(worker, "_use_api_proxy", return_value=True), patch.object(
            worker, "_allow_direct_longport", return_value=False
        ), patch.object(
            worker,
            "_api_get_json",
            return_value={
                "available": True,
                "last": 100.0,
                "change_pct": 1.0,
                "price_type": worker._session_kind_et(datetime.now(timezone.utc).astimezone(worker._ET)),
                "prev_close": 99.0,
            },
        ):
            result = worker._quote_last("AAPL.US")

        self.assertIsNone(result)

    def test_proxy_quote_with_fresh_timestamp_is_accepted(self):
        now_et = datetime.now(timezone.utc).astimezone(worker._ET)
        with patch.object(worker, "_use_api_proxy", return_value=True), patch.object(
            worker, "_allow_direct_longport", return_value=False
        ), patch.object(
            worker,
            "_api_get_json",
            return_value={
                "available": True,
                "last": 100.0,
                "change_pct": 1.0,
                "price_type": worker._session_kind_et(now_et),
                "prev_close": 99.0,
                "quote_timestamp": now_et.isoformat(),
            },
        ):
            result = worker._quote_last("AAPL.US")

        self.assertIsNotNone(result)
        self.assertEqual(100.0, result["last"])
        self.assertIn("quote_timestamp", result)

    def test_proxy_quote_carries_the_selected_account_id(self):
        now_et = datetime.now(timezone.utc).astimezone(worker._ET)
        captured = {}

        def fake_get(path, timeout=None):
            captured["path"] = path
            return {
                "available": True,
                "last": 100.0,
                "change_pct": 1.0,
                "price_type": worker._session_kind_et(now_et),
                "prev_close": 99.0,
                "quote_timestamp": now_et.isoformat(),
            }

        with patch.object(worker, "_API_ACCOUNT_ID", "futu-paper"), patch.object(
            worker, "_use_api_proxy", return_value=True
        ), patch.object(worker, "_api_get_json", side_effect=fake_get):
            result = worker._quote_last("AAPL.US")

        self.assertIsNotNone(result)
        self.assertIn("account_id=futu-paper", captured["path"])

    def test_hk_proxy_quote_accepts_as_of_without_us_session_label(self):
        now = datetime.now(timezone.utc)
        with patch.object(worker, "_use_api_proxy", return_value=True), patch.object(
            worker, "_allow_direct_longport", return_value=False
        ), patch.object(
            worker,
            "_api_get_json",
            return_value={
                "available": True,
                "last": 46.16,
                "change_pct": 2.26,
                "price_type": "Tencent HK public",
                "prev_close": 45.14,
                "as_of": now.isoformat(),
            },
        ):
            result = worker._quote_last("02269.HK")

        self.assertIsNotNone(result)
        self.assertEqual(46.16, result["last"])
        self.assertEqual(2.26, result["change_pct"])

    def test_strong_stock_daily_kline_fallback_calculates_change(self):
        service = object.__new__(AutoTraderService)
        service._scan_bars_cache = {}
        service._get_universe = lambda _market: ["02269.HK"]
        intraday = [SimpleNamespace(close=30.0 + i) for i in range(21)]
        daily = [SimpleNamespace(close=45.14), SimpleNamespace(close=46.16)]
        service._fetch_bars = lambda _symbol, _days, kline: daily if kline == "1d" else intraday
        service._quote_last = lambda _symbol: None

        rows = service.screen_strong_stocks("hk", 8, "4h")

        self.assertEqual(1, len(rows))
        self.assertEqual(46.16, rows[0]["last"])
        self.assertEqual(2.26, rows[0]["change_pct"])
        self.assertEqual("日K线收盘", rows[0]["price_type"])
        self.assertEqual("daily_kline_close", rows[0]["price_source"])

    def test_scan_bar_cache_reuses_and_trims_larger_window(self):
        service = object.__new__(AutoTraderService)
        service._scan_bars_cache = {}
        calls = []

        def fetch(_symbol, days, kline):
            calls.append((days, kline))
            return [
                SimpleNamespace(date=datetime(2026, 8, 1, tzinfo=timezone.utc), close=1.0),
                SimpleNamespace(date=datetime(2026, 8, 15, tzinfo=timezone.utc), close=2.0),
                SimpleNamespace(date=datetime(2026, 8, 26, tzinfo=timezone.utc), close=3.0),
            ]

        service._fetch_bars = fetch
        larger = service._fetch_bars_for_scan("AAPL.US", 30, "1d")
        smaller = service._fetch_bars_for_scan("AAPL.US", 10, "1d")

        self.assertEqual([(30, "1d")], calls)
        self.assertEqual(3, len(larger))
        self.assertEqual([3.0], [row.close for row in smaller])

    def test_live_quotes_public_mode_never_calls_broker_quote(self):
        class _PublicQuoteService:
            def quote(self, symbols, source="auto"):
                self.symbols = list(symbols)
                self.source = source
                return {
                    "ok": True,
                    "items": [
                        {
                            "symbol": "02269.HK",
                            "last": 46.16,
                            "prev_close": 45.14,
                            "change_pct": 2.26,
                            "price_type": "Tencent HK public",
                            "source": "tencent_hk",
                            "as_of": "2026-09-07T09:54:32+08:00",
                        }
                    ],
                }

        public_service = _PublicQuoteService()

        with patch.object(main, "get_public_market_data_service", return_value=public_service) as get_public, patch.object(
            main,
            "_quote_last",
            side_effect=AssertionError("public fallback must not call the broker quote path"),
        ):
            body = main.auto_trader_live_quotes(["02269.HK"], owner_id="alice", source="public")
            cached = main.auto_trader_live_quotes(["02269.HK"], owner_id="alice", source="public")

        self.assertEqual("public_fallback", body["source_mode"])
        self.assertEqual(15, body["refresh_interval_seconds"])
        self.assertFalse(body["longbridge_requested"])
        self.assertFalse(body["cache_hit"])
        self.assertTrue(cached["cache_hit"])
        self.assertEqual(1, len(body["items"]))
        self.assertTrue(body["items"][0]["available"])
        self.assertEqual("02269.HK", body["items"][0]["symbol"])
        self.assertEqual(46.16, body["items"][0]["last"])
        self.assertEqual(2.26, body["items"][0]["change_pct"])
        self.assertEqual("Tencent HK public", body["items"][0]["price_type"])
        self.assertEqual("tencent_hk", body["items"][0]["source"])
        self.assertEqual(["02269.HK"], public_service.symbols)
        get_public.assert_called_once()

    def test_live_quotes_public_mode_batches_requested_symbols(self):
        calls = []

        class _PublicQuoteService:
            def quote(self, symbols, source="auto"):
                calls.append((list(symbols), source))
                return {
                    "ok": True,
                    "items": [
                        {
                            "symbol": "02269.HK",
                            "last": 46.16,
                            "change_pct": 2.26,
                            "price_type": "Tencent HK public",
                            "source": "tencent_hk",
                        },
                        {
                            "symbol": "00700.HK",
                            "last": 510.0,
                            "change_pct": 1.15,
                            "price_type": "Tencent HK public",
                            "source": "tencent_hk",
                        },
                    ],
                }

        with patch.object(main, "get_public_market_data_service", return_value=_PublicQuoteService()), patch.object(
            main,
            "_quote_last",
            side_effect=AssertionError("public fallback must not call the broker quote path"),
        ):
            body = main.auto_trader_live_quotes(
                ["02269.HK", "00700.HK", "02269.HK"], owner_id="alice", source="public"
            )

        self.assertEqual(1, len(calls))
        self.assertEqual(["02269.HK", "00700.HK"], calls[0][0])
        self.assertEqual(["02269.HK", "00700.HK"], [item["symbol"] for item in body["items"]])
        self.assertEqual("public_fallback", body["source_mode"])

    def test_live_quotes_public_mode_coalesces_concurrent_refreshes(self):
        started = threading.Event()
        release = threading.Event()
        calls = 0
        calls_lock = threading.Lock()
        results: list[dict] = []

        class _PublicQuoteService:
            def quote(self, symbols, source="auto"):
                nonlocal calls
                with calls_lock:
                    calls += 1
                started.set()
                if not release.wait(2):
                    raise AssertionError("test refresh was not released")
                return {
                    "ok": True,
                    "items": [
                        {
                            "symbol": symbols[0],
                            "last": 500.0,
                            "source": "tencent_hk",
                        }
                    ],
                }

        public_service = _PublicQuoteService()
        with patch.object(main, "get_public_market_data_service", return_value=public_service), patch.object(
            main,
            "_quote_last",
            side_effect=AssertionError("public fallback must not call the broker quote path"),
        ):
            first = threading.Thread(
                target=lambda: results.append(main.auto_trader_live_quotes(["00700.HK"], source="public"))
            )
            second = threading.Thread(
                target=lambda: results.append(main.auto_trader_live_quotes(["00700.HK"], source="public"))
            )
            first.start()
            self.assertTrue(started.wait(1))
            second.start()
            time.sleep(0.05)
            release.set()
            first.join(2)
            second.join(2)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(1, calls)
        self.assertEqual(2, len(results))
        self.assertEqual({500.0}, {result["items"][0]["last"] for result in results})

    def test_live_quotes_public_mode_slows_empty_results(self):
        class _PublicQuoteService:
            def quote(self, symbols, source="auto"):
                return {"ok": True, "items": []}

        with patch.object(main, "get_public_market_data_service", return_value=_PublicQuoteService()):
            body = main.auto_trader_live_quotes(["00700.HK"], source="public")

        self.assertEqual(30, body["refresh_interval_seconds"])
        self.assertFalse(body["items"][0]["available"])
        self.assertFalse(body["longbridge_requested"])

    def test_live_quotes_symbols_are_query_parameters(self):
        schema = main.app.openapi()
        parameters = schema["paths"]["/auto-trader/live-quotes"]["get"]["parameters"]
        symbols = next(item for item in parameters if item["name"] == "symbols")

        self.assertEqual("query", symbols["in"])
        self.assertTrue(symbols["required"])

    def test_live_quotes_defaults_to_broker_quote_path(self):
        quote = {
            "last": 100.0,
            "change_pct": 1.0,
            "price_type": "regular",
            "prev_close": 99.01,
            "source": "broker_sdk",
        }
        with patch.object(main, "_quote_last", return_value=quote) as mock_quote:
            body = main.auto_trader_live_quotes(["AAPL.US"], owner_id="alice")

        mock_quote.assert_called_once_with("AAPL.US", allow_public=True, owner_id="alice")
        self.assertEqual("AAPL.US", body["items"][0]["symbol"])
        self.assertTrue(body["items"][0]["available"])
        self.assertEqual(100.0, body["items"][0]["last"])


if __name__ == "__main__":
    unittest.main()
