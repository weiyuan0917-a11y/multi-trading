from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


MARKET_DATA_EXECUTION = "execution"
MARKET_DATA_LONGBRIDGE = "longbridge_global"
MARKET_DATA_PUBLIC = "public"

RESEARCH_MARKET_DATA = "market_data"
RESEARCH_LONGBRIDGE = "longbridge"
RESEARCH_PUBLIC = "public"
RESEARCH_YFINANCE = "yfinance"


@dataclass(frozen=True)
class AccountRouting:
    owner_id: str
    execution_account_id: str | None
    market_data_account: str
    research_data_source: str
    execution_broker_provider: str | None = None
    market_data_broker_provider: str | None = None
    warnings: tuple[str, ...] = ()


def _owner_env(owner_id: str | None, root: Path | None = None) -> dict[str, str]:
    owner = str(owner_id or "").strip().lower()
    if owner:
        try:
            from config.user_env_store import resolve_user_env_with_defaults

            return dict(resolve_user_env_with_defaults(owner, root))
        except Exception:
            pass
    import os

    return {key: str(value or "") for key, value in os.environ.items()}


def _normalise_market_data_account(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"", "auto", "default", "execution_broker", "execution-account"}:
        return MARKET_DATA_EXECUTION
    if raw in {"longbridge", "longport", "longbridge_global", "global_longbridge"}:
        return MARKET_DATA_LONGBRIDGE
    if raw in {"public", "local_public", "yfinance", "yahoo"}:
        return MARKET_DATA_PUBLIC
    return str(value).strip()


def _normalise_research_source(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"", "auto", "market", "market_data", "broker"}:
        return RESEARCH_MARKET_DATA
    if raw in {"longport", "longbridge", "longbridge_global"}:
        return RESEARCH_LONGBRIDGE
    if raw in {"public", "local_public", "public_market"}:
        return RESEARCH_PUBLIC
    if raw in {"yahoo", "yfinance"}:
        return RESEARCH_YFINANCE
    return raw


def resolve_account_routing(
    owner_id: str | None = None,
    *,
    root: Path | None = None,
    registry: Any | None = None,
) -> AccountRouting:
    owner = str(owner_id or "").strip().lower()
    env = _owner_env(owner, root)
    registry = registry
    if registry is None:
        try:
            from api.services.account_registry import get_account_registry

            registry = get_account_registry()
        except Exception:
            registry = None

    warnings: list[str] = []
    default_account_id = str(env.get("DEFAULT_ACCOUNT_ID") or "").strip()
    if registry is not None:
        try:
            default_account_id = str(
                registry.get_default_account_id(owner_id=owner or None)
            ).strip() or default_account_id
        except Exception:
            pass

    configured_execution = str(env.get("EXECUTION_ACCOUNT_ID") or "").strip()
    if configured_execution.lower() in {"", "default", "auto"}:
        configured_execution = ""
    execution_account_id = configured_execution or default_account_id or None
    market_data_account = _normalise_market_data_account(env.get("MARKET_DATA_ACCOUNT_ID"))
    research_data_source = _normalise_research_source(env.get("RESEARCH_DATA_SOURCE"))

    execution_provider: str | None = None
    market_provider: str | None = None
    if registry is not None and execution_account_id:
        try:
            rec = registry.get_account_record(execution_account_id, owner_id=owner or None)
            execution_provider = str(getattr(rec, "broker_provider", "") or "").strip().lower() or None
        except Exception:
            warnings.append(f"execution_account_not_found:{execution_account_id}")

    if market_data_account not in {
        MARKET_DATA_EXECUTION,
        MARKET_DATA_LONGBRIDGE,
        MARKET_DATA_PUBLIC,
    }:
        if registry is not None:
            try:
                rec = registry.get_account_record(market_data_account, owner_id=owner or None)
                market_provider = str(getattr(rec, "broker_provider", "") or "").strip().lower() or None
            except Exception:
                warnings.append(f"market_data_account_not_found:{market_data_account}")
        else:
            warnings.append(f"market_data_account_unresolved:{market_data_account}")
    elif market_data_account == MARKET_DATA_EXECUTION:
        market_provider = execution_provider
    elif market_data_account == MARKET_DATA_LONGBRIDGE:
        market_provider = "longbridge"
    else:
        market_provider = "public"

    if research_data_source == RESEARCH_MARKET_DATA and market_data_account == MARKET_DATA_PUBLIC:
        warnings.append("research_market_data_is_public")
    if not execution_account_id:
        warnings.append("execution_account_not_configured")

    return AccountRouting(
        owner_id=owner,
        execution_account_id=execution_account_id,
        market_data_account=market_data_account,
        research_data_source=research_data_source,
        execution_broker_provider=execution_provider,
        market_data_broker_provider=market_provider,
        warnings=tuple(warnings),
    )


def routing_status(owner_id: str | None = None, *, root: Path | None = None) -> dict[str, Any]:
    route = resolve_account_routing(owner_id, root=root)
    return {
        "execution_account_id": route.execution_account_id,
        "market_data_account": route.market_data_account,
        "research_data_source": route.research_data_source,
        "execution_broker_provider": route.execution_broker_provider,
        "market_data_broker_provider": route.market_data_broker_provider,
        "warnings": list(route.warnings),
        "backward_compatible_defaults": {
            "execution_account_id": "default_account_id",
            "market_data_account": MARKET_DATA_EXECUTION,
            "research_data_source": RESEARCH_MARKET_DATA,
        },
    }


def longbridge_credentials_configured(owner_id: str | None = None, *, root: Path | None = None) -> bool:
    env = _owner_env(owner_id, root)
    return bool(
        str(env.get("LONGPORT_APP_KEY") or "").strip()
        and str(env.get("LONGPORT_APP_SECRET") or "").strip()
        and str(env.get("LONGPORT_ACCESS_TOKEN") or "").strip()
    )
