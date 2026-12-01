from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

import numpy as np
import pandas as pd


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.factor_lab import (  # noqa: E402
    FactorLabError,
    factor_catalog,
    normalize_factor_proposal,
    prepare_factor_lab_fundamental_context,
    prepare_factor_feasibility_report,
    run_factor_lab,
)
from api.factor_lab_fundamentals import (  # noqa: E402
    build_pit_fundamental_panels,
    normalize_pit_observation,
)
from api.schemas_auto_trader import FactorLabRunBody  # noqa: E402

from test_factor_lab import RESEARCH_NOW, _bars_by_symbol, _request  # noqa: E402


def _pit_snapshot() -> dict:
    observations = []
    for index, symbol in enumerate(_bars_by_symbol()):
        observations.append(
            {
                "symbol": symbol,
                "period_end": "2023-12-31",
                "filed_at": "2024-01-02",
                "source": "synthetic_fixture",
                "values": {
                    "net_margin_ttm": 0.08 + index * 0.01,
                    "gross_margin_ttm": 0.35 + index * 0.01,
                    "market_cap": 1_000_000_000 + index * 100_000_000,
                    "float_market_cap": 800_000_000 + index * 80_000_000,
                },
            }
        )
    return {
        "snapshot_id": "pit-synthetic-v1",
        "market": "us",
        "version": "factor_lab_pit_v1",
        "observations": observations,
    }


class TestFactorLabPit(unittest.TestCase):
    def test_factor_catalog_exposes_pit_metric_contract(self):
        catalog = factor_catalog()
        self.assertEqual(
            ["float_market_cap", "gross_margin_ttm", "market_cap", "net_margin_ttm"],
            catalog["feasibility_contract"]["fundamental_fields"],
        )
        self.assertEqual(
            catalog["families"]["fundamental_metric"]["params"]["metric"],
            catalog["feasibility_contract"]["family_requirements"]["fundamental_metric"]["parameter_bounds"]["metric"]["allowed"],
        )

    def test_provider_aliases_are_normalized_into_pit_fields(self):
        observation, reason = normalize_pit_observation(
            {
                "symbol": "AAA",
                "period_end": "2023-12-31",
                "filing_date": "2024-02-01",
                "values": {
                    "totalRevenue": 1000,
                    "netIncomeLoss": 100,
                    "grossProfit": 400,
                    "sharesOutstanding": 50,
                    "floatShares": 30,
                    "marketCap": 5000,
                    "floatMarketCap": 3000,
                    "peRatio": 20,
                },
            },
            market="us",
        )
        self.assertIsNone(reason)
        self.assertEqual(1000.0, observation["values"]["revenue_ttm"])
        self.assertEqual(0.4, observation["values"]["gross_margin_ttm"])
        self.assertEqual(30.0, observation["values"]["float_shares_outstanding"])
        self.assertEqual(3000.0, observation["values"]["float_market_cap"])

    def test_available_from_alias_is_required_for_future_safe_visibility(self):
        observation, reason = normalize_pit_observation(
            {
                "symbol": "AAA",
                "as_of": "2024-03-31",
                "available_from": "2024-05-01",
                "values": {"market_cap": 5000},
            },
            market="us",
        )
        self.assertIsNone(reason)
        self.assertEqual("2024-05-01", observation["filing_date"])
        self.assertEqual("2024-05-01", observation["available_from"])

    def test_public_float_and_sic_are_retained_as_sec_snapshot_evidence(self):
        observation, reason = normalize_pit_observation(
            {
                "symbol": "AAA",
                "period_end": "2024-03-31",
                "filed_at": "2024-05-01",
                "values": {"public_float_value": 250_000_000},
                "sic": "3570",
                "sic_description": "Computer and Office Equipment",
            },
            market="us",
        )
        self.assertIsNone(reason)
        self.assertEqual(250_000_000.0, observation["values"]["public_float_value"])
        self.assertEqual("3570", observation["metadata"]["sic"])

    def test_filing_date_is_not_visible_until_next_session(self):
        sessions = pd.DatetimeIndex(pd.to_datetime(["2024-01-04", "2024-01-05", "2024-01-08"]))
        result = build_pit_fundamental_panels(
            snapshot={
                "snapshot_id": "filing-delay",
                "market": "us",
                "observations": [
                    {
                        "symbol": "AAA.US",
                        "period_end": "2023-12-31",
                        "filed_at": "2024-01-05",
                        "values": {"market_cap": 123.0},
                    }
                ],
            },
            market="us",
            symbols=["AAA.US", "BBB.US", "CCC.US"],
            sessions=sessions,
        )
        panel = result["panels"]["market_cap"]
        self.assertTrue(np.isnan(panel.loc[pd.Timestamp("2024-01-05"), "AAA.US"]))
        self.assertEqual(123.0, panel.loc[pd.Timestamp("2024-01-08"), "AAA.US"])

    def test_market_cap_uses_pit_shares_and_same_day_close(self):
        sessions = pd.DatetimeIndex(pd.to_datetime(["2024-01-04", "2024-01-05", "2024-01-08"]))
        closes = pd.DataFrame(
            {"AAA.US": [10.0, 11.0, 12.0]},
            index=sessions,
        )
        result = build_pit_fundamental_panels(
            snapshot={
                "snapshot_id": "shares-derived-cap",
                "market": "us",
                "observations": [
                    {
                        "symbol": "AAA.US",
                        "period_end": "2023-12-31",
                        "filed_at": "2024-01-05",
                        "values": {"shares_outstanding": 100.0},
                    }
                ],
            },
            market="us",
            symbols=["AAA.US"],
            sessions=sessions,
            close_prices=closes,
        )
        panel = result["panels"]["market_cap"]
        self.assertTrue(np.isnan(panel.loc[pd.Timestamp("2024-01-05"), "AAA.US"]))
        self.assertEqual(1200.0, panel.loc[pd.Timestamp("2024-01-08"), "AAA.US"])

    def test_growth_uses_only_prior_version_available_at_current_filing(self):
        sessions = pd.DatetimeIndex(pd.date_range("2024-01-02", "2024-03-08", freq="B"))
        result = build_pit_fundamental_panels(
            snapshot={
                "snapshot_id": "growth-revision-safety",
                "market": "us",
                "observations": [
                    {
                        "symbol": "AAA.US",
                        "period_end": "2023-12-31",
                        "filed_at": "2024-01-15",
                        "revision_id": "initial",
                        "values": {"revenue_ttm": 100.0},
                    },
                    {
                        "symbol": "AAA.US",
                        "period_end": "2023-12-31",
                        "filed_at": "2024-04-01",
                        "revision_id": "late-amendment",
                        "values": {"revenue_ttm": 150.0},
                    },
                    {
                        "symbol": "AAA.US",
                        "period_end": "2024-12-31",
                        "filed_at": "2024-03-01",
                        "revision_id": "current",
                        "values": {"revenue_ttm": 120.0},
                    },
                ],
            },
            market="us",
            symbols=["AAA.US"],
            sessions=sessions,
        )
        growth = result["panels"]["revenue_growth_yoy"]
        effective = pd.Timestamp("2024-03-04")
        self.assertAlmostEqual(0.2, float(growth.loc[effective, "AAA.US"]), places=8)

    def test_mode_off_keeps_fundamental_candidate_blocked(self):
        request = _request()
        request.update(
            {
                "fundamental_data_mode": "off",
                "include_default_factors": False,
                "proposals": [
                    {"id": "pit", "family": "fundamental_metric", "params": {"metric": "market_cap"}}
                ],
            }
        )
        result = run_factor_lab(bars_by_symbol=_bars_by_symbol(), request=request, now=RESEARCH_NOW)
        evaluation = result["factor_evaluations"][0]
        self.assertEqual("blocked", evaluation["feasibility"]["status"])
        self.assertEqual("fundamental_data_mode_off", evaluation["feasibility"]["reason"])
        self.assertEqual("blocked", result["feasibility"]["fundamental"]["status"])

    def test_pit_metrics_are_allow_listed_and_evaluated(self):
        with self.assertRaisesRegex(FactorLabError, "unsupported_fundamental_metric"):
            normalize_factor_proposal(
                {"id": "unsafe", "family": "fundamental_metric", "params": {"metric": "eps"}}
            )

        request = _request()
        request.update(
            {
                "fundamental_data_mode": "pit_us_v1",
                "include_default_factors": False,
                "proposals": [
                    {
                        "id": "pit_market_cap",
                        "family": "fundamental_metric",
                        "params": {"metric": "market_cap"},
                        "direction": 1,
                    }
                ],
            }
        )
        context = prepare_factor_lab_fundamental_context(
            bars_by_symbol=_bars_by_symbol(),
            request=request,
            snapshot=_pit_snapshot(),
            now=RESEARCH_NOW,
        )
        report = prepare_factor_feasibility_report(
            bars_by_symbol=_bars_by_symbol(),
            request=request,
            now=RESEARCH_NOW,
            fundamental_context=context,
        )
        self.assertEqual("computable", report["families"]["fundamental_metric"]["status"])
        self.assertEqual(
            ["net_margin_ttm", "gross_margin_ttm", "market_cap", "float_market_cap"],
            report["families"]["fundamental_metric"]["parameter_bounds"]["metric"]["allowed"],
        )
        result = run_factor_lab(
            bars_by_symbol=_bars_by_symbol(),
            request=request,
            now=RESEARCH_NOW,
            fundamental_context=context,
            feasibility_report=report,
        )
        evaluation = result["factor_evaluations"][0]
        self.assertEqual("computable", evaluation["feasibility"]["status"])
        self.assertGreater(evaluation["segments"]["train"]["samples"], 0)
        self.assertEqual("pit-synthetic-v1", result["data_manifest"]["fundamental"]["snapshot_id"])

    def test_schema_defaults_fundamentals_to_off(self):
        body = FactorLabRunBody.model_validate({"market": "us"})
        self.assertEqual("off", body.fundamental_data_mode)
        self.assertIsNone(body.fundamental_snapshot_id)


def test_pit_refresh_preserves_existing_snapshot_when_provider_returns_no_rows(tmp_path, monkeypatch):
    from api import main
    from api.factor_lab_fundamentals import FactorLabFundamentalStore

    monkeypatch.setattr(main, "_factor_lab_store_for_owner", lambda _owner: SimpleNamespace(root=tmp_path))
    store = FactorLabFundamentalStore(tmp_path)
    old = store.save(
        market="us",
        observations=[
            {
                "symbol": symbol,
                "period_end": "2024-01-01",
                "filed_at": "2024-02-01",
                "values": {"net_margin_ttm": 0.1},
            }
            for symbol in ("AAA.US", "BBB.US", "CCC.US")
        ],
    )
    monkeypatch.setattr(main, "_sec_edgar_user_agent_for_owner", lambda _owner: "test@example.com")
    monkeypatch.setattr(
        main,
        "collect_us_sec_pit_observations",
        lambda **_kwargs: ([], {"status": "blocked", "reason": "sec_provider_empty", "provider": "sec_edgar_xbrl"}),
    )
    response = main.auto_trader_factor_lab_fundamental_refresh(
        main.FactorLabFundamentalRefreshBody.model_validate(
            {"market": "us", "symbols": ["AAA.US", "BBB.US", "CCC.US"]}
        ),
        owner_id="alice",
    )
    assert response["ok"] is False
    assert response["preserved_snapshot_id"] == old["snapshot_id"]
    assert store.latest("us")["snapshot_id"] == old["snapshot_id"]


def test_pit_refresh_saves_new_owner_scoped_snapshot(tmp_path, monkeypatch):
    from api import main

    monkeypatch.setattr(main, "_factor_lab_store_for_owner", lambda _owner: SimpleNamespace(root=tmp_path))
    monkeypatch.setattr(main, "_sec_edgar_user_agent_for_owner", lambda _owner: "test@example.com")
    monkeypatch.setattr(
        main,
        "collect_us_sec_pit_observations",
        lambda **_kwargs: (
            [
                {
                    "symbol": symbol,
                    "period_end": "2024-01-01",
                    "filed_at": "2024-02-01",
                    "values": {"net_margin_ttm": 0.1},
                }
                for symbol in ("AAA.US", "BBB.US", "CCC.US")
            ],
            {"status": "computable", "provider": "sec_edgar_xbrl", "observation_count": 3},
        ),
    )
    response = main.auto_trader_factor_lab_fundamental_refresh(
        main.FactorLabFundamentalRefreshBody.model_validate(
            {"market": "us", "symbols": ["AAA.US", "BBB.US", "CCC.US"]}
        ),
        owner_id="alice",
    )
    assert response["ok"] is True
    assert response["snapshot"]["snapshot_id"].startswith("fpf-")


if __name__ == "__main__":
    unittest.main()
