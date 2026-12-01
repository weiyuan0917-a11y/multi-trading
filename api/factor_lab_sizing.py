"""Read-only lot preview and shared whole-lot arithmetic for Paper execution."""
from math import isfinite
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class LotPreviewTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    symbol: str = Field(min_length=1, max_length=32, pattern=r"^[A-Z0-9.-]+\.(US|HK|SH|SZ)$")
    target_quantity: int = Field(ge=0, le=10**12)
    target_weight: float = Field(ge=0, le=1)
    reference_price: float = Field(gt=0)


class LotPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    market: Literal["us", "hk", "cn"]
    capital: float = Field(gt=0, le=10**12)
    targets: list[LotPreviewTarget] = Field(min_length=1, max_length=60)

    @model_validator(mode="after")
    def check_market(self):
        suffixes = {"us": {"US"}, "hk": {"HK"}, "cn": {"SH", "SZ"}}[self.market]
        symbols = [row.symbol for row in self.targets]
        if len(set(symbols)) != len(symbols) or any(symbol.rsplit(".", 1)[-1] not in suffixes for symbol in symbols):
            raise ValueError("preview_symbols_invalid_for_market")
        if sum(row.target_weight for row in self.targets) > 1.000001:
            raise ValueError("preview_weights_exceed_one")
        return self


def lot_adjustment(quantity: int, lot_size: Any) -> dict[str, Any]:
    # Unknown metadata is not a zero-share target. Never assume one share for HK/CN.
    try:
        lot = int(lot_size)
        if isinstance(lot_size, bool) or lot <= 0 or float(lot_size) != lot:
            raise ValueError()
    except (ValueError, TypeError, OverflowError):
        return {"requested_target_quantity": quantity, "target_quantity": None, "lot_size": None,
                "rounding_removed_quantity": None, "rounding_reason": "lot_size_unavailable"}
    rounded = quantity // lot * lot
    reason = "zero_target" if quantity == 0 else "below_one_lot" if rounded == 0 else "rounded_to_lot" if rounded < quantity else "unchanged"
    return {"requested_target_quantity": quantity, "target_quantity": rounded, "lot_size": lot,
            "rounding_removed_quantity": quantity - rounded, "rounding_reason": reason}


def preview_lots(request: LotPreviewBody, lots: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for target in request.targets:
        sizing = lot_adjustment(target.target_quantity, lots.get(target.symbol, 1 if request.market == "us" else None))
        quantity = sizing["target_quantity"]
        notional = quantity * target.reference_price if quantity is not None else None
        weight = notional / request.capital if notional is not None else None
        rows.append({"symbol": target.symbol, **sizing, "reference_price": target.reference_price,
                     "target_weight": target.target_weight, "executable_notional": notional,
                     "executable_weight": weight,
                     "weight_deviation_pp": (weight - target.target_weight) * 100 if weight is not None else None})
    complete = all(row["target_quantity"] is not None for row in rows)
    used = sum(row["executable_notional"] for row in rows) if complete else None
    return {"ok": True, "market": request.market, "capital": request.capital, "price_source": "signal_reference",
            "status": "ready" if complete else "incomplete", "rows": rows,
            "below_one_lot_count": sum(row["rounding_reason"] == "below_one_lot" for row in rows),
            "adjusted_count": sum((row["rounding_removed_quantity"] or 0) > 0 for row in rows),
            "estimated_cash": request.capital - used if used is not None else None,
            "estimated_cash_ratio": 1 - used / request.capital if used is not None else None}


def reconciliation_row(target: dict[str, Any], actual: int, mark_price: float, equity: float) -> dict[str, Any]:
    requested = target["requested_target_quantity"]
    weight = target.get("target_weight")
    actual_weight = actual * mark_price / equity if equity > 0 and isfinite(equity) else None
    return {"symbol": target["symbol"], **lot_adjustment(requested, target["lot_size"]),
            "actual_quantity": actual, "remaining_quantity": target["target_quantity"] - actual,
            "original_quantity_gap": requested - actual, "target_weight": weight,
            "actual_weight": actual_weight,
            "weight_deviation_pp": (actual_weight - weight) * 100 if actual_weight is not None and weight is not None else None}
