"""Deterministic fundamental-to-entry-rule selection for stock auto trading.

The selector only consumes cached, structured research data.  It never calls an
LLM or a broker during a scan, and it falls back to strategy cross when the
fundamental profile is unavailable or ambiguous.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


ENTRY_RULE_LABELS = {
    "breakout": "突破入场",
    "mean_reversion": "均值回归入场",
    "strategy_cross": "策略交叉信号",
}


def _symbol(value: Any) -> str:
    text = str(value or "").strip().upper()
    return text if "." in text else f"{text}.US" if text else ""


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value != value:
        return None
    # Research providers commonly use either 0..1 or 0..100 scores.
    if value > 1.0 and value <= 100.0:
        value /= 100.0
    if value < 0.0 or value > 1.0:
        return None
    return round(value, 4)


def _first_number(row: dict[str, Any], names: tuple[str, ...]) -> float | None:
    for name in names:
        value = _number(row.get(name))
        if value is not None:
            return value
    return None


def _merge_profile(parent: dict[str, Any], nested: dict[str, Any]) -> dict[str, Any]:
    merged = dict(parent)
    merged.update(nested)
    if not merged.get("symbol"):
        merged["symbol"] = parent.get("ticker") or parent.get("code")
    return merged


def _profile_rows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract only explicit symbol-level structured rows from known snapshot fields."""
    rows: list[dict[str, Any]] = []

    def add(value: Any, parent: dict[str, Any] | None = None) -> None:
        if isinstance(value, list):
            for item in value:
                add(item, parent)
            return
        if not isinstance(value, dict):
            return
        row = _merge_profile(parent or {}, value)
        if _symbol(row.get("symbol") or row.get("ticker") or row.get("code")):
            rows.append(row)
        for key in ("fundamental_snapshot_v2", "fundamentals", "profile", "metrics"):
            nested = value.get(key)
            if isinstance(nested, dict):
                add(nested, row)

    for key in ("fundamental_profiles", "symbol_factors", "strong_stocks", "allocation_plan", "strategy_rankings"):
        add(snapshot.get(key))
    external = snapshot.get("external_research")
    if isinstance(external, dict):
        for key in ("symbol_factors", "fundamental_profiles", "tradingagents_insights"):
            add(external.get(key))
    return rows


def build_fundamental_profiles(
    snapshot: dict[str, Any] | None,
    configured_profiles: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    profiles: dict[str, dict[str, Any]] = {}
    source_counts: dict[str, int] = {}

    if isinstance(configured_profiles, dict):
        for raw_symbol, raw_profile in configured_profiles.items():
            if not isinstance(raw_profile, dict):
                continue
            symbol = _symbol(raw_symbol)
            if symbol:
                profiles[symbol] = {**raw_profile, "symbol": symbol, "source": "config"}
                source_counts["config"] = source_counts.get("config", 0) + 1

    if isinstance(snapshot, dict):
        for row in _profile_rows(snapshot):
            symbol = _symbol(row.get("symbol") or row.get("ticker") or row.get("code"))
            if not symbol or symbol in profiles:
                continue
            profiles[symbol] = {**row, "symbol": symbol, "source": "research_snapshot"}
            source_counts["research_snapshot"] = source_counts.get("research_snapshot", 0) + 1

    generated_at = snapshot.get("generated_at") if isinstance(snapshot, dict) else None
    return profiles, {"profile_count": len(profiles), "source_counts": source_counts, "generated_at": generated_at}


def snapshot_age_minutes(generated_at: Any) -> float | None:
    text = str(generated_at or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() / 60.0)


def select_entry_rule(
    symbol: str,
    profile: dict[str, Any] | None,
    *,
    growth_threshold: float = 0.65,
    value_threshold: float = 0.65,
) -> dict[str, Any]:
    symbol = _symbol(symbol)
    if not isinstance(profile, dict):
        return {
            "selected_rule": "strategy_cross",
            "selected_rule_label": ENTRY_RULE_LABELS["strategy_cross"],
            "source": "fallback",
            "profile_available": False,
            "reason_code": "fundamental_profile_unavailable",
            "reason": "没有可用的结构化基本面快照，回退到策略交叉信号",
            "symbol": symbol,
        }

    growth_values = [
        _first_number(profile, ("growth_score", "growth", "earnings_growth_score")),
        _first_number(profile, ("profitability_score", "profitability", "earnings_quality_score")),
        _first_number(profile, ("quality_score", "quality", "business_quality_score")),
    ]
    value_values = [
        _first_number(profile, ("valuation_score", "valuation", "value_score")),
        _first_number(profile, ("oversold_score", "oversold", "reversion_score")),
    ]
    growth_values = [x for x in growth_values if x is not None]
    value_values = [x for x in value_values if x is not None]
    growth = round(sum(growth_values) / len(growth_values), 4) if growth_values else None
    value = round(sum(value_values) / len(value_values), 4) if value_values else None
    if growth is None and value is None:
        return {
            "selected_rule": "strategy_cross",
            "selected_rule_label": ENTRY_RULE_LABELS["strategy_cross"],
            "source": profile.get("source", "research_snapshot"),
            "profile_available": True,
            "reason_code": "fundamental_scores_unavailable",
            "reason": "快照存在但缺少可解释的增长、质量或估值分数，回退到策略交叉信号",
            "symbol": symbol,
        }

    growth_threshold = max(0.0, min(1.0, float(growth_threshold)))
    value_threshold = max(0.0, min(1.0, float(value_threshold)))
    if growth is not None and growth >= growth_threshold and (value is None or growth >= value + 0.05):
        selected = "breakout"
        code = "fundamental_growth_quality_favors_breakout"
        reason = "增长/盈利质量分数较高，优先使用突破入场"
    elif value is not None and value >= value_threshold and (growth is None or value >= growth + 0.05):
        selected = "mean_reversion"
        code = "fundamental_value_oversold_favors_reversion"
        reason = "估值/超卖分数较高，优先使用均值回归入场"
    else:
        selected = "strategy_cross"
        code = "fundamental_direction_conflict"
        reason = "增长质量与估值/超卖方向没有形成明显优势，使用策略交叉信号"

    return {
        "selected_rule": selected,
        "selected_rule_label": ENTRY_RULE_LABELS[selected],
        "source": profile.get("source", "research_snapshot"),
        "profile_available": True,
        "reason_code": code,
        "reason": reason,
        "symbol": symbol,
        "growth_score": growth,
        "value_score": value,
        "growth_threshold": growth_threshold,
        "value_threshold": value_threshold,
        "as_of": profile.get("as_of") or profile.get("period") or profile.get("generated_at"),
    }
