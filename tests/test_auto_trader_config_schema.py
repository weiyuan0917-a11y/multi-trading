from api.schemas_auto_trader import AutoTraderConfigBody


def test_config_body_preserves_multi_market_fields() -> None:
    body = AutoTraderConfigBody.model_validate(
        {
            "market": "us",
            "enabled_markets": ["us", "hk"],
            "market_configs": {
                "us": {"interval_seconds": 360},
                "hk": {"interval_seconds": 180},
            },
        }
    )

    payload = body.model_dump(exclude_none=True)
    assert payload["enabled_markets"] == ["us", "hk"]
    assert payload["market_configs"]["hk"]["interval_seconds"] == 180


def test_config_body_accepts_pair_trading_settings() -> None:
    body = AutoTraderConfigBody.model_validate(
        {
            "pair_mode": True,
            "pair_trading": {
                "enabled": True,
                "pairs": {"semiconductor-3x": {"long_symbol": "SOXL.US", "short_symbol": "SOXS.US"}},
            },
        }
    )

    payload = body.model_dump(exclude_none=True)
    assert payload["pair_mode"] is True
    assert payload["pair_trading"]["enabled"] is True
    assert payload["pair_trading"]["pairs"]["semiconductor-3x"]["long_symbol"] == "SOXL.US"
