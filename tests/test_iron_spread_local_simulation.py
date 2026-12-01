from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from api.services import iron_spread_simulation as ledger
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from mcp_server.strategy_qqq_0dte.iron_spread import close_debit, select_iron_spread


NOW = datetime(2026, 10, 8, 15, 0, tzinfo=timezone.utc)


def _quotes() -> dict[str, dict]:
    stamp = NOW.isoformat()
    return {
        "QQQ261008P00500000.US": {"bid": 2.2, "ask": 2.25, "timestamp": stamp},
        "QQQ261008P00498000.US": {"bid": 1.3, "ask": 1.35, "timestamp": stamp},
        "QQQ261008C00500000.US": {"bid": 2.2, "ask": 2.25, "timestamp": stamp},
        "QQQ261008C00502000.US": {"bid": 1.3, "ask": 1.35, "timestamp": stamp},
    }


def _cfg(variant: str = "iron_butterfly") -> Qqq0dteConfig:
    return Qqq0dteConfig.from_dict({
        "strategy_variant": variant,
        "symbol": "QQQ.US",
        "iron_butterfly_min_net_credit": 0.1,
        "iron_butterfly_max_risk_usd": 500,
    })


def test_select_and_close_four_leg_butterfly() -> None:
    position = select_iron_spread(
        _quotes(),
        {"spot": 500, "expiry": "2026-10-08", "at": NOW.isoformat()},
        _cfg(),
        NOW,
        "iron_butterfly",
    )
    assert position is not None
    assert len(position["legs"]) == 4
    assert {leg["side"] for leg in position["legs"]} == {"buy", "sell"}
    assert close_debit(position, _quotes(), NOW, _cfg(), "iron_butterfly") > 0


def test_quote_skew_fails_closed() -> None:
    quotes = _quotes()
    quotes["QQQ261008C00502000.US"]["timestamp"] = datetime(2026, 10, 8, 15, 0, 30, tzinfo=timezone.utc).isoformat()
    assert select_iron_spread(
        quotes,
        {"spot": 500, "expiry": "2026-10-08", "at": NOW.isoformat()},
        _cfg(),
        NOW,
        "iron_butterfly",
    ) is None


def test_local_ledger_restores_four_legs_and_closes(tmp_path: Path) -> None:
    state = ledger.empty_state("owner", "account")
    position = select_iron_spread(
        _quotes(),
        {"spot": 500, "expiry": "2026-10-08", "at": NOW.isoformat()},
        _cfg(),
        NOW,
        "iron_butterfly",
    )
    assert position is not None
    state = ledger.open_position(tmp_path, state, position)
    restored = ledger.load(tmp_path, "owner", "account")
    assert restored["position"]["combo_id"] == state["position"]["combo_id"]
    assert len(ledger.local_position_rows(restored["position"])) == 4
    closed = ledger.close_position(tmp_path, restored, exit_price=0.5, reason="test")
    assert closed["position"] is None
    assert len(closed["closed_trades"]) == 1


def test_malformed_ledger_is_rejected(tmp_path: Path) -> None:
    path = ledger.state_path(tmp_path, "owner", "account")
    path.write_text('{"schema":"iron_four_leg_simulation.v1","owner_id":"owner","account_id":"account","execution_model":"iron_four_leg_local_sim.v1","position":{"variant":"iron_butterfly","contracts":1,"legs":[]}}', encoding="utf-8")
    with pytest.raises(ValueError, match="requires_four_legs"):
        ledger.load(tmp_path, "owner", "account")

