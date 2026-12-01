from __future__ import annotations

from unittest.mock import patch

from mcp_server.risk_manager import RiskConfig, RiskManager
from api import qqq_0dte_live_worker as qqq_worker
from api import stock_options_swing_worker as swing_worker


def _manager_with_config(cfg: RiskConfig) -> RiskManager:
    mgr = RiskManager()
    mgr.cfg = cfg
    return mgr


def test_stock_account_level_pct_blocks_large_order() -> None:
    mgr = _manager_with_config(
        RiskConfig(
            enabled=True,
            max_order_amount=100_000.0,
            max_position_pct=1.0,
            min_cash_ratio=0.0,
            max_stock_order_notional_pct=0.03,
            max_stock_position_pct=1.0,
        )
    )

    with patch.object(mgr, "reload", return_value=None), patch("mcp_server.risk_manager.get_today_realized_pnl", return_value=0.0):
        result = mgr.full_check_before_order(
            symbol="AAPL.US",
            action="buy",
            quantity=100,
            price=50.0,
            total_assets=100_000.0,
            available_cash=100_000.0,
        )

    assert result["passed"] is False
    assert any(block["rule"] == "股票单笔账户占比" for block in result["blocks"])


def test_option_account_risk_uses_0dte_lower_limit() -> None:
    mgr = _manager_with_config(
        RiskConfig(
            enabled=True,
            min_cash_ratio=0.0,
            max_option_order_loss_pct=0.01,
            max_0dte_order_loss_pct=0.002,
            max_option_daily_new_risk_pct=1.0,
            max_total_option_risk_pct=1.0,
            max_total_risk_pct=1.0,
        )
    )

    with patch.object(mgr, "reload", return_value=None):
        result = mgr.check_option_account_risk(
            order_risk=300.0,
            total_option_risk=0.0,
            total_assets=100_000.0,
            available_cash=100_000.0,
            is_0dte=True,
            live=True,
        )

    assert result["blocked"] is True
    assert any(block["rule"] == "期权单笔最大风险" for block in result["blocks"])


def test_qqq_worker_applies_global_risk_gate() -> None:
    class _FakeManager:
        def check_option_account_risk(self, **_kwargs):
            return {"blocked": True, "blocks": [{"rule": "期权单笔最大风险"}]}

    raw = {"account_risk": {"enabled": True, "max_order_premium_pct": 1.0}}
    legs = [{"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 3.0}]

    with (
        patch.object(qqq_worker, "_api_get_trade_account", return_value={"net_assets": 100_000.0, "buy_power": 100_000.0}),
        patch.object(qqq_worker, "_api_get_option_positions_checked", return_value=([], None)),
        patch.object(qqq_worker, "get_manager", return_value=_FakeManager()),
    ):
        gate = qqq_worker._account_level_risk_gate(raw, legs=legs, dry_run=False)

    assert gate["blocked"] is True
    assert "global:1" in gate["blocks"]
    assert gate["global_risk_gate"]["blocked"] is True


def test_swing_worker_applies_global_risk_gate() -> None:
    class _FakeManager:
        def check_option_account_risk(self, **_kwargs):
            return {"blocked": True, "blocks": [{"rule": "期权总风险暴露"}]}

    raw = {"dry_run": False, "auto_submit_orders": True, "account_risk": {"enabled": True, "max_order_premium_pct": 1.0}}

    with (
        patch.object(swing_worker, "_fetch_trade_account", return_value={"net_assets": 100_000.0, "buy_power": 100_000.0}),
        patch.object(swing_worker, "get_manager", return_value=_FakeManager()),
    ):
        gate = swing_worker._account_level_risk_gate(raw, positions=[], order_premium=300.0, dry_run=False)

    assert gate["blocked"] is True
    assert "global:1" in gate["blocks"]
    assert gate["global_risk_gate"]["blocked"] is True
