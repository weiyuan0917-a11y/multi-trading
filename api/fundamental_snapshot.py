"""Point-in-time-safe normalization for structured fundamental data.

This module deliberately does not fetch data.  It converts provider payloads
already collected by an adapter into a small, serializable snapshot and makes
the publication/filing boundary explicit.  A reporting-period end is *not* a
publication time: consumers that make historical decisions must use
``safe_metrics`` (or ``is_fundamental_snapshot_available``), not raw metrics.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping


FUNDAMENTAL_SNAPSHOT_SCHEMA_VERSION = "fundamental_point_in_time_v1"


class FundamentalSnapshotError(ValueError):
    """Raised when a point-in-time boundary cannot be parsed."""


_METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "revenue": (
        "revenue", "totalRevenue", "total_revenue", "totalOperatingRevenue",
        "operate_income", "OPERATE_INCOME", "TOTALOPERATEREVE", "TOTAL_OPERATE_INCOME",
        "营业收入", "营业总收入", "主营业务收入",
    ),
    "net_income": (
        "netIncome", "netIncomeLoss", "net_income", "n_income_attr_p", "n_income",
        "HOLDER_PROFIT", "PARENTNETPROFIT", "PARENT_NETPROFIT", "NETPROFIT", "净利润", "归母净利润",
    ),
    "gross_profit": (
        "grossProfit", "gross_profit", "grossprofit", "GROSS_PROFIT", "grossIncome",
        "毛利润", "营业毛利",
    ),
    "gross_margin": (
        "grossMargin", "grossProfitMargin", "gross_margin", "gross_profit_margin",
        "grossProfitRatio", "XSMLL", "毛利率", "销售毛利率",
    ),
    "total_shares": (
        "sharesOutstanding", "totalShares", "total_shares", "totalShare", "total_share",
        "totalShareCapital", "total_share_capital", "TOTAL_SHARES", "TOTAL_SHARE_CAPITAL",
        "总股本", "总股本(股)",
    ),
    "float_shares": (
        "floatShares", "float_shares", "freeFloatShares", "sharesFloat", "floatShare",
        "circulatingShares", "circulating_share", "float_share", "FLOAT_SHARES",
        "CIRCULATING_SHARES", "流通股本", "流通A股", "流通股",
    ),
    "market_cap": (
        "marketCap", "market_cap", "totalMarketCap", "total_market_cap", "marketCapitalization",
        "total_mv", "totalMv", "TOTAL_MARKET_CAP", "总市值",
    ),
    "floating_market_cap": (
        "floatMarketCap", "floatingMarketCap", "float_market_cap", "circulatingMarketCap",
        "float_mv", "circ_mv", "FLOAT_MARKET_CAP", "流通市值",
    ),
    "pe": (
        "pe", "peRatio", "priceEarningsRatio", "trailingPE", "priceToEarningsRatio", "pe_ttm",
        "PE_TTM", "市盈率",
    ),
    "pb": (
        "pb", "pbRatio", "priceToBookRatio", "priceToBook", "pb_ttm", "PB", "市净率",
    ),
    "ps": (
        "ps", "psRatio", "priceToSalesRatio", "priceSalesRatio", "priceToSales", "ps_ttm",
        "市销率",
    ),
    "pcf": (
        "pcf", "priceToCashFlow", "priceToFreeCashFlowsRatio", "priceCashFlowRatio", "市现率",
    ),
    "enterprise_value": (
        "enterpriseValue", "enterprise_value", "EV", "ev", "企业价值",
    ),
    "ev_to_ebitda": (
        "enterpriseValueOverEBITDA", "evToEbitda", "ev_to_ebitda", "EV_EBITDA", "evEbitda",
    ),
}
_INCOME_METRICS = {"revenue", "net_income", "gross_profit", "gross_margin"}
_CAPITALIZATION_METRICS = {"total_shares", "float_shares", "market_cap", "floating_market_cap"}
_VALUATION_METRICS = {"pe", "pb", "ps", "pcf", "enterprise_value", "ev_to_ebitda"}
_REPORT_DATE_KEYS = (
    "as_of", "asOf", "date", "report_date", "reportDate", "end_date", "endDate",
    "period_end", "periodEnd", "fiscalDateEnding", "REPORT_DATE",
)
_FILING_DATE_KEYS = (
    "available_from", "availableFrom", "filing_date", "filingDate", "fillingDate",
    "acceptedDate", "accepted_date", "published_at", "publishedAt", "publication_date",
    "publicationDate", "ann_date", "f_ann_date", "ANN_DATE", "NOTICE_DATE", "UPDATE_DATE",
)
_ROOT_METADATA_KEYS = ("as_of", "asOf", "report_date", "reportDate", "date")
_ROOT_FILING_KEYS = _FILING_DATE_KEYS


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").casefold())


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, Mapping):
        return [dict(value)]
    if isinstance(value, list):
        return [dict(row) for row in value if isinstance(row, Mapping)]
    return []


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip().replace(",", "").replace(" ", "")
        if not text or text.lower() in {"na", "n/a", "none", "null", "-", "--"}:
            return None
        if text.startswith("(") and text.endswith(")"):
            text = "-" + text[1:-1]
        text = text.replace("$", "").replace("¥", "").replace("￥", "")
        try:
            value = float(text)
        except ValueError:
            return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _lookup(row: Mapping[str, Any], aliases: Iterable[str]) -> tuple[float | None, str | None]:
    indexed = {_key(name): (str(name), value) for name, value in row.items()}
    for alias in aliases:
        found = indexed.get(_key(alias))
        if found is None:
            continue
        value = _number(found[1])
        if value is not None:
            return value, found[0]
    return None, None


def _text_lookup(row: Mapping[str, Any], aliases: Iterable[str]) -> tuple[Any, str | None]:
    indexed = {_key(name): (str(name), value) for name, value in row.items()}
    for alias in aliases:
        found = indexed.get(_key(alias))
        if found is not None and found[1] not in (None, ""):
            return found[1], found[0]
    return None, None


def _parse_timestamp(value: Any, *, name: str) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text[:10])
            except ValueError as exc:
                raise FundamentalSnapshotError(f"invalid_{name}") from exc
    else:
        raise FundamentalSnapshotError(f"invalid_{name}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_timestamp(value: datetime | None, original: Any = None) -> str | None:
    if value is None:
        return None
    text = str(original or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return value.date().isoformat()
    return value.isoformat().replace("+00:00", "Z")


def _first_timestamp(row: Mapping[str, Any], keys: Iterable[str], *, name: str) -> tuple[datetime | None, str | None, Any]:
    value, raw_key = _text_lookup(row, keys)
    return _parse_timestamp(value, name=name), raw_key, value


def _report_timestamp(row: Mapping[str, Any]) -> tuple[datetime | None, str | None, Any]:
    return _first_timestamp(row, _REPORT_DATE_KEYS, name="report_date")


def _availability_timestamp(row: Mapping[str, Any]) -> tuple[datetime | None, str | None, Any]:
    return _first_timestamp(row, _FILING_DATE_KEYS, name="available_from")


def _sort_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    def ordering(row: dict[str, Any]) -> tuple[datetime, datetime]:
        report, _, _ = _report_timestamp(row)
        available, _, _ = _availability_timestamp(row)
        return report or datetime.min.replace(tzinfo=timezone.utc), available or datetime.min.replace(tzinfo=timezone.utc)

    return sorted(rows, key=ordering, reverse=True)


def _container_rows(raw: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return a deterministic, source-aware lookup order for common adapters."""

    out: list[tuple[str, dict[str, Any]]] = []
    for key in ("income_statements", "incomeStatements", "income", "statements"):
        for index, row in enumerate(_sort_rows(_rows(raw.get(key)))):
            out.append((f"{key}[{index}]", row))
    for key in ("balance_sheets", "balanceSheets", "balance_sheet"):
        for index, row in enumerate(_sort_rows(_rows(raw.get(key)))):
            out.append((f"{key}[{index}]", row))
    for key in ("valuation", "valuations", "ratios", "profile", "metrics", "quote", "market_data"):
        row = _mapping(raw.get(key))
        if row:
            out.append((key, row))
    out.append(("root", dict(raw)))
    return out


def _metric_row_order(metric: str, containers: list[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
    if metric in _INCOME_METRICS:
        preferred = ("income_statements", "incomeStatements", "income", "statements")
    elif metric in _CAPITALIZATION_METRICS:
        preferred = ("balance_sheets", "balanceSheets", "balance_sheet", "valuation", "profile", "metrics", "root")
    else:
        preferred = ("valuation", "valuations", "ratios", "profile", "metrics", "root")
    return sorted(
        containers,
        key=lambda item: next((index for index, prefix in enumerate(preferred) if item[0].startswith(prefix)), len(preferred)),
    )


def _normalise_margin(value: float | None) -> float | None:
    if value is None:
        return None
    # Provider margins are commonly decimals or percentages.  Values beyond
    # +/-100% are preserved: they may be a valid small-revenue margin instead
    # of a unit conversion problem, and this helper must not invent a scale.
    if 1.0 < abs(value) <= 100.0:
        return value / 100.0
    return value


def _source_chain(raw: Mapping[str, Any]) -> list[str]:
    chain = raw.get("source_chain")
    values = [str(item).strip() for item in chain] if isinstance(chain, list) else []
    source = str(raw.get("source") or "").strip()
    if source and source not in values:
        values.insert(0, source)
    return [value for index, value in enumerate(values) if value and value not in values[:index]]


def _metadata_timestamp(raw: Mapping[str, Any], keys: Iterable[str], *, name: str) -> tuple[datetime | None, str | None, Any]:
    return _first_timestamp(raw, keys, name=name)


def normalize_fundamental_snapshot(
    raw: Mapping[str, Any],
    *,
    symbol: str | None = None,
    market: str | None = None,
) -> dict[str, Any]:
    """Normalize one provider payload without applying a decision-time gate.

    Values remain in the provider's stated currency and scale.  ``field_provenance``
    makes the raw field and nested row used for every normalized metric auditable.
    """

    if not isinstance(raw, Mapping):
        raise FundamentalSnapshotError("fundamental_payload_must_be_object")
    payload = dict(raw)
    containers = _container_rows(payload)
    metrics: dict[str, float | None] = {name: None for name in _METRIC_ALIASES}
    provenance: dict[str, dict[str, Any]] = {}
    report_dates: list[tuple[datetime, Any]] = []
    availability_dates: list[tuple[datetime, Any]] = []

    root_report, root_report_key, root_report_raw = _metadata_timestamp(payload, _ROOT_METADATA_KEYS, name="as_of")
    root_available, root_available_key, root_available_raw = _metadata_timestamp(payload, _ROOT_FILING_KEYS, name="available_from")
    if root_report is not None:
        report_dates.append((root_report, root_report_raw))
    if root_available is not None:
        availability_dates.append((root_available, root_available_raw))

    for metric, aliases in _METRIC_ALIASES.items():
        for path, row in _metric_row_order(metric, containers):
            value, raw_key = _lookup(row, aliases)
            if value is None:
                continue
            if metric == "gross_margin":
                value = _normalise_margin(value)
            metrics[metric] = value
            report, report_key, report_raw = _report_timestamp(row)
            available, available_key, available_raw = _availability_timestamp(row)
            if report is not None:
                report_dates.append((report, report_raw))
            if available is not None:
                availability_dates.append((available, available_raw))
            provenance[metric] = {
                "path": path,
                "raw_field": raw_key,
                "report_date": _format_timestamp(report, report_raw),
                "available_from": _format_timestamp(available, available_raw),
            }
            break

    if metrics["gross_margin"] is None and metrics["gross_profit"] is not None and metrics["revenue"] not in (None, 0.0):
        metrics["gross_margin"] = float(metrics["gross_profit"]) / float(metrics["revenue"])
        provenance["gross_margin"] = {
            "path": "derived",
            "raw_field": None,
            "derived_from": ["gross_profit", "revenue"],
            "report_date": None,
            "available_from": None,
        }

    as_of_dt, as_of_raw = max(report_dates, key=lambda item: item[0]) if report_dates else (None, None)
    available_dt, available_raw = max(availability_dates, key=lambda item: item[0]) if availability_dates else (None, None)
    filing_dt, filing_key, filing_raw = _metadata_timestamp(payload, ("filing_date", "filingDate", "fillingDate", "acceptedDate", "accepted_date", "ann_date", "f_ann_date", "ANN_DATE", "NOTICE_DATE"), name="filing_date")
    if filing_dt is None and available_dt is not None:
        filing_dt, filing_raw = available_dt, available_raw

    valuation = {name: metrics[name] for name in sorted(_VALUATION_METRICS) if metrics[name] is not None}
    capitalisation = {name: metrics[name] for name in sorted(_CAPITALIZATION_METRICS) if metrics[name] is not None}
    financials = {name: metrics[name] for name in sorted(_INCOME_METRICS) if metrics[name] is not None}
    missing = [name for name, value in metrics.items() if value is None]
    return {
        "schema_version": FUNDAMENTAL_SNAPSHOT_SCHEMA_VERSION,
        "symbol": str(symbol if symbol is not None else payload.get("symbol") or payload.get("ticker") or "").strip().upper(),
        "market": str(market if market is not None else payload.get("market") or "").strip().lower(),
        "source": str(payload.get("source") or "").strip(),
        "source_chain": _source_chain(payload),
        "data_currency": str(payload.get("data_currency") or payload.get("currency") or "").strip(),
        "period_basis": str(payload.get("period_basis") or "").strip(),
        "as_of": _format_timestamp(as_of_dt, as_of_raw),
        "filing_date": _format_timestamp(filing_dt, filing_raw),
        "available_from": _format_timestamp(available_dt, available_raw),
        "metrics": metrics,
        "financials": financials,
        "capitalization": capitalisation,
        "valuation": valuation,
        "field_provenance": provenance,
        "missing_fields": missing,
        "metadata_provenance": {
            "as_of_raw_field": root_report_key,
            "available_from_raw_field": root_available_key,
            "filing_date_raw_field": filing_key,
        },
    }


def fundamental_snapshot_availability(
    snapshot: Mapping[str, Any],
    *,
    decision_at: date | datetime | str | None = None,
    as_of: date | datetime | str | None = None,
) -> dict[str, Any]:
    """Return the point-in-time availability decision for a normalized snapshot.

    ``as_of`` is retained as a user-friendly alias for ``decision_at``.  When
    only dates are supplied, comparison is date-granular and inclusive.
    """

    if decision_at is not None and as_of is not None:
        raise FundamentalSnapshotError("decision_at_and_as_of_are_mutually_exclusive")
    decision_raw = decision_at if decision_at is not None else as_of
    report_dt = _parse_timestamp(snapshot.get("as_of"), name="snapshot_as_of")
    filing_dt = _parse_timestamp(snapshot.get("filing_date"), name="filing_date")
    available_dt = _parse_timestamp(snapshot.get("available_from"), name="available_from")
    decision_dt = _parse_timestamp(decision_raw, name="decision_at")
    result = {
        "decision_at": _format_timestamp(decision_dt, decision_raw),
        "as_of": snapshot.get("as_of"),
        "filing_date": snapshot.get("filing_date"),
        "available_from": snapshot.get("available_from"),
        "available": None,
        "status": "not_checked",
        "reason": "decision_at_not_supplied",
    }
    if decision_dt is None:
        return result
    if available_dt is None:
        result.update({"available": False, "status": "unavailable", "reason": "available_from_missing"})
        return result
    if report_dt is not None and report_dt > decision_dt:
        result.update({"available": False, "status": "future_data_rejected", "reason": "reporting_period_after_decision"})
        return result
    if available_dt > decision_dt:
        result.update({"available": False, "status": "future_data_rejected", "reason": "available_from_after_decision"})
        return result
    if filing_dt is not None and filing_dt > decision_dt:
        result.update({"available": False, "status": "future_data_rejected", "reason": "filing_date_after_decision"})
        return result
    result.update({"available": True, "status": "available", "reason": "available_at_decision"})
    return result


def build_point_in_time_fundamental_snapshot(
    raw: Mapping[str, Any],
    *,
    decision_at: date | datetime | str | None = None,
    as_of: date | datetime | str | None = None,
    symbol: str | None = None,
    market: str | None = None,
) -> dict[str, Any]:
    """Normalize a payload and explicitly gate it for the requested decision time."""

    snapshot = normalize_fundamental_snapshot(raw, symbol=symbol, market=market)
    availability = fundamental_snapshot_availability(snapshot, decision_at=decision_at, as_of=as_of)
    safe_metrics = dict(snapshot["metrics"]) if availability["available"] is True else {}
    return {
        **snapshot,
        "availability": availability,
        "available": availability["available"],
        "reason": availability["reason"],
        "safe_metrics": safe_metrics,
    }


def select_point_in_time_fundamental_snapshot(
    candidates: Iterable[Mapping[str, Any]],
    *,
    decision_at: date | datetime | str,
    symbol: str | None = None,
    market: str | None = None,
) -> dict[str, Any]:
    """Select the newest candidate published by ``decision_at``.

    Future candidates are inspected only to record rejection counts; their
    normalized values are never returned in ``safe_metrics``.
    """

    normalized: list[dict[str, Any]] = []
    rejected: list[dict[str, str | None]] = []
    for raw in candidates:
        snapshot = build_point_in_time_fundamental_snapshot(
            raw, decision_at=decision_at, symbol=symbol, market=market
        )
        if snapshot["available"] is True:
            normalized.append(snapshot)
        else:
            rejected.append(
                {
                    "as_of": snapshot.get("as_of"),
                    "available_from": snapshot.get("available_from"),
                    "reason": snapshot.get("reason"),
                }
            )
    if normalized:
        def rank(snapshot: dict[str, Any]) -> tuple[datetime, datetime]:
            available = _parse_timestamp(snapshot.get("available_from"), name="available_from")
            report = _parse_timestamp(snapshot.get("as_of"), name="snapshot_as_of")
            floor = datetime.min.replace(tzinfo=timezone.utc)
            return available or floor, report or floor

        selected = max(normalized, key=rank)
        return {
            **selected,
            "candidate_count": len(normalized) + len(rejected),
            "rejected_candidate_count": len(rejected),
            "rejected_candidates": rejected,
        }
    decision = _parse_timestamp(decision_at, name="decision_at")
    availability = {
        "decision_at": _format_timestamp(decision, decision_at),
        "as_of": None,
        "filing_date": None,
        "available_from": None,
        "available": False,
        "status": "future_data_rejected" if any(row["reason"] and "after_decision" in row["reason"] for row in rejected) else "unavailable",
        "reason": "no_snapshot_available_at_decision",
    }
    return {
        "schema_version": FUNDAMENTAL_SNAPSHOT_SCHEMA_VERSION,
        "symbol": str(symbol or "").strip().upper(),
        "market": str(market or "").strip().lower(),
        "as_of": None,
        "filing_date": None,
        "available_from": None,
        "metrics": {},
        "financials": {},
        "capitalization": {},
        "valuation": {},
        "field_provenance": {},
        "missing_fields": list(_METRIC_ALIASES),
        "availability": availability,
        "available": False,
        "reason": availability["reason"],
        "safe_metrics": {},
        "candidate_count": len(rejected),
        "rejected_candidate_count": len(rejected),
        "rejected_candidates": rejected,
    }


# Compact aliases make the helper convenient for new call sites without tying
# them to the implementation-oriented function names above.
build_fundamental_snapshot = build_point_in_time_fundamental_snapshot
is_fundamental_snapshot_available = fundamental_snapshot_availability

