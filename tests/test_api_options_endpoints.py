import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.main import _quote_payload_from_fallback, app


class _FakeBalance:
    buy_power = 100000
    net_assets = 200000
    currency = "USD"


class _FakeTradeContext:
    positions = []

    def account_balance(self):
        return [_FakeBalance()]

    def today_orders(self):
        return []

    def stock_positions(self):
        class _P:
            channels = []

        positions = list(getattr(self, "positions", []) or [])
        if not positions:
            return _P()
        channel = type("_Channel", (), {})()
        channel.positions = positions
        p = _P()
        p.channels = [channel]
        return p

    def submit_order(self, **_kwargs):
        class _Resp:
            order_id = "ORD-TEST-1"

        return _Resp()


class _FakeQuoteContext:
    def option_chain_expiry_date_list(self, _symbol):
        from datetime import date

        return [date(2026, 6, 19)]

    def option_chain_info_by_date(self, _symbol, _target):
        class _Item:
            price = 200
            call_symbol = "AAPL260619C00200000"
            put_symbol = "AAPL260619P00200000"
            standard = True

        return [_Item()]

    def quote(self, _symbols):
        return []


class _FakeBrokerQuote:
    def __init__(self, *, last_done: float, prev_close: float):
        self.last_done = last_done
        self.prev_close = prev_close
        self.pre_market_quote = None
        self.post_market_quote = None
        self.overnight_quote = None


class _FakeOptionQuote:
    def __init__(self, *, symbol: str, last_done: float, bid: float | None = None, ask: float | None = None):
        self.symbol = symbol
        self.last_done = last_done
        self.prev_close = 0
        self.bid_price = bid
        self.ask_price = ask


class TestApiOptionsEndpoints(unittest.TestCase):
    def setUp(self):
        self._old_env = dict(os.environ)
        os.environ["LOCAL_AGENT_OWNER_PLAN"] = "premium"
        os.environ["LOCAL_AGENT_ALLOW_USER_OWNERS"] = "true"
        # These endpoint tests exercise the legacy local-owner header path.
        # Device-session security is covered explicitly in test_device_session_security.py.
        os.environ["LOCAL_DEVICE_AUTH_ENABLED"] = "false"
        self.headers = {"X-MT-Local-Owner": "alice"}
        self.client = TestClient(app)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)

    def test_public_quote_as_of_is_promoted_to_quote_timestamp(self):
        payload = _quote_payload_from_fallback(
            "02269.HK",
            {
                "last": 46.16,
                "prev_close": 45.14,
                "price_type": "Tencent HK public",
                "source": "quote_fallback",
                "as_of": "2026-08-17T14:48:23+08:00",
            },
            "broker_quote_unavailable",
        )

        self.assertIsNotNone(payload)
        self.assertIn("quote_timestamp", payload)
        self.assertEqual(2.26, payload["change_pct"])

    @patch("api.main.ensure_contexts", return_value=(_FakeQuoteContext(), _FakeTradeContext()))
    def test_options_chain(self, _mock_ctx):
        r = self.client.get("/options/chain", params={"symbol": "AAPL.US"}, headers=self.headers)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn("options", body)
        self.assertGreaterEqual(len(body["options"]), 1)

    @patch("mcp_server.options_service.fetch_option_full_depth")
    @patch("api.main.ensure_contexts", return_value=(_FakeQuoteContext(), _FakeTradeContext()))
    def test_options_depth_returns_one_complete_snapshot(self, _mock_ctx, mock_depth):
        mock_depth.return_value = {"bid": 1.1, "ask": 1.3, "complete": True, "source": "depth"}

        r = self.client.get(
            "/options/depth",
            params={"symbol": "QQQ260619C00700000.US"},
            headers=self.headers,
        )

        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(),
            {
                "symbol": "QQQ260619C00700000.US",
                "bid": 1.1,
                "ask": 1.3,
                "complete": True,
                "source": "depth",
            },
        )

    @patch("api.main.ensure_contexts", return_value=(_FakeQuoteContext(), _FakeTradeContext()))
    @patch("api.main._ensure_l3_confirmation", return_value=None)
    def test_options_order(self, _mock_auth, _mock_ctx):
        r = self.client.post(
            "/options/order",
            json={
                "legs": [
                    {"symbol": "AAPL260619C00200000", "side": "buy", "contracts": 1, "price": 1.2},
                    {"symbol": "AAPL260619C00210000", "side": "sell", "contracts": 1, "price": 0.7},
                ],
                "confirmation_token": "ok",
            },
            headers=self.headers,
        )
        self.assertEqual(r.status_code, 200)
        self.assertIn("risk", r.json())

    @patch("api.main.ensure_contexts", return_value=(_FakeQuoteContext(), _FakeTradeContext()))
    @patch("api.main._ensure_l3_confirmation", return_value=None)
    def test_options_order_blocks_uncovered_single_sell(self, _mock_auth, _mock_ctx):
        r = self.client.post(
            "/options/order",
            json={
                "legs": [{"symbol": "AAPL260619C00200000", "side": "sell", "contracts": 1, "price": 1.2}],
                "confirmation_token": "ok",
            },
            headers=self.headers,
        )
        self.assertEqual(r.status_code, 400)
        detail = r.json()["detail"]
        self.assertEqual("option_sell_uncovered", detail["error"])

    @patch("api.main._ensure_l3_confirmation", return_value=None)
    def test_options_order_allows_sell_to_close_with_broker_position(self, _mock_auth):
        pos = type("_Pos", (), {})()
        pos.symbol = "AAPL260619C00200000"
        pos.quantity = 1
        pos.cost_price = 1.0
        trade_ctx = _FakeTradeContext()
        trade_ctx.positions = [pos]
        with patch("api.main.ensure_contexts", return_value=(_FakeQuoteContext(), trade_ctx)):
            r = self.client.post(
                "/options/order",
                json={
                    "legs": [{"symbol": "AAPL260619C00200000", "side": "sell", "contracts": 1, "price": 1.2}],
                    "confirmation_token": "ok",
                },
                headers=self.headers,
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual("single_leg", r.json()["mode"])

    @patch("api.main._gateway_get_json", return_value=None)
    @patch("api.main._quote_fallback_last", return_value=None)
    @patch("api.main.ensure_contexts", side_effect=RuntimeError("broker_connect_breaker_open"))
    def test_internal_longport_quote_returns_unavailable_on_broker_breaker(self, _mock_ctx, _mock_fallback, _mock_gateway):
        r = self.client.get("/internal/longport/quote", params={"symbol": "QQQ.US"}, headers=self.headers)

        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual("QQQ.US", body["symbol"])
        self.assertFalse(body["available"])
        self.assertEqual("broker_connect_unavailable", body["reason"])

    @patch("api.main._gateway_get_json", return_value=None)
    @patch("api.main.broker_get_quotes", return_value=[])
    @patch("api.main.ensure_contexts", return_value=(_FakeQuoteContext(), _FakeTradeContext()))
    @patch(
        "api.main._cloud_collector_quote_last",
        return_value={"last": 699.12, "change_pct": 0.78, "price_type": "pre_market", "prev_close": 693.69, "source": "qqq_cloud_collector"},
    )
    @patch(
        "api.main._public_market_quote_last",
        return_value={"last": 698.83, "change_pct": 0.74, "price_type": "EastMoney public", "prev_close": 693.69},
    )
    def test_internal_longport_quote_falls_back_to_cloud_before_public_quote(
        self, _mock_public, _mock_cloud, _mock_ctx, _mock_quotes, _mock_gateway
    ):
        r = self.client.get("/internal/longport/quote", params={"symbol": "QQQ.US"}, headers=self.headers)

        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["available"])
        self.assertEqual(699.12, body["last"])
        self.assertEqual(693.69, body["prev_close"])
        self.assertEqual("qqq_cloud_collector", body["source"])

    @patch("api.main._gateway_get_json", return_value=None)
    @patch("api.main._session_kind_et", return_value="盘前")
    @patch(
        "api.main._public_market_quote_last",
        return_value={"last": 698.83, "change_pct": 0.74, "price_type": "EastMoney public", "prev_close": 693.69},
    )
    @patch("api.main.broker_get_quotes", return_value=[_FakeBrokerQuote(last_done=693.69, prev_close=707.83)])
    @patch("api.main.ensure_contexts", return_value=(_FakeQuoteContext(), _FakeTradeContext()))
    def test_internal_longport_quote_uses_public_overlay_when_broker_quote_stale_in_premarket(
        self, _mock_ctx, _mock_quotes, _mock_public, _mock_session, _mock_gateway
    ):
        r = self.client.get("/internal/longport/quote", params={"symbol": "QQQ.US"}, headers=self.headers)

        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["available"])
        self.assertEqual(698.83, body["last"])
        self.assertEqual(693.69, body["prev_close"])

    @patch("api.main._gateway_get_json", return_value=None)
    @patch("api.main._session_kind_et", return_value="盘前")
    @patch("api.main._quote_fallback_last")
    @patch("api.main.broker_get_quotes", return_value=[_FakeBrokerQuote(last_done=46.16, prev_close=45.14)])
    @patch("api.main.ensure_contexts", return_value=(_FakeQuoteContext(), _FakeTradeContext()))
    def test_internal_longport_quote_keeps_hk_broker_quote_during_us_premarket(
        self, _mock_ctx, _mock_quotes, mock_fallback, _mock_session, _mock_gateway
    ):
        r = self.client.get("/internal/longport/quote", params={"symbol": "02269.HK"}, headers=self.headers)

        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["available"])
        self.assertEqual(46.16, body["last"])
        self.assertEqual(2.26, body["change_pct"])
        self.assertEqual("broker_sdk", body["source"])
        mock_fallback.assert_not_called()

    @patch("api.main._gateway_get_json", return_value=None)
    @patch("api.main.broker_get_quotes", return_value=[])
    @patch("api.main.ensure_contexts", return_value=(_FakeQuoteContext(), _FakeTradeContext()))
    @patch("api.main.get_global_longbridge_quote_context")
    def test_internal_longport_quote_uses_global_longbridge_for_option_fallback(
        self, mock_global_ctx, _mock_ctx, _mock_quotes, _mock_gateway
    ):
        class _GlobalCtx:
            def option_quote(self, _symbols):
                return [_FakeOptionQuote(symbol="QQQ260612P00690000.US", last_done=1.23, bid=1.21, ask=1.25)]

        mock_global_ctx.return_value = type("_Info", (), {"quote_ctx": _GlobalCtx(), "source": "test_env"})()

        r = self.client.get(
            "/internal/longport/quote",
            params={"symbol": "QQQ260612P00690000.US"},
            headers=self.headers,
        )

        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["available"])
        self.assertEqual(1.23, body["last"])
        self.assertEqual(1.21, body["bid"])
        self.assertEqual(1.25, body["ask"])
        self.assertEqual("longbridge_global_option_quote_fallback", body["source"])


if __name__ == "__main__":
    unittest.main()
