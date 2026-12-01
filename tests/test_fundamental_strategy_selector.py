from api.fundamental_strategy_selector import build_fundamental_profiles, select_entry_rule


def test_growth_quality_profile_selects_breakout():
    profiles, meta = build_fundamental_profiles(
        {
            "generated_at": "2026-08-10T00:00:00+00:00",
            "external_research": {
                "symbol_factors": [
                    {"symbol": "AAPL.US", "growth_score": 0.9, "quality_score": 0.8}
                ]
            },
        }
    )
    result = select_entry_rule("AAPL.US", profiles["AAPL.US"])
    assert result["selected_rule"] == "breakout"
    assert result["reason_code"] == "fundamental_growth_quality_favors_breakout"
    assert meta["profile_count"] == 1


def test_value_oversold_profile_selects_mean_reversion():
    result = select_entry_rule(
        "MSFT.US",
        {"source": "research_snapshot", "valuation_score": 0.88, "oversold_score": 0.76},
    )
    assert result["selected_rule"] == "mean_reversion"


def test_missing_or_conflicting_profile_falls_back_to_cross():
    missing = select_entry_rule("NVDA.US", None)
    conflict = select_entry_rule(
        "NVDA.US",
        {"growth_score": 0.7, "valuation_score": 0.72},
    )
    assert missing["selected_rule"] == "strategy_cross"
    assert missing["reason_code"] == "fundamental_profile_unavailable"
    assert conflict["selected_rule"] == "strategy_cross"
    assert conflict["reason_code"] == "fundamental_direction_conflict"


def test_configured_profile_takes_precedence_over_snapshot():
    profiles, _ = build_fundamental_profiles(
        {"strong_stocks": [{"symbol": "AAPL.US", "growth_score": 0.9}]},
        {"AAPL.US": {"valuation_score": 0.9}},
    )
    assert profiles["AAPL.US"]["source"] == "config"
    assert select_entry_rule("AAPL.US", profiles["AAPL.US"])["selected_rule"] == "mean_reversion"
