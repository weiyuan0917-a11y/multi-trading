"""Quote acquisition boundary for local four-leg simulation."""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from api.services.credit_spread_execution import fresh_quotes
from api.brokers import service_layer as broker
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from mcp_server.strategy_qqq_0dte.iron_spread import IRON_VARIANTS, select_iron_spread


def select_live(qctx: Any, cfg: Qqq0dteConfig, signal: dict[str, Any]) -> dict[str, Any] | None:
    variant = str(cfg.strategy_variant)
    if variant not in IRON_VARIANTS:
        raise ValueError("iron_spread_variant_required")
    chain = broker.get_option_chain_by_date(qctx, cfg.symbol, date.fromisoformat(str(signal["expiry"])))
    symbols: list[str] = []
    for item in chain:
        if not getattr(item, "standard", True):
            continue
        for name in ("put_symbol", "call_symbol"):
            symbol = getattr(item, name, None)
            if symbol:
                symbols.append(str(symbol).upper())
    return select_iron_spread(fresh_quotes(qctx, sorted(set(symbols))), signal, cfg, datetime.now(timezone.utc), variant)


def position_quotes(qctx: Any, position: dict[str, Any]) -> dict[str, dict[str, Any]]:
    symbols = [str(leg["symbol"]) for leg in position.get("legs", [])]
    return fresh_quotes(qctx, symbols)

