from __future__ import annotations

import os
import sys

import pytest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.fundamental_snapshot import (  # noqa: E402
    FundamentalSnapshotError,
    build_point_in_time_fundamental_snapshot,
    normalize_fundamental_snapshot,
    select_point_in_time_fundamental_snapshot,
)


def _raw_snapshot(
    *,
    report_date: str = "2025-12-31",
    filing_date: str = "2026-02-15",
    revenue: float = 1_000.0,
) -> dict:
    return {
        "symbol": "TEST.US",
        "market": "us",
        "source": "synthetic_filing",
        "source_chain": ["synthetic_filing"],
        "as_of": report_date,
        "filing_date": filing_date,
        "data_currency": "USD",
        "period_basis": "FY / synthetic filing / USD",
        "income_statements": [
            {
                "date": report_date,
                "filingDate": filing_date,
                "totalRevenue": revenue,
                "netIncomeLoss": 200.0,
                "grossProfit": 420.0,
            }
        ],
        "balance_sheets": [
            {
                "date": report_date,
                "filingDate": filing_date,
                "sharesOutstanding": 100.0,
                "floatShares": 75.0,
            }
        ],
        "valuation": {
            "date": report_date,
            "filingDate": filing_date,
            "marketCap": 5_000.0,
            "floatMarketCap": 3_750.0,
            "peRatio": 25.0,
            "priceToBookRatio": 3.0,
            "priceToSalesRatio": 5.0,
            "enterpriseValue": 5_400.0,
            "enterpriseValueOverEBITDA": 14.0,
        },
    }


def test_normalizes_financial_capitalization_and_valuation_fields_with_provenance():
    snapshot = normalize_fundamental_snapshot(_raw_snapshot())

    assert snapshot["as_of"] == "2025-12-31"
    assert snapshot["filing_date"] == "2026-02-15"
    assert snapshot["available_from"] == "2026-02-15"
    assert snapshot["financials"] == {
        "gross_margin": 0.42,
        "gross_profit": 420.0,
        "net_income": 200.0,
        "revenue": 1_000.0,
    }
    assert snapshot["capitalization"] == {
        "float_shares": 75.0,
        "floating_market_cap": 3_750.0,
        "market_cap": 5_000.0,
        "total_shares": 100.0,
    }
    assert snapshot["valuation"] == {
        "enterprise_value": 5_400.0,
        "ev_to_ebitda": 14.0,
        "pb": 3.0,
        "pe": 25.0,
        "ps": 5.0,
    }
    assert snapshot["field_provenance"]["revenue"]["raw_field"] == "totalRevenue"
    assert snapshot["field_provenance"]["market_cap"]["raw_field"] == "marketCap"


def test_aliases_and_derived_gross_margin_are_normalized_without_provider_specific_code():
    snapshot = normalize_fundamental_snapshot(
        {
            "source": "synthetic_cn_provider",
            "as_of": "2025-09-30",
            "ann_date": "2025-10-30",
            "income_statements": [{
                "REPORT_DATE": "2025-09-30",
                "ANN_DATE": "2025-10-30",
                "TOTALOPERATEREVE": "2,000",
                "PARENTNETPROFIT": "300",
                "gross_profit": "800",
            }],
            "valuation": {
                "TOTAL_MARKET_CAP": 12_000,
                "float_mv": 8_000,
                "pe_ttm": 18,
                "pb": 2.5,
            },
            "profile": {"TOTAL_SHARES": 1_200, "CIRCULATING_SHARES": 800},
        }
    )

    assert snapshot["metrics"]["revenue"] == 2_000.0
    assert snapshot["metrics"]["net_income"] == 300.0
    assert snapshot["metrics"]["gross_profit"] == 800.0
    assert snapshot["metrics"]["gross_margin"] == 0.4
    assert snapshot["metrics"]["total_shares"] == 1_200.0
    assert snapshot["metrics"]["float_shares"] == 800.0
    assert snapshot["metrics"]["market_cap"] == 12_000.0
    assert snapshot["metrics"]["floating_market_cap"] == 8_000.0
    assert snapshot["metrics"]["pe"] == 18.0
    assert snapshot["metrics"]["pb"] == 2.5
    assert snapshot["available_from"] == "2025-10-30"
    assert snapshot["field_provenance"]["gross_margin"]["derived_from"] == ["gross_profit", "revenue"]


def test_filing_boundary_rejects_future_data_and_hides_safe_metrics():
    before_filing = build_point_in_time_fundamental_snapshot(
        _raw_snapshot(), decision_at="2026-02-14"
    )
    on_filing_date = build_point_in_time_fundamental_snapshot(
        _raw_snapshot(), decision_at="2026-02-15"
    )

    assert before_filing["available"] is False
    assert before_filing["availability"]["status"] == "future_data_rejected"
    assert before_filing["reason"] == "available_from_after_decision"
    assert before_filing["metrics"]["revenue"] == 1_000.0  # retained only for audit diagnostics
    assert before_filing["safe_metrics"] == {}
    assert on_filing_date["available"] is True
    assert on_filing_date["safe_metrics"]["revenue"] == 1_000.0


def test_missing_availability_date_is_not_point_in_time_usable():
    raw = _raw_snapshot()
    raw.pop("filing_date")
    for row in raw["income_statements"] + raw["balance_sheets"]:
        row.pop("filingDate")
    raw["valuation"].pop("filingDate")

    snapshot = build_point_in_time_fundamental_snapshot(raw, decision_at="2026-03-01")

    assert snapshot["available"] is False
    assert snapshot["availability"]["status"] == "unavailable"
    assert snapshot["reason"] == "available_from_missing"
    assert snapshot["safe_metrics"] == {}


def test_selector_uses_latest_filed_candidate_and_never_returns_future_candidate_metrics():
    older = _raw_snapshot(report_date="2025-12-31", filing_date="2026-02-15", revenue=1_000.0)
    future = _raw_snapshot(report_date="2026-06-30", filing_date="2026-08-10", revenue=1_500.0)

    selected = select_point_in_time_fundamental_snapshot(
        [future, older], decision_at="2026-07-15", symbol="TEST.US", market="us"
    )

    assert selected["available"] is True
    assert selected["as_of"] == "2025-12-31"
    assert selected["safe_metrics"]["revenue"] == 1_000.0
    assert selected["candidate_count"] == 2
    assert selected["rejected_candidate_count"] == 1
    assert selected["rejected_candidates"][0]["reason"] == "available_from_after_decision"


def test_rejects_a_reporting_period_after_the_decision_even_when_metadata_is_inconsistent():
    raw = _raw_snapshot(report_date="2026-06-30", filing_date="2026-01-31")

    snapshot = build_point_in_time_fundamental_snapshot(raw, decision_at="2026-02-01")

    assert snapshot["available"] is False
    assert snapshot["reason"] == "reporting_period_after_decision"


def test_invalid_boundary_is_explicit_not_silently_coerced():
    with pytest.raises(FundamentalSnapshotError, match="invalid_available_from"):
        normalize_fundamental_snapshot({"as_of": "2025-12-31", "filing_date": "not-a-date"})

