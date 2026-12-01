from __future__ import annotations

from api.brokers.base import BrokerAdapter


_ADAPTERS: dict[str, BrokerAdapter] = {}


def register_broker_adapter(broker_id: str, adapter: BrokerAdapter) -> BrokerAdapter:
    key = str(broker_id or "").strip().lower()
    if not key:
        raise ValueError("broker_id_required")
    _ADAPTERS[key] = adapter
    return adapter


def _load_longbridge_adapter() -> BrokerAdapter:
    adapter = _ADAPTERS.get("longbridge")
    if adapter is None:
        from api.brokers.longbridge_adapter import LongBridgeAdapter

        adapter = LongBridgeAdapter()
        _ADAPTERS["longbridge"] = adapter
        # Keep backward compatibility with existing naming in env/config.
        _ADAPTERS["longport"] = adapter
    return adapter


def _load_tiger_adapter() -> BrokerAdapter:
    adapter = _ADAPTERS.get("tiger")
    if adapter is None:
        from api.brokers.tiger_adapter import TigerAdapter

        adapter = TigerAdapter()
        _ADAPTERS["tiger"] = adapter
        _ADAPTERS["itiger"] = adapter
    return adapter


def _load_fosun_adapter() -> BrokerAdapter:
    adapter = _ADAPTERS.get("fosun")
    if adapter is None:
        from api.brokers.fosun_adapter import FosunAdapter

        adapter = FosunAdapter()
        _ADAPTERS["fosun"] = adapter
        _ADAPTERS["fosunwealth"] = adapter
    return adapter


def _load_usmart_adapter() -> BrokerAdapter:
    adapter = _ADAPTERS.get("usmart")
    if adapter is None:
        from api.brokers.usmart_adapter import USmartAdapter

        adapter = USmartAdapter()
        _ADAPTERS["usmart"] = adapter
    return adapter


def _load_futu_adapter() -> BrokerAdapter:
    adapter = _ADAPTERS.get("futu")
    if adapter is None:
        from api.brokers.futu_adapter import FutuAdapter

        adapter = FutuAdapter()
        _ADAPTERS["futu"] = adapter
        _ADAPTERS["futunn"] = adapter
    return adapter


def get_broker_adapter(broker_id: str) -> BrokerAdapter:
    key = str(broker_id or "").strip().lower()
    if key in {"longbridge", "longport"}:
        return _load_longbridge_adapter()
    if key in {"tiger", "itiger"}:
        return _load_tiger_adapter()
    if key in {"fosun", "fosunwealth"}:
        return _load_fosun_adapter()
    if key == "usmart":
        return _load_usmart_adapter()
    if key in {"futu", "futunn"}:
        return _load_futu_adapter()
    adapter = _ADAPTERS.get(key)
    if adapter is None:
        supported = "longbridge, longport, tiger, itiger, fosun, fosunwealth, usmart, futu"
        raise ValueError(f"Unsupported broker provider: {broker_id}. Supported: {supported}")
    return adapter
