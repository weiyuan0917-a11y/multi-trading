"""Paper-only circuit breaker policy and deterministic measurements."""
from datetime import datetime
from math import isfinite
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field


class PaperRiskPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    enabled: bool
    max_drawdown_pct: float = Field(gt=0, le=100)
    max_daily_loss_pct: float = Field(gt=0, le=100)


DEFAULT_PAPER_RISK = {"enabled": False, "max_drawdown_pct": 15.0, "max_daily_loss_pct": 5.0}


class PaperRiskUpdateBody(PaperRiskPolicy):
    market: Literal["us", "hk", "cn"]


class PaperRiskResumeBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    market: Literal["us", "hk", "cn"]
    confirmation: Literal["RESUME_PAPER_CONSUMPTION"]
    reason: str = Field(min_length=3, max_length=300)


def measure_risk(state: dict[str, Any], policy: dict[str, Any], now: datetime) -> dict[str, Any]:
    tz = {"us": "America/New_York", "hk": "Asia/Hong_Kong", "cn": "Asia/Shanghai"}[state["market"]]
    day = now.astimezone(ZoneInfo(tz)).date().isoformat()
    equity = float(state["equity"])
    initial = float(state["initial_capital"])
    peak = max(initial, float(state.get("peak_equity") or initial), equity)
    previous = [row for row in state.get("equity_history", []) if row["date"] < day]
    baseline = float(previous[-1]["equity"]) if previous else initial
    if not all(isfinite(value) for value in (equity, initial, peak, baseline)) or min(initial, peak, baseline) <= 0:
        raise ValueError("paper_risk_equity_invalid")
    drawdown = max(0.0, (1 - equity / peak) * 100)
    daily_loss = max(0.0, (1 - equity / baseline) * 100)
    reasons = []
    if policy["enabled"]:
        if drawdown + 1e-9 >= policy["max_drawdown_pct"]:
            reasons.append("max_drawdown")
        if daily_loss + 1e-9 >= policy["max_daily_loss_pct"]:
            reasons.append("max_daily_loss")
    return {"date": day, "equity": equity, "peak_equity": peak, "daily_baseline": baseline,
            "drawdown_pct": round(drawdown, 6), "daily_loss_pct": round(daily_loss, 6), "reasons": reasons}
