from __future__ import annotations

import json
from pathlib import Path

from api import runtime_bridge as rt


class _FakeMain:
    def __init__(self, root: Path) -> None:
        self.ROOT = str(root)

    @staticmethod
    def _qqq_live_status_account_context(instance: str, owner_id: str | None) -> dict[str, str]:
        return {
            "owner_id": str(owner_id or "").lower(),
            "account_id": "account-1",
            "broker_provider": "longbridge",
        }

    @staticmethod
    def _manual_review_lock_matches_context(lock: dict, context: dict) -> bool:
        return all(not context.get(key) or lock.get(key) == context.get(key) for key in ("owner_id", "account_id", "broker_provider"))


def _write_lock(tmp_path: Path) -> Path:
    path = tmp_path / "data" / "qqq_0dte" / "live_worker_manual_review_lock.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "locked": True,
                "instance": "0dte",
                "created_at": "2026-08-03T14:51:45+00:00",
                "reason": "post_entry_order_state_uncertain",
                "order_ids": ["order-1"],
                "expected_symbols": ["QQQ260803C696000.US"],
                "owner_id": "owner-1",
                "account_id": "account-1",
                "broker_provider": "longbridge",
            }
        ),
        encoding="utf-8",
    )
    return path


def _patch_context(monkeypatch, tmp_path: Path) -> None:
    fake_main = _FakeMain(tmp_path)
    monkeypatch.setattr(rt, "_m", lambda: fake_main)


def test_manual_review_lock_clears_after_terminal_order_and_zero_position(monkeypatch, tmp_path: Path) -> None:
    lock_path = _write_lock(tmp_path)
    _patch_context(monkeypatch, tmp_path)
    monkeypatch.setattr(
        rt,
        "options_orders",
        lambda **kwargs: {
            "orders": [
                {
                    "order_id": "order-1",
                    "symbol": "QQQ260803C696000.US",
                    "status": "OrderStatus.Canceled",
                    "filled_quantity": 0,
                }
            ]
        },
    )
    monkeypatch.setattr(rt, "options_positions", lambda **kwargs: {"positions": []})

    result = rt.qqq_0dte_live_worker_manual_review_lock_clear(
        {"confirmed": True, "note": "test"}, owner_id="owner-1"
    )

    assert result["ok"] is True
    assert result["cleared"] is True
    assert result["verification"]["residual_positions"] == []
    assert not lock_path.exists()
    lifecycle = lock_path.with_name("live_worker_order_lifecycle.jsonl").read_text(encoding="utf-8")
    assert "manual_review_lock_cleared" in lifecycle


def test_manual_review_lock_stays_when_order_is_not_terminal(monkeypatch, tmp_path: Path) -> None:
    lock_path = _write_lock(tmp_path)
    _patch_context(monkeypatch, tmp_path)
    monkeypatch.setattr(
        rt,
        "options_orders",
        lambda **kwargs: {
            "orders": [
                {
                    "order_id": "order-1",
                    "symbol": "QQQ260803C696000.US",
                    "status": "OrderStatus.WaitToNew",
                    "filled_quantity": 0,
                }
            ]
        },
    )
    monkeypatch.setattr(rt, "options_positions", lambda **kwargs: {"positions": []})

    result = rt.qqq_0dte_live_worker_manual_review_lock_clear({"confirmed": True}, owner_id="owner-1")

    assert result["ok"] is False
    assert result["error"] == "manual_review_order_not_terminal"
    assert lock_path.exists()


def test_manual_review_lock_stays_when_related_position_remains(monkeypatch, tmp_path: Path) -> None:
    lock_path = _write_lock(tmp_path)
    _patch_context(monkeypatch, tmp_path)
    monkeypatch.setattr(
        rt,
        "options_orders",
        lambda **kwargs: {
            "orders": [
                {
                    "order_id": "order-1",
                    "symbol": "QQQ260803C696000.US",
                    "status": "Filled",
                    "filled_quantity": 1,
                }
            ]
        },
    )
    monkeypatch.setattr(
        rt,
        "options_positions",
        lambda **kwargs: {"positions": [{"symbol": "QQQ260803C696000.US", "quantity": 1}]},
    )

    result = rt.qqq_0dte_live_worker_manual_review_lock_clear({"confirmed": True}, owner_id="owner-1")

    assert result["ok"] is False
    assert result["error"] == "manual_review_residual_position"
    assert result["verification"]["residual_positions"][0]["quantity"] == 1
    assert lock_path.exists()


def test_manual_review_lock_requires_explicit_confirmation(monkeypatch, tmp_path: Path) -> None:
    lock_path = _write_lock(tmp_path)
    _patch_context(monkeypatch, tmp_path)

    result = rt.qqq_0dte_live_worker_manual_review_lock_clear({}, owner_id="owner-1")

    assert result["ok"] is False
    assert result["error"] == "manual_review_lock_clear_confirmation_required"
    assert lock_path.exists()


def test_manual_review_lock_ignores_inferred_internal_order_ids(monkeypatch, tmp_path: Path) -> None:
    lock_path = _write_lock(tmp_path)
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    data["order_ids"].append("inferred:QQQ260803C696000.US:123")
    lock_path.write_text(json.dumps(data), encoding="utf-8")
    _patch_context(monkeypatch, tmp_path)
    monkeypatch.setattr(
        rt,
        "options_orders",
        lambda **kwargs: {
            "orders": [
                {
                    "order_id": "order-1",
                    "symbol": "QQQ260803C696000.US",
                    "status": "Canceled",
                    "filled_quantity": 0,
                }
            ]
        },
    )
    monkeypatch.setattr(rt, "options_positions", lambda **kwargs: {"positions": []})

    result = rt.qqq_0dte_live_worker_manual_review_lock_clear({"confirmed": True}, owner_id="owner-1")

    assert result["ok"] is True
    assert result["cleared"] is True
    assert result["verification"]["ignored_internal_order_ids"] == ["inferred:QQQ260803C696000.US:123"]


def test_manual_review_lock_clear_uses_active_instance_artifacts(monkeypatch, tmp_path: Path) -> None:
    legacy_lock = _write_lock(tmp_path)
    instance_dir = tmp_path / "data" / "owners" / "owner-1" / "worker_instances" / "active"
    instance_dir.mkdir(parents=True)
    active_lock = instance_dir / "manual_review_lock.json"
    active_lock.write_text(legacy_lock.read_text(encoding="utf-8"), encoding="utf-8")
    _patch_context(monkeypatch, tmp_path)
    fake_main = rt._m()
    fake_main._worker_instance_artifact = lambda _type, name, _fallback, **_kwargs: str(
        instance_dir / ("manual_review_lock.json" if name == "manual_review_lock" else "order_lifecycle.jsonl")
    )
    monkeypatch.setattr(rt, "options_orders", lambda **_kwargs: {
        "orders": [{"order_id": "order-1", "symbol": "QQQ260803C696000.US", "status": "Canceled"}]
    })
    monkeypatch.setattr(rt, "options_positions", lambda **_kwargs: {"positions": []})

    result = rt.qqq_0dte_live_worker_manual_review_lock_clear({"confirmed": True}, owner_id="owner-1")

    assert result["cleared"] is True
    assert not active_lock.exists()
    assert legacy_lock.exists()
    assert "manual_review_lock_cleared" in (instance_dir / "order_lifecycle.jsonl").read_text(encoding="utf-8")
