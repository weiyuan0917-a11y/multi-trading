from __future__ import annotations

from typing import Final

BrokerCapability = str

_ALIASES: Final[dict[str, str]] = {
    "longport": "longbridge",
    "itiger": "tiger",
    "fosunwealth": "fosun",
    "futunn": "futu",
}

_CAPABILITIES: Final[dict[str, frozenset[BrokerCapability]]] = {
    "longbridge": frozenset({
        "stock_quote", "stock_trade", "option_quote", "option_chain",
        "option_trade", "option_greeks", "market_depth", "history_bars",
    }),
    "tiger": frozenset({"stock_quote", "stock_trade", "option_quote", "option_chain", "market_depth", "history_bars"}),
    "fosun": frozenset({"stock_quote", "stock_trade", "option_quote", "option_trade", "market_depth", "history_bars", "realtime_push"}),
    "futu": frozenset({"stock_quote", "stock_trade", "market_depth", "history_bars", "realtime_push"}),
    "usmart": frozenset({"stock_quote", "stock_trade", "market_depth", "realtime_push"}),
}

_WORKER_REQUIREMENTS: Final[dict[str, frozenset[BrokerCapability]]] = {
    "auto_trader": frozenset({"stock_quote", "stock_trade"}),
    "qqq_0dte": frozenset({"option_quote", "option_chain", "option_trade", "option_greeks"}),
    "qqq_1dte": frozenset({"option_quote", "option_chain", "option_trade", "option_greeks"}),
    "stock_options_swing": frozenset({"option_quote", "option_chain", "option_trade", "option_greeks"}),
}


def canonical_broker_id(provider: str | None) -> str:
    key = str(provider or "").strip().lower()
    return _ALIASES.get(key, key)


def broker_capabilities(provider: str | None) -> frozenset[BrokerCapability]:
    return _CAPABILITIES.get(canonical_broker_id(provider), frozenset())


def worker_capability_result(provider: str | None, worker: str) -> dict[str, object]:
    broker_id = canonical_broker_id(provider)
    required = _WORKER_REQUIREMENTS.get(str(worker or "").strip().lower(), frozenset())
    available = broker_capabilities(broker_id)
    missing = sorted(required - available)
    return {
        "broker_provider": broker_id,
        "worker": str(worker or "").strip().lower(),
        "supported": not missing,
        "required": sorted(required),
        "available": sorted(available),
        "missing": missing,
    }


def capability_summary(provider: str | None) -> dict[str, object]:
    broker_id = canonical_broker_id(provider)
    available = broker_capabilities(broker_id)
    return {
        "broker_provider": broker_id,
        "available": sorted(available),
        "stock_auto_supported": not ({"stock_quote", "stock_trade"} - available),
        "option_auto_supported": not ({"option_quote", "option_chain", "option_trade", "option_greeks"} - available),
    }
