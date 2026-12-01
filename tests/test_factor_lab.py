from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.factor_lab import (  # noqa: E402
    FactorLabError,
    FactorLabStore,
    attach_factor_proposal_feasibility,
    default_factor_proposals,
    normalize_factor_lab_proposals,
    normalize_factor_proposal,
    prepare_factor_feasibility_report,
    run_factor_lab,
    run_factor_lab_with_fetcher,
)
from mcp_server.backtest_engine import Bar  # noqa: E402

RESEARCH_NOW = datetime(2024, 8, 28, 22, tzinfo=timezone.utc)


def _synthetic_bars(symbol_index: int, rows: int = 240) -> list[Bar]:
    start = datetime(2024, 1, 2)
    bars: list[Bar] = []
    drift = 0.0003 + symbol_index * 0.00025
    for index in range(rows):
        date = start + timedelta(days=index)
        seasonal = math.sin(index / 9.0 + symbol_index) * 0.001
        close = 100.0 * math.exp((drift * index) + seasonal)
        open_price = close * (1.0 - drift * 0.25)
        bars.append(
            Bar(
                date=date,
                open=open_price,
                high=max(open_price, close) * 1.002,
                low=min(open_price, close) * 0.998,
                close=close,
                volume=1_000_000.0 + symbol_index * 50_000.0 + index * 100.0,
            )
        )
    return bars


def _bars_by_symbol() -> dict[str, list[Bar]]:
    return {f"S{index}.US": _synthetic_bars(index) for index in range(6)}


def _request(cost_bps: float = 8.0) -> dict:
    return {
        "market": "us",
        "symbols": list(_bars_by_symbol()),
        "include_default_factors": False,
        "proposals": [
            {
                "id": "llm_momentum_20",
                "family": "momentum",
                "source": "llm",
                "model": "test-model",
                "run_id": "test-run",
                "params": {"window": 20},
                "direction": 1,
                "hypothesis": "Persistent relative drift should retain its cross-sectional rank.",
            }
        ],
        "horizon_days": 5,
        "rebalance_days": 5,
        "top_k": 2,
        "max_factors": 2,
        "min_ic_periods": 5,
        "min_mean_ic": 0.0,
        "initial_capital": 100000.0,
        "cost_bps": cost_bps,
    }


class TestFactorLab(unittest.TestCase):
    def test_template_grid_is_bounded_and_unique(self):
        proposals = default_factor_proposals()
        self.assertEqual(46, len(proposals))
        self.assertEqual(len(proposals), len({row["id"] for row in proposals}))

    def test_rejects_unbounded_factor_family(self):
        with self.assertRaisesRegex(FactorLabError, "unsupported_factor_family"):
            normalize_factor_proposal({"id": "unsafe", "family": "python_eval", "params": {}})

        with self.assertRaisesRegex(FactorLabError, "invalid_factor_direction"):
            normalize_factor_proposal({"id": "zero", "family": "momentum", "direction": 0, "params": {}})

    def test_cross_sectional_backtest_and_shadow_plan(self):
        request = _request()
        first = run_factor_lab(bars_by_symbol=_bars_by_symbol(), request=request, now=RESEARCH_NOW)
        second = run_factor_lab(bars_by_symbol=_bars_by_symbol(), request=request, now=RESEARCH_NOW)

        self.assertTrue(first["ok"])
        self.assertEqual("signal_close_to_next_open_forward_return", first["label_policy"])
        self.assertEqual(["llm_momentum_20"], [row["id"] for row in first["selected_factors"]])
        self.assertEqual(1, first["source_comparison"]["llm"]["selected"])
        self.assertTrue(first["portfolio_backtest"]["ok"])
        self.assertGreater(first["portfolio_backtest"]["metrics"]["rebalance_count"], 0)
        self.assertEqual("shadow_only", first["shadow_plan"]["status"])
        self.assertFalse(first["shadow_plan"]["execution_allowed"])
        self.assertTrue(first["shadow_plan"]["signals"])
        self.assertEqual(
            [row["signal_id"] for row in first["shadow_plan"]["signals"]],
            [row["signal_id"] for row in second["shadow_plan"]["signals"]],
        )
        for rebalance in first["portfolio_backtest"]["rebalances"]:
            self.assertLess(rebalance["signal_date"], rebalance["execution_date"])

    def test_default_template_grid_runs_as_one_comparable_experiment(self):
        request = _request()
        request.update({"include_default_factors": True, "proposals": [], "max_factors": 4})
        result = run_factor_lab(bars_by_symbol=_bars_by_symbol(), request=request, now=RESEARCH_NOW)

        self.assertEqual(46, len(result["factor_evaluations"]))
        self.assertEqual(46, result["source_comparison"]["template"]["candidates"])
        self.assertLessEqual(len(result["selected_factors"]), 4)
        self.assertTrue(result["portfolio_backtest"]["ok"])

    def test_data_preflight_reports_fields_bounds_and_context_gaps(self):
        request = _request()
        request["llm_context"] = "希望结合财报净利润、新闻情绪和分时盘口进行筛选"
        report = prepare_factor_feasibility_report(
            bars_by_symbol=_bars_by_symbol(), request=request, now=RESEARCH_NOW
        )

        self.assertEqual("factor_feasibility_v1", report["version"])
        self.assertTrue(report["fields"]["open"]["available"])
        self.assertTrue(report["fields"]["close"]["available"])
        self.assertTrue(report["fields"]["volume"]["available"])
        self.assertTrue(report["fields"]["high"]["available"])
        self.assertTrue(report["fields"]["low"]["available"])
        self.assertLess(report["families"]["momentum"]["parameter_bounds"]["window"]["max"], 504)
        self.assertGreater(report["summary"]["available_parameter_combinations"], 0)
        self.assertLessEqual(
            report["summary"]["available_parameter_combinations"],
            report["summary"]["theoretical_parameter_combinations"],
        )
        categories = {row["category"] for row in report["unsupported_research_requirements"]}
        self.assertTrue({"fundamental_financial_data", "news_or_sentiment", "intraday_or_order_book"}.issubset(categories))

        proposals = normalize_factor_lab_proposals(request)
        _, with_candidates = attach_factor_proposal_feasibility(proposals, report)
        candidate = with_candidates["candidate_rows"][0]
        self.assertEqual("computable", candidate["status"])
        self.assertEqual(21, candidate["required_history"])
        self.assertEqual(1.0, candidate["coverage"])

    def test_candidate_above_preflight_limit_is_reported_and_not_evaluated(self):
        request = _request()
        request["proposals"][0]["params"] = {"window": 504}
        result = run_factor_lab(bars_by_symbol=_bars_by_symbol(), request=request, now=RESEARCH_NOW)

        evaluation = result["factor_evaluations"][0]
        self.assertEqual("blocked", evaluation["feasibility"]["status"])
        self.assertFalse(evaluation["eligible"])
        self.assertIn("parameter_exceeds_feasible_upper_bound", evaluation["rejection_reason"])
        self.assertEqual(1, result["feasibility"]["candidate_summary"]["blocked"])
        self.assertEqual(0, result["source_comparison"]["llm"]["evaluated"])
        self.assertEqual(1, result["source_comparison"]["llm"]["blocked"])

    def test_preflight_accounts_for_horizon_labels_in_validation_split(self):
        request = _request()
        request.update({"horizon_days": 20, "min_ic_periods": 10})
        short_history = {f"S{index}.US": _synthetic_bars(index, rows=100) for index in range(6)}
        report = prepare_factor_feasibility_report(
            bars_by_symbol=short_history,
            request=request,
            now=RESEARCH_NOW,
        )

        self.assertLess(report["label_capacity"]["segments"]["validation"], request["min_ic_periods"])
        self.assertEqual("blocked", report["families"]["momentum"]["status"])
        self.assertEqual(
            "insufficient_validation_label_samples_for_minimum_ic_periods",
            report["families"]["momentum"]["reason"],
        )
        proposals = normalize_factor_lab_proposals(request)
        _, with_candidates = attach_factor_proposal_feasibility(proposals, report)
        self.assertEqual("blocked", with_candidates["candidate_rows"][0]["status"])

    def test_unsupported_research_requirement_needs_explicit_proxy_confirmation(self):
        request = _request()
        request["llm_context"] = "请结合财报净利润和新闻舆情"
        report = prepare_factor_feasibility_report(
            bars_by_symbol=_bars_by_symbol(), request=request, now=RESEARCH_NOW
        )
        self.assertEqual("blocked", report["research_requirement_status"])
        self.assertEqual("blocked", report["status"])

        request["allow_price_volume_proxy"] = True
        proxy_report = prepare_factor_feasibility_report(
            bars_by_symbol=_bars_by_symbol(), request=request, now=RESEARCH_NOW
        )
        self.assertEqual("degraded", proxy_report["research_requirement_status"])
        self.assertNotEqual("blocked", proxy_report["formula_status"])

    def test_quarterly_profit_margin_and_market_cap_are_strictly_blocked(self):
        request = _request()
        # Regression for the exact natural-language requirement that was
        # previously missed and let daily price-volume candidates through.
        request["llm_context"] = "公司季度利润率、市值"
        report = prepare_factor_feasibility_report(
            bars_by_symbol=_bars_by_symbol(), request=request, now=RESEARCH_NOW
        )

        self.assertEqual("blocked", report["research_requirement_status"])
        self.assertEqual("blocked", report["status"])
        fundamental = next(
            row for row in report["unsupported_research_requirements"]
            if row["category"] == "fundamental_financial_data"
        )
        self.assertIn("季度利润率", fundamental["matched_terms"])
        self.assertIn("市值", fundamental["matched_terms"])

        request["allow_price_volume_proxy"] = True
        proxy_report = prepare_factor_feasibility_report(
            bars_by_symbol=_bars_by_symbol(), request=request, now=RESEARCH_NOW
        )
        self.assertEqual("degraded", proxy_report["research_requirement_status"])
        self.assertEqual("price_volume_proxy_explicitly_allowed", proxy_report["research_requirement_reason"])

    def test_transaction_cost_reduces_equity(self):
        no_cost = run_factor_lab(bars_by_symbol=_bars_by_symbol(), request=_request(cost_bps=0.0), now=RESEARCH_NOW)
        with_cost = run_factor_lab(bars_by_symbol=_bars_by_symbol(), request=_request(cost_bps=50.0), now=RESEARCH_NOW)

        self.assertGreater(
            no_cost["portfolio_backtest"]["metrics"]["final_equity"],
            with_cost["portfolio_backtest"]["metrics"]["final_equity"],
        )
        self.assertGreater(with_cost["portfolio_backtest"]["metrics"]["estimated_cost"], 0.0)

    def test_fetcher_persists_snapshot_registry_and_ledger(self):
        bars = _bars_by_symbol()
        request = _request()
        with tempfile.TemporaryDirectory() as temp_dir:
            store = FactorLabStore(temp_dir)
            result = run_factor_lab_with_fetcher(
                fetch_bars=lambda symbol, _days, _kline: bars[symbol],
                request=request,
                store=store,
                now=RESEARCH_NOW,
            )

            latest = store.latest("us")
            self.assertEqual(result["snapshot_id"], latest["snapshot_id"])
            self.assertEqual(
                "validated",
                store.registry()["markets"]["us"]["factors"]["llm_momentum_20"]["status"],
            )
            self.assertEqual("completed", store.experiments()[0]["status"])
            snapshot_path = os.path.join(temp_dir, "snapshots", "us", f"{result['snapshot_id']}.json")
            with open(snapshot_path, "r", encoding="utf-8") as handle:
                saved = json.load(handle)
            self.assertFalse(saved["approval"]["execution_allowed"])

    def test_data_blocked_candidate_is_not_registered_as_a_normal_candidate(self):
        bars = _bars_by_symbol()
        request = _request()
        request["proposals"][0]["params"] = {"window": 504}
        with tempfile.TemporaryDirectory() as temp_dir:
            store = FactorLabStore(temp_dir)
            run_factor_lab_with_fetcher(
                fetch_bars=lambda symbol, _days, _kline: bars[symbol],
                request=request,
                store=store,
                now=RESEARCH_NOW,
            )
            factor = store.registry()["markets"]["us"]["factors"]["llm_momentum_20"]
            self.assertEqual("blocked", factor["status"])
            self.assertIn("parameter_exceeds_feasible_upper_bound", factor["blocked_reason"])

    def test_invalid_run_is_recorded_in_experiment_ledger(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = FactorLabStore(temp_dir)
            with self.assertRaisesRegex(FactorLabError, "at_least_three_symbols_required"):
                run_factor_lab_with_fetcher(
                    fetch_bars=lambda _symbol, _days, _kline: [],
                    request={"market": "us", "symbols": ["ONLY.US"]},
                    store=store,
                )

            self.assertEqual("failed", store.experiments()[0]["status"])


if __name__ == "__main__":
    unittest.main()
