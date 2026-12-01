import json
from datetime import datetime, timezone

from scripts.option_strategy_broker_preflight import build_preflight


NOW = datetime(2026, 10, 15, 8, 0, tzinfo=timezone.utc)


def seed(root, *, account_id="paper-1", paper_0dte=True, paper_1dte=False):
    for instance, paper in (("0dte", paper_0dte), ("1dte", paper_1dte)):
        path = root / f"data/owners/alice/qqq_{instance}/live_worker_config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"owner_id": "alice", "account_id": account_id,
                                    "broker_provider": "longbridge", "dry_run": False,
                                    "paper_account": paper, "strategy_config": {"symbol": "QQQ.US"}}),
                        encoding="utf-8")


def _account(account_id="paper-1", *, quote=True, trade=True):
    return {"owner_id": "alice", "account_id": account_id, "broker_provider": "longbridge",
            "is_default": True, "status": "ready" if quote and trade else "registered",
            "quote_ready": quote, "trade_ready": trade, "manual_disconnected": False,
            "last_error": None, "last_init_at": None}


def _detail():
    return {"account": {"credentials": {"longport_app_key_configured": True,
                                          "longport_app_secret_configured": True,
                                          "longport_access_token_configured": True,
                                          "app_secret": "super-secret",
                                          "access_token": "super-token"}}}


def test_preflight_keeps_paper_marker_separate_from_broker_environment(tmp_path):
    seed(tmp_path)
    report = build_preflight(root=tmp_path, owner_id="alice", now=NOW,
                             accounts=[_account()], details={"paper-1": _detail()},
                             diagnostics={"owner_id": "alice", "owner_scoped": True,
                                          "account_registered": True, "default_account_id": "paper-1",
                                          "quote_ctx_ready": True, "trade_ctx_ready": True,
                                          "probe": {"requested": False, "ok": None}})
    assert report["read_only"] is True
    assert report["broker_probe_requested"] is False
    assert report["broker_connection_verified"] is True
    assert report["broker_account_verified"] is False
    assert report["instances"][0]["configuration"]["paper_declared"] is True
    assert report["instances"][0]["broker_environment"]["verified"] is False
    assert "broker_context_not_ready" not in report["instances"][0]["blockers"]
    assert "broker_environment_unverified" in report["instances"][0]["blockers"]


def test_probe_flag_is_recorded_without_turning_connection_into_environment_proof(tmp_path):
    seed(tmp_path)
    report = build_preflight(root=tmp_path, owner_id="alice", now=NOW, probe=True,
                             accounts=[_account()], details={"paper-1": _detail()},
                             diagnostics={"owner_id": "alice", "owner_scoped": True,
                                          "account_registered": True, "default_account_id": "paper-1",
                                          "quote_ctx_ready": True, "trade_ctx_ready": True,
                                          "probe": {"requested": True, "ok": True}})
    assert report["broker_probe_requested"] is True
    assert report["broker_connection_verified"] is True
    assert report["broker_account_verified"] is False


def test_preflight_surfaces_missing_account_and_connection(tmp_path):
    seed(tmp_path, account_id="missing")
    report = build_preflight(root=tmp_path, owner_id="alice", now=NOW,
                             accounts=[_account("other", quote=False, trade=False)],
                             details={"other": _detail()}, diagnostics={})
    zero = report["instances"][0]
    assert zero["account"] is None
    assert "account_not_registered" in zero["blockers"]
    assert "broker_environment_unverified" in zero["blockers"]


def test_preflight_does_not_emit_credentials(tmp_path):
    seed(tmp_path)
    report = build_preflight(root=tmp_path, owner_id="alice", now=NOW,
                             accounts=[_account()], details={"paper-1": _detail()}, diagnostics={})
    serialized = json.dumps(report, ensure_ascii=False)
    assert "super-secret" not in serialized
    assert "super-token" not in serialized
