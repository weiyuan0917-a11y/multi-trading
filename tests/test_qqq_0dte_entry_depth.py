from __future__ import annotations

from mcp_server import options_service
from mcp_server.strategy_qqq_0dte.live_contract import resolve_from_chain_payload


def _chain() -> dict:
    return {
        "symbol": "QQQ.US",
        "expiry_date": "2026-08-01",
        "options": [
            {
                "strike_price": 700.0,
                "put_symbol": "QQQ260801P00700000.US",
                "put_quote": {"last_done": 1.2},
            }
        ],
    }


def test_full_depth_reads_bid_and_ask_from_one_broker_response(monkeypatch) -> None:
    calls = []

    def fake_depth(_context, symbol):
        calls.append(symbol)
        return {"bids": [{"price": 1.1}], "asks": [{"price": 1.3}]}

    monkeypatch.setattr(options_service.broker_service, "get_depth", fake_depth)
    monkeypatch.setattr(options_service, "get_global_longbridge_quote_context", lambda _owner: None)

    snapshot = options_service.fetch_option_full_depth(object(), "QQQ260801P00700000.US")

    assert calls == ["QQQ260801P00700000.US"]
    assert snapshot == {"bid": 1.1, "ask": 1.3, "complete": True, "source": "depth"}


def test_resolve_uses_complete_fresh_depth_for_buy_limit(monkeypatch) -> None:
    monkeypatch.setattr(
        "mcp_server.options_service.fetch_option_full_depth",
        lambda *_args, **_kwargs: {"bid": 1.1, "ask": 1.3, "complete": True, "source": "depth"},
    )

    result = resolve_from_chain_payload(
        _chain(),
        700.0,
        "put",
        quote_ctx=object(),
        use_ask_for_buy_limit=True,
        require_full_depth=True,
    )

    assert result["entry_depth_required"] is True
    assert result["entry_depth"]["complete"] is True
    assert result["suggested_limit_price_per_share"] == 1.3
    assert result["suggested_limit_price_source"] == "depth_ask"


def test_resolve_keeps_incomplete_depth_visible_for_worker_to_block(monkeypatch) -> None:
    monkeypatch.setattr(
        "mcp_server.options_service.fetch_option_full_depth",
        lambda *_args, **_kwargs: {"bid": None, "ask": 1.3, "complete": False, "source": "depth"},
    )

    result = resolve_from_chain_payload(
        _chain(),
        700.0,
        "put",
        quote_ctx=object(),
        use_ask_for_buy_limit=True,
        require_full_depth=True,
    )

    assert result["entry_depth_required"] is True
    assert result["entry_depth"]["complete"] is False
    assert result["entry_depth"]["bid"] is None
