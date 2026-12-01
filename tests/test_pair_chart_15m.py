from datetime import datetime
from typing import get_args, get_type_hints
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("symbol", ["SOXL.US", "SOXS.US"])
def test_pair_market_chart_requests_native_15m(monkeypatch, symbol):
    from api import main
    from api.routers.auto_trader import auto_trader_market_chart as route

    assert "15m" in get_args(get_type_hints(route)["period"])
    assert main._resolve_period("15m") == main.Period.Min_15
    assert main._kline_to_minutes("15m") == 15
    bar = main.Bar(date=datetime(2026, 11, 20, 14, 45), open=11, high=12,
                   low=10, close=10.5, volume=123)
    fetch = Mock(return_value=[bar])
    monkeypatch.setattr(main, "_fetch_bars_calendar_days", fetch)
    chart = main.auto_trader_market_chart(symbol, "15m", owner_id="test")
    fetch.assert_called_once_with(symbol, chart["range_days"], "15m", owner_id="test")
    assert chart["symbol"] == symbol
    assert chart["period"] == chart["source_kline"] == "15m"
    assert chart["items"][0]["close"] == 10.5
