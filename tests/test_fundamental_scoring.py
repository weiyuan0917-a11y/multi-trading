import gzip
import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

from api import fundamental_scoring as scoring
from api.fundamental_scoring import score_fundamental_profile


class _FakeSecResponse:
    def __init__(self, payload: bytes, content_encoding: str = ""):
        self._payload = payload
        self.headers = {"Content-Encoding": content_encoding}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self) -> bytes:
        return self._payload


def test_sec_user_agent_wraps_plain_email():
    assert scoring._normalized_sec_user_agent("owner@example.com") == "MultiTrading research contact=owner@example.com"
    assert scoring._normalized_sec_user_agent("MultiTrading research owner@example.com") == "MultiTrading research owner@example.com"


def test_sec_get_json_decodes_gzip_response(monkeypatch):
    payload = {"0": {"ticker": "AMD", "cik_str": 1234567}}
    compressed = gzip.compress(json.dumps(payload).encode("utf-8"))
    captured_headers: dict[str, str] = {}

    def fake_urlopen(request, timeout):
        captured_headers.update(dict(request.header_items()))
        return _FakeSecResponse(compressed, "gzip")

    monkeypatch.setattr(scoring.urllib.request, "urlopen", fake_urlopen)

    assert scoring._sec_get_json("https://data.sec.gov/example", user_agent="owner@example.com") == payload
    assert captured_headers["User-agent"] == "MultiTrading research contact=owner@example.com"


def test_sec_fact_map_accepts_foreign_annual_filings():
    taxonomy = {
        "Revenues": {
            "units": {
                "USD": [
                    {"end": "2025-12-31", "filed": "2026-02-01", "form": "20-F", "fp": "FY", "val": 1200}
                ]
            }
        }
    }

    assert scoring._sec_fact_map(taxonomy, ("Revenues",), unit="USD") == {"2025-12-31": 1200.0}


def test_sec_monetary_unit_uses_foreign_filing_currency():
    taxonomy = {
        "RevenueFromContractWithCustomerExcludingAssessedTax": {
            "units": {"EUR": [{"val": 1200}]}
        }
    }

    assert scoring._sec_monetary_unit(
        taxonomy,
        ("RevenueFromContractWithCustomerExcludingAssessedTax",),
    ) == "EUR"


def test_refresh_uses_explicit_user_key_and_keeps_cache_owner_scoped(monkeypatch):
    cache_file = Path(scoring.ROOT) / ".test_fundamental_scores_owner_scope.json"
    cache_file.unlink(missing_ok=True)
    monkeypatch.setattr(scoring, "FUNDAMENTAL_SCORE_CACHE_FILE", str(cache_file))
    calls: list[str] = []

    def fake_get(endpoint: str, symbol: str, key: str, **kwargs):
        calls.append(key)
        if endpoint == "income-statement":
            return [
                {"symbol": "AMD", "date": "2026-06-30", "revenue": 120, "netIncome": 24},
                {"symbol": "AMD", "date": "2025-06-30", "revenue": 90, "netIncome": 16},
            ]
        if endpoint == "balance-sheet-statement":
            return [{"symbol": "AMD", "totalDebt": 20, "totalStockholdersEquity": 100}]
        if endpoint == "cash-flow-statement":
            return [{"symbol": "AMD", "freeCashFlow": 12, "revenue": 120}]
        return [{"symbol": "AMD", "pe": 22, "returnOnEquity": 0.22}]

    monkeypatch.setattr(scoring, "_fmp_get", fake_get)
    try:
        result = scoring.refresh_fundamental_scores(
            ["AMD.US"],
            fmp_api_key="user-specific-key",
            owner_id="local",
        )

        assert calls and set(calls) == {"user-specific-key"}
        assert result["summary"]["total"] == 1
        assert result["profiles"][0]["owner_id"] == "local"
        assert scoring.get_cached_fundamental_scores(market="us", owner_id="another-user")["summary"]["total"] == 0
    finally:
        cache_file.unlink(missing_ok=True)


def test_batch_permission_failure_falls_back_to_single_symbol_requests(monkeypatch):
    calls: list[str] = []

    def fake_get(endpoint: str, symbol: str, key: str, **kwargs):
        calls.append(symbol)
        if "," in symbol:
            raise HTTPError("https://example.test", 402, "Payment Required", {}, None)
        if endpoint == "income-statement":
            return [
                {"symbol": symbol, "date": "2026-06-30", "revenue": 120, "netIncome": 24},
                {"symbol": symbol, "date": "2025-06-30", "revenue": 90, "netIncome": 16},
            ]
        if endpoint == "balance-sheet-statement":
            return [{"symbol": symbol, "totalDebt": 20, "totalStockholdersEquity": 100}]
        if endpoint == "cash-flow-statement":
            return [{"symbol": symbol, "freeCashFlow": 12, "revenue": 120}]
        return [{"symbol": symbol, "pe": 22, "returnOnEquity": 0.22}]

    monkeypatch.setattr(scoring, "_fmp_get", fake_get)
    rows = scoring._fetch_fundamental_profiles_batch(["AMD.US", "AAPL.US"], "us", fmp_api_key="test-key")

    assert len(rows) == 2
    assert all(row["available"] for row in rows)
    assert any("," in call for call in calls)
    assert all("," not in call for call in calls[-10:])


def test_incremental_refresh_skips_available_profiles_and_limits_pending_batch(monkeypatch):
    cache_file = Path(scoring.ROOT) / ".test_fundamental_scores_incremental.json"
    cache_file.unlink(missing_ok=True)
    monkeypatch.setattr(scoring, "FUNDAMENTAL_SCORE_CACHE_FILE", str(cache_file))
    try:
        scoring._write_cache(
            {
                "profiles": [
                    {
                        "symbol": "AAPL.US",
                        "market": "us",
                        "owner_id": "local",
                        "available": True,
                        "fundamental_score": 0.8,
                        "last_attempted_at": datetime.now(timezone.utc).isoformat(),
                        "scoring": {"method": scoring.FUNDAMENTAL_SCORE_SCHEMA_VERSION},
                    },
                ]
            }
        )
        requested: list[list[str]] = []

        def fake_batch(
            symbols: list[str],
            market: str,
            *,
            fmp_api_key: str | None = None,
            owner_id: str | None = None,
            sec_user_agent: str | None = None,
        ):
            requested.append(symbols)
            return [
                {"symbol": symbol, "market": market, "available": False, "fundamental_score": None}
                for symbol in symbols
            ]

        monkeypatch.setattr(scoring, "_fetch_fundamental_profiles_batch", fake_batch)
        result = scoring.refresh_fundamental_scores(
            ["AAPL.US", "AMD.US", "NVDA.US"],
            owner_id="local",
            max_symbols_per_refresh=1,
        )

        assert requested == [["AMD.US"]]
        assert result["incremental"]["skipped_cached"] == 1
        assert result["incremental"]["remaining_candidates"] == 1
    finally:
        cache_file.unlink(missing_ok=True)


def test_fmp_failure_falls_back_to_sec_edgar_and_longbridge_quote(monkeypatch):
    facts = {
        "facts": {
            "us-gaap": {
                "Revenues": {"units": {"USD": [
                    {"end": "2025-12-31", "filed": "2026-02-01", "form": "10-K", "fp": "FY", "val": 1200},
                    {"end": "2024-12-31", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "val": 1000},
                ]}},
                "NetIncomeLoss": {"units": {"USD": [
                    {"end": "2025-12-31", "filed": "2026-02-01", "form": "10-K", "fp": "FY", "val": 240},
                    {"end": "2024-12-31", "filed": "2025-02-01", "form": "10-K", "fp": "FY", "val": 150},
                ]}},
                "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
                    {"end": "2025-12-31", "filed": "2026-02-01", "form": "10-K", "fp": "FY", "val": 300},
                ]}},
                "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [
                    {"end": "2025-12-31", "filed": "2026-02-01", "form": "10-K", "fp": "FY", "val": 80},
                ]}},
                "LongTermDebt": {"units": {"USD": [
                    {"end": "2025-12-31", "filed": "2026-02-01", "form": "10-K", "fp": "FY", "val": 100},
                ]}},
                "StockholdersEquity": {"units": {"USD": [
                    {"end": "2025-12-31", "filed": "2026-02-01", "form": "10-K", "fp": "FY", "val": 1000},
                ]}},
                "AssetsCurrent": {"units": {"USD": [
                    {"end": "2025-12-31", "filed": "2026-02-01", "form": "10-K", "fp": "FY", "val": 800},
                ]}},
                "LiabilitiesCurrent": {"units": {"USD": [
                    {"end": "2025-12-31", "filed": "2026-02-01", "form": "10-K", "fp": "FY", "val": 400},
                ]}},
            },
            "dei": {
                "EntityCommonStockSharesOutstanding": {"units": {"shares": [
                    {"end": "2025-12-31", "filed": "2026-02-01", "form": "10-K", "fp": "FY", "val": 100},
                ]}}
            },
        }
    }

    def fake_sec_get(url: str, *, user_agent: str | None = None):
        if url == scoring._SEC_TICKERS_URL:
            return {"0": {"ticker": "AMD", "cik_str": 1234567}}
        return facts

    def fail_fmp(endpoint: str, symbol: str, key: str, **kwargs):
        raise RuntimeError("fmp_quota_exhausted")

    monkeypatch.setattr(scoring, "_SEC_TICKER_CIK_CACHE", None)
    monkeypatch.setattr(scoring, "_sec_get_json", fake_sec_get)
    monkeypatch.setattr(scoring, "_fmp_get", fail_fmp)
    monkeypatch.setattr(scoring, "_longbridge_quote_price", lambda symbol, owner_id=None: (120.0, "longbridge_read_only_quote"))

    row = scoring.fetch_fundamental_profile("AMD.US", fmp_api_key="fmp-key", owner_id="local")

    assert row["available"] is True
    assert row["source"] == "sec_edgar_xbrl"
    assert row["fallback_from"] == "fmp_structured_fundamentals"
    assert "sec_edgar_xbrl" in row["source_chain"]
    assert "longbridge_read_only_quote" in row["source_chain"]
    assert row["market_price"] == 120.0
    assert row["period_basis"] == "FY / SEC annual filing / USD"
    assert row["provider_errors"]


def test_fmp_without_period_is_marked_pending_and_falls_back_to_sec(monkeypatch):
    def incomplete_fmp(endpoint: str, symbol: str, key: str, **kwargs):
        if endpoint in {"income-statement", "balance-sheet-statement", "cash-flow-statement"}:
            raise HTTPError("https://example.test", 403, "Forbidden", {}, None)
        return [{"symbol": symbol, "pe": 20, "returnOnEquity": 0.2}]

    sec_raw = {
        "source": "sec_edgar_xbrl",
        "source_chain": ["sec_edgar_xbrl"],
        "profile": {"date": "2026-06-30", "pe": 20, "returnOnEquity": 0.2},
        "income_statements": [
            {"date": "2026-06-30", "revenue": 120, "netIncome": 24},
            {"date": "2025-06-30", "revenue": 100, "netIncome": 18},
        ],
        "balance_sheets": [{"date": "2026-06-30", "totalDebt": 20, "totalStockholdersEquity": 100}],
        "cash_flows": [{"date": "2026-06-30", "freeCashFlow": 12}],
        "period_basis": "TTM / SEC quarterly filings / USD",
        "as_of": "2026-06-30",
        "filing_date": "2026-07-30",
    }

    monkeypatch.setattr(scoring, "_fmp_get", incomplete_fmp)
    monkeypatch.setattr(scoring, "_sec_fundamental_raw", lambda *args, **kwargs: (sec_raw, []))

    row = scoring.fetch_fundamental_profile("AMD.US", fmp_api_key="fmp-key", owner_id="local")

    assert row["available"] is True
    assert row["source"] == "sec_edgar_xbrl"
    assert row["fallback_from"] == "fmp_structured_fundamentals"
    assert row["as_of"] == "2026-06-30"


def test_missing_reporting_period_is_pending_not_scored():
    row = score_fundamental_profile(
        "AMD.US",
        {"profile": {"pe": 20, "returnOnEquity": 0.2}, "ratios": {"priceToBookRatio": 3}},
    )

    assert row["available"] is False
    assert row["fundamental_score"] is None
    assert row["period_basis"] == "数据期未知 / 待补充"
    assert row["reason"] == "financial_period_unknown"
    assert "数据期未知" in row["missing_fields"]


def test_a_share_uses_tushare_before_public_market_fallback(monkeypatch):
    tushare_raw = {
        "source": "tushare_pro_financials",
        "source_chain": ["tushare_pro_financials"],
        "profile": {"date": "2026-06-30", "returnOnEquity": 18.0},
        "income_statements": [
            {"date": "2026-06-30", "revenue": 120, "netIncome": 24},
            {"date": "2025-06-30", "revenue": 100, "netIncome": 18},
        ],
        "balance_sheets": [{"date": "2026-06-30", "totalDebt": 20, "totalStockholdersEquity": 100}],
        "cash_flows": [],
        "as_of": "2026-06-30",
        "filing_date": "2026-08-15",
        "data_currency": "CNY",
        "period_basis": "YTD / Tushare Pro consolidated financial statements / CNY",
    }
    monkeypatch.setattr(scoring, "_tushare_cn_fundamental_raw", lambda symbol: (tushare_raw, []))
    monkeypatch.setattr(scoring, "_akshare_market_fundamental_raw", lambda *args: (_ for _ in ()).throw(AssertionError("fallback should not run")))

    row = scoring.fetch_fundamental_profile("600519.SH", market="cn")

    assert row["available"] is True
    assert row["source"] == "tushare_pro_financials"
    assert row["as_of"] == "2026-06-30"
    assert row["data_currency"] == "CNY"
    assert row["period_basis"].startswith("YTD /")


def test_hk_uses_market_financials_with_comparable_reporting_period(monkeypatch):
    hk_raw = {
        "source": "eastmoney_hk_financials",
        "source_chain": ["eastmoney_hk_financials"],
        "profile": {"date": "2026-06-30", "returnOnEquity": 16.0},
        "income_statements": [
            {"date": "2026-06-30", "revenue": 220, "netIncome": 55},
            {"date": "2025-06-30", "revenue": 180, "netIncome": 40},
        ],
        "balance_sheets": [{"date": "2026-06-30", "totalDebt": 0.4, "totalStockholdersEquity": 0.6}],
        "cash_flows": [],
        "as_of": "2026-06-30",
        "data_currency": "HKD",
        "period_basis": "YTD / EastMoney structured financial indicators / HKD",
    }
    monkeypatch.setattr(scoring, "_akshare_market_fundamental_raw", lambda symbol, market: (hk_raw, []))
    monkeypatch.setattr(scoring, "_sec_fundamental_raw", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("SEC must not run for HK")))

    row = scoring.fetch_fundamental_profile("00700.HK", market="hk")

    assert row["available"] is True
    assert row["source"] == "eastmoney_hk_financials"
    assert row["as_of"] == "2026-06-30"
    assert row["data_currency"] == "HKD"
    assert row["metrics"]["revenue_growth_pct"] == 22.2222


def test_hk_provider_failure_is_pending_without_sec_edgar_label(monkeypatch):
    monkeypatch.setattr(scoring, "_akshare_market_fundamental_raw", lambda *args: (None, ["akshare:HTTPError"]))

    row = scoring.fetch_fundamental_profile("00700.HK", market="hk")

    assert row["available"] is False
    assert row["reason"] == "market_financial_data_unavailable"
    assert row["period_basis"] == "数据期未知 / 待补充"
    assert row["source_chain"] == ["eastmoney_hk_financials"]
    assert "sec_edgar_xbrl" not in row["source_chain"]
    assert row["provider_errors"] == ["akshare:HTTPError"]


def test_incremental_refresh_rotates_failed_symbols_by_oldest_attempt(monkeypatch):
    cache_file = Path(scoring.ROOT) / ".test_fundamental_scores_rotation.json"
    cache_file.unlink(missing_ok=True)
    monkeypatch.setattr(scoring, "FUNDAMENTAL_SCORE_CACHE_FILE", str(cache_file))
    try:
        scoring._write_cache(
            {
                "profiles": [
                    {
                        "symbol": "AAPL.US",
                        "market": "us",
                        "owner_id": "local",
                        "available": False,
                        "last_attempted_at": "2026-08-12T00:00:00+00:00",
                        "attempt_count": 1,
                    },
                    {
                        "symbol": "AMD.US",
                        "market": "us",
                        "owner_id": "local",
                        "available": False,
                        "last_attempted_at": "2026-08-12T00:01:00+00:00",
                        "attempt_count": 1,
                    },
                ]
            }
        )
        requested: list[list[str]] = []

        def fake_batch(symbols: list[str], market: str, **kwargs):
            requested.append(symbols)
            return [{"symbol": symbol, "market": market, "available": False} for symbol in symbols]

        monkeypatch.setattr(scoring, "_fetch_fundamental_profiles_batch", fake_batch)
        scoring.refresh_fundamental_scores(
            ["AAPL.US", "AMD.US", "NVDA.US", "MSFT.US"],
            owner_id="local",
            max_symbols_per_refresh=2,
        )

        assert requested == [["NVDA.US", "MSFT.US"]]
        latest = scoring._read_cache()["profiles"]
        nvda = next(row for row in latest if row["symbol"] == "NVDA.US")
        assert nvda["attempt_count"] == 1
        assert nvda["last_attempted_at"]
    finally:
        cache_file.unlink(missing_ok=True)


def test_stale_available_cache_is_refreshed_after_ttl(monkeypatch):
    cache_file = Path(scoring.ROOT) / ".test_fundamental_scores_stale.json"
    cache_file.unlink(missing_ok=True)
    monkeypatch.setattr(scoring, "FUNDAMENTAL_SCORE_CACHE_FILE", str(cache_file))
    try:
        scoring._write_cache({"profiles": [{
            "symbol": "AAPL.US", "market": "us", "owner_id": "local", "available": True,
            "last_attempted_at": "2026-08-10T00:00:00+00:00",
            "scoring": {"method": scoring.FUNDAMENTAL_SCORE_SCHEMA_VERSION},
        }]})
        requested: list[list[str]] = []

        def fake_batch(symbols: list[str], market: str, **kwargs):
            requested.append(symbols)
            return [{"symbol": symbol, "market": market, "available": False} for symbol in symbols]

        monkeypatch.setattr(scoring, "_fetch_fundamental_profiles_batch", fake_batch)
        result = scoring.refresh_fundamental_scores(["AAPL.US"], owner_id="local")

        assert requested == [["AAPL.US"]]
        assert result["incremental"]["skipped_cached"] == 0
    finally:
        cache_file.unlink(missing_ok=True)


def test_sec_quarters_are_discretized_before_ttm_scoring():
    def flow(values: list[tuple[str, str, str, str, float, str]]):
        return {"units": {"USD": [{"start": start, "end": end, "fy": fy, "fp": fp, "val": value, "filed": filed, "form": "10-Q" if fp != "FY" else "10-K"} for start, end, fy, fp, value, filed in values]}}

    periods = [
        ("2025-01-01", "2025-03-31", "2025", "Q1", 100.0, "2025-05-01"),
        ("2025-01-01", "2025-06-30", "2025", "Q2", 230.0, "2025-08-01"),
        ("2025-01-01", "2025-09-30", "2025", "Q3", 360.0, "2025-11-01"),
        ("2025-01-01", "2025-12-31", "2025", "FY", 500.0, "2026-02-01"),
        ("2026-01-01", "2026-03-31", "2026", "Q1", 130.0, "2026-05-01"),
        ("2026-01-01", "2026-06-30", "2026", "Q2", 280.0, "2026-08-01"),
        ("2026-01-01", "2026-09-30", "2026", "Q3", 450.0, "2026-11-01"),
    ]
    gaap = {"Revenues": flow(periods), "NetIncomeLoss": flow([(a, b, c, d, value / 5, filed) for a, b, c, d, value, filed in periods])}

    revenue = scoring._sec_flow_quarters(gaap, ("Revenues",), unit="USD")
    income = scoring._sec_flow_quarters(gaap, ("NetIncomeLoss",), unit="USD")
    rows, as_of, filed = scoring._sec_ttm_income_rows(revenue, income) or ([], "", "")

    assert revenue["2025-06-30"]["value"] == 130.0
    assert revenue["2025-12-31"]["value"] == 140.0
    assert rows[0]["revenue"] == 590.0
    assert rows[1]["revenue"] == 550.0
    assert as_of == "2026-09-30"
    assert filed == "2026-11-01"


def test_fmp_explicit_quarters_are_normalized_to_ttm():
    quarters = [
        {"date": date, "period": period, "revenue": revenue, "netIncome": revenue / 5, "acceptedDate": "2026-08-01"}
        for date, period, revenue in [
            ("2026-06-30", "Q2", 160), ("2026-03-31", "Q1", 150), ("2025-12-31", "Q4", 140),
            ("2025-09-30", "Q3", 130), ("2025-06-30", "Q2", 120),
        ]
    ]
    normalized = scoring._normalize_fmp_ttm_raw({
        "profile": {"pe": 20, "returnOnEquity": 0.2}, "income_statements": quarters,
        "balance_sheets": [], "cash_flows": [{"date": row["date"], "period": row["period"], "freeCashFlow": row["revenue"] / 10} for row in quarters],
    })

    assert normalized["period_basis"] == "TTM / FMP quarterly statements"
    assert normalized["as_of"] == "2026-06-30"
    assert normalized["income_statements"][0]["revenue"] == 580
    assert normalized["income_statements"][1]["revenue"] == 540


def test_growth_quality_profile_is_scored_and_auditable():
    result = score_fundamental_profile(
        "AMD.US",
        {
            "profile": {"date": "2026-06-30", "returnOnEquity": 0.22, "pe": 22, "priceToBookRatio": 3.2},
            "income_statements": [
                {"date": "2026-06-30", "revenue": 120.0, "netIncome": 24.0},
                {"date": "2025-06-30", "revenue": 90.0, "netIncome": 16.0},
            ],
            "balance_sheets": [{"totalDebt": 20.0, "totalStockholdersEquity": 100.0, "totalCurrentAssets": 80.0, "totalCurrentLiabilities": 40.0}],
            "cash_flows": [{"freeCashFlow": 12.0}],
            "ratios": {},
        },
    )

    assert result["available"] is True
    assert result["symbol"] == "AMD.US"
    assert result["growth_score"] and result["growth_score"] >= 0.8
    assert result["quality_score"] and result["quality_score"] >= 0.75
    assert result["valuation_score"] and result["valuation_score"] >= 0.75
    assert result["metrics"]["revenue_growth_pct"] == 33.3333
    assert result["scoring"]["method"] == scoring.FUNDAMENTAL_SCORE_SCHEMA_VERSION


def test_missing_data_is_not_turned_into_a_low_score():
    result = score_fundamental_profile("AAPL.US", {"profile": {}, "income_statements": []})

    assert result["available"] is False
    assert result["fundamental_score"] is None
    assert result["score_label"] == "待补充"
    assert "营收同比" in result["missing_fields"]
    assert "估值" in result["missing_fields"]
