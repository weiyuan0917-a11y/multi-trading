"""Central Longbridge access-point configuration."""
from __future__ import annotations
import os

LONGBRIDGE_HTTP_URL = str(os.getenv("LONGBRIDGE_HTTP_URL") or os.getenv("LONGPORT_HTTP_URL") or "https://openapi.longbridge.cn").strip().rstrip("/")
LONGBRIDGE_QUOTE_WS_URL = str(os.getenv("LONGBRIDGE_QUOTE_WS_URL") or os.getenv("LONGPORT_QUOTE_WS_URL") or "wss://openapi-quote.longbridge.cn/v2").strip().rstrip("/")
LONGBRIDGE_TRADE_WS_URL = str(os.getenv("LONGBRIDGE_TRADE_WS_URL") or os.getenv("LONGPORT_TRADE_WS_URL") or "wss://openapi-trade.longbridge.cn/v2").strip().rstrip("/")

def endpoint_kwargs() -> dict[str, str]:
    return {"http_url": LONGBRIDGE_HTTP_URL, "quote_ws_url": LONGBRIDGE_QUOTE_WS_URL, "trade_ws_url": LONGBRIDGE_TRADE_WS_URL}
