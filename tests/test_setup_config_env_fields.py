from api.schemas_setup import SetupConfigBody
from api.services.setup_service import apply_setup_env_updates, build_setup_config_response


def test_sec_edgar_user_agent_is_preserved_and_saved() -> None:
    value = "MultiTrading research contact=owner@example.com"
    payload = SetupConfigBody.model_validate({"sec_edgar_user_agent": value}).model_dump()
    env_data: dict[str, str] = {}

    changed = apply_setup_env_updates(
        payload=payload,
        env_data=env_data,
        env_var_map={"sec_edgar_user_agent": "SEC_EDGAR_USER_AGENT"},
    )

    assert payload["sec_edgar_user_agent"] == value
    assert env_data["SEC_EDGAR_USER_AGENT"] == value
    assert changed == ["SEC_EDGAR_USER_AGENT"]


def test_setup_response_returns_sec_edgar_user_agent() -> None:
    value = "MultiTrading research contact=owner@example.com"

    response = build_setup_config_response(
        env_data={"SEC_EDGAR_USER_AGENT": value},
        feishu_cfg={},
        mask_secret=lambda secret: secret,
    )

    assert response["values"]["sec_edgar_user_agent"] == value
