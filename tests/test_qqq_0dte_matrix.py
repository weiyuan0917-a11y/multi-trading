import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP_DIR = os.path.join(ROOT, "mcp_server")
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)

from mcp_server.strategy_qqq_0dte.matrix_runner import apply_grid_to_strategy_dict


class TestQqq0dteMatrixGrid(unittest.TestCase):
    def test_reaction_zone_width_pct_maps_half_width(self) -> None:
        cfg: dict = {}
        apply_grid_to_strategy_dict(cfg, "reaction_zone_width_pct", 0.1)
        self.assertAlmostEqual(cfg["reaction_zone_half_width_pct"], 0.001)

    def test_strategy_variant_string(self) -> None:
        cfg: dict = {}
        apply_grid_to_strategy_dict(cfg, "strategy_variant", "morning_strangle")
        self.assertEqual(cfg["strategy_variant"], "morning_strangle")

    def test_strikes_otm_int(self) -> None:
        cfg: dict = {}
        apply_grid_to_strategy_dict(cfg, "call_strikes_otm", 1.0)
        self.assertEqual(cfg["call_strikes_otm"], 1)

    def test_ui_percent_fields(self) -> None:
        cfg: dict = {}
        apply_grid_to_strategy_dict(cfg, "strangle_range_pct_ui", 0.3)
        self.assertAlmostEqual(cfg["strangle_range_pct"], 0.003)
        apply_grid_to_strategy_dict(cfg, "directional_down_pct_ui", 1.0)
        self.assertAlmostEqual(cfg["directional_down_pct"], 0.01)
        apply_grid_to_strategy_dict(cfg, "directional_up_pct_ui", 1.2)
        self.assertAlmostEqual(cfg["directional_up_pct"], 0.012)
        apply_grid_to_strategy_dict(cfg, "strangle_take_profit_return_ui", 100)
        self.assertAlmostEqual(cfg["strangle_take_profit_return"], 1.0)
        apply_grid_to_strategy_dict(cfg, "directional_take_profit_return_ui", 80)
        self.assertAlmostEqual(cfg["directional_take_profit_return"], 0.8)
        apply_grid_to_strategy_dict(cfg, "directional_stop_loss_pct_ui", 35)
        self.assertAlmostEqual(cfg["directional_stop_loss_pct"], 0.35)
        apply_grid_to_strategy_dict(cfg, "double_strangle_combo_take_profit_pct_ui", 60)
        self.assertAlmostEqual(cfg["double_strangle_combo_take_profit_pct"], 0.60)
        apply_grid_to_strategy_dict(cfg, "double_strangle_combo_stop_loss_pct_ui", 30)
        self.assertAlmostEqual(cfg["double_strangle_combo_stop_loss_pct"], 0.30)
        apply_grid_to_strategy_dict(cfg, "double_strangle_single_leg_stop_loss_pct_ui", 35)
        self.assertAlmostEqual(cfg["double_strangle_single_leg_stop_loss_pct"], 0.35)
        apply_grid_to_strategy_dict(cfg, "double_strangle_call_long_leg_take_profit_pct_ui", 100)
        self.assertAlmostEqual(cfg["double_strangle_call_long_leg_take_profit_pct"], 1.0)
        apply_grid_to_strategy_dict(cfg, "double_strangle_call_short_leg_take_profit_pct_ui", 35)
        self.assertAlmostEqual(cfg["double_strangle_call_short_leg_take_profit_pct"], 0.35)

    def test_orb_retest_ui_percent_fields_and_integer_axes(self) -> None:
        cfg: dict = {}
        apply_grid_to_strategy_dict(cfg, "orb_retest_retest_tolerance_pct_ui", 0.08)
        apply_grid_to_strategy_dict(cfg, "orb_retest_vwap_tolerance_pct_ui", 0.03)
        apply_grid_to_strategy_dict(cfg, "orb_retest_max_chase_pct_ui", 0.15)
        apply_grid_to_strategy_dict(cfg, "orb_retest_hard_stop_loss_pct_ui", 35)
        apply_grid_to_strategy_dict(cfg, "orb_retest_take_profit_return_ui", 60)
        apply_grid_to_strategy_dict(cfg, "orb_retest_opening_range_minutes", 8.0)
        apply_grid_to_strategy_dict(cfg, "orb_retest_breakout_confirm_bars", 2.0)
        apply_grid_to_strategy_dict(cfg, "orb_retest_max_hold_minutes", 20.0)

        self.assertAlmostEqual(cfg["orb_retest_retest_tolerance_pct"], 0.0008)
        self.assertAlmostEqual(cfg["orb_retest_vwap_tolerance_pct"], 0.0003)
        self.assertAlmostEqual(cfg["orb_retest_max_chase_pct"], 0.0015)
        self.assertAlmostEqual(cfg["orb_retest_hard_stop_loss_pct"], 0.35)
        self.assertAlmostEqual(cfg["orb_retest_take_profit_return"], 0.60)
        self.assertEqual(cfg["orb_retest_opening_range_minutes"], 8)
        self.assertEqual(cfg["orb_retest_breakout_confirm_bars"], 2)
        self.assertEqual(cfg["orb_retest_max_hold_minutes"], 20)

    def test_gamma_pro_and_shared_pro_ui_percent_fields(self) -> None:
        cfg: dict = {}
        apply_grid_to_strategy_dict(cfg, "gamma_pro_hard_stop_loss_pct_ui", 30)
        apply_grid_to_strategy_dict(cfg, "gamma_pro_take_profit_return_ui", 60)
        apply_grid_to_strategy_dict(cfg, "gamma_pro_vwap_max_deviation_pct_ui", 0.6)
        apply_grid_to_strategy_dict(cfg, "gamma_pro_overheat_move_pct_ui", 0.3)
        apply_grid_to_strategy_dict(cfg, "gamma_pro_vwap_pullback_pct_ui", 0.15)
        apply_grid_to_strategy_dict(cfg, "pro_market_regime_min_range_pct_ui", 0.1)
        apply_grid_to_strategy_dict(cfg, "pro_strategy_invalidation_vwap_tolerance_pct_ui", 0.05)
        apply_grid_to_strategy_dict(cfg, "pro_trailing_activation_return_ui", 20)
        apply_grid_to_strategy_dict(cfg, "pro_trailing_drawdown_ratio_ui", 30)

        self.assertAlmostEqual(cfg["gamma_pro_hard_stop_loss_pct"], 0.30)
        self.assertAlmostEqual(cfg["gamma_pro_take_profit_return"], 0.60)
        self.assertAlmostEqual(cfg["gamma_pro_vwap_max_deviation_pct"], 0.006)
        self.assertAlmostEqual(cfg["gamma_pro_overheat_move_pct"], 0.003)
        self.assertAlmostEqual(cfg["gamma_pro_vwap_pullback_pct"], 0.0015)
        self.assertAlmostEqual(cfg["pro_market_regime_min_range_pct"], 0.001)
        self.assertAlmostEqual(cfg["pro_strategy_invalidation_vwap_tolerance_pct"], 0.0005)
        self.assertAlmostEqual(cfg["pro_trailing_activation_return"], 0.20)
        self.assertAlmostEqual(cfg["pro_trailing_drawdown_ratio"], 0.30)

    def test_reaction_zone_pro_and_strangle_pro_ui_percent_fields(self) -> None:
        cfg: dict = {}
        apply_grid_to_strategy_dict(cfg, "reaction_zone_pro_max_chase_pct_ui", 0.15)
        apply_grid_to_strategy_dict(cfg, "reaction_zone_pro_max_vwap_deviation_pct_ui", 0.4)
        apply_grid_to_strategy_dict(cfg, "reaction_zone_pro_overheat_move_pct_ui", 0.3)
        apply_grid_to_strategy_dict(cfg, "reaction_zone_pro_pullback_tolerance_pct_ui", 0.08)
        apply_grid_to_strategy_dict(cfg, "reaction_zone_pro_vwap_direction_tolerance_pct_ui", 0.05)
        apply_grid_to_strategy_dict(cfg, "reaction_zone_pro_dynamic_bias_break_pct_ui", 0.1)
        apply_grid_to_strategy_dict(cfg, "strangle_pro_false_break_reclaim_pct_ui", 0.02)
        apply_grid_to_strategy_dict(cfg, "strangle_pro_overheat_move_pct_ui", 0.3)

        self.assertAlmostEqual(cfg["reaction_zone_pro_max_chase_pct"], 0.0015)
        self.assertAlmostEqual(cfg["reaction_zone_pro_max_vwap_deviation_pct"], 0.004)
        self.assertAlmostEqual(cfg["reaction_zone_pro_overheat_move_pct"], 0.003)
        self.assertAlmostEqual(cfg["reaction_zone_pro_pullback_tolerance_pct"], 0.0008)
        self.assertAlmostEqual(cfg["reaction_zone_pro_vwap_direction_tolerance_pct"], 0.0005)
        self.assertAlmostEqual(cfg["reaction_zone_pro_dynamic_bias_break_pct"], 0.001)
        self.assertAlmostEqual(cfg["strangle_pro_false_break_reclaim_pct"], 0.0002)
        self.assertAlmostEqual(cfg["strangle_pro_overheat_move_pct"], 0.003)

    def test_double_strangle_strikes_otm_int(self) -> None:
        cfg: dict = {}
        apply_grid_to_strategy_dict(cfg, "double_strangle_call_long_strikes_otm", 3.0)
        apply_grid_to_strategy_dict(cfg, "double_strangle_call_short_strikes_otm", 1.0)
        apply_grid_to_strategy_dict(cfg, "double_strangle_put_long_strikes_otm", 3.0)
        apply_grid_to_strategy_dict(cfg, "double_strangle_put_short_strikes_otm", 1.0)

        self.assertEqual(cfg["double_strangle_call_long_strikes_otm"], 3)
        self.assertEqual(cfg["double_strangle_call_short_strikes_otm"], 1)
        self.assertEqual(cfg["double_strangle_put_long_strikes_otm"], 3)
        self.assertEqual(cfg["double_strangle_put_short_strikes_otm"], 1)


if __name__ == "__main__":
    unittest.main()
