import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mcp_server import longport_mcp_server as mcp_server


def _text(result):
    return result[0].text


def test_l3_mcp_tool_fails_closed_when_confirmation_token_is_unconfigured(monkeypatch):
    monkeypatch.setattr(mcp_server, "MCP_MAX_TOOL_LEVEL", "L3")
    monkeypatch.setattr(mcp_server, "MCP_ALLOW_L3_TOOLS", True)
    monkeypatch.setattr(mcp_server, "MCP_L3_CONFIRMATION_TOKEN", "")
    monkeypatch.delenv("OPENCLAW_MCP_L3_CONFIRMATION_TOKEN", raising=False)
    monkeypatch.setattr(mcp_server, "_configured_l3_confirmation_token", lambda: "")

    response = mcp_server._authorize_tool_call("submit_order", {"symbol": "AAPL.US"})

    assert response is not None
    assert "confirmation_required" in _text(response)


def test_l3_mcp_tool_rejects_short_configured_confirmation_token(monkeypatch):
    monkeypatch.setattr(mcp_server, "MCP_MAX_TOOL_LEVEL", "L3")
    monkeypatch.setattr(mcp_server, "MCP_ALLOW_L3_TOOLS", True)
    monkeypatch.setattr(mcp_server, "MCP_L3_CONFIRMATION_TOKEN", "12345678")

    response = mcp_server._authorize_tool_call("submit_order", {"confirmation_token": "12345678"})

    assert response is not None
    assert "confirmation_required" in _text(response)


def test_l3_mcp_tool_accepts_matching_high_entropy_confirmation_token(monkeypatch):
    token = "a" * 40
    monkeypatch.setattr(mcp_server, "MCP_MAX_TOOL_LEVEL", "L3")
    monkeypatch.setattr(mcp_server, "MCP_ALLOW_L3_TOOLS", True)
    monkeypatch.setattr(mcp_server, "MCP_L3_CONFIRMATION_TOKEN", token)

    assert mcp_server._authorize_tool_call("submit_order", {"confirmation_token": token}) is None


def test_l3_mcp_tool_uses_configured_environment_token_when_omitted(monkeypatch):
    token = "b" * 40
    monkeypatch.setattr(mcp_server, "MCP_MAX_TOOL_LEVEL", "L3")
    monkeypatch.setattr(mcp_server, "MCP_ALLOW_L3_TOOLS", True)
    monkeypatch.setattr(mcp_server, "MCP_L3_CONFIRMATION_TOKEN", "")
    monkeypatch.setattr(mcp_server, "MCP_AUTO_USE_L3_CONFIRMATION_TOKEN", True)
    monkeypatch.setenv("OPENCLAW_MCP_L3_CONFIRMATION_TOKEN", token)

    assert mcp_server._authorize_tool_call("submit_order", {"symbol": "AAPL.US"}) is None


def test_l3_mcp_tool_rejects_short_environment_token_when_omitted(monkeypatch):
    monkeypatch.setattr(mcp_server, "MCP_MAX_TOOL_LEVEL", "L3")
    monkeypatch.setattr(mcp_server, "MCP_ALLOW_L3_TOOLS", True)
    monkeypatch.setattr(mcp_server, "MCP_L3_CONFIRMATION_TOKEN", "")
    monkeypatch.setattr(mcp_server, "MCP_AUTO_USE_L3_CONFIRMATION_TOKEN", True)
    monkeypatch.setenv("OPENCLAW_MCP_L3_CONFIRMATION_TOKEN", "too-short")

    response = mcp_server._authorize_tool_call("submit_order", {"symbol": "AAPL.US"})

    assert response is not None
    assert "confirmation_required" in _text(response)


@pytest.mark.parametrize(
    "quote_result,quote_error",
    [([], None), (None, RuntimeError("quote unavailable"))],
)
def test_market_buy_does_not_submit_without_valid_risk_quote(monkeypatch, quote_result, quote_error):
    submit = Mock()
    monkeypatch.setattr(mcp_server.broker_service, "get_quotes", Mock(side_effect=quote_error) if quote_error else Mock(return_value=quote_result))
    monkeypatch.setattr(mcp_server.broker_service, "submit_order", submit)

    response = asyncio.run(mcp_server.submit_order({"symbol": "AAPL.US", "action": "buy", "quantity": 1}))

    assert "拒绝下单" in _text(response)
    submit.assert_not_called()


def test_market_buy_does_not_submit_when_account_risk_data_is_unavailable(monkeypatch):
    submit = Mock()
    monkeypatch.setattr(
        mcp_server.broker_service,
        "get_quotes",
        Mock(return_value=[SimpleNamespace(last_done=100.0)]),
    )
    monkeypatch.setattr(mcp_server.broker_service, "get_account_balance", Mock(return_value=[]))
    monkeypatch.setattr(mcp_server.broker_service, "submit_order", submit)

    response = asyncio.run(mcp_server.submit_order({"symbol": "AAPL.US", "action": "buy", "quantity": 1}))

    assert "账户数据不可用" in _text(response)
    submit.assert_not_called()


def test_market_buy_does_not_submit_when_existing_position_quote_is_unavailable(monkeypatch):
    submit = Mock()
    position = SimpleNamespace(symbol="AAPL.US", quantity=2, cost_price=80.0)
    positions = SimpleNamespace(channels=[SimpleNamespace(positions=[position])])
    monkeypatch.setattr(
        mcp_server.broker_service,
        "get_quotes",
        Mock(side_effect=[ [SimpleNamespace(last_done=100.0)], [] ]),
    )
    monkeypatch.setattr(
        mcp_server.broker_service,
        "get_account_balance",
        Mock(return_value=[SimpleNamespace(net_assets=10000.0, buy_power=5000.0)]),
    )
    monkeypatch.setattr(mcp_server.broker_service, "get_stock_positions", Mock(return_value=positions))
    monkeypatch.setattr(mcp_server.broker_service, "submit_order", submit)

    response = asyncio.run(mcp_server.submit_order({"symbol": "AAPL.US", "action": "buy", "quantity": 1}))

    assert "账户数据不可用" in _text(response)
    submit.assert_not_called()


def test_market_buy_submits_after_quote_and_risk_check_pass(monkeypatch):
    submit = Mock(return_value=SimpleNamespace(order_id="order-1"))
    manager = SimpleNamespace(
        full_check_before_order=lambda **kwargs: {"passed": True, "blocks": [], "summary": "ok"}
    )
    monkeypatch.setattr(mcp_server.broker_service, "get_quotes", Mock(return_value=[SimpleNamespace(last_done=100.0)]))
    monkeypatch.setattr(
        mcp_server.broker_service,
        "get_account_balance",
        Mock(return_value=[SimpleNamespace(net_assets=10000.0, buy_power=5000.0)]),
    )
    monkeypatch.setattr(mcp_server.broker_service, "get_stock_positions", Mock(return_value=SimpleNamespace(channels=[])))
    monkeypatch.setattr(mcp_server.broker_service, "submit_order", submit)
    monkeypatch.setattr(mcp_server, "get_manager", lambda: manager)

    response = asyncio.run(mcp_server.submit_order({"symbol": "AAPL.US", "action": "buy", "quantity": 1}))

    assert json.loads(_text(response))["订单已提交"]["订单ID"] == "order-1"
    submit.assert_called_once()


def test_invalid_order_values_are_rejected_before_broker_submit(monkeypatch):
    submit = Mock()
    monkeypatch.setattr(mcp_server.broker_service, "submit_order", submit)

    response = asyncio.run(mcp_server.submit_order({"symbol": "AAPL.US", "action": "buy", "quantity": 1, "price": float("nan")}))

    assert "price 必须" in _text(response)
    submit.assert_not_called()
