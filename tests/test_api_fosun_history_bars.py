from __future__ import annotations

import unittest
from datetime import datetime
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.main import app
from mcp_server.backtest_engine import Bar


class TestApiFosunHistoryBars(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_history_bars_merges_fosun_push_cache_for_qqq_1m(self):
        base_bars = [
            Bar(date=datetime(2026, 6, 10, 20, 0), open=690, high=691, low=689, close=690.5, volume=100),
        ]
        push_bars = [
            Bar(date=datetime(2026, 6, 11, 13, 30), open=693, high=694, low=692, close=694, volume=10),
        ]

        with patch("api.main._gateway_get_json", return_value=None), patch(
            "api.main._fetch_bars_calendar_days", return_value=base_bars
        ), patch(
            "api.main._fetch_fosun_push_minute_bars",
            return_value=(push_bars, {"enabled": True, "bar_count": 1}),
        ):
            resp = self.client.get("/internal/longport/history-bars?symbol=QQQ.US&days=2&kline=1m&fresh=true")

        self.assertEqual(200, resp.status_code)
        data = resp.json()
        self.assertTrue(data["available"])
        self.assertEqual(2, data["count"])
        self.assertEqual("broker_sdk_fresh+fosun_push_minute_cache", data["source"])
        self.assertEqual(1, data["fosun_push_minute_cache"]["bar_count"])


if __name__ == "__main__":
    unittest.main()
