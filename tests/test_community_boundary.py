from fastapi.testclient import TestClient

from api import market_data
from api.community import quote_snapshot
from api.main import app
from mcp_server.community_mcp_server import list_community_tools


def test_community_mcp_tool_list_excludes_real_execution() -> None:
    forbidden = ("broker", "live", "cancel", "credential", "license")
    tools = list_community_tools()
    assert "paper_submit_order" in tools
    assert "submit_" + "stock_order" not in tools
    assert all(not any(marker in name for marker in forbidden) for name in tools)


def test_paper_order_is_simulated() -> None:
    client = TestClient(app)
    response = client.post(
        "/paper/orders",
        json={
            "symbol": "AAPL", "asset_class": "stock", "side": "buy", "quantity": 1,
            "reference_price": 100, "strategy": "unit-test", "execution_mode": "paper",
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "simulated_fill"


def test_rehearsal_is_not_a_live_mode() -> None:
    client = TestClient(app)
    response = client.post(
        "/research/execution-intents",
        json={
            "symbol": "QQQ", "asset_class": "option", "side": "buy", "quantity": 1,
            "reference_price": 10, "strategy": "research", "execution_mode": "rehearsal",
        },
    )
    assert response.status_code == 200
    assert response.json()["execution_mode"] == "rehearsal"


def test_default_quote_is_a_read_only_synthetic_quote(monkeypatch) -> None:
    monkeypatch.delenv("MARKET_DATA_PROVIDER", raising=False)
    quote = quote_snapshot("AAPL")
    assert quote["source"] == "community_synthetic_quote"
    assert quote["read_only"] is True
    assert quote["delayed"] is True


def test_longbridge_quote_is_read_only_when_explicitly_configured(monkeypatch) -> None:
    monkeypatch.setenv("MARKET_DATA_PROVIDER", "longbridge")
    monkeypatch.setattr(
        market_data,
        "_fetch_longbridge_quote",
        lambda symbol: {
            "symbol": symbol,
            "last": 201.5,
            "currency": "USD",
            "source": "longbridge_quote",
            "delayed": False,
            "read_only": True,
            "as_of": "2026-01-01T00:00:00+00:00",
        },
    )
    quote = quote_snapshot("AAPL.US")
    assert quote["source"] == "longbridge_quote"
    assert quote["read_only"] is True


def test_longbridge_failure_falls_back_without_disclosing_credentials(monkeypatch) -> None:
    monkeypatch.setenv("MARKET_DATA_PROVIDER", "longbridge")
    monkeypatch.setattr(
        market_data,
        "_fetch_longbridge_quote",
        lambda _: (_ for _ in ()).throw(market_data.MarketDataProviderError("longbridge_quote_unavailable")),
    )
    quote = quote_snapshot("AAPL.US")
    assert quote["source"] == "community_synthetic_quote"
    assert quote["provider_status"] == "fallback"
    assert "token" not in str(quote).lower()
