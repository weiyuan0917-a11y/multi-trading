from __future__ import annotations

import os
import sys
import unittest

import numpy as np
import pandas as pd


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.factor_lab import (  # noqa: E402
    FactorLabError,
    _factor_series,
    default_factor_proposals,
    factor_catalog,
    normalize_factor_proposal,
)


DERIVED_CASES: dict[str, dict[str, int]] = {
    "volume_growth": {"window": 10},
    "volume_slope": {"window": 20},
    "volume_acceleration": {"short_window": 5, "long_window": 20},
    "volume_surprise": {"window": 20},
    "return_slope": {"window": 20},
    "momentum_acceleration": {"short_window": 5, "long_window": 20},
    "trend_efficiency": {"window": 20},
    "downside_volatility": {"window": 20},
    "volume_volatility": {"window": 20},
    "volume_persistence": {"window": 20},
    "price_volume_correlation": {"window": 20},
    "price_volume_divergence": {"window": 20},
    "dollar_volume_growth": {"short_window": 5, "long_window": 20},
    "amihud_illiquidity": {"window": 20},
}

PRICE_RANGE_CASES: dict[str, dict[str, int]] = {
    "atr": {"window": 14},
    "intraday_range": {"window": 10},
    "upper_shadow": {"window": 10},
    "lower_shadow": {"window": 10},
    "gap": {"window": 10},
}


def _frame(rows: int = 320) -> pd.DataFrame:
    index = pd.bdate_range("2023-01-02", periods=rows)
    step = np.arange(rows, dtype=float)
    close = 100.0 * np.exp(0.001 * step + 0.03 * np.sin(step / 7.0))
    volume = np.exp(13.0 + 0.002 * step + 0.20 * np.sin(step / 5.0) + 0.05 * np.cos(step / 2.0))
    return pd.DataFrame(
        {
            "open": close * (1.0 - 0.001 * np.cos(step / 3.0)),
            "high": close * (1.0 + 0.01 + 0.001 * np.sin(step / 4.0)),
            "low": close * (1.0 - 0.01 - 0.001 * np.cos(step / 5.0)),
            "close": close,
            "volume": volume,
        },
        index=index,
    )


def _proposal(family: str, params: dict[str, int], *, direction: int = 1) -> dict:
    return normalize_factor_proposal(
        {
            "id": f"test_{family}",
            "family": family,
            "source": "manual",
            "params": params,
            "direction": direction,
        }
    )


class TestFactorLabDerivedFactors(unittest.TestCase):
    def test_price_range_families_use_daily_high_low_fields(self):
        frame = _frame()
        for family, params in PRICE_RANGE_CASES.items():
            with self.subTest(family=family):
                values = _factor_series(frame, _proposal(family, params))
                self.assertGreater(int(values.notna().sum()), 200)

    def test_catalog_and_default_templates_cover_all_new_families(self):
        catalog = factor_catalog()
        proposals = default_factor_proposals()

        self.assertEqual(25, len(catalog["families"]))
        self.assertEqual(46, catalog["default_template_count"])
        self.assertEqual(46, len(proposals))
        template_families = {row["family"] for row in proposals}
        self.assertTrue(set(DERIVED_CASES).issubset(template_families))
        self.assertTrue(set(DERIVED_CASES).issubset(catalog["families"]))
        self.assertTrue(
            set(DERIVED_CASES).issubset(catalog["feasibility_contract"]["family_requirements"])
        )

    def test_each_new_family_normalizes_and_produces_finite_values(self):
        frame = _frame()
        for family, params in DERIVED_CASES.items():
            with self.subTest(family=family):
                proposal = _proposal(family, params)
                values = _factor_series(frame, proposal)
                finite = values[np.isfinite(values)]
                self.assertGreater(len(finite), 100)
                self.assertEqual(family, proposal["family"])
                self.assertTrue(proposal["formula"])
                self.assertTrue(proposal["description"])

    def test_future_rows_cannot_change_historical_factor_values(self):
        original = _frame()
        cutoff = original.index[219]
        altered = original.copy()
        future = altered.index > cutoff
        altered.loc[future, "close"] *= np.linspace(2.0, 8.0, int(future.sum()))
        altered.loc[future, "volume"] *= np.linspace(10.0, 100.0, int(future.sum()))

        for family, params in DERIVED_CASES.items():
            with self.subTest(family=family):
                proposal = _proposal(family, params)
                before = _factor_series(original, proposal).loc[:cutoff]
                after = _factor_series(altered, proposal).loc[:cutoff]
                pd.testing.assert_series_equal(before, after, check_exact=True)

    def test_short_long_families_reject_reversed_windows(self):
        for family in ("volume_acceleration", "momentum_acceleration", "dollar_volume_growth"):
            with self.subTest(family=family):
                with self.assertRaisesRegex(FactorLabError, "short_window_must_be_less_than_long_window"):
                    _proposal(family, {"short_window": 20, "long_window": 20})

    def test_direction_is_applied_after_formula_calculation(self):
        frame = _frame()
        positive = _factor_series(frame, _proposal("return_slope", {"window": 20}, direction=1))
        negative = _factor_series(frame, _proposal("return_slope", {"window": 20}, direction=-1))
        common = positive.notna() & negative.notna()
        self.assertTrue(common.any())
        self.assertTrue(np.allclose(positive[common], -negative[common]))


if __name__ == "__main__":
    unittest.main()
