from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from api.factor_lab_sessions import validate_signal_snapshot


FACTOR_LAB_HANDOFF_VERSION = "factor_lab_worker_handoff_v1"
PAPER_CONFIRMATION = "PUBLISH_PAPER_ONLY"
_HANDOFF_LOCK = threading.RLock()


class FactorLabHandoffError(ValueError):
    pass


def _utc_datetime(value: Any) -> datetime:
    raw = str(value or "").strip()
    if not raw:
        raise FactorLabHandoffError("snapshot_generated_at_missing")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except Exception as exc:
        raise FactorLabHandoffError("snapshot_generated_at_invalid") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _handoff_gates(snapshot: dict[str, Any], request: dict[str, Any], *, now: datetime) -> dict[str, Any]:
    if str(request.get("confirmation") or "") != PAPER_CONFIRMATION:
        raise FactorLabHandoffError("paper_confirmation_required")
    market = str(request.get("market") or "").strip().lower()
    if str(snapshot.get("market") or "").strip().lower() != market:
        raise FactorLabHandoffError("snapshot_market_mismatch")
    if str(snapshot.get("snapshot_id") or "") != str(request.get("snapshot_id") or ""):
        raise FactorLabHandoffError("snapshot_id_mismatch")
    if str(snapshot.get("artifact_hash") or "") != str(request.get("artifact_hash") or ""):
        raise FactorLabHandoffError("artifact_hash_mismatch")

    approval = snapshot.get("approval") if isinstance(snapshot.get("approval"), dict) else {}
    shadow = snapshot.get("shadow_plan") if isinstance(snapshot.get("shadow_plan"), dict) else {}
    if bool(approval.get("execution_allowed")) or bool(shadow.get("execution_allowed")):
        raise FactorLabHandoffError("source_snapshot_must_be_non_executable")
    if str(shadow.get("status") or "") != "shadow_only":
        raise FactorLabHandoffError("shadow_plan_not_ready")
    feasibility = snapshot.get("factor_feasibility") or snapshot.get("feasibility")
    if isinstance(feasibility, dict) and str(feasibility.get("research_requirement_status") or "") == "blocked":
        # A generic price-volume result must not be handed off as though it
        # satisfied an explicitly requested fundamental/news/intraday study.
        raise FactorLabHandoffError("research_requirements_not_met")
    try:
        validate_signal_snapshot(snapshot)
    except (ValueError, KeyError, TypeError) as exc:
        raise FactorLabHandoffError(str(exc)) from exc
    if not list(snapshot.get("selected_factors") or []):
        raise FactorLabHandoffError("selected_factors_empty")

    backtest = snapshot.get("portfolio_backtest") if isinstance(snapshot.get("portfolio_backtest"), dict) else {}
    if not bool(backtest.get("ok")):
        raise FactorLabHandoffError("portfolio_backtest_not_valid")
    metrics = backtest.get("metrics") if isinstance(backtest.get("metrics"), dict) else {}
    trading_days = int(metrics.get("trading_days") or 0)
    sharpe = float(metrics.get("sharpe_ratio") or 0.0)
    drawdown = float(metrics.get("max_drawdown_pct") or 0.0)
    # Paper is a simulation gate. Keep it meaningful for the default 60/20/20
    # split without requiring a full year of common history before testing.
    min_test_days = int(request.get("min_test_days", 40))
    min_sharpe = float(request.get("min_sharpe_ratio", 0.0))
    max_drawdown = float(request.get("max_drawdown_pct", 30.0))
    if trading_days < min_test_days:
        raise FactorLabHandoffError("test_period_too_short")
    if sharpe < min_sharpe:
        raise FactorLabHandoffError("sharpe_below_paper_gate")
    if drawdown > max_drawdown:
        raise FactorLabHandoffError("drawdown_above_paper_gate")

    generated_at = _utc_datetime(snapshot.get("generated_at"))
    age_seconds = (now - generated_at).total_seconds()
    max_age_days = int(request.get("max_snapshot_age_days", 7))
    if age_seconds < -300:
        raise FactorLabHandoffError("snapshot_generated_in_future")
    if age_seconds > max_age_days * 86400:
        raise FactorLabHandoffError("snapshot_stale")

    targets = list(shadow.get("target_positions") or [])
    signals = list(shadow.get("signals") or [])
    if not targets or len(targets) > 50:
        raise FactorLabHandoffError("target_positions_invalid")
    if len(signals) != len(targets):
        raise FactorLabHandoffError("shadow_signal_target_count_mismatch")
    symbols: set[str] = set()
    idempotency_keys: set[str] = set()
    total_weight = 0.0
    for target in targets:
        if not isinstance(target, dict):
            raise FactorLabHandoffError("target_position_must_be_object")
        symbol = str(target.get("symbol") or "").strip().upper()
        if not symbol or symbol in symbols:
            raise FactorLabHandoffError("target_symbol_invalid_or_duplicate")
        symbols.add(symbol)
        weight = float(target.get("target_weight") or 0.0)
        price = float(target.get("reference_price") or 0.0)
        quantity = int(target.get("target_quantity") or 0)
        if weight <= 0.0 or weight > 1.0 or price <= 0.0 or quantity < 0:
            raise FactorLabHandoffError("target_position_values_invalid")
        total_weight += weight
    if total_weight > 1.000001:
        raise FactorLabHandoffError("target_weights_exceed_one")
    signal_symbols: set[str] = set()
    for signal in signals:
        if not isinstance(signal, dict):
            raise FactorLabHandoffError("shadow_signal_must_be_object")
        key = str(signal.get("idempotency_key") or "").strip()
        if not key or key in idempotency_keys:
            raise FactorLabHandoffError("shadow_idempotency_key_invalid_or_duplicate")
        idempotency_keys.add(key)
        signal_symbol = str(signal.get("symbol") or "").strip().upper()
        if signal_symbol not in symbols:
            raise FactorLabHandoffError("shadow_signal_symbol_not_targeted")
        if signal_symbol in signal_symbols:
            raise FactorLabHandoffError("shadow_signal_symbol_duplicate")
        signal_symbols.add(signal_symbol)
    if signal_symbols != symbols:
        raise FactorLabHandoffError("shadow_signal_targets_incomplete")

    return {
        "snapshot_age_seconds": round(max(0.0, age_seconds), 3),
        "max_snapshot_age_days": max_age_days,
        "trading_days": trading_days,
        "min_test_days": min_test_days,
        "sharpe_ratio": sharpe,
        "min_sharpe_ratio": min_sharpe,
        "max_drawdown_pct": drawdown,
        "max_drawdown_gate_pct": max_drawdown,
        "target_count": len(targets),
        "target_weight_sum": round(total_weight, 8),
    }


def build_paper_handoff(
    snapshot: dict[str, Any],
    request: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    gates = _handoff_gates(snapshot, request, now=current)
    shadow = snapshot["shadow_plan"]
    seed = "|".join(
        [
            FACTOR_LAB_HANDOFF_VERSION,
            str(snapshot.get("artifact_hash") or ""),
            str(shadow.get("rebalance_id") or ""),
            "paper",
        ]
    )
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    handoff_id = f"FLH-{digest[:20].upper()}"
    signals = []
    for row in list(shadow.get("signals") or []):
        signals.append(
            {
                "signal_id": row.get("signal_id"),
                "idempotency_key": row.get("idempotency_key"),
                "symbol": row.get("symbol"),
                "action": "reconcile_target_position",
                "target_weight": row.get("target_weight"),
                "target_quantity": row.get("target_quantity"),
                "reference_price": row.get("reference_price"),
                "status": "paper_queued",
            }
        )
    return {
        "ok": True,
        "version": FACTOR_LAB_HANDOFF_VERSION,
        "handoff_id": handoff_id,
        "created_at": current.isoformat(),
        "market": snapshot.get("market"),
        "mode": "paper",
        "status": "queued",
        "execution_allowed": False,
        "live_execution_allowed": False,
        "dry_run_required": True,
        "source": {
            "type": "factor_lab",
            "snapshot_id": snapshot.get("snapshot_id"),
            "artifact_hash": snapshot.get("artifact_hash"),
            "rebalance_id": shadow.get("rebalance_id"),
            "as_of": shadow.get("as_of"),
            **({"strategy": snapshot["strategy_source"]} if snapshot.get("strategy_source") else {}),
        },
        "approval": {
            "scope": "paper_only",
            "confirmation": PAPER_CONFIRMATION,
            "live_confirmation_present": False,
        },
        "gates": gates,
        "worker_contract": {
            "consumer": "auto_trader_worker",
            "action": "reconcile_target_position",
            "position_source": "paper_ledger",
            "require_position_reconciliation": True,
            "require_market_open_reprice": True,
            "real_order_submission_forbidden": True,
        },
        "target_positions": list(shadow.get("target_positions") or []),
        "signals": signals,
    }


class FactorLabPaperHandoffStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
            handle.write("\n")
        os.replace(temp, path)

    def publish(self, snapshot: dict[str, Any], request: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
        handoff = build_paper_handoff(snapshot, request, now=now)
        path = self.root / "worker_handoffs" / "paper" / f"{handoff['handoff_id']}.json"
        with _HANDOFF_LOCK:
            if path.is_file():
                try:
                    with path.open("r", encoding="utf-8") as handle:
                        existing = json.load(handle)
                    return {"ok": True, "duplicate": True, "handoff": existing}
                except Exception:
                    pass
            self._write_json(path, handoff)
            self._write_json(self.root / "worker_handoffs" / "paper" / "latest.json", handoff)
            ledger = self.root / "worker_handoffs" / "paper_handoffs.jsonl"
            ledger.parent.mkdir(parents=True, exist_ok=True)
            with ledger.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(handoff, ensure_ascii=False, default=str) + "\n")
        return {"ok": True, "duplicate": False, "handoff": handoff}

    def list(self, limit: int = 50, market: str | None = None) -> list[dict[str, Any]]:
        ledger = self.root / "worker_handoffs" / "paper_handoffs.jsonl"
        if not ledger.is_file():
            return []
        rows: list[dict[str, Any]] = []
        try:
            with ledger.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        value = json.loads(line)
                        if isinstance(value, dict) and (market is None or value.get("market") == market):
                            rows.append(value)
                    except Exception:
                        continue
        except Exception:
            return []
        return rows[-max(1, min(500, int(limit))) :][::-1]

    def get(self, handoff_id: str) -> dict[str, Any] | None:
        key = str(handoff_id or "").strip()
        if not key:
            return None
        path = self.root / "worker_handoffs" / "paper" / f"{key}.json"
        try:
            with path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else None
        except Exception:
            return None
