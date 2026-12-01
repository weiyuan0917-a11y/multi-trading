from types import SimpleNamespace
from unittest.mock import patch

from api.services import global_market_fallback as fallback


def _account_record():
    return SimpleNamespace(
        broker_provider="longbridge",
        credentials=SimpleNamespace(
            app_key="current-app-key",
            app_secret="current-app-secret",
            access_token="current-access-token",
        ),
    )


def test_reserved_system_owner_uses_current_local_owner_account():
    registry = SimpleNamespace(get_account_record=lambda owner_id=None: _account_record())
    with (
        patch.dict("os.environ", {"LOCAL_AGENT_OWNER_ID": "local"}, clear=False),
        patch("api.services.account_registry.get_account_registry", return_value=registry),
        patch(
            "config.user_env_store.resolve_user_env_with_defaults",
            side_effect=AssertionError("reserved owner must not use user env fallback"),
        ),
    ):
        values = fallback._longbridge_credentials_for_owner("__system__")

    assert values == (
        "current-app-key",
        "current-app-secret",
        "current-access-token",
        "account_registry:local",
    )


def test_persist_user_owner_cannot_select_stale_persisted_credentials():
    registry = SimpleNamespace(get_account_record=lambda owner_id=None: _account_record())
    with (
        patch.dict("os.environ", {"LOCAL_AGENT_OWNER_ID": "local"}, clear=False),
        patch("api.services.account_registry.get_account_registry", return_value=registry),
    ):
        values = fallback._longbridge_credentials_for_owner("persist_user")

    assert values[0:3] == (
        "current-app-key",
        "current-app-secret",
        "current-access-token",
    )
    assert values[3] == "account_registry:local"
