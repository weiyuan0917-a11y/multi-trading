from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from api.brokers.base import BrokerContexts, BrokerCredentials
from api.services import account_registry as registry_module


class _Adapter:
    def create_contexts(self, credentials: BrokerCredentials) -> BrokerContexts:
        if credentials.app_key == "fail":
            raise RuntimeError("target connection failed")
        return BrokerContexts(quote=SimpleNamespace(close=lambda: None), trade=SimpleNamespace(close=lambda: None))

    @staticmethod
    def is_connect_error(_err) -> bool:
        return True


@pytest.fixture()
def isolated_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(registry_module, "_ACCOUNTS_DATA_DIR", str(tmp_path))
    with patch("api.services.account_registry.get_broker_adapter", return_value=_Adapter()):
        yield registry_module.AccountRegistry()


def _credentials(key: str) -> BrokerCredentials:
    return BrokerCredentials(app_key=key, app_secret="secret-value", access_token="token-value", extras={"private_key": "pem-value"})


def test_credentials_are_encrypted_at_rest_and_reload(isolated_registry, tmp_path):
    isolated_registry.register_account(owner_id="alice", account_id="main", broker_provider="longbridge", credentials=_credentials("key-value"))
    raw = (tmp_path / "alice.json").read_text(encoding="utf-8")
    assert "key-value" not in raw
    assert "secret-value" not in raw
    assert "token-value" not in raw
    assert "pem-value" not in raw
    assert json.loads(raw)["accounts"][0]["credentials"]["encrypted"].startswith(("dpapi:v1:", "aesgcm:v1:"))

    with patch("api.services.account_registry.get_broker_adapter", return_value=_Adapter()):
        restored = registry_module.AccountRegistry().get_account_record("main", owner_id="alice")
    assert restored.credentials == _credentials("key-value")
    assert restored.status == "registered"
    assert restored.quote_ctx is None


def test_registered_or_error_account_is_not_connected(isolated_registry):
    rec = isolated_registry.register_account(owner_id="alice", account_id="main", broker_provider="longbridge", credentials=_credentials("key"))
    assert isolated_registry.has_connected_account(owner_id="alice") is False
    rec.status = "error"
    assert isolated_registry.has_connected_account(owner_id="alice") is False


def test_failed_account_switch_keeps_old_account_active(isolated_registry):
    isolated_registry.register_account(owner_id="alice", account_id="old", broker_provider="longbridge", credentials=_credentials("ok"))
    isolated_registry.register_account(owner_id="alice", account_id="new", broker_provider="longbridge", credentials=_credentials("fail"))
    isolated_registry.connect_account("old", owner_id="alice")

    with pytest.raises(RuntimeError, match="target connection failed"):
        isolated_registry.connect_account("new", owner_id="alice")

    old = isolated_registry.get_account_record("old", owner_id="alice")
    assert isolated_registry.get_default_account_id(owner_id="alice") == "old"
    assert isolated_registry.is_record_connected(old) is True
    assert isolated_registry.has_connected_account(owner_id="alice") is True


def test_account_switch_keeps_other_contexts_for_independent_market_data(isolated_registry):
    isolated_registry.register_account(owner_id="alice", account_id="execution", broker_provider="longbridge", credentials=_credentials("execution"))
    isolated_registry.register_account(owner_id="alice", account_id="market", broker_provider="longbridge", credentials=_credentials("market"))
    isolated_registry.connect_account("execution", owner_id="alice")
    isolated_registry.ensure_contexts("market", owner_id="alice", allow_non_default=True)

    isolated_registry.connect_account("execution", owner_id="alice")

    market = isolated_registry.get_account_record("market", owner_id="alice")
    assert market.manual_disconnected is False
    assert isolated_registry.is_record_connected(market) is True


def test_market_route_can_reopen_legacy_auto_disconnected_account(isolated_registry):
    isolated_registry.register_account(owner_id="alice", account_id="execution", broker_provider="longbridge", credentials=_credentials("execution"))
    isolated_registry.register_account(owner_id="alice", account_id="market", broker_provider="longbridge", credentials=_credentials("market"))
    isolated_registry.connect_account("execution", owner_id="alice")
    market = isolated_registry.get_account_record("market", owner_id="alice")
    market.manual_disconnected = True
    market.status = "disconnected"

    isolated_registry.ensure_contexts(
        "market",
        owner_id="alice",
        allow_non_default=True,
        allow_manual_reconnect=True,
    )

    assert market.manual_disconnected is False
    assert isolated_registry.is_record_connected(market) is True
