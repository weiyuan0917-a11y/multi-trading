"""Immutable factor combinations and reviewed, scheduled Paper signal snapshots."""
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Any, Callable, Literal

import numpy as np
import pandas as pd
from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field

from api.factor_lab import FactorLabError, _bars_to_frame, _factor_series, _shadow_plan, normalize_factor_proposal
from api.factor_lab_handoff import FactorLabPaperHandoffStore
from api.factor_lab_paper import FactorLabPaperLedgerStore
from api.schemas_auto_trader import FactorLabPaperHandoffBody
from api.factor_lab_sessions import calendar_for, completed_session, validate_signal_snapshot


class StrategyFreezeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: Literal["us", "hk", "cn"]
    snapshot_id: str = Field(min_length=1, max_length=120)
    artifact_hash: str = Field(pattern=r"^[a-fA-F0-9]{64}$")


class StrategyRefreshBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: Literal["us", "hk", "cn"]
    strategy_id: str = Field(pattern=r"^FLSV-[a-f0-9]{24}$")


class StrategyPublishBody(FactorLabPaperHandoffBody):
    strategy_id: str = Field(pattern=r"^FLSV-[a-f0-9]{24}$")
    max_research_age_days: int = Field(default=90, ge=1, le=365)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def utc(value: str) -> datetime:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise FactorLabError("strategy_timestamp_timezone_required")
    return stamp.astimezone(timezone.utc)


def signal_schedule(payload: dict[str, Any], now: datetime) -> dict[str, Any]:
    calendar = calendar_for(payload["market"])
    schedule = calendar.schedule
    try:
        closed_date = completed_session(payload["market"], now)
    except ValueError as exc:
        raise FactorLabError(str(exc)) from exc
    anchor = pd.Timestamp(payload["anchor_date"])
    if anchor not in schedule.index:
        raise FactorLabError("strategy_anchor_not_session")
    start = int(schedule.index.get_loc(anchor))
    last = int(schedule.index.get_loc(closed_date))
    interval = payload["rebalance_days"]
    periods = max(0, (last - start) // interval)
    due = start + periods * interval
    next_index = due + interval
    return {"status": "ready" if periods else "waiting", "as_of": schedule.index[due].date().isoformat(),
            "latest_completed_date": closed_date.date().isoformat(),
            "next_signal_date": schedule.index[next_index].date().isoformat() if next_index < len(schedule) else None}


class FactorStrategyStore:
    def __init__(self, root: Path, market: str):
        if market not in {"us", "hk", "cn"}:
            raise FactorLabError("invalid_market")
        self.owner_root, self.market = Path(root), market
        self.root = self.owner_root / "strategies" / market

    def _lock(self):
        self.root.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.root / "strategy.lock"), timeout=1)

    def _version_path(self, strategy_id: str) -> Path:
        if not re.fullmatch(r"FLSV-[a-f0-9]{24}", strategy_id):
            raise FactorLabError("strategy_id_invalid")
        return self.root / "versions" / f"{strategy_id}.json"

    def get(self, strategy_id: str) -> dict[str, Any]:
        raw = FactorLabPaperLedgerStore._read_json(self._version_path(strategy_id))
        if not raw:
            raise FactorLabError("strategy_missing_or_corrupt")
        value = raw.get("payload") or {}
        hashed = digest(value)
        if raw.get("strategy_id") != strategy_id or raw.get("content_hash") != hashed or strategy_id != f"FLSV-{hashed[:24]}" or value.get("market") != self.market:
            raise FactorLabError("strategy_content_mismatch")
        return raw

    def freeze(self, snapshot: dict[str, Any], request: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
        if snapshot.get("market") != self.market or any(snapshot.get(key) != request.get(key) for key in ("snapshot_id", "artifact_hash")):
            raise FactorLabError("strategy_source_changed")
        if not snapshot.get("ok") or not (snapshot.get("portfolio_backtest") or {}).get("ok"):
            raise FactorLabError("strategy_requires_valid_backtest")
        if (snapshot.get("approval") or {}).get("execution_allowed") or (snapshot.get("shadow_plan") or {}).get("status") != "shadow_only":
            raise FactorLabError("strategy_requires_shadow_snapshot")
        try:
            validate_signal_snapshot(snapshot)
        except ValueError as exc:
            raise FactorLabError(str(exc)) from exc
        selected = snapshot.get("selected_factors") or []
        if not 1 <= len(selected) <= 12 or len({row["id"] for row in selected}) != len(selected):
            raise FactorLabError("strategy_factors_invalid")
        factors = [{**normalize_factor_proposal(row), "weight": float(row["weight"])} for row in selected]
        if any(not isfinite(row["weight"]) or row["weight"] < 0 for row in factors) or abs(sum(row["weight"] for row in factors) - 1) > 1e-5:
            raise FactorLabError("strategy_weights_invalid")
        symbols = sorted((snapshot.get("data_manifest") or {}).get("symbols") or [])
        suffixes = {"us": {"US"}, "hk": {"HK"}, "cn": {"SH", "SZ"}}[self.market]
        if not 3 <= len(symbols) <= 60 or len(set(symbols)) != len(symbols) or any(symbol.rsplit(".", 1)[-1] not in suffixes for symbol in symbols):
            raise FactorLabError("strategy_universe_invalid")
        config = snapshot["config"]
        capital = float(config["initial_capital"])
        top_k, interval = int(config["top_k"]), int(config["rebalance_days"])
        if not isfinite(capital) or capital <= 0 or not 1 <= top_k <= min(50, len(symbols)) or not 1 <= interval <= 21:
            raise FactorLabError("strategy_config_invalid")
        payload = {"market": self.market, "factors": factors, "symbols": symbols, "top_k": top_k,
                   "rebalance_days": interval, "capital": capital, "anchor_date": snapshot["shadow_plan"]["as_of"],
                   "source_snapshot_id": snapshot["snapshot_id"], "source_artifact_hash": snapshot["artifact_hash"],
                   "research_generated_at": snapshot["generated_at"], "backtest": snapshot["portfolio_backtest"], "split": snapshot.get("split", {})}
        utc(payload["research_generated_at"])
        hashed = digest(payload)
        strategy_id = f"FLSV-{hashed[:24]}"
        with self._lock():
            if self._version_path(strategy_id).exists():
                return {"ok": True, "duplicate": True, "strategy": self.summary(self.get(strategy_id))}
            version = {"strategy_id": strategy_id, "content_hash": hashed,
                       "created_at": (now or datetime.now(timezone.utc)).isoformat(), "payload": payload}
            FactorLabPaperLedgerStore._write_json(self._version_path(strategy_id), version)
        return {"ok": True, "duplicate": False, "strategy": self.summary(version)}

    @staticmethod
    def summary(version: dict[str, Any]) -> dict[str, Any]:
        payload = version["payload"]
        return {key: value for key, value in {**payload, "strategy_id": version["strategy_id"],
                                            "created_at": version["created_at"], "backtest_metrics": payload["backtest"].get("metrics", {})}.items() if key != "backtest"}

    def list(self) -> list[dict[str, Any]]:
        return [self.summary(self.get(path.stem)) for path in sorted((self.root / "versions").glob("FLSV-*.json"),
                key=lambda path: path.stat().st_mtime, reverse=True)[:100]]

    def _signal(self, path: Path) -> dict[str, Any]:
        raw = FactorLabPaperLedgerStore._read_json(path)
        if not raw or raw.get("content_hash") != digest(raw.get("snapshot")):
            raise FactorLabError("strategy_signal_corrupt")
        snapshot = raw["snapshot"]
        if (snapshot.get("strategy_source") or {}).get("strategy_id") != path.parent.name or (snapshot.get("shadow_plan") or {}).get("as_of") != path.stem or snapshot.get("market") != self.market:
            raise FactorLabError("strategy_signal_provenance_mismatch")
        return snapshot

    def refresh(self, strategy_id: str, fetch_bars: Callable, *, now: datetime | None = None) -> dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        with self._lock():
            version = self.get(strategy_id)
            payload = version["payload"]
            schedule = signal_schedule(payload, current)
            if schedule["status"] == "waiting":
                return {"ok": True, **schedule, "snapshot": None}
            path = self.root / "signals" / strategy_id / f"{schedule['as_of']}.json"
            if path.exists():
                return {"ok": True, **schedule, "duplicate": True, "snapshot": self._signal(path)}
            # Freeze the whole cross section. Missing members cannot silently
            # change factor ranks or renormalize the factor weights.
            active_factors = [row for row in payload["factors"] if row["weight"] > 0]
            window = max(int(value) for row in active_factors for value in row["params"].values()) + 1
            calendar = calendar_for(self.market)
            date = pd.Timestamp(schedule["as_of"])
            index = int(calendar.sessions.get_loc(date))
            dates = calendar.sessions[max(0, index - window + 1):index + 1]
            if len(dates) != window:
                raise FactorLabError("strategy_insufficient_calendar_history")
            lookback = max(120, (current.date() - dates[0].date()).days + 30)
            with ThreadPoolExecutor(max_workers=min(6, len(payload["symbols"]))) as executor:
                futures = {symbol: executor.submit(fetch_bars, symbol, lookback, "1d") for symbol in payload["symbols"]}
                frames = {}
                for symbol, future in futures.items():
                    try:
                        frame = _bars_to_frame(list(future.result() or [])).reindex(dates)
                        if not np.isfinite(frame.to_numpy()).all() or (frame[["open", "close"]] <= 0).any().any():
                            raise ValueError("missing_or_invalid_session_bars")
                    except Exception as exc:
                        raise FactorLabError(f"strategy_data_incomplete:{symbol}:{exc}") from exc
                    frames[symbol] = frame
            factor_frames = {}
            for factor in active_factors:
                panel = pd.DataFrame({symbol: _factor_series(frame, factor) for symbol, frame in frames.items()})
                if not np.isfinite(panel.loc[date].to_numpy()).all():
                    raise FactorLabError(f"strategy_factor_unavailable:{factor['id']}")
                factor_frames[factor["id"]] = panel
            bar_data = {symbol: [[stamp.date().isoformat(), *map(float, row)] for stamp, row in frame.iterrows()] for symbol, frame in frames.items()}
            data_hash = digest(bar_data)
            artifact = digest({"strategy": version["content_hash"], "as_of": schedule["as_of"], "data_hash": data_hash})
            shadow = _shadow_plan(close_prices=pd.DataFrame({symbol: frame["close"] for symbol, frame in frames.items()}),
                factor_frames=factor_frames, factor_weights={row["id"]: row["weight"] for row in active_factors},
                top_k=payload["top_k"], capital=payload["capital"], artifact_hash=artifact)
            if shadow["status"] != "shadow_only":
                raise FactorLabError(shadow.get("reason", "shadow_cross_section_incomplete"))
            snapshot = {"ok": True, "snapshot_id": f"FLS-{artifact[:24]}", "artifact_hash": artifact,
                "generated_at": current.isoformat(), "market": self.market, "mode": "strategy_signal_shadow",
                "approval": {"execution_allowed": False}, "selected_factors": payload["factors"],
                "portfolio_backtest": payload["backtest"], "shadow_plan": shadow,
                "strategy_source": {"strategy_id": strategy_id, "research_snapshot_id": payload["source_snapshot_id"],
                                    "research_generated_at": payload["research_generated_at"], "backtest_recomputed": False},
                "data_manifest": {"symbols": payload["symbols"], "data_hash": data_hash, "first_date": dates[0].date().isoformat(), "as_of": schedule["as_of"]}}
            FactorLabPaperLedgerStore._write_json(path, {"snapshot": snapshot, "content_hash": digest(snapshot)})
            return {"ok": True, **schedule, "duplicate": False, "snapshot": snapshot}

    def publish(self, request: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        with self._lock():
            payload = self.get(request["strategy_id"])["payload"]
            age = (current - utc(payload["research_generated_at"])).total_seconds()
            if not 0 <= age <= request.get("max_research_age_days", 90) * 86400:
                raise FactorLabError("strategy_research_stale")
            schedule = signal_schedule(payload, current)
            if schedule["status"] != "ready":
                raise FactorLabError("strategy_not_due")
            path = self.root / "signals" / request["strategy_id"] / f"{schedule['as_of']}.json"
            signal = self._signal(path)
            if signal["snapshot_id"] != request["snapshot_id"] or signal["artifact_hash"] != request["artifact_hash"]:
                raise FactorLabError("strategy_signal_changed_refresh_required")
            # Publishing a late refresh must not make an old signal look new.
            if (current.date() - pd.Timestamp(schedule["as_of"]).date()).days > request.get("max_snapshot_age_days", 7):
                raise FactorLabError("strategy_signal_stale")
            return FactorLabPaperHandoffStore(self.owner_root).publish(signal, request, now=current)
