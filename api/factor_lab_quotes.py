from datetime import datetime
from math import isfinite
from typing import Any


def validate_quote_prices(
    quotes: dict[str, dict[str, Any]], symbols: list[str], *, now: datetime, max_age_seconds: int
) -> tuple[dict[str, float], dict[str, str]]:
    prices, timestamps = {}, {}
    for symbol in symbols:
        row = quotes.get(symbol) or {}
        try:
            price = float(row["price"])
            stamp = datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00"))
            if stamp.tzinfo is None or not isfinite(price) or price <= 0:
                raise ValueError()
            if not -5 <= (now - stamp).total_seconds() <= max_age_seconds:
                raise ValueError()
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            raise ValueError(f"quote_missing_stale_or_invalid:{symbol}") from exc
        prices[symbol], timestamps[symbol] = price, stamp.isoformat()
    return prices, timestamps
