from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from api.etf_pair_trading import (
    PairConfig,
    PairState,
    PairTradingController,
    normalize_pair_trading_config,
    pair_configs_from_pool,
)


NOW = datetime(2026, 11, 23, 10, tzinfo=ZoneInfo("America/New_York"))


def quote(price: float, *, now: datetime = NOW, spread_bps: float = 10.0) -> dict[str, float | str]:
    half_spread = price * spread_bps / 10000 / 2
    return {
        "last": price,
        "bid": price - half_spread,
        "ask": price + half_spread,
        "timestamp": now.isoformat(),
    }


def make_pair(**overrides: object) -> PairConfig:
    raw = {
        "long_symbol": "SOXL.US",
        "short_symbol": "SOXS.US",
        "enabled": True,
        "max_quote_age_seconds": 5,
        "confirmation_bars": 1,
    }
    raw.update(overrides)
    return PairConfig.from_dict("semiconductor-3x", "us", raw)


def test_pair_config_normalization_and_pool_derivation() -> None:
    cfg = normalize_pair_trading_config({"enabled": True, "confirmation_bars": 3})
    assert cfg["enabled"] is True
    assert cfg["confirmation_bars"] == 3

    pairs = pair_configs_from_pool(
        {"us": {"SOXL.US": "SOXS.US"}},
        "us",
        cfg,
    )
    assert len(pairs) == 1
    assert pairs[0].long_symbol == "SOXL.US"
    assert pairs[0].short_symbol == "SOXS.US"


def test_flat_pair_opens_only_the_leading_leg() -> None:
    controller = PairTradingController()
    pair = make_pair()

    decision = controller.evaluate(
        pair,
        now=NOW,
        score_long=0.86,
        score_short=0.55,
        long_quote=quote(100),
        short_quote=quote(20),
    )

    assert decision.action == "open_long"
    assert decision.target_symbol == "SOXL.US"
    assert decision.target_side == "long"


def test_confirmation_bars_require_repeated_signal() -> None:
    controller = PairTradingController()
    pair = make_pair(confirmation_bars=2)

    first = controller.evaluate(
        pair,
        now=NOW,
        score_long=0.86,
        score_short=0.55,
        long_quote=quote(100),
        short_quote=quote(20),
    )
    second = controller.evaluate(
        pair,
        now=NOW + timedelta(minutes=1),
        score_long=0.86,
        score_short=0.55,
        long_quote=quote(100, now=NOW + timedelta(minutes=1)),
        short_quote=quote(20, now=NOW + timedelta(minutes=1)),
    )

    assert first.reason == "confirmation_pending"
    assert second.action == "open_long"


def test_opposite_signal_closes_current_leg_before_switching() -> None:
    controller = PairTradingController()
    pair = make_pair(cooldown_minutes=10)
    controller.apply_fill("semiconductor-3x", "buy", side="long", price=100, timestamp=NOW, config=pair)

    decision = controller.evaluate(
        pair,
        now=NOW + timedelta(minutes=2),
        score_long=0.40,
        score_short=0.90,
        long_quote=quote(99, now=NOW + timedelta(minutes=2)),
        short_quote=quote(20, now=NOW + timedelta(minutes=2)),
        held_side="long",
        entry_price=100,
        current_price=99,
        opened_at=NOW,
    )

    assert decision.action == "close"
    assert decision.target_side == "short"
    assert decision.reason.startswith("opposite_signal_switch_pending")

    controller.apply_fill("semiconductor-3x", "sell", side="long", price=99, timestamp=NOW + timedelta(minutes=2), config=pair)
    blocked = controller.evaluate(
        pair,
        now=NOW + timedelta(minutes=3),
        score_long=0.40,
        score_short=0.90,
        long_quote=quote(99, now=NOW + timedelta(minutes=3)),
        short_quote=quote(20, now=NOW + timedelta(minutes=3)),
    )
    assert blocked.reason == "cooldown"


def test_force_flat_and_quote_guards() -> None:
    controller = PairTradingController()
    pair = make_pair(force_flat="15:55")
    controller.apply_fill("semiconductor-3x", "buy", side="long", price=100, timestamp=NOW, config=pair)

    forced = controller.evaluate(
        pair,
        now=NOW.replace(hour=15, minute=56),
        score_long=0.80,
        score_short=0.40,
        long_quote=quote(100, now=NOW.replace(hour=15, minute=56)),
        short_quote=quote(20, now=NOW.replace(hour=15, minute=56)),
        held_side="long",
        entry_price=100,
        current_price=100,
        opened_at=NOW,
    )
    assert forced.action == "close"
    assert forced.reason == "force_flat_session_end"

    fresh = controller.evaluate(
        make_pair(),
        now=NOW,
        score_long=0.90,
        score_short=0.40,
        long_quote=quote(100, spread_bps=100),
        short_quote=quote(20),
    )
    assert fresh.action == "hold"
    assert fresh.reason == "quote_guard:long_wide_spread"


def test_risk_exit_accepts_string_price() -> None:
    controller = PairTradingController()
    pair = make_pair(hard_stop_pct=1.0)
    controller.apply_fill("semiconductor-3x", "buy", side="long", price=100, timestamp=NOW, config=pair)

    decision = controller.evaluate(
        pair,
        now=NOW + timedelta(minutes=1),
        score_long=0.50,
        score_short=0.50,
        long_quote=quote(98.5, now=NOW + timedelta(minutes=1)),
        short_quote=quote(20, now=NOW + timedelta(minutes=1)),
        held_side="long",
        entry_price="100",  # type: ignore[arg-type]
        current_price="98.5",  # type: ignore[arg-type]
        opened_at=NOW,
    )
    assert decision.action == "close"
    assert decision.reason == "hard_stop"
    assert controller.state("semiconductor-3x") == PairState.LONG.value



def test_signal_reversal_exit_requires_confirmation_and_risk_exit_stays_immediate() -> None:
    pair = make_pair(exit_strategy="signal_reversal", confirmation_bars=2)
    controller = PairTradingController()
    controller.apply_fill("semiconductor-3x", "buy", side="long", price=100, timestamp=NOW, config=pair)
    first_time = NOW + timedelta(minutes=1)
    second_time = NOW + timedelta(minutes=2)
    first = controller.evaluate(
        pair, now=first_time, score_long=0.35, score_short=0.90,
        long_quote=quote(100, now=first_time), short_quote=quote(20, now=first_time),
        held_side="long", entry_price=100, current_price=100, opened_at=NOW,
    )
    second = controller.evaluate(
        pair, now=second_time, score_long=0.35, score_short=0.90,
        long_quote=quote(100, now=second_time), short_quote=quote(20, now=second_time),
        held_side="long", entry_price=100, current_price=100, opened_at=NOW,
    )
    assert first.reason == "exit_confirmation_pending"
    assert second.action == "close"

    risk_pair = make_pair(exit_strategy="risk_only", hard_stop_pct=1.0)
    risk_controller = PairTradingController()
    risk_controller.apply_fill("semiconductor-3x", "buy", side="long", price=100, timestamp=NOW, config=risk_pair)
    stopped = risk_controller.evaluate(
        risk_pair, now=NOW + timedelta(minutes=1), score_long=0.2, score_short=0.9,
        long_quote=quote(98, now=NOW + timedelta(minutes=1)), short_quote=quote(20, now=NOW + timedelta(minutes=1)),
        held_side="long", entry_price=100, current_price=98, opened_at=NOW,
    )
    assert stopped.action == "close"
    assert stopped.reason == "hard_stop"


def test_daily_loss_is_dollar_pnl_and_runtime_round_trips() -> None:
    pair = make_pair(max_daily_loss=50, cooldown_minutes=0)
    controller = PairTradingController()
    controller.apply_fill("semiconductor-3x", "buy", side="long", price=100, timestamp=NOW, config=pair, quantity=10)
    controller.apply_fill("semiconductor-3x", "sell", side="long", price=94, timestamp=NOW + timedelta(minutes=1), config=pair, quantity=10)
    assert controller.snapshot()["semiconductor-3x"]["realized_pnl_today"] == -60

    restored = PairTradingController()
    restored.restore(controller.snapshot())
    assert restored.snapshot() == controller.snapshot()
    decision = restored.evaluate(
        pair, now=NOW + timedelta(minutes=2), score_long=0.9, score_short=0.2,
        long_quote=quote(100), short_quote=quote(20),
    )
    assert decision.action == "kill"
    assert decision.reason == "pair_daily_loss_limit"


def test_execution_mode_defaults_to_safe_shadow_and_invalid_mode_is_shadow() -> None:
    assert normalize_pair_trading_config({})["execution_mode"] == "shadow"
    assert normalize_pair_trading_config({"execution_mode": "live_now"})["execution_mode"] == "shadow"


@pytest.mark.parametrize(("market", "beijing", "held", "reason"), [
    ("us", "2026-11-23T13:21:49", None, "before_session_start"),  # Scan 228
    ("us", "2026-11-23T22:34:59", None, "before_session_start"),
    ("us", "2026-11-23T22:35:00", None, "short_score_leads"),
    ("us", "2026-11-24T04:29:59", None, "short_score_leads"),
    ("us", "2026-11-24T04:30:00", None, "new_entries_stopped"),
    ("us", "2026-11-24T04:54:59", "short", "holding_leg"),
    ("us", "2026-11-24T04:55:00", "short", "force_flat_session_end"),
    ("us", "2026-07-13T21:34:59", None, "before_session_start"),
    ("us", "2026-07-13T21:35:00", None, "short_score_leads"),
    ("us", "2026-07-14T03:30:00", None, "new_entries_stopped"),
    ("us", "2026-07-14T03:55:00", "short", "force_flat_session_end"),
    ("hk", "2026-11-23T09:35:00", None, "short_score_leads"),
    ("cn", "2026-11-23T15:30:00", None, "new_entries_stopped"),
])
def test_market_session_boundaries_from_beijing(market, beijing, held, reason):
    stamp = datetime.fromisoformat(beijing + "+08:00")
    utc = stamp.astimezone(timezone.utc)
    result = PairTradingController().evaluate(
        make_pair(market=market), now=stamp, score_long=.60, score_short=.99999,
        long_quote=quote(100, now=utc), short_quote=quote(20, now=utc), held_side=held,
    )
    assert result.reason == reason
    market_zone = {"us": "America/New_York", "cn": "Asia/Shanghai", "hk": "Asia/Hong_Kong"}[market]
    expected_market_time = stamp.astimezone(ZoneInfo(market_zone)).isoformat()
    assert result.guards["market_time"] == expected_market_time
    assert datetime.fromisoformat(result.guards["market_time"]) == utc
    assert result.guards["market_timezone"] == market_zone
    if beijing == "2026-11-23T13:21:49":
        assert result.guards["market_time"] == "2026-11-23T00:21:49-05:00"
        assert "confirmation" not in result.guards


def test_fill_and_restore_keep_us_trade_day_across_beijing_midnight():
    pair = make_pair()
    controller = PairTradingController()
    for ts in ("2026-11-23T23:59:00+08:00", "2026-11-24T00:01:00+08:00"):
        controller.apply_fill(pair.pair_id, "buy", timestamp=ts, config=pair)
    restored = PairTradingController()
    restored.restore(controller.snapshot())
    at = datetime.fromisoformat("2026-11-24T00:02:00+08:00")
    restored.evaluate(pair, now=at, held_side="long", long_quote=quote(100, now=at))
    runtime = restored.snapshot()[pair.pair_id]
    assert (runtime["day_key"], runtime["trades_today"]) == ("2026-11-23", 2)
    restored.evaluate(pair, now="2026-11-24T13:00:00+08:00")
    assert restored.snapshot()[pair.pair_id]["trades_today"] == 0


def test_equivalent_legacy_local_and_utc_stamps_for_quote_age_and_cooldown():
    pair = make_pair()
    controller = PairTradingController()
    # Historical service snapshots stored offset-free wall time on the backend host.
    now = NOW.astimezone(timezone.utc)
    local_naive = now.astimezone().replace(tzinfo=None)
    controller.restore({pair.pair_id: {"day_key": NOW.date().isoformat(), "cooldown_until": (local_naive + timedelta(seconds=5)).isoformat()}})
    assert controller.evaluate(pair, now=now).reason == "cooldown"
    result = controller.evaluate(pair, now=now + timedelta(seconds=6), score_long=0.9, score_short=0.2,
                                 long_quote=quote(100, now=local_naive), short_quote=quote(20, now=now))
    assert "stale" in result.reason
