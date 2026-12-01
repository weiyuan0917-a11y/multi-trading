import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from api.brokers.base import BrokerCredentials, StockOrderRequest
from api.brokers.futu_adapter import FutuAdapter


class _FakeQuote:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.subscriptions = []

    def subscribe(self, codes, subtypes, subscribe_push=False):
        self.subscriptions.append((codes, subtypes, subscribe_push))
        return 0, ""

    def get_stock_quote(self, codes):
        return 0, [{"code": codes[0], "last_price": 188.5, "prev_close_price": 187.0, "data_time": "2026-08-19 10:00:00"}]

    def request_history_kline(self, *args, **kwargs):
        return 0, [{"time_key": "2026-08-19", "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 10}], None

    def close(self):
        self.closed = True


class _FakeTrade:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.place_kwargs = None

    def accinfo_query(self, **kwargs):
        self.selector = kwargs
        return 0, [{"total_assets": 10000, "cash": 8000, "currency": "USD"}]

    def position_list_query(self, **kwargs):
        self.selector = kwargs
        return 0, [{"code": "US.AAPL", "qty": 2, "cost_price": 100}]

    def order_list_query(self, **kwargs):
        return 0, [{"order_id": "F-1", "code": "US.AAPL", "qty": 1, "price": 188, "order_status": "SUBMITTED"}]

    def place_order(self, **kwargs):
        self.place_kwargs = kwargs
        return 0, [{"order_id": "F-2"}]

    def modify_order(self, **kwargs):
        self.modify_kwargs = kwargs
        return 0, "success"

    def unlock_trade(self, password):
        self.unlock_password = password
        return 0, "success"

    def close(self):
        self.closed = True


class TestFutuAdapter(unittest.TestCase):
    def test_contexts_quotes_and_symbol_mapping(self):
        fake = types.SimpleNamespace(
            OpenQuoteContext=_FakeQuote,
            OpenSecTradeContext=_FakeTrade,
            RET_OK=0,
            TrdMarket=types.SimpleNamespace(US="US", NONE="NONE"),
            SecurityFirm=types.SimpleNamespace(FUTUSECURITIES="FUTUSECURITIES"),
            TrdEnv=types.SimpleNamespace(SIMULATE="SIMULATE", REAL="REAL"),
            SubType=types.SimpleNamespace(QUOTE="QUOTE", ORDER_BOOK="ORDER_BOOK", TICKER="TICKER"),
            OrderType=types.SimpleNamespace(NORMAL="NORMAL", MARKET="MARKET"),
            TrdSide=types.SimpleNamespace(BUY="BUY", SELL="SELL"),
            TimeInForce=types.SimpleNamespace(DAY="DAY"),
            KLType=types.SimpleNamespace(K_DAY="K_DAY"),
            AuType=types.SimpleNamespace(QFQ="QFQ"),
            Session=types.SimpleNamespace(ALL="ALL"),
            ModifyOrderOp=types.SimpleNamespace(CANCEL="CANCEL"),
        )
        with patch.dict(sys.modules, {"futu": fake}):
            adapter = FutuAdapter()
            contexts = adapter.create_contexts(BrokerCredentials("", "", "123", {"trade_market": "US"}))
            quote = adapter.get_quotes(contexts.quote, ["AAPL.US"])
            self.assertEqual("AAPL.US", quote[0].symbol)
            self.assertEqual(188.5, quote[0].last_done)
            self.assertEqual("US.AAPL", contexts.quote.quote_context.subscriptions[0][0][0])

    def test_trade_calls_are_normalized_and_account_scoped(self):
        fake = types.SimpleNamespace(
            OpenQuoteContext=_FakeQuote,
            OpenSecTradeContext=_FakeTrade,
            RET_OK=0,
            TrdMarket=types.SimpleNamespace(US="US", NONE="NONE"),
            SecurityFirm=types.SimpleNamespace(FUTUSECURITIES="FUTUSECURITIES"),
            TrdEnv=types.SimpleNamespace(SIMULATE="SIMULATE", REAL="REAL"),
            SubType=types.SimpleNamespace(QUOTE="QUOTE"),
            OrderType=types.SimpleNamespace(NORMAL="NORMAL", MARKET="MARKET"),
            TrdSide=types.SimpleNamespace(BUY="BUY", SELL="SELL"),
            TimeInForce=types.SimpleNamespace(DAY="DAY"),
            ModifyOrderOp=types.SimpleNamespace(CANCEL="CANCEL"),
        )
        with patch.dict(sys.modules, {"futu": fake}):
            adapter = FutuAdapter()
            contexts = adapter.create_contexts(BrokerCredentials("", "", "123", {"trade_env": "SIMULATE", "acc_id": "123"}))
            balance = adapter.get_account_balance(contexts.trade)[0]
            self.assertEqual(8000, balance.buy_power)
            positions = adapter.get_stock_positions(contexts.trade).channels[0].positions
            self.assertEqual("AAPL.US", positions[0].symbol)
            result = adapter.submit_stock_order(
                contexts.trade,
                StockOrderRequest("AAPL.US", "buy", "limit", 1, submitted_price=188.5),
            )
            self.assertEqual("F-2", result.order_id)
            self.assertEqual("US.AAPL", contexts.trade.trade_context.place_kwargs["code"])
            self.assertEqual(123, contexts.trade.trade_context.place_kwargs["acc_id"])
            adapter.cancel_order(contexts.trade, "F-2")
            self.assertEqual(0, contexts.trade.trade_context.modify_kwargs["qty"])
            self.assertEqual(123, contexts.trade.trade_context.modify_kwargs["acc_id"])


if __name__ == "__main__":
    unittest.main()
