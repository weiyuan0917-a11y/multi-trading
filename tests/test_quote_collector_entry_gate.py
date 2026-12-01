from api.runtime_bridge import (
    _collector_entry_gate_from_quality,
    _collector_research_release_quality,
)


def test_entry_gate_ignores_full_chain_breadth_when_selected_depth_is_fresh() -> None:
    gate = _collector_entry_gate_from_quality(
        {
            "status": "blocked",
            "breadth_status": "blocked",
            "executable_latest_age_seconds": 30,
            "provider_future_executable_contracts": 0,
        },
        {
            "selected_contract_count": 2,
            "selected_quote_age_ok_count": 2,
            "selected_quote_gate_pass_count": 2,
            "selected_quote_gate_coverage_pct": 100.0,
        },
    )

    assert gate["status"] == "ready"
    assert gate["blocked"] is False
    assert gate["valid_depth_contract_count"] == 2


def test_entry_gate_blocks_missing_depth_or_stale_selected_contracts() -> None:
    gate = _collector_entry_gate_from_quality(
        {"status": "ready", "executable_latest_age_seconds": 240},
        {
            "selected_contract_count": 2,
            "selected_quote_age_ok_count": 1,
            "selected_quote_gate_pass_count": 0,
        },
    )

    assert gate["status"] == "blocked"
    assert "selected_core_valid_depth_missing" in gate["blocks"]
    assert "selected_core_quotes_stale" in gate["blocks"]


def test_research_release_quality_preserves_breadth_as_diagnostic() -> None:
    quality = _collector_research_release_quality(
        {
            "status": "ready",
            "breadth_status": "blocked",
            "freshness_status": "degraded",
            "quality_layers": {
                "point_in_time": {"status": "ready"},
                "executable_quotes": {"status": "ready"},
            },
        }
    )

    assert quality["research_status"] == "ready"
    assert quality["release_status"] == "ready"
    assert quality["breadth_status"] == "blocked"

