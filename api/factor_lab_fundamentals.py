"""Point-in-time fundamental data support for Factor Lab.

This module intentionally does *not* reuse ``.auto_trader_fundamental_scores``.
That cache is a current research snapshot and therefore is useful for a live
research card, but it is not safe to replay in a historical factor backtest.

The contract here stores the reporting period, filing date, source evidence and
the conservative first session at which a value may be used.  A report is never
made visible merely because its financial period ended.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from api.fundamental_snapshot import normalize_fundamental_snapshot


PIT_SCHEMA_VERSION = "factor_lab_pit_v1"
PIT_AVAILABILITY_POLICY = "next_completed_market_session_after_filing"

# These fields are deliberately explicit.  A provider may supply more facts,
# but only a field in this allow-list can become a Factor Lab input.
PIT_VALUE_FIELDS = {
    "revenue_ttm",
    "net_income_ttm",
    "gross_profit_ttm",
    "operating_income_ttm",
    "free_cash_flow_ttm",
    "total_equity",
    "total_debt",
    "shares_outstanding",
    "float_shares_outstanding",
    "public_float_value",
    "market_cap",
    "float_market_cap",
    "pe_ttm",
    "pb",
    "ps_ttm",
    "net_margin_ttm",
    "gross_margin_ttm",
    "operating_margin_ttm",
    "revenue_growth_yoy",
    "earnings_growth_yoy",
    "roe_ttm",
    "debt_to_equity",
    "fcf_margin_ttm",
}

# ``fundamental_metric`` is intentionally limited to these well-defined
# cross-sectional signals.  More complex accounting transformations should be
# added only alongside source-specific tests and a documented point-in-time
# definition.
SUPPORTED_PIT_METRICS = {
    "net_margin_ttm": {
        "label": "TTM 净利率",
        "direction": 1,
        "required_fields": ("net_margin_ttm",),
    },
    "gross_margin_ttm": {
        "label": "TTM 毛利率",
        "direction": 1,
        "required_fields": ("gross_margin_ttm",),
    },
    "operating_margin_ttm": {
        "label": "TTM 营业利润率",
        "direction": 1,
        "required_fields": ("operating_margin_ttm",),
    },
    "revenue_growth_yoy": {
        "label": "TTM 营收同比",
        "direction": 1,
        "required_fields": ("revenue_growth_yoy",),
    },
    "earnings_growth_yoy": {
        "label": "TTM 净利润同比",
        "direction": 1,
        "required_fields": ("earnings_growth_yoy",),
    },
    "market_cap": {
        "label": "总市值",
        # Size has no universally correct long/short sign.  The proposal has a
        # direction field so the researcher must make that economic choice.
        "direction": 1,
        "required_fields": ("market_cap",),
    },
    "float_market_cap": {
        "label": "流通市值",
        "direction": 1,
        "required_fields": ("float_market_cap",),
    },
    "pe_ttm": {
        "label": "TTM 市盈率",
        "direction": -1,
        "required_fields": ("pe_ttm",),
    },
    "pb": {
        "label": "市净率",
        "direction": -1,
        "required_fields": ("pb",),
    },
    "ps_ttm": {
        "label": "TTM 市销率",
        "direction": -1,
        "required_fields": ("ps_ttm",),
    },
}

_POSITIVE_ONLY_FIELDS = {
    "revenue_ttm",
    "gross_profit_ttm",
    "total_equity",
    "shares_outstanding",
    "float_shares_outstanding",
    "public_float_value",
    "market_cap",
    "float_market_cap",
    "pe_ttm",
    "pb",
    "ps_ttm",
}


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _date_text(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return pd.Timestamp(text).date().isoformat()
    except (TypeError, ValueError):
        return ""


def _normalized_symbol(value: Any, market: str) -> str:
    symbol = str(value or "").strip().upper()
    if not symbol:
        return ""
    if "." in symbol:
        return symbol
    suffix = {"us": ".US", "hk": ".HK", "cn": ".SH"}.get(str(market or "").lower(), "")
    return f"{symbol}{suffix}" if suffix else symbol


def _canonical_values(raw: dict[str, Any]) -> dict[str, float]:
    source = raw.get("values") if isinstance(raw.get("values"), dict) else raw
    values: dict[str, float] = {}
    for field in PIT_VALUE_FIELDS:
        value = _number(source.get(field)) if isinstance(source, dict) else None
        if value is not None:
            if field in {"net_margin_ttm", "gross_margin_ttm", "operating_margin_ttm"} and 1.0 < abs(value) <= 100.0:
                value /= 100.0
            values[field] = value

    # Reuse the shared provider-alias normalizer for raw financial payloads.
    # ``values`` remains the authoritative PIT envelope when callers already
    # supplied canonical fields; aliases only fill fields that are absent.
    if isinstance(source, dict):
        try:
            payload = {**raw, **source}
            normalized = normalize_fundamental_snapshot(payload)
            metrics = normalized.get("metrics") if isinstance(normalized, dict) else {}
            aliases = {
                "revenue_ttm": "revenue",
                "net_income_ttm": "net_income",
                "gross_profit_ttm": "gross_profit",
                "gross_margin_ttm": "gross_margin",
                "shares_outstanding": "total_shares",
                "float_shares_outstanding": "float_shares",
                "market_cap": "market_cap",
                "float_market_cap": "floating_market_cap",
                "pe_ttm": "pe",
                "pb": "pb",
                "ps_ttm": "ps",
            }
            for target, source_name in aliases.items():
                if target in values:
                    continue
                value = _number(metrics.get(source_name)) if isinstance(metrics, dict) else None
                if value is not None:
                    values[target] = value
        except Exception:
            # Alias normalization is additive; malformed optional provider
            # metadata must not erase already-canonical PIT values.
            pass
    return values


def normalize_pit_observation(
    raw: dict[str, Any],
    *,
    market: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one PIT observation without silently inventing a known date."""

    if not isinstance(raw, dict):
        return None, "observation_not_object"
    symbol = _normalized_symbol(raw.get("symbol"), market)
    period_end = _date_text(raw.get("period_end") or raw.get("periodEnd") or raw.get("as_of") or raw.get("date"))
    filed_at = _date_text(
        raw.get("filed_at")
        or raw.get("filing_date")
        or raw.get("filingDate")
        or raw.get("available_from")
        or raw.get("availableFrom")
        or raw.get("available_at")
        or raw.get("known_from")
        or raw.get("published_at")
    )
    values = _canonical_values(raw)
    if not symbol:
        return None, "symbol_missing"
    if not period_end:
        return None, "period_end_missing"
    if not filed_at:
        # Requiring a filing/known date is the core anti-look-ahead rule.
        return None, "filing_date_missing"
    if not values:
        return None, "pit_values_missing"
    return {
        "symbol": symbol,
        "market": str(market or "").lower(),
        "period_end": period_end,
        "as_of": period_end,
        "filed_at": filed_at,
        "filing_date": filed_at,
        "available_at": filed_at,
        "available_from": filed_at,
        "revision_id": str(raw.get("revision_id") or raw.get("accession") or raw.get("source_document_id") or filed_at)[:160],
        "source": str(raw.get("source") or "unknown_pit_source")[:120],
        "source_document_id": str(raw.get("source_document_id") or raw.get("accession") or "")[:240],
        "currency": str(raw.get("currency") or "")[:16],
        "unit": str(raw.get("unit") or "")[:80],
        "values": values,
        "metadata": {
            key: raw[key]
            for key in ("sic", "sic_description", "industry", "sector")
            if raw.get(key) not in (None, "")
        },
    }, None


def _add_growth_values(observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Derive YoY growth from already PIT-safe TTM observations.

    The result is attached only to the current event and therefore starts at
    that event's filing date.  It never changes old dates after a revision.
    """

    by_symbol: dict[str, list[dict[str, Any]]] = {}
    for observation in observations:
        by_symbol.setdefault(str(observation["symbol"]), []).append(observation)
    enriched: list[dict[str, Any]] = []
    for rows in by_symbol.values():
        rows = sorted(rows, key=lambda row: (str(row["period_end"]), str(row["filed_at"]), str(row["revision_id"])))
        # Keep every disclosed version.  A later-period filing must only use
        # the latest prior-period version that was already public at that
        # filing date; otherwise a late amendment could leak into history.
        prior_by_period: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            item = {**row, "values": dict(row["values"])}
            period = pd.Timestamp(str(row["period_end"]))
            previous_cutoff = period - pd.DateOffset(years=1)
            filed_at = str(row["filed_at"])
            candidates: list[dict[str, Any]] = []
            for end, versions in prior_by_period.items():
                if abs((pd.Timestamp(end) - previous_cutoff).days) > 45:
                    continue
                eligible = [
                    previous for previous in versions
                    if str(previous.get("filed_at") or "") <= filed_at
                ]
                if eligible:
                    candidates.append(
                        max(
                            eligible,
                            key=lambda entry: (
                                str(entry.get("filed_at") or ""),
                                str(entry.get("revision_id") or ""),
                            ),
                        )
                    )
            if candidates:
                previous = max(
                    candidates,
                    key=lambda entry: (
                        str(entry.get("period_end") or ""),
                        str(entry.get("filed_at") or ""),
                        str(entry.get("revision_id") or ""),
                    ),
                )
                for current_field, target_field in (
                    ("revenue_ttm", "revenue_growth_yoy"),
                    ("net_income_ttm", "earnings_growth_yoy"),
                ):
                    current = _number(item["values"].get(current_field))
                    base = _number((previous.get("values") or {}).get(current_field))
                    if current is not None and base is not None and abs(base) > 1e-12:
                        item["values"].setdefault(target_field, round(current / abs(base) - 1.0, 10))
            # Keep the most recently filed version for future comparisons.  A
            # revision remains a separate current event, not a backfill.
            prior_by_period.setdefault(str(item["period_end"]), []).append(item)
            enriched.append(item)
    return enriched


def _derive_ratio_panels(panels: dict[str, pd.DataFrame]) -> None:
    def ratio(target: str, numerator: str, denominator: str) -> None:
        if numerator not in panels or denominator not in panels:
            return
        numerator_frame = panels[numerator]
        denominator_frame = panels[denominator].replace(0.0, np.nan)
        derived = numerator_frame.div(denominator_frame).replace([np.inf, -np.inf], np.nan)
        if target in panels:
            panels[target] = panels[target].combine_first(derived)
        else:
            panels[target] = derived

    ratio("net_margin_ttm", "net_income_ttm", "revenue_ttm")
    ratio("gross_margin_ttm", "gross_profit_ttm", "revenue_ttm")
    ratio("operating_margin_ttm", "operating_income_ttm", "revenue_ttm")
    ratio("fcf_margin_ttm", "free_cash_flow_ttm", "revenue_ttm")
    ratio("roe_ttm", "net_income_ttm", "total_equity")
    ratio("debt_to_equity", "total_debt", "total_equity")


def _first_session_after(sessions: pd.DatetimeIndex, value: str) -> pd.Timestamp | None:
    if not len(sessions):
        return None
    day = pd.Timestamp(value).normalize()
    index = int(sessions.searchsorted(day, side="right"))
    return pd.Timestamp(sessions[index]) if index < len(sessions) else None


def _field_is_valid(field: str, values: pd.DataFrame) -> pd.DataFrame:
    numeric = values.apply(pd.to_numeric, errors="coerce").replace([np.inf, -np.inf], np.nan)
    return numeric.notna() & (numeric > 0.0 if field in _POSITIVE_ONLY_FIELDS else True)


def build_pit_fundamental_panels(
    *,
    snapshot: dict[str, Any] | None,
    market: str,
    symbols: list[str],
    sessions: pd.DatetimeIndex,
    close_prices: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Turn a frozen PIT snapshot into daily panels indexed by market sessions.

    Values become visible on the first completed session *after* their filing
    date.  This conservative convention works even when a provider does not
    provide an intraday filing timestamp.
    """

    canonical_symbols = [_normalized_symbol(symbol, market) for symbol in symbols]
    canonical_symbols = list(dict.fromkeys(symbol for symbol in canonical_symbols if symbol))
    empty = {
        "snapshot": {},
        "panels": {},
        "fields": {},
        "diagnostics": {
            "status": "blocked",
            "reason": "pit_snapshot_not_selected",
            "availability_policy": PIT_AVAILABILITY_POLICY,
            "observation_count": 0,
            "accepted_observation_count": 0,
            "rejected_observations": {},
        },
    }
    if not snapshot:
        return empty
    if str(snapshot.get("market") or "").lower() != str(market).lower():
        empty["diagnostics"] = {
            **empty["diagnostics"],
            "reason": "pit_snapshot_market_mismatch",
            "snapshot_id": snapshot.get("snapshot_id"),
        }
        return empty

    raw_rows = snapshot.get("observations") if isinstance(snapshot.get("observations"), list) else []
    observations: list[dict[str, Any]] = []
    rejected: Counter[str] = Counter()
    for raw in raw_rows:
        observation, reason = normalize_pit_observation(raw, market=market)
        if observation is None:
            rejected[str(reason or "invalid_observation")] += 1
            continue
        if observation["symbol"] in canonical_symbols:
            observations.append(observation)
    observations = _add_growth_values(observations)

    panels: dict[str, pd.DataFrame] = {}
    source_counts: Counter[str] = Counter()
    delayed = 0
    for field in PIT_VALUE_FIELDS:
        event_matrix = pd.DataFrame(np.nan, index=sessions, columns=canonical_symbols, dtype=float)
        for observation in sorted(
            observations,
            key=lambda row: (str(row["filed_at"]), str(row["period_end"]), str(row["revision_id"])),
        ):
            value = _number((observation.get("values") or {}).get(field))
            if value is None:
                continue
            effective = _first_session_after(sessions, str(observation["available_at"]))
            if effective is None:
                continue
            delayed += 1
            event_matrix.at[effective, str(observation["symbol"])] = value
            source_counts[str(observation["source"])] += 1
        if event_matrix.notna().any().any():
            panels[field] = event_matrix.ffill().replace([np.inf, -np.inf], np.nan)
    _derive_ratio_panels(panels)

    # SEC Company Facts generally provides historical shares outstanding but
    # not a historical market-cap series.  Derive total market cap only from
    # the same-date daily close and the shares panel whose availability is
    # already delayed until the filing becomes public.  Never use a current
    # quote or today's share count to backfill an old date.
    if "shares_outstanding" in panels and isinstance(close_prices, pd.DataFrame):
        shares = panels["shares_outstanding"].reindex(index=sessions, columns=canonical_symbols)
        closes = close_prices.reindex(index=sessions, columns=canonical_symbols)
        derived_market_cap = shares.mul(closes).replace([np.inf, -np.inf], np.nan)
        existing = panels.get("market_cap")
        panels["market_cap"] = (
            existing.reindex(index=sessions, columns=canonical_symbols).combine_first(derived_market_cap)
            if isinstance(existing, pd.DataFrame)
            else derived_market_cap
        )

    field_rows: dict[str, dict[str, Any]] = {}
    for field in sorted(set(SUPPORTED_PIT_METRICS) | PIT_VALUE_FIELDS):
        panel = panels.get(field)
        if panel is None or panel.empty:
            field_rows[field] = {
                "available": False,
                "status": "blocked",
                "coverage": 0.0,
                "usable_symbol_count": 0,
                "requested_symbol_count": len(canonical_symbols),
                "reason": "pit_field_not_present_in_frozen_snapshot",
            }
            continue
        mask = _field_is_valid(field, panel)
        usable = [symbol for symbol in panel.columns if bool(mask[symbol].any())]
        common = mask.sum(axis=1) >= 3
        first = common[common].index[0] if bool(common.any()) else None
        last = common[common].index[-1] if bool(common.any()) else None
        cells = int(mask.size)
        coverage = float(mask.to_numpy(dtype=float).sum()) / cells if cells else 0.0
        is_available = len(usable) >= 3 and bool(common.any())
        field_rows[field] = {
            "available": is_available,
            "status": "computable" if is_available else "blocked",
            "coverage": round(coverage, 8),
            "usable_symbol_count": len(usable),
            "requested_symbol_count": len(canonical_symbols),
            "common_calendar_rows": int(common.sum()),
            "first_available_date": first.date().isoformat() if first is not None else None,
            "last_available_date": last.date().isoformat() if last is not None else None,
            "reason": None if is_available else "pit_cross_section_coverage_below_three_symbols",
        }

    has_panel = bool(panels)
    diagnostics = {
        "status": "computable" if observations and has_panel else "blocked",
        "reason": (
            None
            if observations and has_panel
            else str(snapshot.get("reason") or (
                "pit_observations_outside_requested_session_range" if observations else "pit_snapshot_has_no_usable_observations"
            ))
        ),
        "snapshot_id": snapshot.get("snapshot_id"),
        "artifact_hash": snapshot.get("artifact_hash"),
        "version": snapshot.get("version") or PIT_SCHEMA_VERSION,
        "market": market,
        "availability_policy": PIT_AVAILABILITY_POLICY,
        "generated_at": snapshot.get("generated_at"),
        "observation_count": len(raw_rows),
        "accepted_observation_count": len(observations),
        "rejected_observations": dict(sorted(rejected.items())),
        "delayed_observation_count": delayed,
        "sources": dict(sorted(source_counts.items())),
    }
    return {"snapshot": snapshot, "panels": panels, "fields": field_rows, "diagnostics": diagnostics}


class FactorLabFundamentalStore:
    """Owner-scoped immutable PIT snapshot storage beside Factor Lab snapshots."""

    def __init__(self, root: str | Path):
        self.root = Path(root) / "fundamentals"

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        try:
            with path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else None
        except Exception:
            return None

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".factor_pit_", suffix=".json", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
                handle.write("\n")
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                try:
                    os.remove(temporary)
                except OSError:
                    pass

    def latest(self, market: str) -> dict[str, Any] | None:
        return self._read_json(self.root / f"latest.{str(market).lower()}.json")

    def get(self, market: str, snapshot_id: str) -> dict[str, Any] | None:
        safe = str(snapshot_id or "").strip()
        if not safe or "/" in safe or "\\" in safe or ".." in safe:
            return None
        return self._read_json(self.root / "snapshots" / str(market).lower() / f"{safe}.json")

    def save(
        self,
        *,
        market: str,
        observations: list[dict[str, Any]],
        provider_diagnostics: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        mk = str(market or "").lower()
        if mk not in {"us", "hk", "cn"}:
            raise ValueError("pit_invalid_market")
        accepted: list[dict[str, Any]] = []
        rejected: Counter[str] = Counter()
        for raw in observations:
            normalized, reason = normalize_pit_observation(raw, market=mk)
            if normalized is None:
                rejected[str(reason or "invalid_observation")] += 1
            else:
                accepted.append(normalized)
        accepted = _add_growth_values(accepted)
        accepted.sort(
            key=lambda row: (
                str(row.get("symbol") or ""),
                str(row.get("period_end") or ""),
                str(row.get("filed_at") or ""),
                str(row.get("revision_id") or ""),
            )
        )
        moment = now or datetime.now(timezone.utc)
        stable_payload = {
            "version": PIT_SCHEMA_VERSION,
            "market": mk,
            "availability_policy": PIT_AVAILABILITY_POLICY,
            "observations": accepted,
            "provider_diagnostics": provider_diagnostics or {},
        }
        artifact_hash = hashlib.sha256(
            json.dumps(stable_payload, ensure_ascii=True, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        snapshot_id = f"fpf-{moment.strftime('%Y%m%d%H%M%S')}-{artifact_hash[:10]}"
        snapshot = {
            **stable_payload,
            "snapshot_id": snapshot_id,
            "artifact_hash": artifact_hash,
            "generated_at": moment.isoformat(),
            "summary": {
                "input_observation_count": len(observations),
                "accepted_observation_count": len(accepted),
                "rejected_observations": dict(sorted(rejected.items())),
                "symbol_count": len({str(row["symbol"]) for row in accepted}),
            },
        }
        self._write_json(self.root / "snapshots" / mk / f"{snapshot_id}.json", snapshot)
        self._write_json(self.root / f"latest.{mk}.json", snapshot)
        return snapshot


def _sec_value_rows(taxonomy: dict[str, Any], concepts: tuple[str, ...], unit: str) -> list[dict[str, Any]]:
    """Use SEC facts without collapsing later amendments into older filings."""

    rows: list[dict[str, Any]] = []
    for concept in concepts:
        fact = taxonomy.get(concept) if isinstance(taxonomy, dict) else None
        units = fact.get("units") if isinstance(fact, dict) else None
        values = units.get(unit) if isinstance(units, dict) else None
        for value in values if isinstance(values, list) else []:
            if not isinstance(value, dict):
                continue
            number = _number(value.get("val"))
            end = _date_text(value.get("end"))
            filed = _date_text(value.get("filed"))
            if number is None or not end or not filed:
                continue
            rows.append({
                "end": end,
                "filed": filed,
                "value": number,
                "form": str(value.get("form") or ""),
                "accn": str(value.get("accn") or ""),
            })
    return rows


def _sec_monetary_unit(gaap: dict[str, Any], concepts: tuple[str, ...]) -> str:
    units: set[str] = set()
    for concept in concepts:
        fact = gaap.get(concept) if isinstance(gaap, dict) else None
        raw_units = fact.get("units") if isinstance(fact, dict) else None
        for unit in raw_units if isinstance(raw_units, dict) else []:
            cleaned = str(unit or "").upper()
            if len(cleaned) == 3 and cleaned.isalpha():
                units.add(cleaned)
    if "USD" in units:
        return "USD"
    return sorted(units)[0] if units else "USD"


def _sec_quarter_rows(
    taxonomy: dict[str, Any], concepts: tuple[str, ...], unit: str
) -> dict[str, dict[str, Any]]:
    """Delegate SEC cumulative-quarter normalization to the existing audited helper."""

    try:
        from api.fundamental_scoring import _sec_flow_quarters  # local import avoids a broad startup dependency

        return _sec_flow_quarters(taxonomy, concepts, unit=unit)
    except Exception:
        return {}


def _latest_fact_at_or_before(rows: list[dict[str, Any]], end: str, filed_at: str) -> float | None:
    candidates = [
        row for row in rows
        if str(row.get("end") or "") <= end and str(row.get("filed") or "") <= filed_at
    ]
    if not candidates:
        return None
    return _number(sorted(candidates, key=lambda row: (str(row["end"]), str(row["filed"])))[-1].get("value"))


def _latest_fact_filed_on_or_before(rows: list[dict[str, Any]], filed_at: str) -> float | None:
    """Select a stock-count fact by filing date, not report-period end.

    ``dei:EntityCommonStockSharesOutstanding`` commonly uses the filing date
    as its ``end`` value, so requiring ``end <= period_end`` would discard
    otherwise valid point-in-time share counts.
    """

    candidates = [row for row in rows if str(row.get("filed") or "") <= str(filed_at or "")]
    if not candidates:
        return None
    selected = sorted(candidates, key=lambda row: (str(row.get("filed") or ""), str(row.get("end") or "")))[-1]
    return _number(selected.get("value"))


def collect_us_sec_pit_observations(
    *,
    symbols: list[str],
    sec_user_agent: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Collect US quarterly PIT observations from SEC Company Facts.

    SEC is used only when an explicit contact-bearing User-Agent is configured.
    It is a manual refresh path, never an automatic side effect of a factor run.
    """

    if not str(sec_user_agent or "").strip():
        return [], {
            "status": "blocked",
            "reason": "sec_edgar_user_agent_missing",
            "provider": "sec_edgar_xbrl",
        }
    try:
        from api.fundamental_scoring import _sec_get_json, _sec_ticker_cik
    except Exception as exc:  # pragma: no cover - import failure is diagnostic only
        return [], {"status": "blocked", "reason": f"sec_edgar_import:{type(exc).__name__}", "provider": "sec_edgar_xbrl"}

    observations: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    revenue_concepts = (
        "Revenues",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "SalesRevenueNet",
        "SalesRevenueGoodsNet",
    )
    income_concepts = ("NetIncomeLoss", "ProfitLoss")
    gross_concepts = ("GrossProfit",)
    for symbol in symbols:
        normalized = _normalized_symbol(symbol, "us")
        ticker = normalized[:-3] if normalized.endswith(".US") else normalized
        try:
            cik = _sec_ticker_cik(ticker, sec_user_agent=sec_user_agent)
            if not cik:
                errors[normalized] = "sec_edgar_ticker_cik_not_found"
                continue
            payload = _sec_get_json(
                f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
                user_agent=sec_user_agent,
            )
            facts = payload.get("facts") if isinstance(payload, dict) else {}
            gaap = facts.get("us-gaap") if isinstance(facts, dict) else {}
            dei = facts.get("dei") if isinstance(facts, dict) else {}
            if not isinstance(gaap, dict):
                errors[normalized] = "sec_edgar_companyfacts_missing"
                continue
            unit = _sec_monetary_unit(gaap, revenue_concepts)
            revenue = _sec_quarter_rows(gaap, revenue_concepts, unit)
            net_income = _sec_quarter_rows(gaap, income_concepts, unit)
            gross_profit = _sec_quarter_rows(gaap, gross_concepts, unit)
            ends = sorted(set(revenue).intersection(net_income))
            equity_rows = _sec_value_rows(
                gaap,
                ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
                unit,
            )
            shares_rows = _sec_value_rows(dei if isinstance(dei, dict) else {}, ("EntityCommonStockSharesOutstanding",), "shares")
            public_float_rows = _sec_value_rows(dei if isinstance(dei, dict) else {}, ("EntityPublicFloat",), unit)
            sic = payload.get("sic") if isinstance(payload, dict) else None
            sic_description = payload.get("sicDescription") if isinstance(payload, dict) else None
            for index in range(3, len(ends)):
                ttm_ends = ends[index - 3:index + 1]
                revenue_values = [
                    _number(revenue[end].get("value")) for end in ttm_ends
                ]
                income_values = [
                    _number(net_income[end].get("value")) for end in ttm_ends
                ]
                if any(value is None for value in revenue_values + income_values):
                    continue
                current_end = ttm_ends[-1]
                filing_dates = [str(revenue[end].get("filed") or "") for end in ttm_ends] + [
                    str(net_income[end].get("filed") or "") for end in ttm_ends
                ]
                filed_at = max(filing_dates)
                gross_values = [_number(gross_profit.get(end, {}).get("value")) for end in ttm_ends]
                values: dict[str, float] = {
                    "revenue_ttm": float(sum(value for value in revenue_values if value is not None)),
                    "net_income_ttm": float(sum(value for value in income_values if value is not None)),
                }
                if all(value is not None for value in gross_values):
                    values["gross_profit_ttm"] = float(sum(value for value in gross_values if value is not None))
                equity = _latest_fact_at_or_before(equity_rows, current_end, filed_at)
                if equity is not None:
                    values["total_equity"] = equity
                shares = _latest_fact_filed_on_or_before(shares_rows, filed_at)
                if shares is not None:
                    values["shares_outstanding"] = shares
                public_float = _latest_fact_filed_on_or_before(public_float_rows, filed_at)
                if public_float is not None:
                    values["public_float_value"] = public_float
                observations.append({
                    "symbol": normalized,
                    "period_end": current_end,
                    "filed_at": filed_at,
                    "source": "sec_edgar_xbrl",
                    "source_document_id": f"CIK{cik}:{current_end}:{filed_at}",
                    "revision_id": f"CIK{cik}:{current_end}:{filed_at}",
                    "currency": unit,
                    "values": values,
                    "sic": str(sic or "")[:16],
                    "sic_description": str(sic_description or "")[:160],
                })
        except Exception as exc:  # one unavailable issuer must not erase others
            errors[normalized] = f"sec_edgar:{type(exc).__name__}"
    return observations, {
        "status": "computable" if observations else "blocked",
        "reason": None if observations else "sec_edgar_no_usable_quarterly_observations",
        "provider": "sec_edgar_xbrl",
        "requested_symbols": len(symbols),
        "observation_count": len(observations),
        "errors": errors,
    }
