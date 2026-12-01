"""Read-only, deterministic stock-pool fundamental scoring.

The module is deliberately separated from the trading loop.  It is refreshed
manually from a public fundamentals provider, cached locally, and then consumed
by research/strategy selection as a structured snapshot.
"""

from __future__ import annotations

import gzip
import json
import math
import os
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FUNDAMENTAL_SCORE_CACHE_FILE = os.path.join(ROOT, ".auto_trader_fundamental_scores.json")
INCREMENTAL_REFRESH_BATCH_SIZE = 4
FUNDAMENTAL_SCORE_CACHE_TTL_HOURS = max(1, int(os.getenv("FUNDAMENTAL_SCORE_CACHE_TTL_HOURS", "24")))
FUNDAMENTAL_SCORE_SCHEMA_VERSION = "deterministic_fundamental_v4_market_routed"
_SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
_SEC_COMPANY_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
_SEC_TICKER_CIK_CACHE: dict[str, str] | None = None
_SEC_TICKER_CIK_LOCK = threading.RLock()


def _num(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _first_number(row: dict[str, Any], *names: str) -> float | None:
    for name in names:
        value = _num(row.get(name))
        if value is not None:
            return value
    return None


def _as_row(value: Any) -> dict[str, Any]:
    if isinstance(value, list):
        return value[0] if value and isinstance(value[0], dict) else {}
    return value if isinstance(value, dict) else {}


def _normalized_symbol(symbol: Any, market: str = "us") -> str:
    value = str(symbol or "").strip().upper()
    if not value:
        return ""
    if "." in value:
        return value
    suffix = {"us": ".US", "hk": ".HK", "cn": ".SH"}.get(str(market or "us").lower(), ".US")
    return f"{value}{suffix}"


def _provider_symbol(symbol: str) -> str:
    """FMP expects bare US symbols; keep exchange suffixes for non-US queries."""
    value = str(symbol or "").strip().upper()
    return value[:-3] if value.endswith(".US") else value


def _symbol_code(symbol: str) -> str:
    return str(symbol or "").strip().upper().split(".", 1)[0]


def _date_text(value: Any) -> str:
    """Keep an explicit report-end date without accepting quote timestamps."""
    text = str(value or "").strip()
    if len(text) >= 10 and text[:4].isdigit():
        return text[:10].replace("/", "-").replace(".", "-")
    return ""


def _record_value(row: dict[str, Any], *names: str) -> Any:
    for name in names:
        if name in row and row.get(name) is not None:
            return row.get(name)
    lowered = {str(key).lower(): key for key in row}
    for name in names:
        key = lowered.get(name.lower())
        if key is not None and row.get(key) is not None:
            return row.get(key)
    return None


def _records_from_table(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [dict(row) for row in value if isinstance(row, dict)]
    if hasattr(value, "to_dict"):
        try:
            return [dict(row) for row in value.to_dict(orient="records") if isinstance(row, dict)]
        except Exception:
            return []
    return []


def _period_basis(as_of: str, source: str, currency: str) -> str:
    basis = "FY" if as_of.endswith("-12-31") else "YTD"
    return f"{basis} / {source} / {currency or 'currency unknown'}"


def _scale_band(value: float | None, bands: tuple[tuple[float, float], ...]) -> float | None:
    if value is None:
        return None
    for threshold, score in bands:
        if value >= threshold:
            return score
    return 0.15


def _average(values: list[float | None]) -> float | None:
    items = [float(v) for v in values if v is not None]
    return round(sum(items) / len(items), 4) if items else None


def _pct_growth(current: float | None, previous: float | None) -> float | None:
    if current is None or previous is None or abs(previous) < 1e-9:
        return None
    return round((current / abs(previous) - 1.0) * 100.0, 4)


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or abs(denominator) < 1e-9:
        return None
    return round(numerator / denominator, 6)


def _score_label(score: float | None) -> str:
    if score is None:
        return "待补充"
    if score >= 0.8:
        return "优秀"
    if score >= 0.65:
        return "良好"
    if score >= 0.45:
        return "中性"
    return "偏弱"


def score_fundamental_profile(symbol: str, raw: dict[str, Any], market: str = "us") -> dict[str, Any]:
    """Turn provider records into an auditable 0..1 fundamental profile.

    Missing data remains missing.  It is never converted to zero and cannot
    make an instrument eligible for the auto-selection rule by accident.
    """
    profile = _as_row(raw.get("profile"))
    income_rows = raw.get("income_statements") if isinstance(raw.get("income_statements"), list) else []
    balance_rows = raw.get("balance_sheets") if isinstance(raw.get("balance_sheets"), list) else []
    cashflow_rows = raw.get("cash_flows") if isinstance(raw.get("cash_flows"), list) else []
    income_rows = sorted((row for row in income_rows if isinstance(row, dict)), key=lambda row: str(row.get("date") or ""), reverse=True)
    balance_rows = sorted((row for row in balance_rows if isinstance(row, dict)), key=lambda row: str(row.get("date") or ""), reverse=True)
    cashflow_rows = sorted((row for row in cashflow_rows if isinstance(row, dict)), key=lambda row: str(row.get("date") or ""), reverse=True)
    ratios = _as_row(raw.get("ratios"))
    current_income = _as_row(income_rows)
    previous_income = _as_row(income_rows[1:])
    current_balance = _as_row(balance_rows)
    current_cashflow = _as_row(cashflow_rows)

    revenue = _first_number(current_income, "revenue", "totalRevenue")
    previous_revenue = _first_number(previous_income, "revenue", "totalRevenue")
    net_income = _first_number(current_income, "netIncome", "netIncomeLoss")
    previous_net_income = _first_number(previous_income, "netIncome", "netIncomeLoss")
    revenue_growth_pct = _pct_growth(revenue, previous_revenue)
    earnings_growth_pct = _pct_growth(net_income, previous_net_income)

    net_margin = _ratio(net_income, revenue)
    roe = _first_number(profile, "returnOnEquity", "roe")
    if roe is None:
        roe = _first_number(ratios, "returnOnEquity", "returnOnEquityRatio")
    if roe is not None and abs(roe) > 1.5:
        roe /= 100.0
    operating_margin = _first_number(profile, "operatingProfitMargin", "operatingMargins")
    if operating_margin is None:
        operating_margin = _first_number(ratios, "operatingProfitMargin", "operatingMargin")
    if operating_margin is not None and abs(operating_margin) > 1.5:
        operating_margin /= 100.0
    free_cash_flow = _first_number(current_cashflow, "freeCashFlow", "freeCashflow")
    if free_cash_flow is None:
        free_cash_flow = _first_number(profile, "freeCashFlow", "freeCashflow")
    free_cash_flow_margin = _ratio(free_cash_flow, revenue)
    total_debt = _first_number(current_balance, "totalDebt", "totalDebtAndCapitalLeaseObligation")
    equity = _first_number(current_balance, "totalStockholdersEquity", "totalEquity")
    debt_to_equity = _ratio(total_debt, equity)
    current_assets = _first_number(current_balance, "totalCurrentAssets")
    current_liabilities = _first_number(current_balance, "totalCurrentLiabilities")
    current_ratio = _ratio(current_assets, current_liabilities)

    pe = _first_number(profile, "pe", "peRatio", "priceEarningsRatio", "trailingPE")
    if pe is None:
        pe = _first_number(ratios, "priceEarningsRatio", "priceToEarningsRatio")
    pb = _first_number(profile, "priceToBookRatio", "priceToBook", "pbRatio")
    if pb is None:
        pb = _first_number(ratios, "priceToBookRatio", "priceToBook")

    revenue_growth_score = _scale_band(revenue_growth_pct, ((20.0, 1.0), (10.0, 0.8), (0.0, 0.55), (-10.0, 0.35)))
    earnings_growth_score = _scale_band(earnings_growth_pct, ((25.0, 1.0), (10.0, 0.8), (0.0, 0.55), (-15.0, 0.3)))
    profitability_score = _average(
        [
            _scale_band(net_margin, ((0.25, 1.0), (0.15, 0.8), (0.08, 0.65), (0.0, 0.4))),
            _scale_band(roe, ((0.25, 1.0), (0.15, 0.8), (0.08, 0.65), (0.0, 0.4))),
            _scale_band(operating_margin, ((0.25, 1.0), (0.15, 0.8), (0.08, 0.65), (0.0, 0.4))),
        ]
    )
    cashflow_score = _scale_band(free_cash_flow_margin, ((0.2, 1.0), (0.1, 0.8), (0.03, 0.65), (0.0, 0.4)))
    leverage_score = _average(
        [
            _scale_band((-debt_to_equity) if debt_to_equity is not None else None, ((-0.5, 1.0), (-1.0, 0.8), (-2.0, 0.55))),
            _scale_band(current_ratio, ((2.0, 1.0), (1.3, 0.75), (1.0, 0.55))),
        ]
    )
    valuation_score = _average(
        [
            _scale_band((-pe) if pe is not None and pe > 0 else None, ((-15.0, 1.0), (-25.0, 0.8), (-40.0, 0.55), (-70.0, 0.35))),
            _scale_band((-pb) if pb is not None and pb > 0 else None, ((-2.0, 1.0), (-4.0, 0.8), (-8.0, 0.55), (-15.0, 0.35))),
        ]
    )
    growth_score = _average([revenue_growth_score, earnings_growth_score])
    quality_score = _average([profitability_score, cashflow_score, leverage_score])
    components = [(growth_score, 0.42), (quality_score, 0.42), (valuation_score, 0.16)]
    as_of = str(raw.get("as_of") or profile.get("date") or current_income.get("date") or "").strip()
    period_verified = bool(as_of)
    available_components = [(score, weight) for score, weight in components if score is not None]
    fundamental_score = None
    if period_verified and len(available_components) >= 2:
        weight_total = sum(weight for _, weight in available_components)
        fundamental_score = round(sum(score * weight for score, weight in available_components) / weight_total, 4)

    missing: list[str] = []
    if revenue_growth_pct is None:
        missing.append("营收同比")
    if earnings_growth_pct is None:
        missing.append("净利润同比")
    if profitability_score is None:
        missing.append("盈利能力")
    if cashflow_score is None:
        missing.append("自由现金流")
    if leverage_score is None:
        missing.append("偿债能力")
    if valuation_score is None:
        missing.append("估值")
    if not period_verified:
        missing.append("数据期未知")

    generated_at = datetime.now(timezone.utc).isoformat()
    source = str(raw.get("source") or "fmp_structured_fundamentals").strip()
    source_chain = raw.get("source_chain") if isinstance(raw.get("source_chain"), list) else [source]
    source_chain = [str(item).strip() for item in source_chain if str(item).strip()]
    if not source_chain:
        source_chain = [source]
    return {
        "symbol": _normalized_symbol(symbol, market),
        "market": str(market or "us").lower(),
        "available": fundamental_score is not None,
        "source": source,
        "source_label": _source_label(source),
        "source_chain": source_chain,
        "generated_at": generated_at,
        "as_of": as_of,
        "filing_date": str(raw.get("filing_date") or ""),
        "data_currency": str(raw.get("data_currency") or ""),
        "period_basis": str(raw.get("period_basis") or "FY / 财务报表") if period_verified else "数据期未知 / 待补充",
        "market_price": _num(raw.get("market_price")),
        "quote_source": str(raw.get("quote_source") or ""),
        "fundamental_score": fundamental_score,
        "score_label": _score_label(fundamental_score),
        "growth_score": growth_score,
        "quality_score": quality_score,
        "profitability_score": profitability_score,
        "valuation_score": valuation_score,
        "metrics": {
            "revenue_growth_pct": revenue_growth_pct,
            "earnings_growth_pct": earnings_growth_pct,
            "net_margin_pct": round(net_margin * 100.0, 4) if net_margin is not None else None,
            "roe_pct": round(roe * 100.0, 4) if roe is not None else None,
            "operating_margin_pct": round(operating_margin * 100.0, 4) if operating_margin is not None else None,
            "free_cash_flow": free_cash_flow,
            "free_cash_flow_margin_pct": round(free_cash_flow_margin * 100.0, 4) if free_cash_flow_margin is not None else None,
            "debt_to_equity": debt_to_equity,
            "current_ratio": current_ratio,
            "pe": pe,
            "pb": pb,
        },
        "missing_fields": missing,
        "reason": "financial_period_unknown" if not period_verified else "",
        "scoring": {
            "method": FUNDAMENTAL_SCORE_SCHEMA_VERSION,
            "weights": {"growth": 0.42, "quality": 0.42, "valuation": 0.16},
            "minimum_components": 2,
        },
    }


def _fmp_key(explicit_key: str | None = None) -> str:
    return str(explicit_key or os.getenv("FMP_API_KEY") or os.getenv("API_KEY_FINANCIALMODELINGPREP") or "").strip()


def _source_label(source: Any) -> str:
    value = str(source or "").strip().lower()
    return {
        "fmp_structured_fundamentals": "FMP 财务数据",
        "sec_edgar_xbrl": "SEC EDGAR 年度财报",
        "tushare_pro_financials": "Tushare Pro 合并财报",
        "eastmoney_a_share_financials": "东方财富 A 股财务指标",
        "eastmoney_hk_financials": "东方财富港股财务指标",
        "market_fundamental_provider_chain": "本地市场财务数据链路",
    }.get(value, value or "未知来源")


def _market_pending_profile(symbol: str, market: str, source_chain: list[str], errors: list[str]) -> dict[str, Any]:
    mk = str(market or "").lower()
    market_name = {"cn": "A 股", "hk": "港股"}.get(mk, "本地市场")
    return {
        "symbol": _normalized_symbol(symbol, market),
        "market": mk,
        "available": False,
        "source": "market_fundamental_provider_chain",
        "source_label": "本地市场财务数据链路",
        "source_chain": source_chain,
        "reason": "market_financial_data_unavailable",
        "score_label": "待补充",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "as_of": "",
        "period_basis": "数据期未知 / 待补充",
        "missing_fields": ["数据期未知"],
        "provider_errors": errors or [f"{mk or 'market'}:financial_data_unavailable"],
        "data_source_hint": f"{market_name}未取得可核验财报；请检查数据源覆盖、网络或授权。",
    }


def _tushare_cn_symbol(symbol: str) -> str:
    normalized = _normalized_symbol(symbol, "cn")
    code, _, suffix = normalized.partition(".")
    return f"{code}.{suffix or 'SH'}"


def _tushare_cn_fundamental_raw(symbol: str) -> tuple[dict[str, Any] | None, list[str]]:
    """Read consolidated A-share statements when a Tushare Pro credential is present."""
    token = str(os.getenv("TUSHARE_TOKEN") or "").strip()
    if not token:
        return None, ["tushare:token_missing"]
    try:
        import tushare as ts

        pro = ts.pro_api(token)
        ts_code = _tushare_cn_symbol(symbol)
        income = _records_from_table(pro.income(ts_code=ts_code))
        balance = _records_from_table(pro.balancesheet(ts_code=ts_code))
        cashflow = _records_from_table(pro.cashflow(ts_code=ts_code))
        indicators = _records_from_table(pro.fina_indicator(ts_code=ts_code))
        if not income:
            return None, ["tushare:income_empty"]

        def report_date(row: dict[str, Any]) -> str:
            return _date_text(_record_value(row, "end_date", "report_date"))

        income = [row for row in income if report_date(row)]
        income.sort(key=report_date, reverse=True)
        if not income:
            return None, ["tushare:report_period_missing"]
        current = income[0]
        as_of = report_date(current)
        current_period = str(_record_value(current, "end_type", "report_type") or "")
        comparable_income = [row for row in income if str(_record_value(row, "end_type", "report_type") or "") == current_period]
        comparable_income.sort(key=report_date, reverse=True)

        def normalize_income(row: dict[str, Any]) -> dict[str, Any]:
            return {
                "date": report_date(row),
                "revenue": _record_value(row, "total_revenue", "revenue"),
                "netIncome": _record_value(row, "n_income_attr_p", "n_income"),
            }

        def matching(rows: list[dict[str, Any]]) -> dict[str, Any]:
            return next((row for row in rows if report_date(row) == as_of), {})

        indicator = matching(indicators)
        balance_row = matching(balance)
        cash_row = matching(cashflow)
        currency = str(_record_value(current, "currency") or "CNY")
        return {
            "source": "tushare_pro_financials",
            "source_chain": ["tushare_pro_financials"],
            "profile": {
                "date": as_of,
                "returnOnEquity": _record_value(indicator, "roe", "roe_waa"),
            },
            "income_statements": [normalize_income(row) for row in comparable_income[:2]],
            "balance_sheets": [{
                "date": as_of,
                "totalDebt": _record_value(balance_row, "total_liab"),
                "totalStockholdersEquity": _record_value(balance_row, "total_hldr_eqy_inc_min_int", "total_hldr_eqy_exc_min_int"),
            }],
            "cash_flows": [{
                "date": as_of,
                "freeCashFlow": _record_value(cash_row, "n_cashflow_act"),
            }],
            "as_of": as_of,
            "filing_date": _date_text(_record_value(current, "f_ann_date", "ann_date")),
            "data_currency": currency,
            "period_basis": _period_basis(as_of, "Tushare Pro consolidated financial statements", currency),
        }, []
    except Exception as exc:
        return None, [f"tushare:{type(exc).__name__}"]


def _akshare_market_fundamental_raw(symbol: str, market: str) -> tuple[dict[str, Any] | None, list[str]]:
    """Normalize explicit reporting-period indicators from EastMoney via AkShare."""
    mk = str(market or "").lower()
    try:
        import akshare as ak

        code = _symbol_code(symbol)
        if mk == "hk":
            rows = _records_from_table(ak.stock_financial_hk_analysis_indicator_em(symbol=code, indicator="报告期"))
            source = "eastmoney_hk_financials"
            currency_default = "HKD"
        elif mk == "cn":
            rows = _records_from_table(ak.stock_financial_analysis_indicator_em(symbol=_normalized_symbol(symbol, "cn")))
            source = "eastmoney_a_share_financials"
            currency_default = "CNY"
        else:
            return None, [f"akshare:{mk or 'market'}_unsupported"]
    except Exception as exc:
        return None, [f"akshare:{type(exc).__name__}"]

    def report_date(row: dict[str, Any]) -> str:
        return _date_text(_record_value(row, "REPORT_DATE", "report_date", "date"))

    rows = [row for row in rows if report_date(row)]
    if not rows:
        return None, [f"akshare:{mk}_financial_indicator_empty"]
    rows.sort(key=report_date, reverse=True)
    current = rows[0]
    as_of = report_date(current)
    period_key = str(_record_value(current, "DATE_TYPE_CODE", "REPORT_TYPE", "REPORT_DATE_NAME") or "")
    comparable = [row for row in rows if str(_record_value(row, "DATE_TYPE_CODE", "REPORT_TYPE", "REPORT_DATE_NAME") or "") == period_key]
    comparable.sort(key=report_date, reverse=True)
    currency = str(_record_value(current, "CURRENCY", "currency") or currency_default)

    def normalize_income(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "date": report_date(row),
            "revenue": _record_value(row, "OPERATE_INCOME", "TOTALOPERATEREVE", "TOTAL_OPERATE_INCOME"),
            "netIncome": _record_value(row, "HOLDER_PROFIT", "PARENTNETPROFIT", "PARENT_NETPROFIT", "NETPROFIT"),
        }

    roe = _record_value(current, "ROE_AVG", "ROE_YEARLY", "ROEJQ")
    debt_asset_pct = _num(_record_value(current, "DEBT_ASSET_RATIO", "ZCFZL"))
    balance_rows: list[dict[str, Any]] = []
    if debt_asset_pct is not None and 0.0 <= debt_asset_pct < 100.0:
        debt_asset = debt_asset_pct / 100.0
        if debt_asset < 0.999999:
            balance_rows.append({"date": as_of, "totalDebt": debt_asset, "totalStockholdersEquity": 1.0 - debt_asset})
    return {
        "source": source,
        "source_chain": [source],
        "profile": {"date": as_of, "returnOnEquity": roe},
        "income_statements": [normalize_income(row) for row in comparable[:2]],
        "balance_sheets": balance_rows,
        "cash_flows": [],
        "as_of": as_of,
        "filing_date": _date_text(_record_value(current, "NOTICE_DATE", "ANN_DATE", "UPDATE_DATE")),
        "data_currency": currency,
        "period_basis": _period_basis(as_of, "EastMoney structured financial indicators", currency),
    }, []


def _market_fundamental_raw(symbol: str, market: str) -> tuple[dict[str, Any] | None, list[str]]:
    mk = str(market or "").lower()
    errors: list[str] = []
    if mk == "cn":
        raw, provider_errors = _tushare_cn_fundamental_raw(symbol)
        errors.extend(provider_errors)
        if raw is not None:
            return raw, errors
    raw, provider_errors = _akshare_market_fundamental_raw(symbol, mk)
    errors.extend(provider_errors)
    return raw, errors


def _fetch_market_fundamental_profile(symbol: str, market: str) -> dict[str, Any]:
    raw, errors = _market_fundamental_raw(symbol, market)
    mk = str(market or "").lower()
    chain = ["tushare_pro_financials", "eastmoney_a_share_financials"] if mk == "cn" else ["eastmoney_hk_financials"]
    if raw is None:
        return _market_pending_profile(symbol, market, chain, errors)
    row = score_fundamental_profile(symbol, raw, market)
    row["provider_errors"] = errors
    if not row.get("available"):
        row["reason"] = "market_financial_data_incomplete"
        row["data_source_hint"] = "已取得财报，但缺少可比历史期或足够的评分字段。"
    return row


def _normalized_sec_user_agent(value: str | None) -> str:
    user_agent = str(value or os.getenv("SEC_EDGAR_USER_AGENT") or "").strip()
    if not user_agent:
        return "MultiTrading research contact=unconfigured"
    if "@" in user_agent and not any(char.isspace() for char in user_agent):
        return f"MultiTrading research contact={user_agent}"
    return user_agent


def _sec_get_json(url: str, *, user_agent: str | None = None) -> Any:
    user_agent = _normalized_sec_user_agent(user_agent)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
        },
    )
    with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310
        raw = response.read()
        content_encoding = str(response.headers.get("Content-Encoding") or "").strip().lower()
    if content_encoding == "gzip":
        raw = gzip.decompress(raw)
    elif content_encoding == "deflate":
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            raw = zlib.decompress(raw, -zlib.MAX_WBITS)
    text = raw.decode("utf-8-sig", errors="strict") if raw else ""
    return json.loads(text) if text else None


def _sec_ticker_cik(symbol: str, *, sec_user_agent: str | None = None) -> str:
    """Resolve a US ticker to its SEC CIK once per backend process."""
    global _SEC_TICKER_CIK_CACHE
    ticker = _provider_symbol(symbol).upper()
    if not ticker:
        return ""
    with _SEC_TICKER_CIK_LOCK:
        if _SEC_TICKER_CIK_CACHE is None:
            payload = _sec_get_json(_SEC_TICKERS_URL, user_agent=sec_user_agent)
            rows = payload.values() if isinstance(payload, dict) else []
            mapping: dict[str, str] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                code = str(row.get("ticker") or "").strip().upper()
                cik_raw = row.get("cik_str")
                try:
                    cik = f"{int(cik_raw):010d}"
                except (TypeError, ValueError):
                    cik = ""
                if code and cik:
                    mapping[code] = cik
            _SEC_TICKER_CIK_CACHE = mapping
        return str(_SEC_TICKER_CIK_CACHE.get(ticker) or "")


def _sec_fact_map(
    taxonomy: dict[str, Any],
    concepts: tuple[str, ...],
    *,
    unit: str,
    annual_only: bool = True,
) -> dict[str, float]:
    """Return one primary-filing value per reporting period.

    Fundamental scoring deliberately uses annual FY values here. Besides 10-K,
    foreign private issuers commonly file 20-F or 40-F annual reports.
    """
    selected: dict[str, tuple[str, float]] = {}
    for concept in concepts:
        raw = taxonomy.get(concept) if isinstance(taxonomy, dict) else None
        units = raw.get("units") if isinstance(raw, dict) else None
        values = units.get(unit) if isinstance(units, dict) else None
        for row in values if isinstance(values, list) else []:
            if not isinstance(row, dict):
                continue
            form = str(row.get("form") or "").upper()
            if form not in {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A", "10-Q", "10-Q/A"}:
                continue
            if annual_only and str(row.get("fp") or "").upper() != "FY":
                continue
            end = str(row.get("end") or "").strip()
            value = _num(row.get("val"))
            if not end or value is None:
                continue
            filed = str(row.get("filed") or "")
            previous = selected.get(end)
            if previous is None or filed >= previous[0]:
                selected[end] = (filed, value)
    return {end: value for end, (_, value) in selected.items()}


def _sec_fact_rows(
    taxonomy: dict[str, Any],
    concepts: tuple[str, ...],
    *,
    unit: str,
) -> list[dict[str, Any]]:
    """Return primary SEC values with their period and filing metadata preserved."""
    selected: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    allowed_forms = {"10-K", "10-K/A", "20-F", "20-F/A", "40-F", "40-F/A", "10-Q", "10-Q/A"}
    for concept in concepts:
        raw = taxonomy.get(concept) if isinstance(taxonomy, dict) else None
        units = raw.get("units") if isinstance(raw, dict) else None
        values = units.get(unit) if isinstance(units, dict) else None
        for row in values if isinstance(values, list) else []:
            if not isinstance(row, dict):
                continue
            form = str(row.get("form") or "").upper()
            end = str(row.get("end") or "").strip()
            value = _num(row.get("val"))
            if form not in allowed_forms or not end or value is None:
                continue
            start = str(row.get("start") or "").strip()
            fy = str(row.get("fy") or "").strip()
            fp = str(row.get("fp") or "").upper().strip()
            key = (start, end, fy, fp)
            candidate = {"start": start, "end": end, "fy": fy, "fp": fp, "filed": str(row.get("filed") or ""), "value": value}
            previous = selected.get(key)
            if previous is None or candidate["filed"] >= previous["filed"]:
                selected[key] = candidate
    return list(selected.values())


def _sec_period_days(row: dict[str, Any]) -> int | None:
    try:
        return (datetime.fromisoformat(str(row["end"])) - datetime.fromisoformat(str(row["start"]))).days + 1
    except (KeyError, TypeError, ValueError):
        return None


def _sec_flow_quarters(
    taxonomy: dict[str, Any],
    concepts: tuple[str, ...],
    *,
    unit: str,
) -> dict[str, dict[str, Any]]:
    """Normalize SEC direct and year-to-date flow facts into discrete quarters.

    10-Q cash-flow facts are commonly cumulative.  Those are only used after
    subtracting earlier quarters in the same fiscal year; we never mix a YTD
    value into a TTM sum as if it represented one quarter.
    """
    by_fiscal_year: dict[str, list[dict[str, Any]]] = {}
    for row in _sec_fact_rows(taxonomy, concepts, unit=unit):
        fiscal_year = str(row.get("fy") or "")
        fiscal_period = str(row.get("fp") or "")
        if fiscal_year and fiscal_period in {"Q1", "Q2", "Q3", "FY"}:
            by_fiscal_year.setdefault(fiscal_year, []).append(row)

    quarters: dict[str, dict[str, Any]] = {}
    for rows in by_fiscal_year.values():
        by_period: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_period.setdefault(str(row["fp"]), []).append(row)

        resolved: dict[str, dict[str, Any]] = {}
        for period in ("Q1", "Q2", "Q3"):
            direct = [row for row in by_period.get(period, []) if (_sec_period_days(row) or 9999) <= 120]
            if direct:
                resolved[period] = sorted(direct, key=lambda row: (str(row["filed"]), str(row["end"])), reverse=True)[0]

        for period, predecessors in (("Q2", ("Q1",)), ("Q3", ("Q1", "Q2"))):
            if period in resolved or any(item not in resolved for item in predecessors):
                continue
            cumulative = [row for row in by_period.get(period, []) if (_sec_period_days(row) or 0) > 120]
            if cumulative:
                row = sorted(cumulative, key=lambda item: (( _sec_period_days(item) or 0), str(item["filed"])), reverse=True)[0]
                value = row["value"] - sum(resolved[item]["value"] for item in predecessors)
                resolved[period] = {**row, "value": value}

        annual = [row for row in by_period.get("FY", []) if (_sec_period_days(row) or 0) >= 250]
        if annual and all(period in resolved for period in ("Q1", "Q2", "Q3")):
            row = sorted(annual, key=lambda item: (str(item["filed"]), str(item["end"])), reverse=True)[0]
            resolved["Q4"] = {**row, "value": row["value"] - sum(resolved[item]["value"] for item in ("Q1", "Q2", "Q3"))}

        for row in resolved.values():
            end = str(row["end"])
            previous = quarters.get(end)
            if previous is None or str(row["filed"]) >= str(previous["filed"]):
                quarters[end] = row
    return quarters


def _sec_ttm_income_rows(
    revenue_quarters: dict[str, dict[str, Any]],
    income_quarters: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], str, str] | None:
    ends = sorted(set(revenue_quarters).intersection(income_quarters))
    if len(ends) < 5:
        return None
    current_ends = ends[-4:]
    previous_ends = ends[-5:-1]

    def total(items: list[str], values: dict[str, dict[str, Any]]) -> float:
        return sum(float(values[item]["value"]) for item in items)

    latest = current_ends[-1]
    filing_date = max(
        [str(revenue_quarters[item].get("filed") or "") for item in current_ends]
        + [str(income_quarters[item].get("filed") or "") for item in current_ends]
    )
    return (
        [
            {"date": latest, "revenue": total(current_ends, revenue_quarters), "netIncome": total(current_ends, income_quarters)},
            {"date": previous_ends[-1], "revenue": total(previous_ends, revenue_quarters), "netIncome": total(previous_ends, income_quarters)},
        ],
        latest,
        filing_date,
    )


def _sec_monetary_unit(taxonomy: dict[str, Any], concepts: tuple[str, ...]) -> str:
    units: set[str] = set()
    for concept in concepts:
        raw = taxonomy.get(concept) if isinstance(taxonomy, dict) else None
        concept_units = raw.get("units") if isinstance(raw, dict) else None
        if not isinstance(concept_units, dict):
            continue
        for unit in concept_units:
            code = str(unit or "").strip().upper()
            if len(code) == 3 and code.isalpha():
                units.add(code)
    if "USD" in units:
        return "USD"
    return sorted(units)[0] if units else "USD"


def _sec_latest_value(values: dict[str, float], as_of: str) -> float | None:
    if as_of and as_of in values:
        return values[as_of]
    if not values:
        return None
    return values[sorted(values.keys())[-1]]


def _longbridge_quote_price(symbol: str, owner_id: str | None = None) -> tuple[float | None, str]:
    """Read only the market price used to calculate SEC-derived valuation ratios."""
    try:
        from api.brokers import service_layer as broker_service
        from api.services.global_market_fallback import get_global_longbridge_quote_context

        info = get_global_longbridge_quote_context(owner_id)
        if info is None:
            return None, "longbridge_quote_unavailable"
        rows = broker_service.get_quotes(info.quote_ctx, [symbol])
        row = rows[0] if rows else None
        for name in ("last_done", "last", "price", "latest_price"):
            value = _num(getattr(row, name, None)) if row is not None else None
            if value is not None and value > 0:
                return value, "longbridge_read_only_quote"
    except Exception as exc:
        return None, f"longbridge_quote:{type(exc).__name__}"
    return None, "longbridge_quote_empty"


def _sec_fundamental_raw(
    symbol: str,
    market: str,
    *,
    owner_id: str | None = None,
    sec_user_agent: str | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Build the normalized scoring payload from SEC Company Facts for US stocks."""
    if str(market or "us").lower() != "us":
        return None, ["sec_edgar:only_us_market"]
    try:
        cik = _sec_ticker_cik(symbol, sec_user_agent=sec_user_agent)
        if not cik:
            return None, ["sec_edgar:ticker_cik_not_found"]
        payload = _sec_get_json(_SEC_COMPANY_FACTS_URL.format(cik=cik), user_agent=sec_user_agent)
        facts = payload.get("facts") if isinstance(payload, dict) else {}
        gaap = facts.get("us-gaap") if isinstance(facts, dict) else {}
        dei = facts.get("dei") if isinstance(facts, dict) else {}
        if not isinstance(gaap, dict):
            return None, ["sec_edgar:companyfacts_missing"]

        revenue_concepts = (
            "Revenues",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "SalesRevenueNet",
            "SalesRevenueGoodsNet",
        )
        monetary_unit = _sec_monetary_unit(gaap, revenue_concepts)
        annual_revenue = _sec_fact_map(
            gaap,
            revenue_concepts,
            unit=monetary_unit,
        )
        annual_net_income = _sec_fact_map(gaap, ("NetIncomeLoss", "ProfitLoss"), unit=monetary_unit)
        annual_operating_cash = _sec_fact_map(gaap, ("NetCashProvidedByUsedInOperatingActivities",), unit=monetary_unit)
        annual_capex = _sec_fact_map(
            gaap,
            ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"),
            unit=monetary_unit,
        )
        debt = _sec_fact_map(
            gaap,
            ("LongTermDebtAndFinanceLeaseObligationsCurrent", "LongTermDebtCurrent", "LongTermDebtNoncurrent", "LongTermDebt"),
            unit=monetary_unit, annual_only=False,
        )
        equity = _sec_fact_map(
            gaap,
            ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
            unit=monetary_unit, annual_only=False,
        )
        current_assets = _sec_fact_map(gaap, ("AssetsCurrent",), unit=monetary_unit, annual_only=False)
        current_liabilities = _sec_fact_map(gaap, ("LiabilitiesCurrent",), unit=monetary_unit, annual_only=False)
        shares = _sec_fact_map(dei, ("EntityCommonStockSharesOutstanding",), unit="shares", annual_only=False)
        revenue_quarters = _sec_flow_quarters(gaap, revenue_concepts, unit=monetary_unit)
        income_quarters = _sec_flow_quarters(gaap, ("NetIncomeLoss", "ProfitLoss"), unit=monetary_unit)
        operating_cash_quarters = _sec_flow_quarters(
            gaap, ("NetCashProvidedByUsedInOperatingActivities",), unit=monetary_unit
        )
        capex_quarters = _sec_flow_quarters(
            gaap, ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"), unit=monetary_unit
        )
        ttm_income = _sec_ttm_income_rows(revenue_quarters, income_quarters)
        dates = sorted(annual_revenue.keys(), reverse=True)
        if not dates and ttm_income is None:
            return None, ["sec_edgar:annual_revenue_missing"]

        if ttm_income is not None:
            income_rows, as_of, filing_date = ttm_income
            current_net_income = _first_number(income_rows[0], "netIncome")
            period_basis = f"TTM / SEC quarterly filings / {monetary_unit}"
        else:
            income_rows = [
                {"date": end, "revenue": annual_revenue.get(end), "netIncome": annual_net_income.get(end)}
                for end in dates[:2]
            ]
            as_of = dates[0]
            current_net_income = annual_net_income.get(as_of)
            filing_date = max(
                [str(row.get("filed") or "") for row in _sec_fact_rows(gaap, revenue_concepts, unit=monetary_unit) if row.get("end") == as_of]
                or [""]
            )
            period_basis = f"FY / SEC annual filing / {monetary_unit}"
        current_equity = _sec_latest_value(equity, as_of)
        current_shares = _sec_latest_value(shares, as_of)
        price, quote_source = _longbridge_quote_price(symbol, owner_id)
        profile: dict[str, Any] = {"date": as_of}
        if current_net_income is not None and current_equity is not None and abs(current_equity) > 1e-9:
            profile["returnOnEquity"] = current_net_income / current_equity
        if monetary_unit == "USD" and price is not None and current_shares is not None:
            market_cap = price * current_shares
            if current_net_income is not None and current_net_income > 0:
                profile["pe"] = market_cap / current_net_income
            if current_equity is not None and current_equity > 0:
                profile["priceToBookRatio"] = market_cap / current_equity

        free_cash_flow = None
        operating_cash_value = _sec_latest_value(annual_operating_cash, as_of)
        capex_value = _sec_latest_value(annual_capex, as_of)
        if ttm_income is not None:
            ttm_ends = sorted(set(revenue_quarters).intersection(income_quarters))[-4:]
            if all(end in operating_cash_quarters and end in capex_quarters for end in ttm_ends):
                operating_cash_value = sum(float(operating_cash_quarters[end]["value"]) for end in ttm_ends)
                capex_value = sum(float(capex_quarters[end]["value"]) for end in ttm_ends)
        if operating_cash_value is not None and capex_value is not None:
            free_cash_flow = operating_cash_value - abs(capex_value)
        data_sources = ["sec_edgar_xbrl"]
        if price is not None:
            data_sources.append("longbridge_read_only_quote")
        return {
            "source": "sec_edgar_xbrl",
            "source_chain": data_sources,
            "profile": profile,
            "income_statements": income_rows,
            "balance_sheets": [
                {
                    "date": as_of,
                    "totalDebt": _sec_latest_value(debt, as_of),
                    "totalStockholdersEquity": current_equity,
                    "totalCurrentAssets": _sec_latest_value(current_assets, as_of),
                    "totalCurrentLiabilities": _sec_latest_value(current_liabilities, as_of),
                }
            ],
            "cash_flows": [{"date": as_of, "freeCashFlow": free_cash_flow}],
            "ratios": {},
            "market_price": price,
            "quote_source": quote_source,
            "as_of": as_of,
            "filing_date": filing_date,
            "data_currency": monetary_unit,
            "period_basis": period_basis,
        }, []
    except urllib.error.HTTPError as exc:
        return None, [f"sec_edgar:HTTP{exc.code}"]
    except Exception as exc:
        return None, [f"sec_edgar:{type(exc).__name__}"]


def _fmp_get(endpoint: str, symbol: str, key: str, *, period: str | None = None, limit: int | None = None) -> Any:
    params: dict[str, Any] = {"symbol": symbol, "apikey": key}
    if period:
        params["period"] = period
    if limit:
        params["limit"] = limit
    query = urllib.parse.urlencode(params)
    url = f"https://financialmodelingprep.com/stable/{endpoint}?{query}"
    request = urllib.request.Request(url, headers={"User-Agent": "MultiTrading/fundamental-score"})
    with urllib.request.urlopen(request, timeout=12) as response:  # noqa: S310
        raw = response.read().decode("utf-8", errors="ignore")
    return json.loads(raw) if raw else None


def _payload_rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [row for row in value if isinstance(row, dict)]
    if isinstance(value, dict):
        for key in ("data", "results", "items"):
            nested = value.get(key)
            if isinstance(nested, list):
                return [row for row in nested if isinstance(row, dict)]
        return [value]
    return []


def _row_symbol(row: dict[str, Any], market: str) -> str:
    return _normalized_symbol(row.get("symbol") or row.get("ticker") or row.get("code"), market)


def _normalize_fmp_ttm_raw(raw: dict[str, Any]) -> dict[str, Any]:
    """Use only explicit FMP quarterly rows for TTM; otherwise preserve annual fallback."""
    def quarterly(rows: Any) -> list[dict[str, Any]]:
        by_date: dict[str, dict[str, Any]] = {}
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or str(row.get("period") or "").upper() not in {"Q1", "Q2", "Q3", "Q4"}:
                continue
            date = str(row.get("date") or "")
            if date and date not in by_date:
                by_date[date] = row
        return [by_date[date] for date in sorted(by_date, reverse=True)]

    income = quarterly(raw.get("income_statements"))
    if len(income) < 5:
        return raw
    current, previous = income[:4], income[1:5]

    def total(rows: list[dict[str, Any]], *names: str) -> float | None:
        values = [_first_number(row, *names) for row in rows]
        return sum(value for value in values if value is not None) if all(value is not None for value in values) else None

    ttm_income = [
        {"date": str(current[0].get("date") or ""), "revenue": total(current, "revenue", "totalRevenue"), "netIncome": total(current, "netIncome", "netIncomeLoss")},
        {"date": str(previous[0].get("date") or ""), "revenue": total(previous, "revenue", "totalRevenue"), "netIncome": total(previous, "netIncome", "netIncomeLoss")},
    ]
    cash_rows = quarterly(raw.get("cash_flows"))[:4]
    free_cash_flow = total(cash_rows, "freeCashFlow", "freeCashflow") if len(cash_rows) == 4 else None
    if free_cash_flow is None and len(cash_rows) == 4:
        operating = total(cash_rows, "operatingCashFlow", "netCashProvidedByUsedInOperatingActivities")
        capex = total(cash_rows, "capitalExpenditure", "capitalExpenditures")
        free_cash_flow = operating - abs(capex) if operating is not None and capex is not None else None
    latest = current[0]
    profile = dict(_as_row(raw.get("profile")))
    profile["date"] = str(latest.get("date") or profile.get("date") or "")
    return {
        **raw,
        "profile": profile,
        "income_statements": ttm_income,
        "cash_flows": [{"date": profile["date"], "freeCashFlow": free_cash_flow}],
        "as_of": profile["date"],
        "filing_date": str(latest.get("acceptedDate") or latest.get("filingDate") or latest.get("fillingDate") or ""),
        "period_basis": "TTM / FMP quarterly statements",
    }


def _fetch_fundamental_profiles_batch(
    symbols: list[str],
    market: str,
    *,
    fmp_api_key: str | None = None,
    owner_id: str | None = None,
    sec_user_agent: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch five FMP data sets for the full stock pool, not five requests per symbol."""
    if str(market or "").lower() in {"cn", "hk"}:
        max_workers = min(4, len(symbols))
        if not symbols:
            return []
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=f"{market}-fundamentals") as executor:
            futures = [executor.submit(_fetch_market_fundamental_profile, symbol, market) for symbol in symbols]
            return [future.result() for future in futures]
    key = _fmp_key(fmp_api_key)
    if not key:
        return [
            fetch_fundamental_profile(
                symbol,
                market,
                fmp_api_key=fmp_api_key,
                owner_id=owner_id,
                sec_user_agent=sec_user_agent,
            )
            for symbol in symbols
        ]
    requested = ",".join(_provider_symbol(symbol) for symbol in symbols)
    endpoint_rows: dict[str, list[dict[str, Any]]] = {}
    errors: list[str] = []
    for target, endpoint in (
        ("profile", "profile"),
        ("income_statements", "income-statement"),
        ("balance_sheets", "balance-sheet-statement"),
        ("cash_flows", "cash-flow-statement"),
        ("ratios", "ratios"),
    ):
        try:
            statement_args = {"period": "quarter", "limit": 8} if target in {"income_statements", "balance_sheets", "cash_flows"} else {}
            endpoint_rows[target] = _payload_rows(_fmp_get(endpoint, requested, key, **statement_args))
        except Exception as exc:
            endpoint_rows[target] = []
            errors.append(f"{target}:{type(exc).__name__}")

    by_kind: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for target, rows in endpoint_rows.items():
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            row_symbol = _row_symbol(row, market)
            if row_symbol:
                grouped.setdefault(row_symbol, []).append(row)
        by_kind[target] = grouped

    # Some FMP plans permit single-symbol fundamentals but reject comma-separated
    # financial statements. Fall back before persisting an all-pending scorecard.
    expected_targets = ("profile", "income_statements", "balance_sheets", "cash_flows", "ratios")
    batch_incomplete = bool(errors) or any(not endpoint_rows.get(target) for target in expected_targets)
    if batch_incomplete:
        return _fetch_fundamental_profiles_individually(
            symbols,
            market,
            key,
            owner_id=owner_id,
            sec_user_agent=sec_user_agent,
        )

    out: list[dict[str, Any]] = []
    for symbol in symbols:
        raw = {
            "source": "fmp_structured_fundamentals",
            "source_chain": ["fmp_structured_fundamentals"],
            "profile": (by_kind.get("profile", {}).get(symbol) or [{}])[0],
            "income_statements": by_kind.get("income_statements", {}).get(symbol, []),
            "balance_sheets": by_kind.get("balance_sheets", {}).get(symbol, []),
            "cash_flows": by_kind.get("cash_flows", {}).get(symbol, []),
            "ratios": (by_kind.get("ratios", {}).get(symbol) or [{}])[0],
        }
        row = score_fundamental_profile(symbol, _normalize_fmp_ttm_raw(raw), market)
        row["provider_errors"] = list(errors)
        if not row.get("available"):
            return_row = _fetch_fundamental_profile_with_sec_fallback(
                symbol,
                market,
                owner_id=owner_id,
                sec_user_agent=sec_user_agent,
                fmp_errors=list(errors) + ["fmp:fundamental_data_incomplete"],
            )
            out.append(return_row)
            continue
            row["reason"] = "fundamental_data_incomplete"
        out.append(row)
    return out


def _fetch_fundamental_profiles_individually(
    symbols: list[str],
    market: str,
    fmp_api_key: str,
    *,
    owner_id: str | None = None,
    sec_user_agent: str | None = None,
) -> list[dict[str, Any]]:
    if not symbols:
        return []
    max_workers = min(4, len(symbols))
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="fmp-fundamentals") as executor:
        futures = [
            executor.submit(
                fetch_fundamental_profile,
                symbol,
                market,
                fmp_api_key=fmp_api_key,
                owner_id=owner_id,
                sec_user_agent=sec_user_agent,
            )
            for symbol in symbols
        ]
        return [future.result() for future in futures]


def _fetch_fundamental_profile_with_sec_fallback(
    symbol: str,
    market: str,
    *,
    owner_id: str | None,
    sec_user_agent: str | None,
    fmp_errors: list[str],
) -> dict[str, Any]:
    sec_raw, sec_errors = _sec_fundamental_raw(
        symbol,
        market,
        owner_id=owner_id,
        sec_user_agent=sec_user_agent,
    )
    if sec_raw is not None:
        row = score_fundamental_profile(symbol, sec_raw, market)
        row["provider_errors"] = list(fmp_errors) + list(sec_errors)
        row["fallback_from"] = "fmp_structured_fundamentals"
        if not row.get("available"):
            row["reason"] = "sec_fundamental_data_incomplete"
        return row
    return {
        "symbol": _normalized_symbol(symbol, market),
        "market": str(market or "us").lower(),
        "available": False,
        "source": "fundamental_provider_chain",
        "source_label": "FMP / SEC EDGAR 兜底链路",
        "source_chain": ["fmp_structured_fundamentals", "sec_edgar_xbrl"],
        "reason": "financial_period_unknown",
        "score_label": "待补充",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "as_of": "",
        "period_basis": "数据期未知 / 待补充",
        "missing_fields": ["数据期未知"],
        "provider_errors": list(fmp_errors) + list(sec_errors),
    }


def fetch_fundamental_profile(
    symbol: str,
    market: str = "us",
    *,
    fmp_api_key: str | None = None,
    owner_id: str | None = None,
    sec_user_agent: str | None = None,
) -> dict[str, Any]:
    normalized = _normalized_symbol(symbol, market)
    if str(market or "").lower() in {"cn", "hk"}:
        return _fetch_market_fundamental_profile(normalized, market)
    key = _fmp_key(fmp_api_key)
    if not key:
        return _fetch_fundamental_profile_with_sec_fallback(
            normalized,
            market,
            owner_id=owner_id,
            sec_user_agent=sec_user_agent,
            fmp_errors=["fmp_api_key_missing"],
        )
        return {
            "symbol": normalized,
            "market": str(market or "us").lower(),
            "available": False,
            "source": "fmp_structured_fundamentals",
            "reason": "fmp_api_key_missing",
            "score_label": "待补充",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
    provider_symbol = _provider_symbol(normalized)
    raw: dict[str, Any] = {
        "source": "fmp_structured_fundamentals",
        "source_chain": ["fmp_structured_fundamentals"],
    }
    errors: list[str] = []
    for target, endpoint in (
        ("profile", "profile"),
        ("income_statements", "income-statement"),
        ("balance_sheets", "balance-sheet-statement"),
        ("cash_flows", "cash-flow-statement"),
        ("ratios", "ratios"),
    ):
        try:
            statement_args = {"period": "quarter", "limit": 8} if target in {"income_statements", "balance_sheets", "cash_flows"} else {}
            raw[target] = _fmp_get(endpoint, provider_symbol, key, **statement_args)
        except Exception as exc:
            errors.append(f"{target}:{type(exc).__name__}")
    row = score_fundamental_profile(normalized, _normalize_fmp_ttm_raw(raw), market)
    row["provider_errors"] = errors
    if not row.get("available"):
        return _fetch_fundamental_profile_with_sec_fallback(
            normalized,
            market,
            owner_id=owner_id,
            sec_user_agent=sec_user_agent,
            fmp_errors=errors or ["fmp:fundamental_data_incomplete"],
        )
        row["reason"] = "fundamental_data_incomplete" if raw else "fmp_request_failed"
    return row


def _read_cache() -> dict[str, Any]:
    try:
        with open(FUNDAMENTAL_SCORE_CACHE_FILE, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _write_cache(value: dict[str, Any]) -> None:
    directory = os.path.dirname(FUNDAMENTAL_SCORE_CACHE_FILE)
    fd, temporary = tempfile.mkstemp(prefix=".fundamental_scores_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, FUNDAMENTAL_SCORE_CACHE_FILE)
    finally:
        if os.path.exists(temporary):
            try:
                os.remove(temporary)
            except OSError:
                pass


def _cache_attempted_at(row: dict[str, Any]) -> datetime | None:
    value = str(row.get("last_attempted_at") or row.get("generated_at") or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _cache_row_is_fresh(row: dict[str, Any], now: datetime | None = None) -> bool:
    if not bool(row.get("available")):
        return False
    if str((row.get("scoring") or {}).get("method") or "") != FUNDAMENTAL_SCORE_SCHEMA_VERSION:
        return False
    attempted_at = _cache_attempted_at(row)
    if attempted_at is None:
        return False
    reference = now or datetime.now(timezone.utc)
    return (reference - attempted_at).total_seconds() <= FUNDAMENTAL_SCORE_CACHE_TTL_HOURS * 3600


def get_cached_fundamental_scores(
    market: str | None = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    cache = _read_cache()
    rows = cache.get("profiles") if isinstance(cache.get("profiles"), list) else []
    mk = str(market or "").strip().lower()
    owner = str(owner_id or "").strip().lower()
    if owner:
        rows = [
            row
            for row in rows
            if isinstance(row, dict) and str(row.get("owner_id") or "").strip().lower() == owner
        ]
    if mk:
        rows = [row for row in rows if isinstance(row, dict) and str(row.get("market") or "").lower() == mk]
    rows = [row for row in rows if isinstance(row, dict)]
    rows.sort(
        key=lambda row: (
            not bool(row.get("available")),
            -(_num(row.get("fundamental_score")) if _num(row.get("fundamental_score")) is not None else -1.0),
            str(row.get("symbol") or ""),
        )
    )
    return {
        "ok": True,
        "generated_at": cache.get("generated_at"),
        "source": "fundamental_score_cache",
        "owner_id": owner or None,
        "profiles": rows,
        "summary": {
            "total": len(rows),
            "available": sum(1 for row in rows if row.get("available")),
            "pending": sum(1 for row in rows if not row.get("available")),
        },
    }


def refresh_fundamental_scores(
    symbols: list[str],
    market: str = "us",
    *,
    fmp_api_key: str | None = None,
    owner_id: str | None = None,
    sec_user_agent: str | None = None,
    force_refresh: bool = False,
    max_symbols_per_refresh: int | None = None,
) -> dict[str, Any]:
    mk = str(market or "us").strip().lower()
    normalized = []
    seen: set[str] = set()
    for raw in symbols:
        symbol = _normalized_symbol(raw, mk)
        if symbol and symbol not in seen:
            normalized.append(symbol)
            seen.add(symbol)
    normalized = normalized[:30]
    cache = _read_cache()
    owner = str(owner_id or "").strip().lower()
    by_symbol = {
        (str(row.get("owner_id") or "").strip().lower(), str(row.get("symbol") or "").upper()): row
        for row in (cache.get("profiles") if isinstance(cache.get("profiles"), list) else [])
        if isinstance(row, dict)
    }
    incremental_limit = max(1, min(int(max_symbols_per_refresh or INCREMENTAL_REFRESH_BATCH_SIZE), 10))
    refresh_now = datetime.now(timezone.utc)
    cached_available = {
        symbol
        for (cached_owner, symbol), row in by_symbol.items()
        if cached_owner == owner and _cache_row_is_fresh(row, refresh_now)
    }
    candidates = list(normalized) if force_refresh else [symbol for symbol in normalized if symbol not in cached_available]
    order = {symbol: index for index, symbol in enumerate(normalized)}
    candidates.sort(
        key=lambda symbol: (
            0 if (owner, symbol) not in by_symbol else (1 if not bool(by_symbol[(owner, symbol)].get("available")) else 2),
            str(by_symbol.get((owner, symbol), {}).get("last_attempted_at") or ""),
            order.get(symbol, 9999),
        )
    )
    to_refresh = candidates[:incremental_limit]
    attempted_at = refresh_now.isoformat()
    refreshed = (
        _fetch_fundamental_profiles_batch(
            to_refresh,
            mk,
            fmp_api_key=fmp_api_key,
            owner_id=owner,
            sec_user_agent=sec_user_agent,
        )
        if to_refresh
        else []
    )
    for row in refreshed:
        row["owner_id"] = owner
        row_key = (owner, str(row.get("symbol") or "").upper())
        previous = by_symbol.get(row_key, {})
        row["last_attempted_at"] = attempted_at
        row["attempt_count"] = int(previous.get("attempt_count") or 0) + 1
        by_symbol[row_key] = row
    payload = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "profiles": list(by_symbol.values()),
    }
    _write_cache(payload)
    result = get_cached_fundamental_scores(market=mk, owner_id=owner)
    result["refreshed"] = len(refreshed)
    result["requested_symbols"] = to_refresh
    result["eligible_symbols"] = normalized
    result["incremental"] = {
        "enabled": not force_refresh,
        "batch_limit": incremental_limit,
        "skipped_cached": len(cached_available.intersection(normalized)) if not force_refresh else 0,
        "stale_available": sum(
            1
            for symbol in normalized
            if (row := by_symbol.get((owner, symbol))) is not None and bool(row.get("available")) and symbol not in cached_available
        ),
        "remaining_candidates": max(0, len(candidates) - len(to_refresh)),
    }
    return result
