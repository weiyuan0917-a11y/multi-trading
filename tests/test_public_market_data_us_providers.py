import tempfile
import unittest
from unittest.mock import patch

from api.services import public_market_data_service as svc_mod
from api.services.public_market_data_service import PublicMarketDataService


class PublicMarketDataUsProviderTests(unittest.TestCase):
    def test_provider_order_contains_non_broker_us_sources(self) -> None:
        svc = PublicMarketDataService()
        with patch.dict("os.environ", {"PUBLIC_MARKET_DATA_PROVIDER_ORDER": ""}, clear=False):
            order = svc._provider_order()
        self.assertLess(order.index("polygon"), order.index("twelvedata"))
        self.assertNotIn("eastmoney", order)
        self.assertNotIn("us_local_cache", order)
        self.assertNotIn("hk_local_cache", order)

    def test_eastmoney_requires_explicit_provider_order_opt_in(self) -> None:
        svc = PublicMarketDataService()
        with patch.dict("os.environ", {"PUBLIC_MARKET_DATA_PROVIDER_ORDER": "polygon"}, clear=False):
            self.assertNotIn("eastmoney", svc._provider_order())
        with patch.dict("os.environ", {"PUBLIC_MARKET_DATA_PROVIDER_ORDER": "polygon,eastmoney"}, clear=False):
            self.assertIn("eastmoney", svc._provider_order())

    def test_unconfigured_api_key_provider_is_disabled(self) -> None:
        with patch.dict("os.environ", {"POLYGON_API_KEY": "", "TWELVE_DATA_API_KEY": ""}, clear=False):
            self.assertFalse(PublicMarketDataService._provider_enabled("polygon"))
            self.assertFalse(PublicMarketDataService._provider_enabled("twelvedata"))

    def test_last_good_cache_roundtrip_for_us_quote(self) -> None:
        with tempfile.TemporaryDirectory() as td, patch.object(svc_mod, "LAST_GOOD_CACHE_DIR", td):
            svc = PublicMarketDataService()
            svc._save_last_good_quote(
                {
                    "symbol": "SPY.US",
                    "last": 500.0,
                    "prev_close": 495.0,
                    "change_pct": 1.01,
                    "source": "eastmoney",
                    "source_label": "EastMoney public",
                }
            )
            item = svc._us_cache_quote("SPY.US")

        self.assertIsNotNone(item)
        self.assertEqual(item["symbol"], "SPY.US")
        self.assertEqual(item["last"], 500.0)
        self.assertEqual(item["source"], "us_local_cache")
        self.assertTrue(item["cache"])
        self.assertTrue(item["stale"])

    def test_last_good_cache_roundtrip_for_hk_quote(self) -> None:
        with tempfile.TemporaryDirectory() as td, patch.object(svc_mod, "LAST_GOOD_CACHE_DIR", td):
            svc = PublicMarketDataService()
            svc._save_last_good_quote(
                {
                    "symbol": "HSI.HK",
                    "last": 25000.0,
                    "prev_close": 24900.0,
                    "change_pct": 0.4,
                    "source": "eastmoney",
                    "source_label": "EastMoney public",
                }
            )
            item = svc._hk_cache_quote("HSI.HK")

        self.assertIsNotNone(item)
        self.assertEqual(item["symbol"], "HSI.HK")
        self.assertEqual(item["last"], 25000.0)
        self.assertEqual(item["source"], "hk_local_cache")
        self.assertTrue(item["cache"])
        self.assertTrue(item["stale"])

    def test_polygon_quote_parses_trade_and_previous_close(self) -> None:
        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            if "/last/trade/" in url:
                return FakeResp({"results": {"p": 501.25, "t": int(__import__("time").time() * 1_000_000_000)}})
            return FakeResp({"results": [{"c": 500.0}]})

        with patch.dict("os.environ", {"POLYGON_API_KEY": "test-key"}, clear=False), patch.object(svc_mod.requests, "get", fake_get):
            item = PublicMarketDataService()._polygon_quote("SPY.US")

        self.assertIsNotNone(item)
        self.assertEqual(item["source"], "polygon")
        self.assertEqual(item["last"], 501.25)
        self.assertEqual(item["prev_close"], 500.0)
        self.assertEqual(item["change_pct"], 0.25)
        self.assertLessEqual(item["quote_age_seconds"], 15)
        self.assertTrue(item["realtime"])
        self.assertEqual(len(calls), 2)

    def test_auto_quote_does_not_silently_fall_back_to_eastmoney_after_new_providers_fail(self) -> None:
        svc = PublicMarketDataService()
        with (
            patch.dict("os.environ", {"PUBLIC_MARKET_DATA_PROVIDER_ORDER": "polygon,twelvedata"}, clear=False),
            patch.object(svc, "_polygon_quote", return_value=None),
            patch.object(svc, "_twelvedata_quote", side_effect=TimeoutError("provider timeout")),
            patch.object(svc, "_eastmoney_quote", side_effect=AssertionError("EastMoney must not run")),
            patch.object(svc, "_us_cache_quote", return_value=None),
            patch.object(svc, "_yahoo_quote", return_value=None),
        ):
            result = svc.quote("AAPL.US")

        self.assertFalse(result["ok"])
        self.assertEqual(result["items"], [])
        self.assertTrue(result["errors"])

    def test_auto_quote_never_falls_back_to_local_stale_cache_by_default(self) -> None:
        svc = PublicMarketDataService()
        with (
            patch.dict("os.environ", {"PUBLIC_MARKET_DATA_PROVIDER_ORDER": "polygon,twelvedata"}, clear=False),
            patch.object(svc, "_polygon_quote", return_value=None),
            patch.object(svc, "_twelvedata_quote", return_value=None),
            patch.object(svc, "_yahoo_quote", return_value=None),
            patch.object(svc, "_stooq_quote", return_value=None),
            patch.object(svc, "_us_cache_quote", side_effect=AssertionError("stale cache must not run")),
        ):
            result = svc.quote("QQQ.US")

        self.assertFalse(result["ok"])
        self.assertEqual(result["items"], [])

    def test_stale_cache_remains_explicitly_read_only(self) -> None:
        with patch.dict("os.environ", {"PUBLIC_MARKET_DATA_PROVIDER_ORDER": "us_local_cache"}, clear=False):
            self.assertEqual(PublicMarketDataService()._providers_for("us_local_cache"), ["us_local_cache"])

    def test_polygon_rejects_previous_close_as_live_quote(self) -> None:
        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        def fake_get(url, **_kwargs):
            if "/last/trade/" in url:
                return FakeResp({"results": {}})
            return FakeResp({"results": [{"c": 500.0}]})

        with patch.dict("os.environ", {"POLYGON_API_KEY": "test-key"}, clear=False), patch.object(svc_mod.requests, "get", fake_get):
            item = PublicMarketDataService()._polygon_quote("SPY.US")

        self.assertIsNone(item)

    def test_twelvedata_quote_marks_closed_session_last_trade_as_not_realtime(self) -> None:
        class FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"close": "347.1", "previous_close": "348.2", "datetime": "2026-10-30"}

        with (
            patch.dict("os.environ", {"TWELVE_DATA_API_KEY": "test-key"}, clear=False),
            patch.object(svc_mod.requests, "get", return_value=FakeResp()),
        ):
            item = PublicMarketDataService()._twelvedata_quote("XLF.US")

        self.assertIsNotNone(item)
        self.assertEqual(item["as_of"], "2026-10-30")
        self.assertFalse(item["realtime"])
        self.assertIsNone(item["quote_age_seconds"])

    def test_twelvedata_quote_rejects_stale_trade_during_market_hours(self) -> None:
        class FakeDateTime(svc_mod.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 2, 15, 0, tzinfo=tz or svc_mod.timezone.utc)

        class FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"close": "347.1", "previous_close": "348.2", "datetime": "2026-11-02T14:00:00Z"}

        with (
            patch.dict("os.environ", {"TWELVE_DATA_API_KEY": "test-key"}, clear=False),
            patch.object(svc_mod, "datetime", FakeDateTime),
            patch.object(svc_mod.requests, "get", return_value=FakeResp()),
        ):
            item = PublicMarketDataService()._twelvedata_quote("XLF.US")

        self.assertIsNotNone(item)
        self.assertEqual(item["quote_age_seconds"], 3600)
        self.assertFalse(item["realtime"])

    def test_twelvedata_quote_marks_fresh_timezone_aware_trade_as_realtime(self) -> None:
        class FakeDateTime(svc_mod.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 2, 15, 0, tzinfo=tz or svc_mod.timezone.utc)

        class FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"close": "347.1", "previous_close": "348.2", "datetime": "2026-11-02T14:59:50Z"}

        with (
            patch.dict("os.environ", {"TWELVE_DATA_API_KEY": "test-key"}, clear=False),
            patch.object(svc_mod, "datetime", FakeDateTime),
            patch.object(svc_mod.requests, "get", return_value=FakeResp()),
        ):
            item = PublicMarketDataService()._twelvedata_quote("XLF.US")

        self.assertIsNotNone(item)
        self.assertEqual(item["quote_age_seconds"], 10)
        self.assertTrue(item["realtime"])

    def test_twelvedata_quote_without_provider_timestamp_is_not_realtime(self) -> None:
        class FakeResp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"close": "347.1", "previous_close": "348.2"}

        with (
            patch.dict("os.environ", {"TWELVE_DATA_API_KEY": "test-key"}, clear=False),
            patch.object(svc_mod.requests, "get", return_value=FakeResp()),
        ):
            item = PublicMarketDataService()._twelvedata_quote("XLF.US")

        self.assertIsNotNone(item)
        self.assertIsNone(item["as_of"])
        self.assertFalse(item["realtime"])

    def test_tencent_hk_quote_parses_index_payload(self) -> None:
        class FakeResp:
            content = (
                'v_hkHSI="100~恒生指数~HSI~25550.720~25962.730~25838.960~15019892.8028~0~0~25550.720'
                '~0~0~0~0~0~0~0~0~0~25550.720~0~0~0~0~0~0~0~0~0~0.0~2026/05/18 11:31:33'
                '~-412.010~-1.59~25838.960~25505.710~25550.720~15019892.8028~15019892.803";'
            ).encode("gbk")

            def raise_for_status(self):
                return None

        def fake_get(url, **kwargs):
            return FakeResp()

        with patch.object(svc_mod.requests, "get", fake_get):
            item = PublicMarketDataService()._tencent_hk_quote("HSI.HK")

        self.assertIsNotNone(item)
        self.assertEqual(item["source"], "tencent_hk")
        self.assertEqual(item["last"], 25550.72)
        self.assertEqual(item["prev_close"], 25962.73)
        self.assertEqual(item["change_pct"], -1.59)


if __name__ == "__main__":
    unittest.main()
