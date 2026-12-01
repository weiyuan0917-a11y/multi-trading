from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from mcp_server import longport_mcp_server as server
from mcp_server import mcp_extensions
from mcp_server.trade_journal import TradeJournal


def test_get_orders_serializes_decimal_sdk_fields():
    order = SimpleNamespace(order_id="read-only-order", symbol="AAPL.US", status="New", side="Buy", quantity=Decimal("2"), executed_quantity=Decimal("0"), price=Decimal("190.25"))
    with patch.object(server.broker_service, "get_today_orders", return_value=[order]):
        result = asyncio.run(server.get_orders())
    payload = json.loads(result[0].text)
    assert payload["订单"][0]["数量"] == 2.0
    assert payload["订单"][0]["已成交"] == 0.0
    assert payload["订单"][0]["价格"] == 190.25


def _account_info(positions, balance_currency="USD", quotes=()):
    with (
        patch.object(server.broker_service, "get_account_balance", return_value=[SimpleNamespace(buy_power=1000, net_assets=5000, currency=balance_currency)]),
        patch.object(server.broker_service, "get_stock_positions", return_value=positions),
        patch.object(server.broker_service, "get_quotes", return_value=list(quotes)),
        patch.object(server, "_mcp_current_identity", return_value={}),
    ):
        return json.loads(asyncio.run(server.get_account_info())[0].text)["账户信息"]


def test_account_summary_revalues_option_multiplier_and_separates_currency():
    positions = SimpleNamespace(channels=[SimpleNamespace(positions=[
        SimpleNamespace(symbol="AAPL.US", currency="USD", quantity=2, cost_price=80, market_value=None),
        SimpleNamespace(symbol="0700.HK", currency="HKD", quantity=3, cost_price=100, market_value=None),
        SimpleNamespace(symbol="AAPL261119C100000.US", currency="USD", quantity=1, cost_price=4, market_value=None),
        SimpleNamespace(symbol="MSFT260619P00200000.US", currency="USD", quantity=2, cost_price=3, market_value=600),
    ])])
    quotes = [SimpleNamespace(symbol="AAPL.US", last_done=Decimal("190")), SimpleNamespace(symbol="0700.HK", last_done=Decimal("400")), SimpleNamespace(symbol="AAPL261119C100000.US", last_done=Decimal("5.2"))]
    account = _account_info(positions, quotes=quotes)
    assert account["持仓数量"] == 4
    assert account["持仓总值"] == 1500
    assert account["持仓总值按币种"] == {"USD": 1500, "HKD": 1200}
    assert account["持仓估值缺失数量"] == 0


def test_account_summary_top_level_usd_matches_usd_bucket_for_non_usd_balance():
    positions = SimpleNamespace(channels=[SimpleNamespace(positions=[SimpleNamespace(symbol="AAPL261119C100000.US", currency="USD", quantity=1, market_value=19_879.09)])])
    quotes = [SimpleNamespace(symbol="AAPL261119C100000.US", last_done=200)]
    account = _account_info(positions, balance_currency="SGD", quotes=quotes)
    assert account["持仓总值"] == account["持仓总值按币种"]["USD"] == 20000


def test_fosun_option_position_maps_currency_multiplier_and_market_value_fallback():
    from api.brokers.fosun_adapter import FosunAdapter
    position = FosunAdapter()._position_row({"productType": 15, "stockCode": "AAPL", "expiry": "20260619", "right": "CALL", "strike": "100", "quantity": "1", "price": "5.2", "currency": "USD"})
    assert position.symbol == "AAPL260619C100000.US"
    assert position.currency == "USD"
    assert position.contract_multiplier == 100
    assert position.market_value == 520

    zero_value_option = FosunAdapter()._position_row({"productType": 15, "stockCode": "AAPL", "expiry": "20260619", "right": "CALL", "strike": "100", "quantity": "1", "price": "5.2", "marketValue": "0"})
    assert zero_value_option.market_value == 520


def test_get_positions_reports_option_market_value_using_contract_multiplier():
    holdings = [
        SimpleNamespace(symbol="XLF261120C56000.US", quantity=-1, cost_price=1.24),
        SimpleNamespace(symbol="RXRX261218C3500.US", quantity=1, cost_price=0.88),
        SimpleNamespace(symbol="QQQ261029P722000.US", quantity=1, cost_price=4.84),
    ]
    quotes = {
        "XLF261120C56000.US": 1.07,
        "RXRX261218C3500.US": 1.10,
        "QQQ261029P722000.US": 3.32,
    }
    with (
        patch.object(server.broker_service, "get_stock_positions", return_value=SimpleNamespace(channels=[SimpleNamespace(positions=holdings)])),
        patch.object(server.broker_service, "get_quotes", side_effect=lambda _ctx, symbols: [SimpleNamespace(symbol=symbols[0], last_done=quotes[symbols[0]])]),
    ):
        rows = json.loads(asyncio.run(server.get_positions())[0].text)["持仓"]

    assert [row["市值"] for row in rows] == [-107, 110, 332]
    assert [row["合约乘数"] for row in rows] == [100, 100, 100]
    assert sum(row["市值"] for row in rows) == 335
    assert sum(row["盈亏"] for row in rows) == -113
    assert [row["货币"] for row in rows] == ["USD", "USD", "USD"]


def test_trade_journal_query_ignores_database_created_at_for_model():
    journal = TradeJournal.__new__(TradeJournal)
    with patch("mcp_server.trade_journal.sqlite3.connect") as connect:
        connect.return_value.cursor.return_value.fetchone.return_value = {"trade_id": "test-trade", "symbol": "AAPL.US", "action": "buy", "quantity": 2, "price": 100, "timestamp": "2026-01-02T15:00:00", "created_at": "2026-01-02T15:00:01"}
        trade = journal.get_trade("test-trade")
    assert trade.trade_id == "test-trade"
    assert not hasattr(trade, "created_at")


def test_get_trade_history_renders_rows_returned_by_journal():
    trade = SimpleNamespace(timestamp="2026-01-02T15:00:00", symbol="AAPL.US", action="buy", quantity=2, price=100, pnl_pct=None, decision_reason="test")
    with (
        patch.object(mcp_extensions, "get_journal") as get_journal,
        patch.object(get_journal.return_value, "query_trades", return_value=[trade]),
    ):
        result = asyncio.run(mcp_extensions.get_trade_history({}))
    assert "AAPL.US" in result[0].text
