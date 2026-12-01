import os
import sys
import unittest
from collections import Counter
from datetime import datetime, timedelta
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP_DIR = os.path.join(ROOT, "mcp_server")
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from mcp_server.backtest_engine import Bar
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from mcp_server.strategy_qqq_0dte.contract_select import select_strike
from mcp_server.strategy_qqq_0dte.controller import (
    BarProcessResult,
    StrategyController,
    _multi_strategy_shadow_score,
    _option_flow_signal_filter_shadow,
    _pro_market_regime_gate,
    _pro_strategy_invalidation,
)
from mcp_server.strategy_qqq_0dte.backtest import run_qqq_0dte_backtest
from mcp_server.strategy_qqq_0dte.regime import classify_gap, GapRegime
from mcp_server.strategy_qqq_0dte.session_us import is_past_new_trade_cutoff
from mcp_server.strategy_qqq_0dte.zones import build_zones_from_levels, find_active_zone
from mcp_server.strategy_qqq_0dte.decision_log_summary import summarize_decision_messages
from mcp_server.strategy_qqq_0dte.exit_rules import (
    evaluate_double_strangle_exit,
    evaluate_exit,
    evaluate_gamma_pro_exit,
    evaluate_morning_directional_exit,
    evaluate_strangle_exit,
)
from mcp_server.strategy_qqq_0dte.live_contract import normalize_option_right, resolve_from_chain_payload
from mcp_server.strategy_qqq_0dte.state import OpenPosition, TradeIntent, TradeIntentKind


class TestQqq0dteStrategy(unittest.TestCase):
    def test_config_roundtrip(self) -> None:
        c = Qqq0dteConfig(symbol="QQQ.US", max_trades_per_day=3)
        c2 = Qqq0dteConfig.from_dict(c.to_dict())
        self.assertEqual(c2.symbol, "QQQ.US")
        self.assertEqual(c2.max_trades_per_day, 3)

    def test_pro_trailing_profit_exits_after_peak_retracement(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="gamma_pro",
            gamma_pro_take_profit_return=9.0,
            gamma_pro_hard_stop_loss_pct=9.0,
            gamma_pro_max_hold_minutes=999,
            gamma_pro_force_close_hhmm_et="15:59",
            pro_trailing_activation_return=0.20,
            pro_trailing_drawdown_ratio=0.30,
        )
        now = datetime(2026, 6, 2, 10, 0)
        pos = OpenPosition("long_call", 500.0, 1, now, 1.0, 1, entry_strategy_variant="gamma_pro")

        first, _ = evaluate_gamma_pro_exit(pos, 1.30, now, cfg, "America/New_York")
        second, detail = evaluate_gamma_pro_exit(pos, 1.20, now, cfg, "America/New_York")

        self.assertEqual(first, "hold")
        self.assertAlmostEqual(pos.peak_return, 0.30)
        self.assertEqual(second, "trailing_profit")
        self.assertIn("peak_R=0.3000", detail)

    def test_pro_strategy_invalidation_closes_directional_strangle_leg(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="morning_strangle_pro",
            pro_strategy_invalidation_confirm_bars=2,
            pro_strategy_invalidation_vwap_tolerance_pct=0.0005,
        )
        bars = [
            Bar(datetime(2026, 6, 2, 9, 30 + i), close, close + 0.05, close - 0.05, close, 1000)
            for i, close in enumerate([100.2, 100.1, 100.0, 99.4, 99.3])
        ]
        pos = OpenPosition(
            "strangle",
            0.0,
            2,
            datetime(2026, 6, 2, 9, 32),
            2.0,
            1,
            entry_strategy_variant="morning_strangle_pro",
            entry_underlying_px=100.0,
            call_strikes_otm=1,
            put_strikes_otm=7,
        )

        invalidated, detail, leg = _pro_strategy_invalidation(pos, bars, cfg)

        self.assertTrue(invalidated)
        self.assertEqual(leg, "call")
        self.assertIn("direction=bullish", detail)

    def test_select_strike(self) -> None:
        self.assertEqual(select_strike(501.2, "call", strike_step=1.0, otm_steps=0), 501.0)
        self.assertEqual(select_strike(501.2, "put", strike_step=1.0, otm_steps=1), 500.0)

    def test_classify_gap(self) -> None:
        cfg = Qqq0dteConfig(gap_threshold_pct=0.001)
        self.assertEqual(classify_gap(101.0, 100.0, cfg), GapRegime.GAP_UP)

    def test_pro_market_regime_allows_aligned_trend(self) -> None:
        bars = [
            Bar(datetime(2026, 6, 2, 9, 30 + i), 100.0 + i * 0.1, 100.12 + i * 0.1, 99.98 + i * 0.1, 100.1 + i * 0.1, 1000)
            for i in range(6)
        ]
        cfg = Qqq0dteConfig(
            pro_market_regime_enabled=True,
            pro_market_regime_lookback_bars=6,
            pro_market_regime_min_range_pct=0.001,
            pro_market_regime_min_efficiency=0.45,
        )
        ok, detail = _pro_market_regime_gate(bars, side="call", cfg=cfg)
        self.assertTrue(ok)
        self.assertEqual(detail["trend"], "up")
        self.assertEqual(detail["reason"], "ok")

    def test_pro_market_regime_blocks_choppy_price_path(self) -> None:
        closes = [100.0, 100.35, 99.7, 100.32, 99.68, 100.3]
        bars = [
            Bar(datetime(2026, 6, 2, 9, 30 + i), close, close + 0.08, close - 0.08, close, 1000)
            for i, close in enumerate(closes)
        ]
        cfg = Qqq0dteConfig(
            pro_market_regime_enabled=True,
            pro_market_regime_lookback_bars=6,
            pro_market_regime_min_range_pct=0.001,
            pro_market_regime_min_efficiency=0.45,
        )
        ok, detail = _pro_market_regime_gate(bars, side="call", cfg=cfg)
        self.assertFalse(ok)
        self.assertEqual(detail["reason"], "choppy_path")

    def test_zones(self) -> None:
        zs = build_zones_from_levels([100.0, 100.5], 0.001)
        self.assertIsNotNone(find_active_zone(100.0, zs))

    def test_decision_summary_counts(self) -> None:
        c = Counter({"no_reaction_zone": 10, "no_volume_spike": 5, "enter_call": 1})
        s = summarize_decision_messages(c, bar_count=20, log_decisions_enabled=True, preview_tail=[])
        self.assertEqual(s["total_log_lines"], 16)
        self.assertEqual(s["by_message"][0]["message"], "no_reaction_zone")
        self.assertTrue(s["by_message"][0]["is_entry_blocker"])

    def test_backtest_empty(self) -> None:
        r = run_qqq_0dte_backtest([], Qqq0dteConfig())
        self.assertEqual(r["bar_count"], 0)
        self.assertIn("decision_summary", r)
        self.assertEqual(r["decision_summary"]["total_log_lines"], 0)
        self.assertEqual(r.get("open_premium_debit_usd"), 0.0)
        self.assertIsNone(r.get("return_pct"))

    def test_backtest_forces_open_position_out_before_next_session(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="reaction_zone",
            option_slippage_pct=0.0,
        )
        bars = [
            Bar(
                date=datetime(2026, 4, 17, 15, 58, 0),
                open=648.7,
                high=649.0,
                low=648.5,
                close=648.71,
                volume=1e6,
            ),
            Bar(
                date=datetime(2026, 4, 20, 9, 30, 0),
                open=648.1,
                high=648.2,
                low=647.8,
                close=648.08,
                volume=1e6,
            ),
        ]

        def fake_process_bar(self: StrategyController, index: int, all_bars: list[Bar]) -> BarProcessResult:
            if index == 0:
                self._pos = OpenPosition(
                    side="long_call",
                    strike=654.0,
                    entry_bar_index=0,
                    entry_time=datetime(2026, 4, 17, 15, 58, 0),
                    entry_px=1.0,
                    contracts=1,
                )
                return BarProcessResult(
                    entry_snapshot={
                        "side": "long_call",
                        "strike": 654.0,
                        "entry_px": 1.0,
                        "contracts": 1,
                    }
                )
            return BarProcessResult()

        with patch.object(StrategyController, "process_bar", fake_process_bar):
            r = run_qqq_0dte_backtest(bars, cfg)

        closes = [t for t in r["trades"] if t.get("event") == "close"]
        self.assertEqual(len(closes), 1)
        self.assertEqual(closes[0]["bar_time_et"], "2026-04-17T15:58:00-04:00")
        self.assertEqual(closes[0]["reason"], "time_exit:eod_session_rollover")
        self.assertGreaterEqual(float(closes[0]["entry_debit_usd"]), 100.0)
        self.assertIn("exit_cash_after_fee_usd", closes[0])

    def test_new_trade_cutoff_et(self) -> None:
        cfg = Qqq0dteConfig(
            no_new_trades_after_enabled=True,
            no_new_trades_after_hour_et=12,
            no_new_trades_after_minute_et=0,
        )
        tz = "America/New_York"
        self.assertFalse(is_past_new_trade_cutoff(datetime(2025, 6, 2, 11, 59, 0), cfg, tz))
        self.assertTrue(is_past_new_trade_cutoff(datetime(2025, 6, 2, 12, 0, 0), cfg, tz))
        self.assertFalse(is_past_new_trade_cutoff(datetime(2025, 6, 2, 12, 0, 0), Qqq0dteConfig(), tz))

    def test_reaction_zone_pro_rejects_over_chased_call(self) -> None:
        bars = [
            Bar(datetime(2026, 6, 1, 15, 58), 100.0, 100.4, 99.8, 100.0, 1000),
            Bar(datetime(2026, 6, 1, 15, 59), 100.0, 100.2, 99.9, 100.0, 1000),
            Bar(datetime(2026, 6, 2, 9, 30), 100.50, 100.55, 100.45, 100.50, 100),
            Bar(datetime(2026, 6, 2, 9, 31), 100.20, 100.25, 100.12, 100.18, 100),
            Bar(datetime(2026, 6, 2, 9, 32), 100.08, 100.10, 99.97, 100.02, 100),
            Bar(datetime(2026, 6, 2, 9, 33), 100.02, 100.05, 99.96, 100.01, 100),
            Bar(datetime(2026, 6, 2, 9, 34), 100.01, 100.09, 100.00, 100.07, 1000),
        ]
        base = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="reaction_zone",
            no_trade_first_minutes=0,
            restricted_opening_minutes=0,
            reaction_zone_entry_start_hhmm_et="09:30",
            reaction_zone_half_width_pct=0.001,
            volume_lookback_bars=2,
            volume_spike_multiplier=1.2,
            gap_threshold_pct=0.001,
            option_slippage_pct=0.0,
            log_decisions=True,
        )
        normal = StrategyController(base)
        normal.prepare(bars)
        normal_result = normal.process_bar(len(bars) - 1, bars)
        self.assertEqual([i.kind for i in normal_result.intents], [TradeIntentKind.BUY_CALL])

        pro_cfg = Qqq0dteConfig.from_dict(
            {
                **base.to_dict(),
                "strategy_variant": "reaction_zone_pro",
                "reaction_zone_pro_max_chase_pct": 0.0002,
                "reaction_zone_pro_max_vwap_deviation_pct": 0.0,
                "reaction_zone_pro_overheat_move_pct": 0.0,
            }
        )
        pro = StrategyController(pro_cfg)
        pro.prepare(bars)
        pro_result = pro.process_bar(len(bars) - 1, bars)
        self.assertEqual(pro_result.intents, [])
        self.assertTrue(any(log.message == "skip_reaction_zone_pro_chase_call" for log in pro_result.logs))

    def test_reaction_zone_respects_entry_window(self) -> None:
        bars = [
            Bar(datetime(2026, 6, 1, 15, 58), 100.0, 100.4, 99.8, 100.0, 1000),
            Bar(datetime(2026, 6, 1, 15, 59), 100.0, 100.2, 99.9, 100.0, 1000),
            Bar(datetime(2026, 6, 2, 9, 30), 100.50, 100.55, 100.45, 100.50, 100),
            Bar(datetime(2026, 6, 2, 9, 31), 100.20, 100.25, 100.12, 100.18, 100),
            Bar(datetime(2026, 6, 2, 9, 32), 100.08, 100.10, 99.97, 100.02, 100),
            Bar(datetime(2026, 6, 2, 9, 33), 100.02, 100.05, 99.96, 100.01, 100),
            Bar(datetime(2026, 6, 2, 9, 34), 100.01, 100.09, 100.00, 100.07, 1000),
        ]
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="reaction_zone",
            no_trade_first_minutes=0,
            restricted_opening_minutes=0,
            reaction_zone_entry_start_hhmm_et="10:00",
            reaction_zone_entry_end_hhmm_et="15:30",
            reaction_zone_half_width_pct=0.001,
            volume_lookback_bars=2,
            volume_spike_multiplier=1.2,
            gap_threshold_pct=0.001,
            option_slippage_pct=0.0,
            log_decisions=True,
        )

        controller = StrategyController(cfg)
        controller.prepare(bars)
        result = controller.process_bar(len(bars) - 1, bars)

        self.assertEqual(result.intents, [])
        self.assertTrue(any(log.message == "skip_reaction_zone_entry_window" for log in result.logs))

    def test_reaction_zone_pro_dynamic_bias_flips_gap_up_to_put(self) -> None:
        bars = [
            Bar(datetime(2026, 6, 1, 15, 58), 100.0, 100.2, 99.8, 100.0, 1000),
            Bar(datetime(2026, 6, 1, 15, 59), 100.0, 100.2, 99.9, 100.0, 1000),
            Bar(datetime(2026, 6, 2, 9, 30), 101.0, 101.1, 100.9, 101.0, 100),
            Bar(datetime(2026, 6, 2, 9, 31), 101.0, 101.0, 100.7, 100.8, 100),
            Bar(datetime(2026, 6, 2, 9, 32), 100.8, 100.85, 100.5, 100.6, 100),
            Bar(datetime(2026, 6, 2, 9, 33), 100.6, 100.65, 100.3, 100.4, 100),
            Bar(datetime(2026, 6, 2, 9, 34), 100.4, 100.45, 100.1, 100.2, 100),
            Bar(datetime(2026, 6, 2, 9, 35), 100.2, 100.25, 99.95, 100.05, 100),
            Bar(datetime(2026, 6, 2, 9, 36), 100.05, 100.1, 99.9, 100.0, 100),
            Bar(datetime(2026, 6, 2, 9, 37), 100.0, 100.1, 99.9, 99.95, 100),
            Bar(datetime(2026, 6, 2, 9, 38), 99.95, 100.05, 99.85, 99.9, 100),
            Bar(datetime(2026, 6, 2, 9, 39), 99.9, 99.95, 99.0, 99.65, 1000),
        ]
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="reaction_zone_pro",
            no_trade_first_minutes=0,
            restricted_opening_minutes=0,
            reaction_zone_half_width_pct=0.003,
            volume_lookback_bars=2,
            volume_spike_multiplier=1.2,
            gap_threshold_pct=0.002,
            breakout_hold_bars=2,
            reaction_zone_pro_max_chase_pct=0.01,
            reaction_zone_pro_max_vwap_deviation_pct=0.02,
            reaction_zone_pro_wick_ratio_max=1.0,
            reaction_zone_pro_overheat_move_pct=0.0,
            reaction_zone_pro_dynamic_bias_enabled=True,
            reaction_zone_pro_dynamic_bias_min_minutes=8,
            reaction_zone_pro_dynamic_bias_break_pct=0.001,
            reaction_zone_pro_dynamic_bias_volume_ratio_min=1.2,
            reaction_zone_pro_dynamic_bias_vwap_confirm=True,
            option_slippage_pct=0.0,
            log_decisions=True,
        )

        disabled_cfg = Qqq0dteConfig.from_dict(
            {
                **cfg.to_dict(),
                "reaction_zone_pro_dynamic_bias_enabled": False,
            }
        )
        disabled = StrategyController(disabled_cfg)
        disabled.prepare(bars)
        disabled_result = disabled.process_bar(len(bars) - 1, bars)
        self.assertEqual(disabled_result.intents, [])

        controller = StrategyController(cfg)
        controller.prepare(bars)
        result = controller.process_bar(len(bars) - 1, bars)
        self.assertEqual([i.kind for i in result.intents], [TradeIntentKind.BUY_PUT])
        self.assertTrue(any(log.message == "reaction_zone_pro_dynamic_bias_flip" for log in result.logs))
        self.assertEqual(result.entry_snapshot["reaction_zone_pro_dynamic_bias"]["direction"], "bearish_flip")

    def test_reaction_zone_pro_blocks_put_above_vwap_direction(self) -> None:
        bars = [
            Bar(datetime(2026, 6, 9, 15, 58), 100.0, 100.2, 99.8, 100.0, 1000),
            Bar(datetime(2026, 6, 9, 15, 59), 100.0, 100.2, 99.9, 100.0, 1000),
            Bar(datetime(2026, 6, 10, 9, 30), 99.0, 99.1, 98.8, 98.9, 100),
            Bar(datetime(2026, 6, 10, 9, 31), 98.9, 99.05, 98.85, 99.0, 100),
            Bar(datetime(2026, 6, 10, 9, 32), 99.0, 99.15, 98.95, 99.1, 100),
            Bar(datetime(2026, 6, 10, 9, 33), 99.1, 99.25, 99.05, 99.2, 100),
            Bar(datetime(2026, 6, 10, 9, 34), 99.2, 99.35, 99.15, 99.3, 100),
            Bar(datetime(2026, 6, 10, 9, 35), 99.3, 99.45, 99.25, 99.4, 100),
            Bar(datetime(2026, 6, 10, 9, 36), 99.4, 99.55, 99.35, 99.5, 100),
            Bar(datetime(2026, 6, 10, 9, 37), 99.5, 99.9, 99.45, 99.75, 100),
            Bar(datetime(2026, 6, 10, 9, 38), 99.75, 100.25, 99.7, 100.05, 100),
            Bar(datetime(2026, 6, 10, 9, 39), 100.05, 100.2, 99.5, 99.6, 300),
        ]
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="reaction_zone_pro",
            no_trade_first_minutes=0,
            restricted_opening_minutes=0,
            reaction_zone_half_width_pct=0.005,
            psychological_step=1.0,
            volume_lookback_bars=2,
            volume_spike_multiplier=1.2,
            gap_threshold_pct=0.002,
            breakout_hold_bars=2,
            reversal_pullback_pct=0.0015,
            reaction_zone_pro_max_chase_pct=0.01,
            reaction_zone_pro_max_vwap_deviation_pct=0.0,
            reaction_zone_pro_wick_ratio_max=1.0,
            reaction_zone_pro_overheat_move_pct=0.0,
            reaction_zone_pro_require_vwap_direction=True,
            reaction_zone_pro_vwap_direction_tolerance_pct=0.0005,
            reaction_zone_pro_neutralize_repaired_opening_bias=False,
            option_slippage_pct=0.0,
            log_decisions=True,
        )

        controller = StrategyController(cfg)
        controller.prepare(bars)
        result = controller.process_bar(len(bars) - 1, bars)

        self.assertEqual(result.intents, [])
        self.assertTrue(any(log.message == "skip_reaction_zone_pro_vwap_direction_put" for log in result.logs))

    def test_reaction_zone_pro_neutralizes_repaired_gap_down_bias(self) -> None:
        bars = [
            Bar(datetime(2026, 6, 9, 15, 58), 100.0, 100.2, 99.8, 100.0, 1000),
            Bar(datetime(2026, 6, 9, 15, 59), 100.0, 100.2, 99.9, 100.0, 1000),
            Bar(datetime(2026, 6, 10, 9, 30), 99.0, 99.1, 98.8, 98.9, 100),
            Bar(datetime(2026, 6, 10, 9, 31), 98.9, 99.05, 98.85, 99.0, 100),
            Bar(datetime(2026, 6, 10, 9, 32), 99.0, 99.15, 98.95, 99.1, 100),
            Bar(datetime(2026, 6, 10, 9, 33), 99.1, 99.25, 99.05, 99.2, 100),
            Bar(datetime(2026, 6, 10, 9, 34), 99.2, 99.35, 99.15, 99.3, 100),
            Bar(datetime(2026, 6, 10, 9, 35), 99.3, 99.45, 99.25, 99.4, 100),
            Bar(datetime(2026, 6, 10, 9, 36), 99.4, 99.55, 99.35, 99.5, 100),
            Bar(datetime(2026, 6, 10, 9, 37), 99.5, 99.9, 99.45, 99.75, 100),
            Bar(datetime(2026, 6, 10, 9, 38), 99.75, 100.25, 99.7, 100.05, 100),
            Bar(datetime(2026, 6, 10, 9, 39), 100.05, 100.2, 99.5, 99.6, 300),
        ]
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="reaction_zone_pro",
            no_trade_first_minutes=0,
            restricted_opening_minutes=0,
            reaction_zone_half_width_pct=0.005,
            psychological_step=1.0,
            volume_lookback_bars=2,
            volume_spike_multiplier=1.2,
            gap_threshold_pct=0.002,
            breakout_hold_bars=2,
            reversal_pullback_pct=0.0015,
            reaction_zone_pro_max_chase_pct=0.01,
            reaction_zone_pro_max_vwap_deviation_pct=0.0,
            reaction_zone_pro_wick_ratio_max=1.0,
            reaction_zone_pro_overheat_move_pct=0.0,
            reaction_zone_pro_require_vwap_direction=False,
            reaction_zone_pro_neutralize_repaired_opening_bias=True,
            reaction_zone_pro_vwap_direction_tolerance_pct=0.0005,
            option_slippage_pct=0.0,
            log_decisions=True,
        )

        controller = StrategyController(cfg)
        controller.prepare(bars)
        result = controller.process_bar(len(bars) - 1, bars)

        self.assertEqual(result.intents, [])
        repair_logs = [log for log in result.logs if log.message == "reaction_zone_pro_opening_bias_repaired"]
        self.assertTrue(repair_logs)
        self.assertFalse(repair_logs[-1].extra.get("bias_puts_after"))

    def test_morning_strangle_pro_dynamic_bias_flips_gap_up_to_bearish(self) -> None:
        bars = [
            Bar(datetime(2026, 6, 1, 15, 58), 100.0, 100.2, 99.8, 100.0, 1000),
            Bar(datetime(2026, 6, 1, 15, 59), 100.0, 100.2, 99.9, 100.0, 1000),
            Bar(datetime(2026, 6, 2, 9, 30), 101.0, 101.2, 100.9, 101.1, 100),
            Bar(datetime(2026, 6, 2, 9, 31), 101.1, 101.25, 100.95, 101.05, 100),
            Bar(datetime(2026, 6, 2, 9, 32), 101.05, 101.15, 100.9, 101.0, 100),
            Bar(datetime(2026, 6, 2, 9, 33), 101.0, 101.08, 100.82, 100.9, 100),
            Bar(datetime(2026, 6, 2, 9, 34), 100.9, 101.0, 100.72, 100.8, 100),
            Bar(datetime(2026, 6, 2, 9, 35), 100.8, 100.88, 100.35, 100.45, 100),
            Bar(datetime(2026, 6, 2, 9, 36), 100.45, 100.52, 100.05, 100.15, 100),
            Bar(datetime(2026, 6, 2, 9, 37), 100.15, 100.2, 99.9, 100.0, 100),
            Bar(datetime(2026, 6, 2, 9, 38), 100.0, 100.05, 99.65, 99.8, 100),
            Bar(datetime(2026, 6, 2, 9, 39), 99.8, 99.85, 99.1, 99.4, 1000),
        ]
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_strangle_pro",
            strangle_entry_start_hhmm_et="09:35",
            strangle_entry_end_hhmm_et="10:30",
            strangle_force_close_hhmm_et="12:00",
            strangle_pro_near_leg_otm_steps=1,
            strangle_pro_far_leg_otm_steps=7,
            strangle_pro_opening_range_minutes=5,
            strangle_pro_max_opening_range_pct=0.02,
            strangle_pro_breakout_buffer_pct=0.0001,
            strangle_pro_breakout_confirm_bars=0,
            strangle_pro_overheat_move_pct=0.0,
            strangle_pro_direction_confidence_threshold=0.35,
            strangle_pro_volume_ratio_min=1.0,
            strangle_pro_vwap_max_deviation_pct=0.02,
            strangle_pro_dynamic_bias_enabled=True,
            strangle_pro_dynamic_bias_min_minutes=8,
            strangle_pro_dynamic_bias_break_pct=0.001,
            strangle_pro_dynamic_bias_volume_ratio_min=1.2,
            strangle_pro_dynamic_bias_vwap_confirm=True,
            option_slippage_pct=0.0,
            log_decisions=True,
        )

        disabled_cfg = Qqq0dteConfig.from_dict(
            {
                **cfg.to_dict(),
                "strangle_pro_dynamic_bias_enabled": False,
            }
        )
        disabled = StrategyController(disabled_cfg)
        disabled.prepare(bars)
        disabled_result = disabled.process_bar(len(bars) - 1, bars)
        self.assertEqual(disabled_result.entry_snapshot["strangle_pro_direction"], "bearish")
        self.assertEqual(disabled_result.entry_snapshot["call_strikes_otm"], 7)
        self.assertEqual(disabled_result.entry_snapshot["put_strikes_otm"], 1)

        controller = StrategyController(cfg)
        controller.prepare(bars)
        result = controller.process_bar(len(bars) - 1, bars)
        self.assertEqual(result.entry_snapshot["strangle_pro_direction_before_dynamic_bias"], "bearish")
        self.assertEqual(result.entry_snapshot["strangle_pro_direction"], "bearish")
        self.assertEqual(result.entry_snapshot["call_strikes_otm"], 7)
        self.assertEqual(result.entry_snapshot["put_strikes_otm"], 1)
        self.assertTrue(any(log.message == "strangle_pro_dynamic_bias_flip" for log in result.logs))
        self.assertEqual(result.entry_snapshot["strangle_pro_dynamic_bias"]["reason"], "bearish_break_opening_range_open_prev_vwap")
        self.assertEqual(result.entry_snapshot["strangle_pro_dynamic_bias"]["opening_bias_direction"], "bullish")

    def test_morning_strangle_pro_dynamic_bias_blocks_unconfirmed_opening_bias_conflict(self) -> None:
        bars = [
            Bar(datetime(2026, 6, 1, 15, 58), 100.0, 100.2, 99.8, 100.0, 1000),
            Bar(datetime(2026, 6, 1, 15, 59), 100.0, 100.2, 99.9, 100.0, 1000),
            Bar(datetime(2026, 6, 2, 9, 30), 101.0, 101.2, 100.9, 101.1, 100),
            Bar(datetime(2026, 6, 2, 9, 31), 101.1, 101.25, 100.95, 101.05, 100),
            Bar(datetime(2026, 6, 2, 9, 32), 101.05, 101.15, 100.9, 101.0, 100),
            Bar(datetime(2026, 6, 2, 9, 33), 101.0, 101.08, 100.82, 100.9, 100),
            Bar(datetime(2026, 6, 2, 9, 34), 100.9, 101.0, 100.72, 100.8, 100),
            Bar(datetime(2026, 6, 2, 9, 35), 100.8, 100.88, 100.35, 100.45, 100),
            Bar(datetime(2026, 6, 2, 9, 36), 100.45, 100.52, 100.05, 100.15, 100),
            Bar(datetime(2026, 6, 2, 9, 37), 100.15, 100.2, 99.9, 100.0, 100),
            Bar(datetime(2026, 6, 2, 9, 38), 100.0, 100.05, 99.65, 99.8, 100),
            Bar(datetime(2026, 6, 2, 9, 39), 99.8, 99.85, 99.1, 99.4, 1000),
        ]
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_strangle_pro",
            strangle_entry_start_hhmm_et="09:35",
            strangle_entry_end_hhmm_et="10:30",
            strangle_pro_near_leg_otm_steps=1,
            strangle_pro_far_leg_otm_steps=7,
            strangle_pro_opening_range_minutes=5,
            strangle_pro_max_opening_range_pct=0.02,
            strangle_pro_breakout_buffer_pct=0.0001,
            strangle_pro_direction_confidence_threshold=0.35,
            strangle_pro_volume_ratio_min=1.0,
            strangle_pro_vwap_max_deviation_pct=0.02,
            strangle_pro_dynamic_bias_enabled=True,
            strangle_pro_dynamic_bias_min_minutes=8,
            strangle_pro_dynamic_bias_break_pct=0.001,
            strangle_pro_dynamic_bias_volume_ratio_min=20.0,
            strangle_pro_dynamic_bias_vwap_confirm=True,
            option_slippage_pct=0.0,
            log_decisions=True,
        )

        controller = StrategyController(cfg)
        controller.prepare(bars)
        result = controller.process_bar(len(bars) - 1, bars)
        self.assertEqual(result.intents, [])
        self.assertTrue(any(log.message == "skip_strangle_pro_dynamic_bias_not_confirmed" for log in result.logs))

    def test_normalize_option_right(self) -> None:
        self.assertEqual(normalize_option_right("C"), "call")
        self.assertEqual(normalize_option_right("put"), "put")

    def test_resolve_from_chain_payload(self) -> None:
        chain = {
            "symbol": "QQQ.US",
            "expiry_date": "2025-06-20",
            "options": [
                {
                    "strike_price": 500.0,
                    "call_symbol": "QQQ250620C500000.US",
                    "put_symbol": "QQQ250620P500000.US",
                    "call_quote": {"last_done": 1.2},
                    "put_quote": {"last_done": 0.8},
                },
            ],
        }
        r = resolve_from_chain_payload(chain, 500.0, "call")
        self.assertTrue(r["ok"])
        self.assertEqual(r["symbol"], "QQQ250620C500000.US")
        self.assertAlmostEqual(float(r["suggested_limit_price_per_share"]), 1.2)

    def test_resolve_from_chain_payload_bid_for_sell_uses_depth(self) -> None:
        from types import SimpleNamespace

        chain = {
            "symbol": "QQQ.US",
            "expiry_date": "2025-06-20",
            "options": [
                {
                    "strike_price": 500.0,
                    "call_symbol": "QQQ250620C500000.US",
                    "put_symbol": "QQQ250620P500000.US",
                    "call_quote": {"last_done": 9.99},
                    "put_quote": {"last_done": 0.8},
                },
            ],
        }

        class Ctx:
            def depth(self, s: str):
                return SimpleNamespace(bid=[SimpleNamespace(price="0.42")])

        r = resolve_from_chain_payload(chain, 500.0, "call", quote_ctx=Ctx(), use_bid_for_sell_limit=True)
        self.assertTrue(r["ok"])
        self.assertAlmostEqual(float(r["suggested_limit_price_per_share"]), 0.42)
        self.assertEqual(r["suggested_limit_price_source"], "depth_bid")

    def test_resolve_from_chain_payload_ask_for_buy_uses_depth(self) -> None:
        from types import SimpleNamespace

        chain = {
            "symbol": "QQQ.US",
            "expiry_date": "2025-06-20",
            "options": [
                {
                    "strike_price": 500.0,
                    "call_symbol": "QQQ250620C500000.US",
                    "put_symbol": "QQQ250620P500000.US",
                    "call_quote": {"last_done": 0.05},
                    "put_quote": {"last_done": 0.8},
                },
            ],
        }

        class Ctx:
            def depth(self, s: str):
                return SimpleNamespace(ask=[SimpleNamespace(price="1.11")])

        r = resolve_from_chain_payload(chain, 500.0, "call", quote_ctx=Ctx(), use_ask_for_buy_limit=True)
        self.assertTrue(r["ok"])
        self.assertAlmostEqual(float(r["suggested_limit_price_per_share"]), 1.11)
        self.assertEqual(r["suggested_limit_price_source"], "depth_ask")

    def test_resolve_from_chain_payload_ask_uses_global_longbridge_fallback(self) -> None:
        from types import SimpleNamespace

        chain = {
            "symbol": "QQQ.US",
            "expiry_date": "2025-06-20",
            "options": [
                {
                    "strike_price": 500.0,
                    "call_symbol": "QQQ250620C500000.US",
                    "put_symbol": "QQQ250620P500000.US",
                    "call_quote": {"last_done": 0.05},
                    "put_quote": {"last_done": 0.8},
                },
            ],
        }

        class PrimaryCtx:
            def depth(self, _s: str):
                return SimpleNamespace(ask=[])

            def option_quote(self, _symbols):
                return []

            def quote(self, _symbols):
                return []

        class GlobalCtx:
            def depth(self, _s: str):
                return SimpleNamespace(ask=[SimpleNamespace(price="1.33")])

        info = SimpleNamespace(quote_ctx=GlobalCtx(), source="test_env")
        with patch("mcp_server.options_service.get_global_longbridge_quote_context", return_value=info):
            r = resolve_from_chain_payload(
                chain,
                500.0,
                "call",
                quote_ctx=PrimaryCtx(),
                use_ask_for_buy_limit=True,
                market_data_fallback_owner_id="alice",
            )

        self.assertTrue(r["ok"])
        self.assertAlmostEqual(float(r["suggested_limit_price_per_share"]), 1.33)
        self.assertEqual(r["suggested_limit_price_source"], "longbridge_global_depth_ask")

    def test_backtest_runs_on_synthetic_bars(self) -> None:
        """两日美东 RTH 内 1m K（naive 时间按 NY 解释），确保回放不抛错。"""
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            no_trade_first_minutes=0,
            restricted_opening_minutes=0,
            volume_spike_multiplier=0.25,
            max_trades_per_day=5,
        )
        bars: list[Bar] = []
        base = datetime(2025, 6, 2, 9, 30, 0)
        for day in (0, 1):
            d0 = base + timedelta(days=day)
            for i in range(120):
                t = d0 + timedelta(minutes=i)
                px = 450.0 + day * 0.5 + i * 0.01
                vol = 1_000_000.0 if i == 60 else 100_000.0
                bars.append(
                    Bar(
                        date=t,
                        open=px,
                        high=px + 0.2,
                        low=px - 0.2,
                        close=px,
                        volume=vol,
                    )
                )
        r = run_qqq_0dte_backtest(bars, cfg)
        self.assertGreaterEqual(r["bar_count"], 200)
        self.assertIn("stats", r)
        self.assertIn("trades", r)

    def test_morning_strangle_opens_once(self) -> None:
        """两日 K：前收 500；次日 9:35 美东 bar 用 low 近似 bid，涨跌幅在阈值内 → 产生宽跨开仓。"""
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_strangle",
            max_trades_per_day=1,
            strangle_range_pct=0.01,
            strangle_entry_start_hhmm_et="09:35",
            strangle_entry_end_hhmm_et="10:00",
            strangle_underlying_field="low",
            log_decisions=False,
        )
        bars: list[Bar] = []
        bars.append(
            Bar(
                date=datetime(2025, 6, 2, 15, 0, 0),
                open=500.0,
                high=500.2,
                low=499.8,
                close=500.0,
                volume=1e6,
            )
        )
        bars.append(
            Bar(
                date=datetime(2025, 6, 3, 9, 35, 0),
                open=500.0,
                high=500.1,
                low=499.95,
                close=500.05,
                volume=1e6,
            )
        )
        r = run_qqq_0dte_backtest(bars, cfg)
        opens = [t for t in r["trades"] if t.get("event") == "open"]
        self.assertEqual(len(opens), 1)
        self.assertEqual(str(opens[0].get("side")), "strangle")
        self.assertIn("call_strike", opens[0])
        self.assertIn("put_strike", opens[0])

    def test_morning_strangle_uses_rth_prev_close_when_afterhours_exists(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_strangle",
            max_trades_per_day=1,
            strangle_range_pct=0.03,
            strangle_entry_start_hhmm_et="09:35",
            strangle_entry_end_hhmm_et="10:00",
            strangle_underlying_field="low",
            option_slippage_pct=0.0,
            log_decisions=True,
        )
        bars = [
            Bar(
                date=datetime(2026, 6, 5, 15, 59, 0),
                open=712.50,
                high=712.80,
                low=712.40,
                close=712.61,
                volume=1e6,
            ),
            Bar(
                date=datetime(2026, 6, 5, 20, 0, 0),
                open=700.40,
                high=700.50,
                low=700.10,
                close=700.30,
                volume=1e5,
            ),
            Bar(
                date=datetime(2026, 6, 8, 9, 35, 0),
                open=714.80,
                high=715.00,
                low=714.68,
                close=714.90,
                volume=1e6,
            ),
        ]
        ctl = StrategyController(cfg)
        ctl.prepare(bars)

        result = ctl.process_bar(2, bars)

        self.assertIsNotNone(result.entry_snapshot)
        assert result.entry_snapshot is not None
        self.assertEqual(result.entry_snapshot["prev_close"], 712.61)
        self.assertEqual(result.entry_snapshot["prev_close_source"], "rth_prev_session_close")
        self.assertAlmostEqual(result.entry_snapshot["chg_from_prev_close"], (714.68 - 712.61) / 712.61)

    def test_morning_strangle_pro_bullish_puts_near_leg_on_call(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_strangle_pro",
            max_trades_per_day=1,
            strangle_entry_start_hhmm_et="09:35",
            strangle_entry_end_hhmm_et="10:00",
            strangle_pro_near_leg_otm_steps=1,
            strangle_pro_far_leg_otm_steps=7,
            strangle_pro_opening_range_minutes=5,
            strangle_pro_volume_ratio_min=1.0,
            strangle_pro_breakout_confirm_bars=0,
            strangle_pro_overheat_move_pct=0.0,
            strangle_pro_direction_confidence_threshold=0.6,
            strangle_pro_underlying_field="close",
            option_slippage_pct=0.0,
            log_decisions=False,
        )
        bars = [
            Bar(date=datetime(2025, 6, 2, 15, 59, 0), open=500.0, high=500.2, low=499.8, close=500.0, volume=1e6),
            Bar(date=datetime(2025, 6, 3, 9, 30, 0), open=500.0, high=500.1, low=499.7, close=499.9, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 31, 0), open=499.9, high=500.0, low=499.6, close=499.8, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 32, 0), open=499.8, high=500.1, low=499.7, close=500.0, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 33, 0), open=500.0, high=500.2, low=499.8, close=500.1, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 34, 0), open=500.1, high=500.2, low=499.9, close=500.0, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 35, 0), open=500.2, high=501.1, low=500.2, close=501.0, volume=220_000),
        ]

        ctl = StrategyController(cfg)
        ctl.prepare(bars)
        result = ctl.process_bar(len(bars) - 1, bars)

        self.assertIsNotNone(result.entry_snapshot)
        assert result.entry_snapshot is not None
        self.assertEqual(result.entry_snapshot["strategy_variant"], "morning_strangle_pro")
        self.assertEqual(result.entry_snapshot["strangle_pro_direction"], "bullish")
        self.assertEqual(result.entry_snapshot["call_strikes_otm"], 1)
        self.assertEqual(result.entry_snapshot["put_strikes_otm"], 7)
        self.assertEqual([intent.reason for intent in result.intents], ["morning_strangle_pro", "morning_strangle_pro"])

    def test_opening_orb_retest_pro_enters_after_confirmed_retest(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="opening_orb_retest_pro",
            max_trades_per_day=1,
            orb_retest_entry_start_hhmm_et="09:37",
            orb_retest_entry_end_hhmm_et="10:15",
            orb_retest_opening_range_minutes=5,
            orb_retest_breakout_confirm_bars=1,
            orb_retest_volume_ratio_min=1.2,
            orb_retest_vwap_tolerance_pct=0.0,
            orb_retest_max_chase_pct=0.002,
            orb_retest_overheat_move_pct=0.0,
            pro_market_regime_min_efficiency=0.0,
            option_slippage_pct=0.0,
            log_decisions=False,
        )
        bars = [
            Bar(datetime(2025, 6, 2, 15, 59), 500.0, 500.2, 499.8, 500.0, 1_000_000),
            Bar(datetime(2025, 6, 3, 9, 30), 500.0, 500.0, 499.8, 499.9, 100_000),
            Bar(datetime(2025, 6, 3, 9, 31), 499.9, 500.0, 499.8, 499.95, 100_000),
            Bar(datetime(2025, 6, 3, 9, 32), 499.95, 500.0, 499.85, 499.9, 100_000),
            Bar(datetime(2025, 6, 3, 9, 33), 499.9, 500.0, 499.85, 499.95, 100_000),
            Bar(datetime(2025, 6, 3, 9, 34), 499.95, 500.0, 499.9, 499.98, 100_000),
            Bar(datetime(2025, 6, 3, 9, 35), 500.0, 500.6, 500.0, 500.3, 220_000),
            Bar(datetime(2025, 6, 3, 9, 36), 500.3, 500.5, 500.2, 500.25, 220_000),
            Bar(datetime(2025, 6, 3, 9, 37), 500.3, 500.35, 500.0, 500.25, 220_000),
        ]
        ctl = StrategyController(cfg)
        ctl.prepare(bars)
        with patch("mcp_server.strategy_qqq_0dte.controller.synthetic_option_price_at_bar", return_value=1.0):
            result = ctl.process_bar(len(bars) - 1, bars)
        assert result.entry_snapshot is not None
        self.assertEqual(result.entry_snapshot["strategy_variant"], "opening_orb_retest_pro")
        self.assertEqual(result.entry_snapshot["signal"], "bullish_orb_retest")
        self.assertEqual([intent.reason for intent in result.intents], ["opening_orb_retest_pro"])

    def test_opening_orb_retest_pro_does_not_chase_without_retest(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="opening_orb_retest_pro",
            orb_retest_entry_start_hhmm_et="09:36",
            orb_retest_entry_end_hhmm_et="10:15",
            orb_retest_opening_range_minutes=5,
            orb_retest_breakout_confirm_bars=1,
            orb_retest_volume_ratio_min=1.0,
            orb_retest_vwap_tolerance_pct=0.0,
            orb_retest_max_chase_pct=0.002,
            log_decisions=True,
        )
        bars = [
            Bar(datetime(2025, 6, 2, 15, 59), 500.0, 500.2, 499.8, 500.0, 1_000_000),
            *[
                Bar(datetime(2025, 6, 3, 9, 30 + i), 500.0, 500.0, 499.8, 499.95, 100_000)
                for i in range(5)
            ],
            Bar(datetime(2025, 6, 3, 9, 35), 500.0, 500.6, 500.0, 500.4, 220_000),
            Bar(datetime(2025, 6, 3, 9, 36), 500.4, 501.4, 500.4, 501.3, 220_000),
        ]
        ctl = StrategyController(cfg)
        ctl.prepare(bars)
        result = ctl.process_bar(len(bars) - 1, bars)
        self.assertIsNone(result.entry_snapshot)
        self.assertTrue(any(log.message == "skip_orb_retest_no_confirmed_retest" for log in result.logs))

    def test_public_oa_orb_60m_template_blocks_narrow_opening_range(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="oa_orb_60m_0dte",
            max_trades_per_day=1,
            option_slippage_pct=0.0,
            log_decisions=True,
        )
        bars = [Bar(datetime(2025, 6, 2, 15, 59), 500.0, 500.2, 499.8, 500.0, 1_000_000)]
        bars.extend(
            Bar(datetime(2025, 6, 3, 9, 30) + timedelta(minutes=i), 500.0, 500.1, 499.95, 500.05, 100_000)
            for i in range(61)
        )
        ctl = StrategyController(cfg)
        ctl.prepare(bars)
        result = ctl.process_bar(len(bars) - 1, bars)
        self.assertIsNone(result.entry_snapshot)
        self.assertTrue(any(log.message == "skip_oa_orb_range" for log in result.logs))

    def test_multi_strategy_uses_first_entry_variant(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="multi_strategy",
            multi_strategy_variants="morning_strangle_pro,reaction_zone_pro,gamma_pro",
            max_trades_per_day=1,
            strangle_entry_start_hhmm_et="09:35",
            strangle_entry_end_hhmm_et="10:00",
            strangle_pro_near_leg_otm_steps=1,
            strangle_pro_far_leg_otm_steps=7,
            strangle_pro_opening_range_minutes=5,
            strangle_pro_volume_ratio_min=1.0,
            strangle_pro_breakout_confirm_bars=0,
            strangle_pro_overheat_move_pct=0.0,
            strangle_pro_direction_confidence_threshold=0.6,
            strangle_pro_underlying_field="close",
            option_slippage_pct=0.0,
            log_decisions=False,
        )
        bars = [
            Bar(date=datetime(2025, 6, 2, 15, 59, 0), open=500.0, high=500.2, low=499.8, close=500.0, volume=1e6),
            Bar(date=datetime(2025, 6, 3, 9, 30, 0), open=500.0, high=500.1, low=499.7, close=499.9, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 31, 0), open=499.9, high=500.0, low=499.6, close=499.8, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 32, 0), open=499.8, high=500.1, low=499.7, close=500.0, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 33, 0), open=500.0, high=500.2, low=499.8, close=500.1, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 34, 0), open=500.1, high=500.2, low=499.9, close=500.0, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 35, 0), open=500.2, high=501.1, low=500.2, close=501.0, volume=220_000),
        ]

        ctl = StrategyController(cfg)
        ctl.prepare(bars)
        result = ctl.process_bar(len(bars) - 1, bars)

        self.assertIsNotNone(result.entry_snapshot)
        assert result.entry_snapshot is not None
        self.assertEqual(result.entry_snapshot["strategy_variant"], "morning_strangle_pro")
        self.assertEqual(result.entry_snapshot["entry_strategy_variant"], "morning_strangle_pro")
        self.assertEqual(result.entry_snapshot["multi_strategy_parent"], "multi_strategy")
        shadow = result.entry_snapshot["multi_strategy_score_shadow"]
        self.assertEqual(result.entry_snapshot["multi_strategy_score_selected_variant"], "morning_strangle_pro")
        self.assertEqual(result.entry_snapshot["multi_strategy_score_selected_by"], "score_then_configured_order")
        self.assertEqual(
            [item["variant"] for item in shadow],
            ["morning_strangle_pro", "reaction_zone_pro", "gamma_pro"],
        )
        self.assertEqual([intent.reason for intent in result.intents], ["morning_strangle_pro", "morning_strangle_pro"])
        self.assertIsNotNone(ctl._pos)
        assert ctl._pos is not None
        self.assertEqual(ctl._pos.entry_strategy_variant, "morning_strangle_pro")

    def test_multi_strategy_prefers_higher_scored_signal(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="multi_strategy",
            multi_strategy_variants="morning_strangle_pro,reaction_zone_pro,gamma_pro",
            assume_bars_timezone="UTC",
        )
        bars = [Bar(datetime(2025, 6, 3, 14, 35), 500.0, 501.0, 499.0, 500.5, 100_000)]
        ctl = StrategyController(cfg)
        ctl.prepare(bars)

        def fake_dispatch(variant: str, index: int, all_bars: list[Bar]) -> BarProcessResult:
            if variant == "morning_strangle_pro":
                return BarProcessResult(
                    intents=[TradeIntent(TradeIntentKind.BUY_CALL, "QQQ.US", 501.0, "call", 1, variant)],
                    entry_snapshot={"market_regime_ok": False},
                )
            if variant == "gamma_pro":
                return BarProcessResult(
                    intents=[TradeIntent(TradeIntentKind.BUY_PUT, "QQQ.US", 499.0, "put", 1, variant)],
                    entry_snapshot={"market_regime_ok": True, "breakout_confirmed": True},
                )
            return BarProcessResult()

        with patch.object(ctl, "_dispatch_variant", side_effect=fake_dispatch):
            result = ctl.process_bar(0, bars)

        assert result.entry_snapshot is not None
        self.assertEqual(result.entry_snapshot["entry_strategy_variant"], "gamma_pro")
        self.assertEqual(result.entry_snapshot["multi_strategy_score_selected_by"], "score_then_configured_order")

    def test_option_flow_score_is_shadow_only_until_priority_is_enabled(self) -> None:
        result = BarProcessResult(
            intents=[TradeIntent(TradeIntentKind.BUY_CALL, "QQQ.US", 501.0, "call", 1, "gamma_pro")],
            entry_snapshot={"valid": True},
        )
        context = {
            "available": True,
            "reason": "ok",
            "direction_score": 0.8,
            "call_velocity_ratio": 2.0,
            "put_velocity_ratio": 0.5,
            "volume_velocity_ratio": 1.5,
            "top_strike_right": "call",
            "top_strike_share": 0.4,
            "two_sided_balance": 0.2,
        }
        shadow_cfg = Qqq0dteConfig(option_flow_rt_context=context, option_flow_priority_enabled=False)
        shadow = _multi_strategy_shadow_score(result, "gamma_pro", 0, shadow_cfg)

        self.assertEqual(shadow["score"], shadow["base_score"])
        self.assertGreater(shadow["option_flow_shadow_score"], shadow["base_score"])
        self.assertGreater(shadow["option_flow_shadow_adjustment"], 0.0)

        priority_cfg = Qqq0dteConfig(option_flow_rt_context=context, option_flow_priority_enabled=True)
        priority = _multi_strategy_shadow_score(result, "gamma_pro", 0, priority_cfg)
        self.assertEqual(priority["score"], priority["option_flow_shadow_score"])
        self.assertGreater(priority["score"], priority["base_score"])

    def test_option_flow_signal_filter_marks_strong_directional_conflict_without_blocking(self) -> None:
        result = BarProcessResult(
            intents=[TradeIntent(TradeIntentKind.BUY_CALL, "QQQ.US", 501.0, "call", 1, "gamma_pro")],
            entry_snapshot={"valid": True},
        )
        cfg = Qqq0dteConfig(
            option_flow_rt_context={
                "available": True,
                "reason": "ok",
                "direction_score": -0.8,
                "call_velocity_ratio": 0.7,
                "put_velocity_ratio": 1.8,
                "volume_velocity_ratio": 1.5,
                "top_strike_right": "put",
                "top_strike_share": 0.4,
                "two_sided_balance": 0.2,
            }
        )

        shadow = _option_flow_signal_filter_shadow(result, "gamma_pro", cfg)

        assert shadow is not None
        self.assertEqual(shadow["verdict"], "conflict")
        self.assertTrue(shadow["would_block"])
        self.assertFalse(shadow["applied"])
        self.assertTrue(shadow["fail_open"])
        self.assertEqual(len(result.intents), 1)
        self.assertGreaterEqual(len(shadow["conflict_evidence"]), 2)

    def test_option_flow_signal_filter_active_mode_applies_conflict(self) -> None:
        result = BarProcessResult(
            intents=[TradeIntent(TradeIntentKind.BUY_CALL, "QQQ.US", 501.0, "call", 1, "gamma_pro")],
            entry_snapshot={"valid": True},
        )
        cfg = Qqq0dteConfig(
            option_flow_signal_filter_enabled=True,
            option_flow_rt_context={
                "available": True,
                "reason": "ok",
                "direction_score": -0.8,
                "call_velocity_ratio": 0.7,
                "put_velocity_ratio": 1.8,
                "top_strike_right": "put",
                "top_strike_share": 0.4,
            },
        )

        shadow = _option_flow_signal_filter_shadow(result, "gamma_pro", cfg)

        assert shadow is not None
        self.assertEqual(shadow["mode"], "active")
        self.assertTrue(shadow["active_enabled"])
        self.assertTrue(shadow["would_block"])
        self.assertTrue(shadow["applied"])

    def test_option_flow_signal_filter_can_use_greeks_conflict(self) -> None:
        result = BarProcessResult(
            intents=[TradeIntent(TradeIntentKind.BUY_CALL, "QQQ.US", 501.0, "call", 1, "gamma_pro")],
            entry_snapshot={"valid": True},
        )
        cfg = Qqq0dteConfig(
            option_flow_signal_filter_greeks_enabled=True,
            option_flow_rt_context={
                "available": True,
                "reason": "ok",
                "direction_score": 0.0,
                "call_velocity_ratio": 1.0,
                "put_velocity_ratio": 1.0,
                "greeks_contracts": 8,
                "greeks_coverage_pct": 100.0,
                "delta_flow_score": -0.8,
                "gamma_flow_score": -0.7,
            },
        )

        shadow = _option_flow_signal_filter_shadow(result, "gamma_pro", cfg)

        assert shadow is not None
        self.assertEqual(shadow["verdict"], "conflict")
        self.assertIn("greeks_delta_flow", shadow["conflict_evidence"])
        self.assertIn("greeks_gamma_flow", shadow["conflict_evidence"])

    def test_option_flow_signal_filter_fails_open_when_metrics_are_unavailable(self) -> None:
        result = BarProcessResult(
            intents=[TradeIntent(TradeIntentKind.BUY_PUT, "QQQ.US", 499.0, "put", 1, "gamma_pro")],
            entry_snapshot={"valid": True},
        )
        cfg = Qqq0dteConfig(option_flow_rt_context={"available": False, "reason": "stale"})

        shadow = _option_flow_signal_filter_shadow(result, "gamma_pro", cfg)

        assert shadow is not None
        self.assertEqual(shadow["verdict"], "unavailable")
        self.assertFalse(shadow["would_block"])
        self.assertTrue(shadow["fail_open"])
        self.assertEqual(len(result.intents), 1)

    def test_multi_strategy_records_flow_filter_conflict_but_keeps_entry_signal(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="multi_strategy",
            multi_strategy_variants="gamma_pro",
            assume_bars_timezone="UTC",
            option_flow_rt_context={
                "available": True,
                "reason": "ok",
                "direction_score": 0.75,
                "call_velocity_ratio": 1.7,
                "put_velocity_ratio": 0.7,
                "volume_velocity_ratio": 1.4,
                "top_strike_right": "call",
                "top_strike_share": 0.35,
                "two_sided_balance": 0.25,
            },
        )
        bars = [Bar(datetime(2026, 8, 28, 14, 35), 500.0, 501.0, 499.0, 500.0, 100_000)]
        ctl = StrategyController(cfg)
        ctl.prepare(bars)

        def fake_dispatch(variant: str, index: int, all_bars: list[Bar]) -> BarProcessResult:
            return BarProcessResult(
                intents=[TradeIntent(TradeIntentKind.BUY_PUT, "QQQ.US", 499.0, "put", 1, variant)],
                entry_snapshot={"valid": True},
            )

        with patch.object(ctl, "_dispatch_variant", side_effect=fake_dispatch):
            result = ctl.process_bar(0, bars)

        assert result.entry_snapshot is not None
        shadow = result.entry_snapshot["option_flow_signal_filter_shadow"]
        self.assertEqual(shadow["verdict"], "conflict")
        self.assertTrue(shadow["would_block"])
        self.assertEqual(len(result.intents), 1)
        self.assertIn("option_flow_signal_filter_shadow", [item.message for item in result.logs])

    def test_multi_strategy_active_flow_filter_skips_conflicting_entry(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="multi_strategy",
            multi_strategy_variants="gamma_pro",
            assume_bars_timezone="UTC",
            option_flow_signal_filter_enabled=True,
            option_flow_rt_context={
                "available": True,
                "reason": "ok",
                "direction_score": 0.75,
                "call_velocity_ratio": 1.7,
                "put_velocity_ratio": 0.7,
                "top_strike_right": "call",
                "top_strike_share": 0.35,
                "two_sided_balance": 0.25,
            },
        )
        bars = [Bar(datetime(2026, 8, 28, 14, 35), 500.0, 501.0, 499.0, 500.0, 100_000)]
        ctl = StrategyController(cfg)
        ctl.prepare(bars)

        def fake_dispatch(variant: str, index: int, all_bars: list[Bar]) -> BarProcessResult:
            return BarProcessResult(
                intents=[TradeIntent(TradeIntentKind.BUY_PUT, "QQQ.US", 499.0, "put", 1, variant)],
                entry_snapshot={"valid": True},
            )

        with patch.object(ctl, "_dispatch_variant", side_effect=fake_dispatch):
            result = ctl.process_bar(0, bars)

        self.assertEqual(result.intents, [])
        filter_logs = [item for item in result.logs if item.message == "option_flow_signal_filter_shadow"]
        self.assertEqual(len(filter_logs), 1)
        self.assertTrue(filter_logs[0].extra["applied"])

    def test_multi_strategy_score_tie_uses_configured_order(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="multi_strategy",
            multi_strategy_variants="reaction_zone_pro,gamma_pro",
            assume_bars_timezone="UTC",
        )
        bars = [Bar(datetime(2025, 6, 3, 14, 35), 500.0, 501.0, 499.0, 500.5, 100_000)]
        ctl = StrategyController(cfg)
        ctl.prepare(bars)

        def fake_dispatch(variant: str, index: int, all_bars: list[Bar]) -> BarProcessResult:
            return BarProcessResult(
                intents=[TradeIntent(TradeIntentKind.BUY_CALL, "QQQ.US", 501.0, "call", 1, variant)],
                entry_snapshot={"valid": True},
            )

        with patch.object(ctl, "_dispatch_variant", side_effect=fake_dispatch):
            result = ctl.process_bar(0, bars)

        assert result.entry_snapshot is not None
        self.assertEqual(result.entry_snapshot["entry_strategy_variant"], "reaction_zone_pro")

    def test_multi_strategy_uses_per_variant_overrides(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="multi_strategy",
            multi_strategy_variants="reaction_zone_pro,gamma_pro",
            multi_strategy_strategy_configs={
                "reaction_zone_pro": {"reaction_zone_pro_max_chase_pct": 0.0007},
                "gamma_pro": {"gamma_pro_max_hold_minutes": 9},
            },
            assume_bars_timezone="UTC",
        )
        bars = [Bar(datetime(2025, 6, 3, 14, 35), 500.0, 501.0, 499.0, 500.5, 100_000)]
        ctl = StrategyController(cfg)
        ctl.prepare(bars)
        seen: dict[str, tuple[float, int]] = {}

        def fake_dispatch(variant: str, index: int, all_bars: list[Bar]) -> BarProcessResult:
            seen[variant] = (
                float(ctl.cfg.reaction_zone_pro_max_chase_pct),
                int(ctl.cfg.gamma_pro_max_hold_minutes),
            )
            return BarProcessResult()

        with patch.object(ctl, "_dispatch_variant", side_effect=fake_dispatch):
            ctl.process_bar(0, bars)

        self.assertEqual(seen["reaction_zone_pro"], (0.0007, 45))
        self.assertEqual(seen["gamma_pro"], (0.0015, 9))
        self.assertEqual(ctl.cfg.strategy_variant, "multi_strategy")

    def test_morning_strangle_pro_bearish_puts_near_leg_on_put(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_strangle_pro",
            max_trades_per_day=1,
            strangle_entry_start_hhmm_et="09:35",
            strangle_entry_end_hhmm_et="10:00",
            strangle_pro_near_leg_otm_steps=2,
            strangle_pro_far_leg_otm_steps=8,
            strangle_pro_opening_range_minutes=5,
            strangle_pro_volume_ratio_min=1.0,
            strangle_pro_breakout_confirm_bars=0,
            strangle_pro_overheat_move_pct=0.0,
            strangle_pro_direction_confidence_threshold=0.6,
            strangle_pro_underlying_field="close",
            option_slippage_pct=0.0,
            log_decisions=False,
        )
        bars = [
            Bar(date=datetime(2025, 6, 2, 15, 59, 0), open=500.0, high=500.2, low=499.8, close=500.0, volume=1e6),
            Bar(date=datetime(2025, 6, 3, 9, 30, 0), open=500.0, high=500.3, low=499.9, close=500.2, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 31, 0), open=500.2, high=500.3, low=500.0, close=500.1, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 32, 0), open=500.1, high=500.2, low=499.9, close=500.0, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 33, 0), open=500.0, high=500.1, low=499.8, close=499.9, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 34, 0), open=499.9, high=500.0, low=499.7, close=499.8, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 35, 0), open=499.7, high=499.8, low=498.8, close=499.0, volume=220_000),
        ]

        ctl = StrategyController(cfg)
        ctl.prepare(bars)
        result = ctl.process_bar(len(bars) - 1, bars)

        self.assertIsNotNone(result.entry_snapshot)
        assert result.entry_snapshot is not None
        self.assertEqual(result.entry_snapshot["strangle_pro_direction"], "bearish")
        self.assertEqual(result.entry_snapshot["call_strikes_otm"], 8)
        self.assertEqual(result.entry_snapshot["put_strikes_otm"], 2)

    def test_morning_strangle_pro_skips_when_direction_confidence_low(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_strangle_pro",
            max_trades_per_day=1,
            strangle_entry_start_hhmm_et="09:35",
            strangle_entry_end_hhmm_et="10:00",
            strangle_pro_opening_range_minutes=5,
            strangle_pro_direction_confidence_threshold=0.95,
            strangle_pro_volume_ratio_min=1.0,
            strangle_pro_underlying_field="close",
            log_decisions=True,
        )
        bars = [
            Bar(date=datetime(2025, 6, 2, 15, 59, 0), open=500.0, high=500.2, low=499.8, close=500.0, volume=1e6),
            Bar(date=datetime(2025, 6, 3, 9, 30, 0), open=500.0, high=500.1, low=499.7, close=499.9, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 31, 0), open=499.9, high=500.0, low=499.6, close=499.8, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 32, 0), open=499.8, high=500.1, low=499.7, close=500.0, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 33, 0), open=500.0, high=500.2, low=499.8, close=500.1, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 34, 0), open=500.1, high=500.2, low=499.9, close=500.0, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 35, 0), open=500.1, high=500.2, low=500.0, close=500.12, volume=220_000),
        ]

        ctl = StrategyController(cfg)
        ctl.prepare(bars)
        result = ctl.process_bar(len(bars) - 1, bars)

        self.assertIsNone(result.entry_snapshot)
        self.assertFalse(result.intents)
        self.assertIn("skip_strangle_pro_direction_confidence", [item.message for item in result.logs])

    def test_morning_strangle_pro_skips_false_break_reclaim(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_strangle_pro",
            max_trades_per_day=1,
            strangle_entry_start_hhmm_et="09:35",
            strangle_entry_end_hhmm_et="10:00",
            strangle_pro_opening_range_minutes=5,
            strangle_pro_breakout_buffer_pct=0.0001,
            strangle_pro_direction_confidence_threshold=0.35,
            strangle_pro_volume_ratio_min=0.0,
            strangle_pro_vwap_max_deviation_pct=0.0,
            log_decisions=True,
        )
        bars = [
            Bar(date=datetime(2025, 6, 2, 15, 59, 0), open=500.0, high=500.2, low=499.8, close=500.0, volume=1e6),
            Bar(date=datetime(2025, 6, 3, 9, 30, 0), open=500.0, high=500.2, low=499.8, close=500.0, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 31, 0), open=500.0, high=500.3, low=499.9, close=500.1, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 32, 0), open=500.1, high=500.2, low=499.8, close=500.0, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 33, 0), open=500.0, high=500.1, low=499.7, close=499.9, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 34, 0), open=499.9, high=500.2, low=499.8, close=500.0, volume=100_000),
            Bar(date=datetime(2025, 6, 3, 9, 35, 0), open=500.1, high=500.7, low=500.0, close=500.2, volume=250_000),
        ]

        ctl = StrategyController(cfg)
        ctl.prepare(bars)
        result = ctl.process_bar(len(bars) - 1, bars)

        self.assertIsNone(result.entry_snapshot)
        self.assertFalse(result.intents)
        self.assertIn("skip_strangle_pro_false_break_reclaim", [item.message for item in result.logs])

    def test_morning_double_strangle_opens_four_legs(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_double_strangle",
            max_trades_per_day=1,
            strangle_range_pct=0.01,
            strangle_entry_start_hhmm_et="09:35",
            strangle_entry_end_hhmm_et="10:00",
            strangle_underlying_field="low",
            double_strangle_call_long_strikes_otm=2,
            double_strangle_call_short_strikes_otm=1,
            double_strangle_put_long_strikes_otm=2,
            double_strangle_put_short_strikes_otm=1,
            log_decisions=False,
        )
        bars: list[Bar] = [
            Bar(
                date=datetime(2025, 6, 2, 15, 0, 0),
                open=500.0,
                high=500.2,
                low=499.8,
                close=500.0,
                volume=1e6,
            ),
            Bar(
                date=datetime(2025, 6, 3, 9, 35, 0),
                open=500.0,
                high=500.1,
                low=499.95,
                close=500.05,
                volume=1e6,
            ),
        ]

        r = run_qqq_0dte_backtest(bars, cfg)
        opens = [t for t in r["trades"] if t.get("event") == "open"]

        self.assertEqual(len(opens), 1)
        self.assertEqual(str(opens[0].get("side")), "double_strangle")
        legs = opens[0].get("double_strangle_legs")
        self.assertIsInstance(legs, dict)
        assert isinstance(legs, dict)
        self.assertEqual(set(legs), {"call_long", "call_short", "put_long", "put_short"})
        self.assertGreater(float(legs["call_long"]["strike"]), float(legs["call_short"]["strike"]))
        self.assertLess(float(legs["put_long"]["strike"]), float(legs["put_short"]["strike"]))
        self.assertGreater(float(opens[0].get("entry_px") or 0.0), 0.0)

    def test_morning_directional_call_on_drawdown(self) -> None:
        """前收 500，9:35 bar low 使 chg ≤ -1% → 买入 Call。"""
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_directional",
            max_trades_per_day=1,
            directional_down_pct=0.01,
            directional_up_pct=0.01,
            strangle_underlying_field="low",
            log_decisions=False,
        )
        bars: list[Bar] = []
        bars.append(
            Bar(
                date=datetime(2025, 6, 2, 15, 0, 0),
                open=500.0,
                high=500.2,
                low=499.8,
                close=500.0,
                volume=1e6,
            )
        )
        bars.append(
            Bar(
                date=datetime(2025, 6, 3, 9, 35, 0),
                open=495.0,
                high=496.0,
                low=494.0,
                close=495.5,
                volume=1e6,
            )
        )
        r = run_qqq_0dte_backtest(bars, cfg)
        opens = [t for t in r["trades"] if t.get("event") == "open"]
        self.assertEqual(len(opens), 1)
        self.assertEqual(str(opens[0].get("side")), "long_call")

    def test_morning_directional_put_on_rally(self) -> None:
        """前收 500，9:35 bar low 使 chg ≥ +1% → 买入 Put。"""
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="morning_directional",
            max_trades_per_day=1,
            directional_down_pct=0.01,
            directional_up_pct=0.01,
            strangle_underlying_field="low",
            log_decisions=False,
        )
        bars: list[Bar] = []
        bars.append(
            Bar(
                date=datetime(2025, 6, 2, 15, 0, 0),
                open=500.0,
                high=500.2,
                low=499.8,
                close=500.0,
                volume=1e6,
            )
        )
        bars.append(
            Bar(
                date=datetime(2025, 6, 3, 9, 35, 0),
                open=506.0,
                high=507.0,
                low=505.5,
                close=506.5,
                volume=1e6,
            )
        )
        r = run_qqq_0dte_backtest(bars, cfg)
        opens = [t for t in r["trades"] if t.get("event") == "open"]
        self.assertEqual(len(opens), 1)
        self.assertEqual(str(opens[0].get("side")), "long_put")

    def test_gamma_pro_breakout_entry(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="gamma_pro",
            log_decisions=False,
            max_trades_per_day=1,
            volume_lookback_bars=3,
            volume_spike_multiplier=1.2,
            gamma_pro_require_leader_confirmation=False,
            gamma_pro_breakout_confirm_bars=0,
            gamma_pro_overheat_move_pct=0.0,
        )
        bars: list[Bar] = [
            Bar(
                date=datetime(2025, 6, 2, 15, 30, 0),
                open=499.0,
                high=500.0,
                low=498.5,
                close=499.5,
                volume=200_000.0,
            ),
            Bar(
                date=datetime(2025, 6, 3, 9, 45, 0),
                open=499.4,
                high=499.6,
                low=499.2,
                close=499.5,
                volume=120_000.0,
            ),
            Bar(
                date=datetime(2025, 6, 3, 9, 50, 0),
                open=499.5,
                high=499.7,
                low=499.3,
                close=499.6,
                volume=130_000.0,
            ),
            Bar(
                date=datetime(2025, 6, 3, 10, 5, 0),
                open=500.2,
                high=501.4,
                low=500.1,
                close=501.2,
                volume=500_000.0,
            ),
        ]
        r = run_qqq_0dte_backtest(bars, cfg)
        opens = [t for t in r["trades"] if t.get("event") == "open"]
        self.assertEqual(len(opens), 1)
        self.assertEqual(str(opens[0].get("side")), "long_call")

    def test_gamma_pro_waits_for_breakout_confirmation(self) -> None:
        cfg = Qqq0dteConfig(
            assume_bars_timezone="America/New_York",
            strategy_variant="gamma_pro",
            log_decisions=True,
            max_trades_per_day=1,
            volume_lookback_bars=3,
            volume_spike_multiplier=1.2,
            gamma_pro_require_leader_confirmation=False,
            gamma_pro_breakout_confirm_bars=1,
            gamma_pro_vwap_max_deviation_pct=0.01,
            gamma_pro_overheat_move_pct=0.01,
        )
        bars: list[Bar] = [
            Bar(date=datetime(2025, 6, 2, 15, 30, 0), open=499.0, high=500.0, low=498.5, close=499.5, volume=200_000.0),
            Bar(date=datetime(2025, 6, 3, 9, 45, 0), open=499.4, high=499.6, low=499.2, close=499.5, volume=120_000.0),
            Bar(date=datetime(2025, 6, 3, 9, 50, 0), open=499.5, high=499.7, low=499.3, close=499.6, volume=130_000.0),
            Bar(date=datetime(2025, 6, 3, 10, 5, 0), open=500.05, high=500.5, low=500.0, close=500.45, volume=500_000.0),
            Bar(date=datetime(2025, 6, 3, 10, 6, 0), open=500.45, high=500.85, low=500.4, close=500.75, volume=700_000.0),
        ]

        ctl = StrategyController(cfg)
        ctl.prepare(bars)
        first = ctl.process_bar(3, bars)
        self.assertFalse(first.intents)
        self.assertTrue(
            any(
                log.message == "skip_gamma_pro_breakout_guard" and log.extra.get("reason") == "breakout_not_confirmed"
                for log in first.logs
            )
        )

        second = ctl.process_bar(4, bars)
        self.assertEqual(len(second.intents), 1)
        self.assertEqual(second.entry_snapshot["signal"], "breakout_call")
        self.assertEqual(second.entry_snapshot["side"], "long_call")

    def test_strangle_exit_tp_bid_sl_last_split(self) -> None:
        """止盈用 bid、止损用 last：bid 很高但 last 已深亏时应先触发单腿止损。"""
        cfg = Qqq0dteConfig(
            strategy_variant="morning_strangle",
            strangle_leg_take_profit_pct=0.30,
            strangle_leg_stop_loss_pct=0.40,
            strangle_take_profit_return=9.0,
        )
        now = datetime(2025, 6, 3, 10, 0, 0)
        pos = OpenPosition(
            side="strangle",
            strike=0.0,
            entry_bar_index=1,
            entry_time=now,
            entry_px=2.0,
            contracts=1,
            call_strike=500.0,
            put_strike=498.0,
            call_entry_px=1.0,
            put_entry_px=1.0,
        )
        # bid 侧 call 仍贵（无 leg TP），但 last 侧 call 已腰斩 → 应先 leg SL call
        reason, detail, leg = evaluate_strangle_exit(pos, 2.0, 1.0, 0.45, 1.0, now, cfg, "America/New_York")
        self.assertEqual(reason, "stop_loss")
        self.assertEqual(leg, "call")
        self.assertIn("strangle_call_leg_sl", detail)

    def test_strangle_combo_tp_includes_realized_leg_after_partial_exit(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="morning_strangle",
            strangle_leg_take_profit_pct=0.0,
            strangle_leg_stop_loss_pct=0.0,
            strangle_take_profit_return=0.60,
        )
        now = datetime(2025, 6, 3, 10, 0, 0)
        pos = OpenPosition(
            side="strangle",
            strike=0.0,
            entry_bar_index=1,
            entry_time=now,
            entry_px=1.0,
            contracts=1,
            call_strike=500.0,
            put_strike=498.0,
            call_entry_px=1.0,
            put_entry_px=0.0,
            strangle_put_active=False,
            strangle_original_entry_px=2.0,
            strangle_realized_exit_px=1.3,
        )

        reason, detail, leg = evaluate_strangle_exit(pos, 1.9, 0.0, 1.9, 0.0, now, cfg, "America/New_York")

        self.assertEqual(reason, "take_profit")
        self.assertEqual(leg, "none")
        self.assertIn("strangle_R=0.6000", detail)

    def test_strangle_partial_leg_tp_precedes_combo_tp_then_combo_closes_remainder(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="morning_strangle",
            strangle_leg_take_profit_pct=1.0,
            strangle_leg_stop_loss_pct=0.0,
            strangle_take_profit_return=0.60,
        )
        now = datetime(2025, 6, 3, 10, 0, 0)
        pos = OpenPosition(
            side="strangle",
            strike=0.0,
            entry_bar_index=1,
            entry_time=now,
            entry_px=2.0,
            contracts=1,
            call_strike=500.0,
            put_strike=498.0,
            call_entry_px=1.0,
            put_entry_px=1.0,
            strangle_original_entry_px=2.0,
        )

        reason, detail, leg = evaluate_strangle_exit(pos, 1.0, 2.1, 1.0, 2.1, now, cfg, "America/New_York")
        self.assertEqual(reason, "take_profit")
        self.assertEqual(leg, "put")
        self.assertIn("strangle_put_leg_tp", detail)

        pos.strangle_realized_exit_px = 2.1
        pos.strangle_put_active = False
        pos.put_entry_px = 0.0
        pos.entry_px = 1.0
        reason2, detail2, leg2 = evaluate_strangle_exit(pos, 1.1, 0.0, 1.1, 0.0, now, cfg, "America/New_York")
        self.assertEqual(reason2, "take_profit")
        self.assertEqual(leg2, "none")
        self.assertIn("strangle_R=0.6000", detail2)

    def test_strangle_leg_tp_uses_long_short_otm_thresholds(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="morning_strangle",
            strangle_leg_take_profit_pct=0.0,
            strangle_long_leg_take_profit_pct=1.50,
            strangle_short_leg_take_profit_pct=0.50,
            strangle_leg_stop_loss_pct=0.0,
            strangle_take_profit_return=9.0,
        )
        now = datetime(2025, 6, 3, 10, 0, 0)
        pos = OpenPosition(
            side="strangle",
            strike=0.0,
            entry_bar_index=1,
            entry_time=now,
            entry_px=2.0,
            contracts=1,
            call_strike=502.0,
            put_strike=499.0,
            call_entry_px=1.0,
            put_entry_px=1.0,
            strangle_original_entry_px=2.0,
            call_strikes_otm=2,
            put_strikes_otm=1,
        )

        reason, detail, leg = evaluate_strangle_exit(pos, 2.6, 1.4, 2.6, 1.4, now, cfg, "America/New_York")
        self.assertEqual(reason, "take_profit")
        self.assertEqual(leg, "call")
        self.assertIn("strangle_call_leg_tp=1.6000>=1.5", detail)

        reason2, detail2, leg2 = evaluate_strangle_exit(pos, 1.4, 1.6, 1.4, 1.6, now, cfg, "America/New_York")
        self.assertEqual(reason2, "take_profit")
        self.assertEqual(leg2, "put")
        self.assertIn("strangle_put_leg_tp=0.6000>=0.5", detail2)

    def test_strangle_leg_tp_equal_otm_uses_short_threshold_for_both_legs(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="morning_strangle",
            strangle_long_leg_take_profit_pct=1.50,
            strangle_short_leg_take_profit_pct=0.50,
            strangle_take_profit_return=9.0,
        )
        now = datetime(2025, 6, 3, 10, 0, 0)
        pos = OpenPosition(
            side="strangle",
            strike=0.0,
            entry_bar_index=1,
            entry_time=now,
            entry_px=2.0,
            contracts=1,
            call_strike=501.0,
            put_strike=499.0,
            call_entry_px=1.0,
            put_entry_px=1.0,
            strangle_original_entry_px=2.0,
            call_strikes_otm=1,
            put_strikes_otm=1,
        )

        reason, detail, leg = evaluate_strangle_exit(pos, 1.6, 1.0, 1.6, 1.0, now, cfg, "America/New_York")
        self.assertEqual(reason, "take_profit")
        self.assertEqual(leg, "call")
        self.assertIn("strangle_call_leg_tp=0.6000>=0.5", detail)

    def test_strangle_leg_tp_legacy_field_remains_compatible(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="morning_strangle",
            strangle_leg_take_profit_pct=0.80,
            strangle_long_leg_take_profit_pct=0.0,
            strangle_short_leg_take_profit_pct=0.0,
            strangle_take_profit_return=9.0,
        )
        now = datetime(2025, 6, 3, 10, 0, 0)
        pos = OpenPosition(
            side="strangle",
            strike=0.0,
            entry_bar_index=1,
            entry_time=now,
            entry_px=2.0,
            contracts=1,
            call_strike=502.0,
            put_strike=499.0,
            call_entry_px=1.0,
            put_entry_px=1.0,
            strangle_original_entry_px=2.0,
            call_strikes_otm=2,
            put_strikes_otm=1,
        )

        reason, detail, leg = evaluate_strangle_exit(pos, 1.9, 1.0, 1.9, 1.0, now, cfg, "America/New_York")
        self.assertEqual(reason, "take_profit")
        self.assertEqual(leg, "call")
        self.assertIn("strangle_call_leg_tp=0.9000>=0.8", detail)

    def test_double_strangle_uses_per_leg_take_profit_thresholds(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="morning_double_strangle",
            double_strangle_call_long_leg_take_profit_pct=1.5,
            double_strangle_call_short_leg_take_profit_pct=0.3,
            double_strangle_put_long_leg_take_profit_pct=1.4,
            double_strangle_put_short_leg_take_profit_pct=0.25,
            double_strangle_single_leg_stop_loss_pct=0.0,
            double_strangle_combo_take_profit_pct=9.0,
            double_strangle_combo_stop_loss_pct=0.0,
            strangle_force_close_hhmm_et="15:00",
        )
        now = datetime(2025, 6, 3, 10, 0, 0)
        pos = OpenPosition(
            side="double_strangle",
            strike=0.0,
            entry_bar_index=1,
            entry_time=now,
            entry_px=4.0,
            strangle_original_entry_px=4.0,
            contracts=1,
            double_strangle_legs={
                "call_long": {"entry_px": 1.0, "active": True},
                "call_short": {"entry_px": 1.0, "active": True},
                "put_long": {"entry_px": 1.0, "active": True},
                "put_short": {"entry_px": 1.0, "active": True},
            },
        )

        reason, detail, leg = evaluate_double_strangle_exit(
            pos,
            {"call_long": 2.0, "call_short": 1.35, "put_long": 1.0, "put_short": 1.0},
            {"call_long": 1.0, "call_short": 1.0, "put_long": 1.0, "put_short": 1.0},
            now,
            cfg,
            "America/New_York",
        )

        self.assertEqual(reason, "take_profit")
        self.assertEqual(leg, "call_short")
        self.assertIn("double_strangle_call_short_tp=0.3500>=0.3", detail)

    def test_double_strangle_combo_tp_includes_realized_partial_exit(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="morning_double_strangle",
            double_strangle_call_long_leg_take_profit_pct=0.0,
            double_strangle_call_short_leg_take_profit_pct=0.0,
            double_strangle_put_long_leg_take_profit_pct=0.0,
            double_strangle_put_short_leg_take_profit_pct=0.0,
            double_strangle_single_leg_stop_loss_pct=0.0,
            double_strangle_combo_take_profit_pct=0.5,
            double_strangle_combo_stop_loss_pct=0.0,
            strangle_force_close_hhmm_et="15:00",
        )
        now = datetime(2025, 6, 3, 10, 0, 0)
        pos = OpenPosition(
            side="double_strangle",
            strike=0.0,
            entry_bar_index=1,
            entry_time=now,
            entry_px=3.0,
            strangle_original_entry_px=4.0,
            strangle_realized_exit_px=1.5,
            contracts=1,
            double_strangle_legs={
                "call_long": {"entry_px": 1.0, "active": False, "realized_exit_px": 1.5},
                "call_short": {"entry_px": 1.0, "active": True},
                "put_long": {"entry_px": 1.0, "active": True},
                "put_short": {"entry_px": 1.0, "active": True},
            },
        )

        reason, detail, leg = evaluate_double_strangle_exit(
            pos,
            {"call_short": 1.5, "put_long": 1.5, "put_short": 1.5},
            {"call_short": 1.0, "put_long": 1.0, "put_short": 1.0},
            now,
            cfg,
            "America/New_York",
        )

        self.assertEqual(reason, "take_profit")
        self.assertEqual(leg, "none")
        self.assertIn("double_strangle_R=0.5000", detail)

    def test_morning_directional_stop_loss(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="morning_directional",
            directional_stop_loss_pct=0.35,
            directional_take_profit_return=9.0,
        )
        now = datetime(2025, 6, 3, 10, 0, 0)
        pos = OpenPosition(
            side="long_call",
            strike=500.0,
            entry_bar_index=1,
            entry_time=now,
            entry_px=1.0,
            contracts=1,
        )
        # bid 仍高，但 last 已深亏 → 应止损
        r, d = evaluate_morning_directional_exit(pos, 1.2, now, cfg, "America/New_York", mark_sl=0.6)
        self.assertEqual(r, "stop_loss")
        self.assertIn("directional_sl", d)

    def test_evaluate_exit_tp_sl_split(self) -> None:
        cfg = Qqq0dteConfig(take_profit_pct=0.50, stop_loss_pct=0.30)
        now = datetime(2025, 6, 3, 10, 0, 0)
        pos = OpenPosition(
            side="long_call",
            strike=500.0,
            entry_bar_index=1,
            entry_time=now,
            entry_px=1.0,
            contracts=1,
        )
        # 止盈用 bid：1.2 未达 50% TP；止损用 last：0.65 为 -35% 触发 SL（先于 TP 分支仍先判 TP，故 bid 不能已达标）
        r_tp, _ = evaluate_exit(pos, 1.2, now, cfg, "America/New_York", mark_sl=0.65)
        self.assertEqual(r_tp, "stop_loss")

    def test_reaction_zone_force_close_exit(self) -> None:
        cfg = Qqq0dteConfig(
            strategy_variant="reaction_zone",
            take_profit_pct=9.0,
            stop_loss_pct=9.0,
            max_hold_minutes=999,
            reaction_zone_force_close_hhmm_et="15:45",
        )
        pos = OpenPosition(
            side="long_call",
            strike=500.0,
            entry_bar_index=1,
            entry_time=datetime(2025, 6, 3, 10, 0, 0),
            entry_px=1.0,
            contracts=1,
        )

        reason, detail = evaluate_exit(pos, 1.1, datetime(2025, 6, 3, 15, 46, 0), cfg, "America/New_York")

        self.assertEqual(reason, "time_exit")
        self.assertIn("reaction_zone_force_close_et=15:45", detail)


if __name__ == "__main__":
    unittest.main()
