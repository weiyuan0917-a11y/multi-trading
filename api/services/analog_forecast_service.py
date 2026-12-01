"""Historical analog (nearest-neighbour) forecasts for intraday stock bars.

The service deliberately works on completed bars only.  It compares the current
session prefix with the same prefix of prior sessions and aggregates the
following bars into a conditional return distribution.  It does not place
orders and is safe to use from both backtests and live dry-run scans.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import math
import os
import re
from statistics import median
import tempfile
from typing import Any, Iterable

try:  # numpy is a project dependency; keep a small pure-Python fallback for reuse.
    import numpy as np
except ImportError:  # pragma: no cover - only used in minimal installations
    np = None  # type: ignore[assignment]


_ANALOG_CACHE_ROOT = os.path.abspath(
    os.getenv("MULTITRADING_ANALOG_CACHE_DIR")
    or os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "analog_forecast")
)


def _safe_cache_component(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "unknown"))[:80]


def _analog_cache_path(symbol: str | None, kline: str, config: "AnalogForecastConfig") -> str:
    horizons = "-".join(str(x) for x in config.forecast_horizons_minutes)
    name = "__".join(
        _safe_cache_component(x)
        for x in (symbol or "generic", kline, config.session_mode, config.observation_minutes, horizons)
    )
    return os.path.join(_ANALOG_CACHE_ROOT, f"{name}.json")


def _load_analog_cache(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return payload if isinstance(payload, dict) and isinstance(payload.get("sessions"), list) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _write_analog_cache(path: str, payload: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="analog-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, path)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


@dataclass(frozen=True)
class AnalogForecastConfig:
    history_days: int = 750
    observation_minutes: int = 30
    forecast_horizons_minutes: tuple[int, ...] = (30, 60)
    top_k: int = 20
    min_candidate_days: int = 20
    distance_tau: float = 1.0
    # Backtests do not need to recompute a forecast on every intraday bar.
    # This controls the minimum spacing between two signal decisions.
    decision_interval_minutes: int = 15
    # ``all`` preserves the raw bar stream; ``rth`` keeps 09:30-16:00 ET.
    # The public service defaults to ``all`` for backwards compatibility;
    # production backtest/auto-trader callers explicitly use ``rth``.
    session_mode: str = "all"
    # ``normal`` includes quantiles and analog details; ``lightweight`` only
    # computes fields required for trading signals.
    calculation_mode: str = "normal"
    # Optional quality gates.  Zero keeps the historical behaviour; callers
    # can enable them to reject weak nearest-neighbour matches.
    min_distance_score: float = 0.0
    min_effective_sample_size: float = 0.0
    require_horizon_agreement: bool = False
    signal_mode: str = "strict"
    min_signal_score: float = 0.65

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> "AnalogForecastConfig":
        raw = raw if isinstance(raw, dict) else {}
        horizons = raw.get("forecast_horizons_minutes", (30, 60))
        if not isinstance(horizons, (list, tuple)):
            horizons = (30, 60)
        parsed_horizons = tuple(sorted({max(5, int(x)) for x in horizons if str(x).strip()})) or (30, 60)
        session_mode = str(raw.get("session_mode", "all") or "all").strip().lower()
        if session_mode not in {"all", "rth"}:
            session_mode = "all"
        calculation_mode = str(raw.get("calculation_mode", "normal") or "normal").strip().lower()
        if calculation_mode not in {"normal", "lightweight"}:
            calculation_mode = "normal"
        raw_horizon_agreement = raw.get("require_horizon_agreement", False)
        if isinstance(raw_horizon_agreement, str):
            horizon_agreement = raw_horizon_agreement.strip().lower() in {"1", "true", "yes", "on"}
        else:
            horizon_agreement = bool(raw_horizon_agreement)
        signal_mode = str(raw.get("signal_mode", "strict") or "strict").strip().lower()
        if signal_mode not in {"strict", "score"}:
            signal_mode = "strict"
        return cls(
            history_days=max(30, int(raw.get("history_days", 750) or 750)),
            observation_minutes=max(5, int(raw.get("observation_minutes", 30) or 30)),
            forecast_horizons_minutes=parsed_horizons,
            top_k=max(3, int(raw.get("top_k", 20) or 20)),
            min_candidate_days=max(3, int(raw.get("min_candidate_days", 20) or 20)),
            distance_tau=max(1e-6, float(raw.get("distance_tau", 1.0) or 1.0)),
            decision_interval_minutes=max(1, int(raw.get("decision_interval_minutes", 15) or 15)),
            session_mode=session_mode,
            calculation_mode=calculation_mode,
            min_distance_score=min(1.0, max(0.0, float(raw.get("min_distance_score", 0.0) or 0.0))),
            min_effective_sample_size=max(0.0, float(raw.get("min_effective_sample_size", 0.0) or 0.0)),
            require_horizon_agreement=horizon_agreement,
            signal_mode=signal_mode,
            min_signal_score=min(1.0, max(0.0, float(raw.get("min_signal_score", 0.65) or 0.65))),
        )


def _timestamp(bar: Any) -> datetime:
    value = getattr(bar, "date", None)
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is None else value.astimezone().replace(tzinfo=None)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=None) if parsed.tzinfo is None else parsed.astimezone().replace(tzinfo=None)


def _float(bar: Any, field: str, default: float = 0.0) -> float:
    try:
        value = float(getattr(bar, field))
        return value if math.isfinite(value) else default
    except (TypeError, ValueError, AttributeError):
        return default


def _group_sessions(bars: Iterable[Any]) -> list[tuple[date, list[Any]]]:
    groups: dict[date, list[Any]] = {}
    for bar in bars:
        stamp = _timestamp(bar)
        close = _float(bar, "close")
        open_price = _float(bar, "open")
        if close <= 0 or open_price <= 0:
            continue
        groups.setdefault(stamp.date(), []).append(bar)
    return [(day, sorted(items, key=_timestamp)) for day, items in sorted(groups.items())]


def _bar_minutes(kline: str) -> int:
    raw = str(kline or "5m").strip().lower()
    if raw in {"1m", "minute"}:
        return 1
    if raw in {"5m"}:
        return 5
    if raw in {"10m"}:
        return 10
    if raw in {"15m"}:
        return 15
    if raw in {"30m"}:
        return 30
    if raw in {"1h", "hour"}:
        return 60
    return 0


def _feature_vector(session: list[Any], observation_bars: int) -> list[float]:
    prefix = session[:observation_bars]
    first_open = _float(prefix[0], "open")
    previous = first_open
    cumulative: list[float] = []
    returns: list[float] = []
    volumes = [_float(bar, "volume") for bar in prefix]
    total_volume = sum(max(0.0, x) for x in volumes)
    for bar in prefix:
        close = _float(bar, "close")
        ret = close / previous - 1.0 if previous > 0 else 0.0
        returns.append(ret)
        cumulative.append(close / first_open - 1.0 if first_open > 0 else 0.0)
        previous = close
    volume_profile = [(max(0.0, v) / total_volume) if total_volume > 0 else 0.0 for v in volumes]
    return cumulative + returns + volume_profile


def _cache_session_entry(
    day: date,
    session: list[Any],
    observation_bars: int,
    horizon_bars: dict[int, int],
) -> dict[str, Any] | None:
    if len(session) < observation_bars:
        return None
    if any(len(session) < observation_bars + offset for offset in horizon_bars.values()):
        return None
    base = _float(session[observation_bars - 1], "close")
    if base <= 0:
        return None
    outcomes: dict[str, float] = {}
    for horizon, offset in horizon_bars.items():
        future = _float(session[observation_bars + offset - 1], "close")
        if future <= 0:
            return None
        outcomes[str(horizon)] = future / base - 1.0
    return {
        "date": day.isoformat(),
        "bar_count": len(session),
        "last_close": _float(session[-1], "close"),
        "vector": _feature_vector(session, observation_bars),
        "outcomes": outcomes,
    }


def _standardized_distance(current: list[float], candidate: list[float], scales: list[float]) -> float:
    if len(current) != len(candidate):
        return float("inf")
    squared = 0.0
    for a, b, scale in zip(current, candidate, scales):
        denominator = scale if scale > 1e-9 else 1.0
        squared += ((a - b) / denominator) ** 2
    return math.sqrt(squared / max(1, len(current)))


def _quantile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * min(1.0, max(0.0, q))
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def _round(value: float, digits: int = 8) -> float:
    return round(float(value), digits)


def analog_signal_score(
    *,
    prob_up: float,
    agreement: float,
    expected_bps: float,
    distance_score: float,
    expected_floor_bps: float,
) -> float:
    """Combine forecast quality dimensions into a bounded, explainable score."""
    def _unit(value: float) -> float:
        return min(1.0, max(0.0, float(value)))

    probability_component = _unit((float(prob_up) - 0.5) / 0.5)
    agreement_component = _unit((float(agreement) - 0.5) / 0.5)
    return_component = _unit(float(expected_bps) / max(1.0, float(expected_floor_bps)))
    similarity_component = _unit(float(distance_score))
    return _round(
        0.35 * probability_component
        + 0.25 * agreement_component
        + 0.25 * return_component
        + 0.15 * similarity_component,
        6,
    )


def _is_rth_bar(bar: Any) -> bool:
    """Return whether a bar belongs to US regular trading hours.

    API/backtest timestamps are normalized to naive UTC by ``Bar``.  Aware
    timestamps are also accepted for direct callers and converted to ET.
    """
    try:
        raw = getattr(bar, "date")
        if isinstance(raw, datetime):
            stamp = raw
        else:
            stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        from zoneinfo import ZoneInfo
        if stamp.tzinfo is None:
            # Bar timestamps produced by the API are naive UTC wall-clock.
            stamp = stamp.replace(tzinfo=timezone.utc)
        local = stamp.astimezone(ZoneInfo("America/New_York"))
        local_minutes = local.hour * 60 + local.minute
        return 9 * 60 + 30 <= local_minutes < 16 * 60
    except Exception:
        return True


def _session_bars(bars: Iterable[Any], mode: str) -> list[Any]:
    values = list(bars or [])
    if str(mode or "all").strip().lower() != "rth":
        return values
    return [bar for bar in values if _is_rth_bar(bar)]


def forecast_analog(
    bars: Iterable[Any],
    *,
    kline: str = "5m",
    config: AnalogForecastConfig | dict[str, Any] | None = None,
    _prepared: dict[str, Any] | None = None,
    _lightweight: bool = False,
) -> dict[str, Any]:
    """Return a JSON-serializable conditional forecast from historical sessions."""
    cfg = config if isinstance(config, AnalogForecastConfig) else AnalogForecastConfig.from_mapping(config)
    bars = _session_bars(bars, cfg.session_mode)
    interval = _bar_minutes(kline)
    result: dict[str, Any] = {
        "ok": False,
        "reason": "",
        "kline": str(kline),
        "history_days": cfg.history_days,
        "session_mode": cfg.session_mode,
        "calculation_mode": cfg.calculation_mode,
        "observation_minutes": cfg.observation_minutes,
        "forecast_horizons_minutes": list(cfg.forecast_horizons_minutes),
        "candidate_count": 0,
        "analogs": [],
    }
    if interval <= 0:
        result["reason"] = "unsupported_intraday_kline"
        return result
    observation_bars = max(2, math.ceil(cfg.observation_minutes / interval))
    horizon_bars = {h: max(1, math.ceil(h / interval)) for h in cfg.forecast_horizons_minutes}
    if _prepared is not None:
        current_day = _prepared["current_day"]
        current = _prepared["current"]
        # The runner owns this prepared cache. Reusing the row objects avoids
        # allocating/copying every historical session on every signal check.
        candidate_rows = _prepared.get("candidate_rows", [])
        scales = list(_prepared.get("scales", []))
        result.update({
            "candidate_count": len(candidate_rows),
            "session_count": int(_prepared.get("session_count", 0)),
            "observation_bars": observation_bars,
        })
    else:
        sessions = _group_sessions(bars)
        if len(sessions) < cfg.min_candidate_days + 1:
            result.update({"reason": "insufficient_sessions", "session_count": len(sessions), "observation_bars": observation_bars})
            return result
        current_day, current = sessions[-1]
    if len(current) < observation_bars:
        result.update({"reason": "insufficient_current_session_bars", "session_count": result.get("session_count", 0), "observation_bars": observation_bars})
        return result

    current_feature = _feature_vector(current, observation_bars)
    if _prepared is None:
        candidate_rows = []
        historical_sessions = sessions[:-1]
        for day, session in historical_sessions[-cfg.history_days :]:
            if len(session) < observation_bars:
                continue
            if any(len(session) < observation_bars + horizon_bars[h] for h in horizon_bars):
                continue
            vector = _feature_vector(session, observation_bars)
            candidate_rows.append({"date": day.isoformat(), "session": session, "vector": vector})
        result["candidate_count"] = len(candidate_rows)
        result["session_count"] = len(sessions)
        result["observation_bars"] = observation_bars
    if len(candidate_rows) < cfg.min_candidate_days:
        result["reason"] = "insufficient_candidate_days"
        return result

    if _prepared is None:
        scales = []
        for index in range(len(current_feature)):
            values = [row["vector"][index] for row in candidate_rows]
            center = median(values)
            deviation = median([abs(value - center) for value in values]) * 1.4826
            scales.append(max(deviation, 1e-4))
    distance_values: list[float]
    if _prepared is not None and np is not None and _prepared.get("matrix") is not None:
        matrix = _prepared["matrix"]
        scale_array = np.asarray(scales, dtype=float)
        scale_array = np.where(scale_array > 1e-9, scale_array, 1.0)
        current_array = np.asarray(current_feature, dtype=float)
        distances = np.sqrt(np.mean(np.square((matrix - current_array) / scale_array), axis=1))
        distance_values = distances.tolist()
    else:
        distance_values = [_standardized_distance(current_feature, row["vector"], scales) for row in candidate_rows]

    # Do not sort/mutate the prepared candidate cache. Besides avoiding a large
    # Python sort on every decision, this keeps distance values aligned with
    # the NumPy matrix on subsequent calls.
    limit = min(cfg.top_k, len(candidate_rows))
    if np is not None and len(distance_values) > limit:
        selected_indices = np.argpartition(np.asarray(distance_values), limit - 1)[:limit].tolist()
    else:
        selected_indices = list(range(len(candidate_rows)))
    selected_indices.sort(key=lambda index: (distance_values[index], candidate_rows[index]["date"]))
    selected = [candidate_rows[index] for index in selected_indices]

    weights = [math.exp(-float(distance_values[index]) / cfg.distance_tau) for index in selected_indices]
    weight_total = sum(weights) or 1.0
    forecast: dict[str, dict[str, float]] = {}
    horizon_returns: dict[str, list[float]] = {}
    for horizon, offset in horizon_bars.items():
        returns: list[float] = []
        for row in selected:
            cached_return = row.get("outcomes", {}).get(str(horizon)) if isinstance(row.get("outcomes"), dict) else None
            if cached_return is not None:
                try:
                    value = float(cached_return)
                    if math.isfinite(value):
                        returns.append(value)
                        continue
                except (TypeError, ValueError):
                    pass
            session = row.get("session", [])
            if len(session) > observation_bars + offset - 1:
                base = _float(session[observation_bars - 1], "close")
                future = _float(session[observation_bars + offset - 1], "close")
                if base > 0:
                    returns.append(future / base - 1.0)
        if not returns:
            continue
        horizon_returns[str(horizon)] = returns
        weighted_mean = sum(weight * value for weight, value in zip(weights, returns)) / weight_total
        weighted_up = sum(weight for weight, value in zip(weights, returns) if value > 0.0) / weight_total
        forecast[str(horizon)] = {
            "prob_up": _round(weighted_up),
            "expected_return": _round(weighted_mean),
        }
        if not _lightweight:
            forecast[str(horizon)].update({
                "p10": _round(_quantile(returns, 0.10)),
                "p50": _round(_quantile(returns, 0.50)),
                "p90": _round(_quantile(returns, 0.90)),
            })
    if not forecast:
        result["reason"] = "no_forward_outcomes"
        return result

    first_horizon = str(cfg.forecast_horizons_minutes[0])
    first_outcomes = horizon_returns.get(first_horizon, [])
    effective_sample_size = (weight_total * weight_total) / max(1e-12, sum(weight * weight for weight in weights))
    distance_score = 1.0 / (1.0 + float(distance_values[selected_indices[0]]))
    weighted_agreement = (
        sum(weight for weight, value in zip(weights, first_outcomes) if value > 0.0) / weight_total
        if first_outcomes else 0.0
    )
    raw_agreement = sum(value > 0.0 for value in first_outcomes) / max(1, len(first_outcomes))
    positive_horizons = [
        float(forecast[str(horizon)].get("expected_return", 0.0) or 0.0) > 0.0
        for horizon in cfg.forecast_horizons_minutes
        if str(horizon) in forecast
    ]
    horizon_agreement = bool(positive_horizons) and all(positive_horizons)
    quality_ok = (
        distance_score >= cfg.min_distance_score
        and effective_sample_size >= cfg.min_effective_sample_size
        and (not cfg.require_horizon_agreement or horizon_agreement)
    )
    quality_reason = "ok"
    if distance_score < cfg.min_distance_score:
        quality_reason = "distance_score_below_threshold"
    elif effective_sample_size < cfg.min_effective_sample_size:
        quality_reason = "effective_sample_size_below_threshold"
    elif cfg.require_horizon_agreement and not horizon_agreement:
        quality_reason = "horizon_direction_disagreement"
    result.update(
        {
            "ok": True,
            "reason": "ok",
            "current_date": current_day.isoformat(),
            "forecast": forecast,
            # Keep the original public threshold semantics: agreement is the
            # fraction of selected analogs pointing up.  The weighted value
            # is exposed separately for the optional score mode.
            "analog_agreement": _round(raw_agreement),
            "weighted_analog_agreement": _round(weighted_agreement),
            "distance_score": _round(distance_score, 6),
            "effective_sample_size": _round(effective_sample_size, 4),
            "horizon_agreement": horizon_agreement,
            "quality_ok": quality_ok,
            "quality_reason": quality_reason,
            "analogs": [] if _lightweight else [
                {
                    "date": row["date"],
                    "distance": _round(float(distance_values[index]), 6),
                    "weight": _round(weight / weight_total, 6),
                }
                for index, row, weight in zip(selected_indices, selected, weights)
            ],
        }
    )
    return result


class AnalogForecastRunner:
    """Incremental walk-forward evaluator used by the backtest engine.

    Historical candidate vectors and their robust scales are immutable during a
    trading session.  They are therefore prepared once when the session date
    changes, instead of being rebuilt for every bar.
    """

    def __init__(self, *, kline: str, config: AnalogForecastConfig, symbol: str | None = None):
        self.kline = str(kline)
        self.config = config
        self.symbol = str(symbol or "").strip().upper() or None
        self._cache_day: date | None = None
        self._cache: dict[str, Any] | None = None
        self._sessions: list[tuple[date, list[Any]]] = []
        self._last_seen_len = 0
        self._last_seen_stamp: datetime | None = None
        self._filtered_bars: list[Any] = []
        self._last_raw_len = 0
        self._last_raw_stamp: datetime | None = None
        self._current_day: date | None = None
        self._current_session_count = 0
        self._last_usable_len = 0
        self._cache_path = _analog_cache_path(self.symbol, self.kline, config)
        self._persistent_cache = _load_analog_cache(self._cache_path)
        self._persistent_dates: set[str] = {
            str(row.get("date"))
            for row in self._persistent_cache.get("sessions", [])
            if isinstance(row, dict) and row.get("date")
        }

    def _filtered_seen_bars(self, bars: list[Any]) -> list[Any]:
        if self.config.session_mode != "rth":
            return bars
        latest_stamp = _timestamp(bars[-1]) if bars else None
        reset = (
            len(bars) < self._last_raw_len
            or (len(bars) == self._last_raw_len and latest_stamp != self._last_raw_stamp)
        )
        if reset:
            self._filtered_bars = []
            start = 0
        else:
            start = self._last_raw_len
        self._filtered_bars.extend(bar for bar in bars[start:] if _is_rth_bar(bar))
        self._last_raw_len = len(bars)
        self._last_raw_stamp = latest_stamp
        return self._filtered_bars

    @staticmethod
    def _tail_session(bars: list[Any], current_day: date) -> list[Any]:
        session: list[Any] = []
        for bar in reversed(bars):
            if _timestamp(bar).date() != current_day:
                break
            session.append(bar)
        session.reverse()
        return session

    def _refresh(self, bars: list[Any], current_day: date) -> None:
        cfg = self.config
        interval = _bar_minutes(self.kline)
        observation_bars = max(2, math.ceil(cfg.observation_minutes / interval))
        horizon_bars = {h: max(1, math.ceil(h / interval)) for h in cfg.forecast_horizons_minutes}
        sessions = self._update_sessions(bars)
        self._update_persistent_cache(sessions, observation_bars, horizon_bars)
        available = {day.isoformat(): session for day, session in sessions[:-1]}
        cached_rows = {
            str(row.get("date")): row
            for row in self._persistent_cache.get("sessions", [])
            if isinstance(row, dict) and str(row.get("date")) in available
        }
        candidate_rows: list[dict[str, Any]] = []
        for day, session in sessions[:-1][-cfg.history_days :]:
            cached = cached_rows.get(day.isoformat())
            if not cached:
                continue
            candidate_rows.append({
                "date": day.isoformat(),
                "session": session,
                "vector": [float(value) for value in cached.get("vector", [])],
                "outcomes": cached.get("outcomes", {}),
            })
        scales: list[float] = []
        if candidate_rows:
            for index in range(len(candidate_rows[0]["vector"])):
                values = [row["vector"][index] for row in candidate_rows]
                center = median(values)
                deviation = median([abs(value - center) for value in values]) * 1.4826
                scales.append(max(deviation, 1e-4))
        current = self._tail_session(bars, current_day)
        self._cache_day = current_day
        self._cache = {
            "current_day": current_day,
            "current": current,
            "candidate_rows": candidate_rows,
            "scales": scales,
            "matrix": np.asarray([row["vector"] for row in candidate_rows], dtype=float) if candidate_rows and np is not None else None,
            "session_count": len(sessions),
        }

    def _update_persistent_cache(
        self,
        sessions: list[tuple[date, list[Any]]],
        observation_bars: int,
        horizon_bars: dict[int, int],
    ) -> None:
        changed = False
        rows_by_date = {
            str(row.get("date")): row
            for row in self._persistent_cache.get("sessions", [])
            if isinstance(row, dict) and row.get("date")
        }
        for day, session in sessions[:-1]:
            # A completed historical session never changes during a
            # walk-forward run. Only compute feature vectors for dates that
            # are not already persisted; rescanning every prior day here would
            # turn a long backtest into an O(days^2) warm-up.
            if day.isoformat() in rows_by_date:
                continue
            entry = _cache_session_entry(day, session, observation_bars, horizon_bars)
            if entry is None:
                continue
            key = entry["date"]
            old = rows_by_date.get(key)
            if (
                not isinstance(old, dict)
                or int(old.get("bar_count", 0) or 0) != entry["bar_count"]
                or float(old.get("last_close", 0.0) or 0.0) != entry["last_close"]
            ):
                rows_by_date[key] = entry
                changed = True
        if not changed and self._persistent_cache:
            return
        ordered = [rows_by_date[key] for key in sorted(rows_by_date)]
        self._persistent_cache = {
            "version": 1,
            "symbol": self.symbol,
            "kline": self.kline,
            "session_mode": self.config.session_mode,
            "observation_minutes": self.config.observation_minutes,
            "forecast_horizons_minutes": list(self.config.forecast_horizons_minutes),
            "sessions": ordered,
        }
        self._persistent_dates = set(rows_by_date)
        _write_analog_cache(self._cache_path, self._persistent_cache)

    def _update_sessions(self, bars: list[Any]) -> list[tuple[date, list[Any]]]:
        """Extend the session index with newly seen bars.

        BacktestEngine appends one bar at a time, so rebuilding every prior
        session on each new trading day would make the warm-up phase quadratic
        in the number of history days.  A changed/same-length live snapshot is
        treated as a reset to avoid retaining stale bars.
        """
        latest_stamp = _timestamp(bars[-1]) if bars else None
        first_stamp = _timestamp(bars[0]) if bars else None
        reset = (
            not self._sessions
            or len(bars) < self._last_seen_len
            or (len(bars) == self._last_seen_len and latest_stamp != self._last_seen_stamp)
            or (self._sessions and first_stamp and self._sessions[0][1] and _timestamp(self._sessions[0][1][0]) != first_stamp)
        )
        if reset:
            self._sessions = []
            start = 0
        else:
            start = self._last_seen_len
        for bar in bars[start:]:
            stamp = _timestamp(bar)
            if _float(bar, "close") <= 0 or _float(bar, "open") <= 0:
                continue
            if self._sessions and self._sessions[-1][0] == stamp.date():
                self._sessions[-1][1].append(bar)
            else:
                self._sessions.append((stamp.date(), [bar]))
        self._last_seen_len = len(bars)
        self._last_seen_stamp = latest_stamp
        return self._sessions

    def forecast(self, bars: list[Any]) -> dict[str, Any]:
        if not bars:
            return forecast_analog([], kline=self.kline, config=self.config)
        if _bar_minutes(self.kline) <= 0:
            return forecast_analog(bars, kline=self.kline, config=self.config)
        usable_bars = self._filtered_seen_bars(bars)
        if not usable_bars:
            return forecast_analog([], kline=self.kline, config=self.config)
        current_day = _timestamp(usable_bars[-1]).date()
        if self._cache_day != current_day or self._cache is None:
            self._refresh(usable_bars, current_day)
        else:
            self._cache["current"] = self._tail_session(usable_bars, current_day)
        return forecast_analog(
            [],
            kline=self.kline,
            config=self.config,
            _prepared=self._cache,
            _lightweight=self.config.calculation_mode == "lightweight",
        )

    def current_session_count(self, bars: list[Any]) -> int:
        usable_bars = self._filtered_seen_bars(bars)
        if not usable_bars:
            return 0
        day = _timestamp(usable_bars[-1]).date()
        if self._current_day == day and len(usable_bars) >= self._last_usable_len:
            self._current_session_count += len(usable_bars) - self._last_usable_len
        else:
            count = 0
            for bar in reversed(usable_bars):
                if _timestamp(bar).date() != day:
                    break
                count += 1
            self._current_day = day
            self._current_session_count = count
        self._last_usable_len = len(usable_bars)
        return self._current_session_count


def warm_analog_forecast_cache(
    bars: list[Any],
    *,
    symbol: str,
    kline: str = "5m",
    config: AnalogForecastConfig | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the persistent candidate cache for a downloaded history window.

    This function is intended for a daemon/background thread. It performs no
    trading and is idempotent: unchanged sessions are skipped on later runs.
    """
    cfg = config if isinstance(config, AnalogForecastConfig) else AnalogForecastConfig.from_mapping(config)
    runner = AnalogForecastRunner(kline=kline, config=cfg, symbol=symbol)
    usable = _session_bars(bars, cfg.session_mode)
    if usable:
        runner._refresh(usable, _timestamp(usable[-1]).date())
    return {
        "ok": True,
        "symbol": str(symbol).upper(),
        "kline": str(kline),
        "session_mode": cfg.session_mode,
        "cache_path": runner._cache_path,
        "session_count": len(runner._persistent_cache.get("sessions", [])),
    }


def build_analog_strategy_fn(
    *,
    symbol: str | None = None,
    kline: str = "5m",
    config: AnalogForecastConfig | dict[str, Any] | None = None,
    min_prob_up: float = 0.62,
    min_analog_agreement: float = 0.60,
    min_expected_return_bps: float = 25.0,
    commission_bps: float = 3.0,
    slippage_bps: float = 5.0,
    edge_buffer_bps: float = 5.0,
    exit_min_prob_up: float = 0.48,
    exit_min_analog_agreement: float = 0.45,
    min_distance_score: float | None = None,
    min_effective_sample_size: float | None = None,
    require_horizon_agreement: bool | None = None,
):
    """Build a walk-forward strategy callback for :class:`BacktestEngine`.

    The callback receives only bars available at the current decision point;
    therefore forecasts are walk-forward and contain no future bars. Historical
    candidates are cached per session while orders are executed by the existing
    engine according to its configured execution mode.
    """
    if isinstance(config, AnalogForecastConfig):
        cfg = config
    else:
        strategy_config = dict(config) if isinstance(config, dict) else {}
        strategy_config.setdefault("session_mode", "rth")
        strategy_config.setdefault("calculation_mode", "lightweight")
        cfg = AnalogForecastConfig.from_mapping(strategy_config)
    if min_distance_score is not None or min_effective_sample_size is not None or require_horizon_agreement is not None:
        cfg = AnalogForecastConfig.from_mapping({
            **cfg.__dict__,
            **({"min_distance_score": min_distance_score} if min_distance_score is not None else {}),
            **({"min_effective_sample_size": min_effective_sample_size} if min_effective_sample_size is not None else {}),
            **({"require_horizon_agreement": require_horizon_agreement} if require_horizon_agreement is not None else {}),
        })
    horizons = cfg.forecast_horizons_minutes
    cost_bps = max(0.0, float(commission_bps) + float(slippage_bps) + float(edge_buffer_bps))
    min_prob = min(0.5, max(0.01, float(exit_min_prob_up)))
    runner = AnalogForecastRunner(kline=kline, config=cfg, symbol=symbol)
    interval = _bar_minutes(kline)
    decision_bars = max(1, math.ceil(cfg.decision_interval_minutes / interval)) if interval > 0 else 1

    def _current_session_count(seen_bars: list[Any]) -> int:
        if not seen_bars:
            return 0
        day = _timestamp(seen_bars[-1]).date()
        count = 0
        for bar in reversed(seen_bars):
            if _timestamp(bar).date() != day:
                break
            count += 1
        return count

    def _signal(seen_bars: list[Any], position: int) -> str:
        observation_bars = max(2, math.ceil(cfg.observation_minutes / interval)) if interval > 0 else 0
        session_count = runner.current_session_count(seen_bars)
        # Signals are evaluated on completed observation windows.  Holding on
        # skipped bars preserves the existing position until the next check.
        if interval <= 0 or session_count < observation_bars or (session_count - observation_bars) % decision_bars != 0:
            return "hold"
        result = runner.forecast(seen_bars)
        if not result.get("ok"):
            return "hold"
        forecast = result.get("forecast") if isinstance(result.get("forecast"), dict) else {}
        short = forecast.get(str(horizons[0]), {})
        long = forecast.get(str(horizons[-1]), short)
        prob_up = float(short.get("prob_up", 0.0) or 0.0)
        agreement = float(result.get("analog_agreement", 0.0) or 0.0)
        expected_bps = float(long.get("expected_return", 0.0) or 0.0) * 10000.0
        quality_ok = bool(result.get("quality_ok", True))
        signal_score = analog_signal_score(
            prob_up=prob_up,
            agreement=agreement,
            expected_bps=expected_bps,
            distance_score=float(result.get("distance_score", 0.0) or 0.0),
            expected_floor_bps=max(float(min_expected_return_bps), cost_bps),
        )
        if position > 0:
            if prob_up < min_prob or agreement < float(exit_min_analog_agreement):
                return "sell"
            return "hold"
        strict_signal = (
            prob_up >= float(min_prob_up)
            and agreement >= float(min_analog_agreement)
            and expected_bps >= max(float(min_expected_return_bps), cost_bps)
        )
        score_signal = (
            prob_up >= 0.55
            and agreement >= 0.50
            and expected_bps >= cost_bps
            and signal_score >= cfg.min_signal_score
        )
        if quality_ok and (score_signal if cfg.signal_mode == "score" else strict_signal):
            return "buy"
        return "hold"

    _signal.__name__ = "analog_forecast"
    return _signal


def run_analog_backtest(
    bars: list[Any],
    *,
    symbol: str,
    kline: str = "5m",
    config: AnalogForecastConfig | dict[str, Any] | None = None,
    initial_capital: float = 100_000.0,
    position_size: float = 0.95,
    commission_bps: float = 3.0,
    slippage_bps: float = 5.0,
) -> dict[str, Any]:
    """Run a no-future-data analog strategy through the shared backtest engine."""
    if not bars:
        return {"ok": False, "reason": "empty_bars", "symbol": symbol}
    from mcp_server.backtest_engine import BacktestEngine

    strategy_fn = build_analog_strategy_fn(
        symbol=symbol,
        kline=kline,
        config=config,
        commission_bps=commission_bps,
        slippage_bps=slippage_bps,
    )
    result = BacktestEngine(
        bars=list(bars),
        symbol=str(symbol),
        strategy_name="analog_forecast",
        strategy_fn=strategy_fn,
        initial_capital=float(initial_capital),
        position_size=min(1.0, max(0.01, float(position_size))),
        execution_mode="next_open",
        commission_bps=float(commission_bps),
        slippage_bps=float(slippage_bps),
    ).run()
    return {"ok": True, "strategy": "analog_forecast", "symbol": str(symbol), "summary": result.to_summary(), "result": result}
