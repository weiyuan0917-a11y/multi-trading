import json
from pathlib import Path

from api import runtime_bridge as rt


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")


def test_option_auto_trade_records_reads_qqq_ledger_and_decision_tail(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rt, "_qqq_live_status_context", lambda _instance, _owner_id=None: {"owner_id": "local", "account_id": "paper"})
    monkeypatch.setattr(rt, "_m", lambda: type("M", (), {"ROOT": str(tmp_path)})())
    _write_jsonl(
        tmp_path / "data" / "qqq_0dte" / "live_worker_execution_ledger.jsonl",
        [
            {
                "at": "2026-06-12T14:30:00+00:00",
                "order_id": "live-1",
                "symbol": "QQQ260612C700000.US",
                "side": "buy",
                "contracts": 1,
                "price": 1.2,
                "owner_id": "local",
                "account_id": "paper",
            }
        ],
    )
    _write_jsonl(
        tmp_path / "data" / "qqq_0dte" / "live_worker_decision_tail.jsonl",
        [
            {
                "at": "2026-06-12T14:35:00+00:00",
                "owner_id": "local",
                "account_id": "paper",
                "action": {
                    "action": "entry",
                    "ok": True,
                    "detail": {
                        "step": "entry",
                        "order": {
                            "dry_run": True,
                            "mode": "single_leg",
                            "order": {
                                "order_id": "dry_run:QQQ260612P690000.US:buy:1",
                                "symbol": "QQQ260612P690000.US",
                                "side": "buy",
                                "contracts": 1,
                                "price": 0.8,
                                "dry_run": True,
                            },
                        },
                    },
                },
            }
        ],
    )

    result = rt.option_auto_trade_records_get("options-0dte", limit=10, owner_id="local")

    assert result["ok"] is True
    assert result["returned"] == 2
    assert [row["symbol"] for row in result["items"]] == ["QQQ260612P690000.US", "QQQ260612C700000.US"]
    assert result["items"][0]["mode"] == "simulated"
    assert result["items"][1]["mode"] == "live"


def test_option_auto_trade_records_prefers_active_worker_instance_artifact(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rt, "_qqq_live_status_context", lambda _instance, _owner_id=None: {"owner_id": "local"})
    instance_ledger = tmp_path / "data" / "owners" / "local" / "worker_instances" / "qqq-instance" / "execution_ledger.jsonl"
    _write_jsonl(
        instance_ledger,
        [{
            "at": "2026-09-01T14:30:00+00:00",
            "order_id": "instance-1",
            "symbol": "QQQ260901C700000.US",
            "side": "buy",
            "contracts": 1,
            "price": 1.2,
            "owner_id": "local",
        }],
    )

    class FakeModule:
        ROOT = str(tmp_path)

        @staticmethod
        def _worker_instance_artifact(worker_type, artifact, fallback, *, owner_id=None):
            assert worker_type == "qqq_0dte"
            assert artifact == "execution_ledger"
            assert owner_id == "local"
            return str(instance_ledger)

    monkeypatch.setattr(rt, "_m", lambda: FakeModule())
    result = rt.option_auto_trade_records_get("options-0dte", limit=10, owner_id="local")

    assert result["ok"] is True
    assert result["items"][0]["order_id"] == "instance-1"
    assert result["path"] == str(instance_ledger)


def test_option_auto_trade_records_uses_latest_stopped_worker_instance(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rt, "_qqq_live_status_context", lambda _instance, _owner_id=None: {"owner_id": "local"})
    instance_ledger = tmp_path / "data" / "owners" / "local" / "worker_instances" / "qqq-stopped" / "execution_ledger.jsonl"
    _write_jsonl(
        instance_ledger,
        [{
            "at": "2026-09-02T14:30:00+00:00",
            "order_id": "stopped-instance-1",
            "symbol": "QQQ260902C700000.US",
            "side": "buy",
            "contracts": 1,
            "price": 1.2,
            "owner_id": "local",
        }],
    )

    class FakeRegistry:
        def list_instances(self, *, owner_id=None):
            assert owner_id == "local"
            return [{
                "worker_type": "qqq_0dte",
                "updated_at": "2026-09-02T15:00:00+00:00",
                "paths": {"execution_ledger": str(instance_ledger)},
            }]

    class FakeModule:
        ROOT = str(tmp_path)
        WORKER_INSTANCE_REGISTRY = FakeRegistry()

        @staticmethod
        def _worker_instance_artifact(_worker_type, _artifact, fallback, *, owner_id=None):
            return fallback

    monkeypatch.setattr(rt, "_m", lambda: FakeModule())
    result = rt.option_auto_trade_records_get("options-0dte", limit=10, owner_id="local")

    assert result["ok"] is True
    assert result["items"][0]["order_id"] == "stopped-instance-1"
    assert result["path"] == str(instance_ledger)


def test_option_auto_trade_records_merges_owner_scoped_and_legacy_qqq_ledger(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rt, "_qqq_live_status_context", lambda _instance, _owner_id=None: {"owner_id": "local", "account_id": "paper"})
    monkeypatch.setattr(rt, "_m", lambda: type("M", (), {"ROOT": str(tmp_path)})())
    _write_jsonl(
        tmp_path / "data" / "qqq_0dte" / "live_worker_execution_ledger.jsonl",
        [
            {
                "at": "2026-06-12T14:30:00+00:00",
                "order_id": "legacy-1",
                "symbol": "QQQ260612C700000.US",
                "side": "buy",
                "contracts": 1,
                "price": 1.2,
                "owner_id": "local",
                "account_id": "paper",
            }
        ],
    )
    _write_jsonl(
        tmp_path / "data" / "owners" / "local" / "qqq_0dte" / "live_worker_execution_ledger.jsonl",
        [
            {
                "at": "2026-06-12T15:30:00+00:00",
                "order_id": "owner-1",
                "symbol": "QQQ260612P690000.US",
                "side": "buy",
                "contracts": 1,
                "price": 0.8,
                "owner_id": "local",
                "account_id": "paper",
            }
        ],
    )

    result = rt.option_auto_trade_records_get("options-0dte", limit=10, owner_id="local")

    assert result["ok"] is True
    assert [row["symbol"] for row in result["items"]] == ["QQQ260612P690000.US", "QQQ260612C700000.US"]
    assert result["paths"][0].replace("\\", "/").endswith("data/owners/local/qqq_0dte/live_worker_execution_ledger.jsonl")
    assert result["path"].replace("\\", "/").endswith("data/owners/local/qqq_0dte/live_worker_execution_ledger.jsonl")


def test_option_auto_trade_records_enriches_ledger_from_decision_tail_by_order_id(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rt, "_qqq_live_status_context", lambda _instance, _owner_id=None: {"owner_id": "local", "account_id": "paper"})
    monkeypatch.setattr(rt, "_m", lambda: type("M", (), {"ROOT": str(tmp_path)})())
    ledger_path = tmp_path / "data" / "owners" / "local" / "qqq_0dte" / "live_worker_execution_ledger.jsonl"
    decision_path = tmp_path / "data" / "owners" / "local" / "qqq_0dte" / "live_worker_decision_tail.jsonl"
    _write_jsonl(
        ledger_path,
        [{
            "at": "2026-06-12T14:30:02+00:00",
            "order_id": "same-order",
            "symbol": "QQQ260612P690000.US",
            "side": "sell",
            "contracts": 1,
            "price": 1.5,
            "owner_id": "local",
            "account_id": "paper",
        }],
    )
    _write_jsonl(
        decision_path,
        [{
            "at": "2026-06-12T14:30:00+00:00",
            "owner_id": "local",
            "account_id": "paper",
            "action": {
                "action": "exit",
                "ok": True,
                "close_reason": "stop_loss:pnl_pct=-0.35<=-0.35",
                "entry_strategy_variant": "reaction_zone_pro",
                "detail": {
                    "order": {
                        "mode": "single_leg",
                        "order": {
                            "order_id": "same-order",
                            "symbol": "QQQ260612P690000.US",
                            "side": "sell",
                            "contracts": 1,
                            "price": 1.5,
                        },
                    },
                },
            },
        }],
    )

    result = rt.option_auto_trade_records_get("options-0dte", limit=10, owner_id="local")

    assert result["returned"] == 1
    assert result["items"][0]["entry_strategy_variant"] == "reaction_zone_pro"
    assert result["items"][0]["close_reason"].startswith("stop_loss")


def test_option_auto_trade_records_marks_broker_manual_close_and_uses_fill_time(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rt, "_qqq_live_status_context", lambda _instance, _owner_id=None: {"owner_id": "local", "account_id": "paper"})
    monkeypatch.setattr(rt, "_m", lambda: type("M", (), {"ROOT": str(tmp_path)})())
    _write_jsonl(
        tmp_path / "data" / "qqq_0dte" / "live_worker_execution_ledger.jsonl",
        [
            {
                "at": "2026-07-16T23:02:09+00:00",
                "ts": 1784214002,
                "order_id": "manual-exit-1",
                "symbol": "QQQ260716P709000.US",
                "side": "sell",
                "contracts": 1,
                "price": 5.49,
                "event": "manual_close",
                "source": "broker_manual_close",
                "close_reason": "manual_close",
                "owner_id": "local",
                "account_id": "paper",
            }
        ],
    )

    result = rt.option_auto_trade_records_get("options-0dte", limit=10, owner_id="local")

    row = result["items"][0]
    assert row["action"] == "manual_close"
    assert row["price"] == 5.49
    assert row["at"] == "2026-07-16T15:00:02+00:00"


def test_option_auto_trade_records_reads_swing_dry_run_exit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(rt, "_stock_options_swing_status_context", lambda _owner_id=None: {"owner_id": "local", "account_id": "paper"})
    monkeypatch.setattr(rt, "_m", lambda: type("M", (), {"ROOT": str(tmp_path)})())
    _write_jsonl(
        tmp_path / "data" / "stock_options_swing" / "live_worker_execution_ledger.jsonl",
        [
            {
                "event": "exit_dry_run",
                "at": "2026-06-12T15:30:00+00:00",
                "underlying": "AAPL.US",
                "option_symbol": "AAPL260619C200000.US",
                "contracts": 1,
                "price": 3.4,
                "owner_id": "local",
                "account_id": "paper",
                "order_preview": {
                    "symbol": "AAPL260619C200000.US",
                    "side": "sell",
                    "contracts": 1,
                    "price": 3.4,
                },
            }
        ],
    )

    result = rt.option_auto_trade_records_get("options-swing", limit=10, owner_id="local")

    assert result["ok"] is True
    assert result["returned"] == 1
    row = result["items"][0]
    assert row["symbol"] == "AAPL260619C200000.US"
    assert row["action"] == "close"
    assert row["mode"] == "simulated"
    assert row["side"] == "sell"
