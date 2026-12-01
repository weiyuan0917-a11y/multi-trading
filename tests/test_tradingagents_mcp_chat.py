import unittest
import asyncio
from unittest.mock import patch

from api.services import tradingagents_chat_service as chat
from mcp_server.longport_mcp_server import validate_tool_registry


class TradingAgentsMcpChatTests(unittest.TestCase):
    def test_tradingagents_discovers_complete_mcp_registry(self):
        rows, schemas = chat._load_mcp_tools()
        validation = asyncio.run(validate_tool_registry())
        self.assertTrue(validation["ok"], validation)
        self.assertEqual(len(rows), validation["listed_count"])
        self.assertEqual(len(schemas), len(rows))
        self.assertGreater(len(rows), len(chat.TOOL_ALLOWLIST))

    def test_every_l3_tool_requires_confirmation(self):
        from mcp_server.longport_mcp_server import TOOL_LEVELS

        l3_names = [name for name, level in TOOL_LEVELS.items() if level == "L3"]
        for name in l3_names:
            _, meta = chat._execute_tool(name, {}, allow_trade=False, confirmation_token=None)
            self.assertEqual(meta["status"], "confirmation_required", name)
            self.assertEqual(meta["tool_level"], "L3", name)

    def test_explicit_mcp_tool_call_supports_unlisted_language_shortcuts(self):
        calls = chat.infer_direct_tool_calls(
            '调用工具 get_macro_indicators {"region":"us","limit":3}',
            "TSLA.US",
            "us",
        )
        self.assertEqual(calls, [("get_macro_indicators", {"region": "us", "limit": 3})])

    def test_symbol_and_market_are_inferred_from_message_content(self):
        self.assertEqual(chat._symbol_from_question("回测TSLA股票最近一年", "", "us"), "TSLA.US")
        self.assertEqual(chat._symbol_from_question("分析600519 A股", "", "us"), "600519.SH")
        self.assertEqual(chat._symbol_from_question("分析700港股", "", "us"), "700.HK")

    def test_research_intent_routes_without_template_controls(self):
        self.assertEqual(chat.infer_direct_tool_calls("分析 TSLA 基本面和估值", "", "us"), [("get_financials", {"symbol": "TSLA.US"})])
        self.assertEqual(chat.infer_direct_tool_calls("研究 TSLA 趋势和关键价位", "", "us"), [("analyze_stock", {"symbol": "TSLA.US"})])

    def test_backtest_request_routes_to_ma_cross_and_years(self):
        calls = chat.infer_direct_tool_calls(
            "帮我用日线双均线策略回测评TSLA股票最近5年的回测结果",
            "TSLA.US",
            "us",
        )
        self.assertEqual(calls[0][0], "run_backtest")
        self.assertEqual(calls[0][1]["symbol"], "TSLA.US")
        self.assertEqual(calls[0][1]["strategy"], "ma_cross")
        self.assertEqual(calls[0][1]["days"], 1825)

    def test_named_strategy_and_daily_kline_are_preserved(self):
        calls = chat.infer_direct_tool_calls(
            "用日线 MACD 策略回测 TSLA 最近一年",
            "TSLA.US",
            "us",
        )
        self.assertEqual(calls, [(
            "run_backtest",
            {"symbol": "TSLA.US", "days": 365, "kline": "1d", "strategy": "macd", "params": {}},
        )])

    def test_different_strategies_route_to_comparison(self):
        calls = chat.infer_direct_tool_calls(
            "用不同策略回测 TSLA 最近一年，周期按日线",
            "TSLA.US",
            "us",
        )
        self.assertEqual(calls[0][0], "compare_strategies")
        self.assertEqual(calls[0][1]["symbol"], "TSLA.US")
        self.assertEqual(calls[0][1]["days"], 365)
        self.assertEqual(calls[0][1]["kline"], "1d")
        self.assertIn("macd", calls[0][1]["strategies"])
        self.assertIn("rsi", calls[0][1]["strategies"])

    def test_intraday_kline_is_parsed(self):
        calls = chat.infer_direct_tool_calls(
            "用 RSI 策略回测 TSLA 最近一年，使用 5 分钟分时",
            "TSLA.US",
            "us",
        )
        self.assertEqual(calls[0][1]["strategy"], "rsi")
        self.assertEqual(calls[0][1]["kline"], "5m")

    def test_live_tool_is_blocked_until_confirmation(self):
        text, meta = chat._execute_tool("submit_order", {"symbol": "TSLA.US", "action": "buy", "quantity": 1}, allow_trade=False, confirmation_token=None)
        self.assertEqual(meta["status"], "confirmation_required")
        self.assertIn("确认", text)

    def test_order_intent_creates_confirmation_action(self):
        calls = chat.infer_direct_tool_calls("帮我买入 TSLA 10 股", "TSLA.US", "us")
        self.assertEqual(calls, [("submit_order", {"symbol": "TSLA.US", "action": "buy", "quantity": 10})])

    def test_direct_tool_result_is_returned_as_artifact(self):
        with patch.object(
            chat,
            "_execute_tool",
            return_value=(
                '{"股票代码":"TSLA.US","策略名称":"ma_cross","收益指标":{"总收益率":"+10.00%"}}',
                {"status": "completed", "data": {"股票代码": "TSLA.US", "策略名称": "ma_cross"}},
            ),
        ):
            result = chat.run_tradingagents_chat(
                messages=[{"role": "user", "content": "回测 TSLA 最近5年双均线"}],
                symbol="TSLA.US",
                market="us",
            )
        self.assertEqual(result["tool_trace"][0]["name"], "run_backtest")
        self.assertEqual(result["artifacts"][0]["type"], "run_backtest")
        self.assertIn("TSLA.US", result["assistant_message_markdown"])


if __name__ == "__main__":
    unittest.main()
