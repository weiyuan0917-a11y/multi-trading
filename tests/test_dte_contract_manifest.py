from __future__ import annotations

from api.services.qqq_0dte_quote_store import (
    list_dte_contract_manifests,
    load_dte_contract_manifest,
    read_dte_contract_manifest,
    upsert_dte_contract_manifest,
)


def _contracts():
    return [
        {
            "option_symbol": "QQQ261016C600000.US",
            "right": "C",
            "strike": 600,
            "reason": "entry_long_call",
        },
        {
            "option_symbol": "QQQ261016P590000.US",
            "right": "P",
            "strike": 590,
            "reason": "entry_long_put",
        },
    ]


def test_manifest_upsert_is_idempotent_and_replaces_membership(tmp_path):
    db_path = tmp_path / "quotes.sqlite3"
    first = upsert_dte_contract_manifest(
        owner_id="Alice",
        session_date="2026-10-16",
        dte=0,
        expiry="2026-10-16",
        contracts=_contracts(),
        db_path=str(db_path),
    )
    second = upsert_dte_contract_manifest(
        owner_id="alice",
        session_date="2026-10-16",
        dte=0,
        expiry="2026-10-16",
        contracts=list(reversed(_contracts())),
        db_path=str(db_path),
    )

    assert first["manifest_id"] == second["manifest_id"]
    assert [row["option_symbol"] for row in second["contracts"]] == [
        "QQQ261016C600000.US",
        "QQQ261016P590000.US",
    ]
    assert len(list_dte_contract_manifests(owner_id="alice", db_path=str(db_path))) == 1

    replaced = upsert_dte_contract_manifest(
        owner_id="alice",
        session_date="2026-10-16",
        dte=0,
        expiry="2026-10-16",
        contracts=[
            {
                "symbol": "QQQ261016C601000.US",
                "right": "c",
                "strike": 601,
                "reason": "replacement",
            }
        ],
        db_path=str(db_path),
    )
    assert replaced["manifest_id"] == first["manifest_id"]
    assert replaced["contracts"] == [
        {
            "option_symbol": "QQQ261016C601000.US",
            "right": "C",
            "strike": 601.0,
            "reason": "replacement",
        }
    ]
    assert read_dte_contract_manifest(
        owner_id="alice",
        session_date="2026-10-16",
        dte=0,
        expiry="2026-10-16",
        db_path=str(db_path),
    )["contracts"] == replaced["contracts"]


def test_load_manifest_supports_project_root_and_multiple_expiries(tmp_path):
    db_path = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    upsert_dte_contract_manifest(
        owner_id="alice",
        session_date="2026-10-16",
        dte=1,
        expiry="2026-10-17",
        contracts=[_contracts()[0]],
        expected_session_minutes=390,
        db_path=str(db_path),
    )
    upsert_dte_contract_manifest(
        owner_id="alice",
        session_date="2026-10-16",
        dte=1,
        expiry="2026-10-18",
        contracts=[_contracts()[1]],
        db_path=str(db_path),
    )

    loaded = load_dte_contract_manifest(
        tmp_path, "alice", "2026-10-16", 1
    )
    assert loaded["dte"] == 1
    assert len(loaded["manifests"]) == 2
    assert loaded["manifest_id"] is None
    assert len(loaded["manifest_ids"]) == 2
    assert loaded["expiry"] is None
    assert {row["option_symbol"] for row in loaded["contracts"]} == {
        "QQQ261016C600000.US",
        "QQQ261016P590000.US",
    }

    one = load_dte_contract_manifest(
        tmp_path, "alice", "2026-10-16", 1, expiry="2026-10-18"
    )
    assert one["expiry"] == "2026-10-18"
    assert one["manifest_id"]
    assert one["manifest_ids"] == [one["manifest_id"]]
    assert one["expected_session_minutes"] == 390
    assert one["contracts"][0]["right"] == "P"


def test_core_manifest_loader_exposes_authoritative_metadata_and_filter(tmp_path):
    db_path = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    manifest = upsert_dte_contract_manifest(
        owner_id="alice",
        session_date="2026-10-19",
        dte=0,
        expiry="2026-10-19",
        contracts=[{**_contracts()[0], "is_core": True}],
        manifest_scope="core",
        manifest_status="frozen",
        active_from="2026-10-19",
        db_path=str(db_path),
    )
    loaded = load_dte_contract_manifest(tmp_path, "alice", "2026-10-19", 0)
    assert loaded["manifest_id"] == manifest["manifest_id"]
    assert loaded["manifest_ids"] == [manifest["manifest_id"]]
    assert loaded["authoritative"] is True
    assert loaded["is_core"] is True
    assert loaded["manifest_scope"] == "core"
    assert loaded["manifest_status"] == "frozen"
    assert loaded["core_contracts"][0]["option_symbol"] == _contracts()[0]["option_symbol"]
    assert loaded["active_from"] == "2026-10-19"

    filtered = load_dte_contract_manifest(
        tmp_path,
        "alice",
        "2026-10-19",
        0,
        manifest_ids=[manifest["manifest_id"]],
    )
    assert filtered["manifest_id"] == manifest["manifest_id"]


def test_mixed_manifest_prefers_core_frozen_metadata(tmp_path):
    db_path = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    manifest = upsert_dte_contract_manifest(
        owner_id="alice",
        session_date="2026-10-21",
        dte=0,
        expiry="2026-10-21",
        contracts=[
            {**_contracts()[0], "manifest_scope": "discovery", "manifest_status": "active"},
            {**_contracts()[1], "manifest_scope": "core", "is_core": True, "manifest_status": "frozen", "frozen_at": "2026-10-21T13:25:00+00:00"},
        ],
        manifest_scope="discovery",
        manifest_status="active",
        db_path=str(db_path),
    )

    loaded = load_dte_contract_manifest(tmp_path, "alice", "2026-10-21", 0)
    assert loaded["manifest_id"] == manifest["manifest_id"]
    assert loaded["manifest_scope"] == "core"
    assert loaded["manifest_status"] == "frozen"
    assert loaded["frozen_at"] == "2026-10-21T13:25:00+00:00"
    assert loaded["is_core"] is True

