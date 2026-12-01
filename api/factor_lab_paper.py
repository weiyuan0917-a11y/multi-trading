from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from math import floor, isfinite
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from filelock import FileLock
from api.factor_lab_quotes import validate_quote_prices
from api.factor_lab_sizing import lot_adjustment, reconciliation_row
from api.factor_lab_risk import DEFAULT_PAPER_RISK, PaperRiskPolicy, measure_risk


PAPER_LEDGER_VERSION = "factor_lab_paper_ledger_v1"
_PAPER_LOCK = threading.RLock()


class FactorLabPaperError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except Exception:
        return float(default)
    return parsed if isfinite(parsed) else float(default)


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return int(default)


def _round(value: Any, digits: int = 8) -> float:
    return round(_safe_float(value), digits)


class FactorLabPaperLedgerStore:
    def __init__(self, root: str | Path, market: str | None = None):
        self.root = Path(root)
        if market is not None and market not in {"us", "hk", "cn"}:
            raise FactorLabPaperError("invalid_market")
        self.market = market

    def _account_metadata(self, state: dict[str, Any]) -> dict[str, Any]:
        markets = {row.get("market") for row in (state.get("processed_handoffs") or {}).values() if row.get("market")}
        market = self.market or state.get("market")
        if market:
            if markets - {market} or state.get("market", market) != market:
                raise FactorLabPaperError("paper_ledger_market_mismatch")
            currency = {"us": "USD", "hk": "HKD", "cn": "CNY"}[market]
            if state.get("currency", currency) != currency:
                raise FactorLabPaperError("paper_ledger_currency_mismatch")
            state.update(market=market, currency=currency, account_id=f"paper-{market}")
        return state

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
            handle.write("\n")
        os.replace(temp, path)

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any] | None:
        try:
            with path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else None
        except Exception:
            return None

    def _state_path(self) -> Path:
        return self.root / "paper_ledger.json"

    def _events_path(self) -> Path:
        return self.root / "paper_events.jsonl"

    def _risk_config(self) -> dict[str, Any]:
        path = self.root / "paper_risk.json"
        if not path.exists():
            return {"policy": dict(DEFAULT_PAPER_RISK), "history": []}
        data = self._read_json(path)
        try:
            if not data or (self.market and data.get("market") != self.market):
                raise ValueError()
            data["policy"] = PaperRiskPolicy.model_validate(data["policy"]).model_dump()
            if not isinstance(data.get("history"), list):
                raise ValueError()
        except Exception as exc:
            raise FactorLabPaperError("paper_risk_config_corrupt") from exc
        return data

    def risk_status(self) -> dict[str, Any]:
        config = self._risk_config()
        state = self.snapshot()
        risk = state.get("risk") or {}
        return {"ok": True, "market": self.market or state.get("market"), "policy": config["policy"],
                "tripped": bool(risk.get("tripped")), "trigger": risk.get("trigger"),
                "history": sorted(config["history"] + list(risk.get("history") or []),
                                  key=lambda row: row["at"], reverse=True)[:50]}

    def configure_risk(self, policy: dict[str, Any]) -> dict[str, Any]:
        parsed = PaperRiskPolicy.model_validate(policy).model_dump()
        self.root.mkdir(parents=True, exist_ok=True)
        with _PAPER_LOCK, FileLock(str(self.root / "paper_ledger.lock"), timeout=10):
            config = self._risk_config()
            history = config["history"] + [{"at": _now().isoformat(), "event": "policy_updated", "policy": parsed}]
            self._write_json(self.root / "paper_risk.json", {"market": self.market or self.snapshot().get("market"),
                                                           "policy": parsed, "history": history[-100:]})
            return self.risk_status()

    def resume_risk(self, reason: str) -> dict[str, Any]:
        if len(reason.strip()) < 3:
            raise FactorLabPaperError("paper_risk_resume_reason_required")
        self.root.mkdir(parents=True, exist_ok=True)
        with _PAPER_LOCK, FileLock(str(self.root / "paper_ledger.lock"), timeout=10):
            state = self.snapshot()
            if not (state.get("risk") or {}).get("tripped"):
                return self.risk_status()
            policy = self._risk_config()["policy"]
            now = _now()
            valuation = state.get("valuation") or {}
            if policy["enabled"]:
                if state.get("positions"):
                    timestamps = valuation.get("quote_timestamps") or {}
                    quotes = {symbol: {"price": row["market_price"], "timestamp": timestamps.get(symbol)}
                              for symbol, row in state["positions"].items()}
                    try:
                        if valuation.get("price_source") != "broker_quote":
                            raise ValueError()
                        validate_quote_prices(quotes, list(state["positions"]), now=now, max_age_seconds=120)
                    except ValueError as exc:
                        raise FactorLabPaperError("paper_risk_resume_requires_fresh_valuation") from exc
                if measure_risk(state, policy, now)["reasons"]:
                    raise FactorLabPaperError("paper_risk_limits_still_breached")
            state["risk"]["tripped"] = False
            state["risk"]["history"] = (state["risk"].get("history", []) + [
                {"at": now.isoformat(), "event": "resumed", "reason": reason.strip()}])[-100:]
            state["updated_at"] = now.isoformat()
            self._write_json(self._state_path(), state)
            return self.risk_status()

    def _check_risk(self, state: dict[str, Any], now: datetime, policy: dict[str, Any]) -> bool:
        if (state.get("risk") or {}).get("tripped"):
            return True
        if not policy["enabled"]:
            return False
        observed = measure_risk(state, policy, now)
        if not observed["reasons"]:
            return False
        trigger = {"at": now.isoformat(), "event": "tripped", "policy": policy, **observed}
        history = (state.get("risk") or {}).get("history", [])
        state["risk"] = {"tripped": True, "trigger": trigger, "history": (history + [trigger])[-100:]}
        return True

    def _initial_state(self, initial_capital: float, commission_bps: float, slippage_bps: float) -> dict[str, Any]:
        capital = max(0.0, float(initial_capital))
        return {
            "version": PAPER_LEDGER_VERSION,
            "mode": "paper",
            "cash": _round(capital, 2),
            "initial_capital": _round(capital, 2),
            "realized_pnl": 0.0,
            "fees": 0.0,
            "positions": {},
            "processed_handoffs": {},
            "last_handoff_id": None,
            "last_rebalance_id": None,
            "updated_at": _now().isoformat(),
            "pricing": {
                "commission_bps": _round(commission_bps, 4),
                "slippage_bps": _round(slippage_bps, 4),
            },
            "equity": _round(capital, 2),
            "paper_return_pct": 0.0,
            "gross_exposure": 0.0,
            "cash_ratio": 1.0,
            "equity_history": [],
        }

    def _load_or_create(self, request: dict[str, Any]) -> dict[str, Any]:
        state = self._read_json(self._state_path())
        if self._state_path().exists() and not state:
            raise FactorLabPaperError("paper_ledger_corrupt")
        if not state:
            state = self._initial_state(
                _safe_float(request.get("initial_capital"), 100000.0),
                _safe_float(request.get("commission_bps"), 5.0),
                _safe_float(request.get("slippage_bps"), 5.0),
            )
        if str(state.get("mode") or "") != "paper":
            raise FactorLabPaperError("paper_ledger_mode_invalid")
        if not isinstance(state.get("positions"), dict):
            state["positions"] = {}
        if not isinstance(state.get("processed_handoffs"), dict):
            state["processed_handoffs"] = {}
        pricing = state.get("pricing") if isinstance(state.get("pricing"), dict) else {}
        state["pricing"] = {
            "commission_bps": _safe_float(pricing.get("commission_bps"), _safe_float(request.get("commission_bps"), 5.0)),
            "slippage_bps": _safe_float(pricing.get("slippage_bps"), _safe_float(request.get("slippage_bps"), 5.0)),
        }
        return self._account_metadata(state)

    def _append_event(self, event: dict[str, Any]) -> None:
        path = self._events_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")

    @staticmethod
    def _mark_to_market(state: dict[str, Any], prices: dict[str, float]) -> dict[str, Any]:
        positions = state.get("positions") if isinstance(state.get("positions"), dict) else {}
        cash = _safe_float(state.get("cash"))
        exposure = 0.0
        unrealized = 0.0
        clean_positions: dict[str, dict[str, Any]] = {}
        for symbol, raw in positions.items():
            row = raw if isinstance(raw, dict) else {}
            quantity = max(0, _safe_int(row.get("quantity")))
            if quantity <= 0:
                continue
            average_price = max(0.0, _safe_float(row.get("average_price")))
            market_price = max(0.0, _safe_float(prices.get(symbol), _safe_float(row.get("market_price"), average_price)))
            market_value = quantity * market_price
            exposure += market_value
            unrealized += quantity * (market_price - average_price)
            clean_positions[symbol] = {
                "symbol": symbol,
                "quantity": quantity,
                "average_price": _round(average_price, 6),
                "market_price": _round(market_price, 6),
                "market_value": _round(market_value, 2),
                "unrealized_pnl": _round(quantity * (market_price - average_price), 2),
                "updated_at": row.get("updated_at"),
            }
        equity = cash + exposure
        initial = _safe_float(state.get("initial_capital"))
        state["positions"] = clean_positions
        state["equity"] = _round(equity, 2)
        state["gross_exposure"] = _round(exposure, 2)
        state["cash_ratio"] = _round(cash / equity, 8) if equity > 0 else 0.0
        state["unrealized_pnl"] = _round(unrealized, 2)
        state["paper_return_pct"] = _round((equity / initial - 1.0) * 100.0, 6) if initial > 0 else 0.0
        return state

    @staticmethod
    def _record_equity(state: dict[str, Any], *, now: datetime, source: str) -> None:
        market_tz = {"us": "America/New_York", "hk": "Asia/Hong_Kong", "cn": "Asia/Shanghai"}[state["market"]]
        day = now.astimezone(ZoneInfo(market_tz)).date().isoformat()
        equity = float(state["equity"])
        initial = float(state["initial_capital"])
        peak = max(initial, _safe_float(state.get("peak_equity")), equity)
        drawdown = (1 - equity / peak) * 100 if peak > 0 else 0
        state["peak_equity"] = _round(peak, 2)
        state["drawdown_pct"] = _round(drawdown, 6)
        state["max_drawdown_pct"] = _round(max(drawdown, _safe_float(state.get("max_drawdown_pct"))), 6)
        history = list(state.get("equity_history") or [])
        if history and history[-1]["date"] > day:
            raise FactorLabPaperError("paper_valuation_time_regression")
        if history and history[-1]["date"] == day:
            history.pop()
        previous = float(history[-1]["equity"]) if history else initial
        state["day_pnl"] = _round(equity - previous, 2)
        state["day_return_pct"] = _round((equity / previous - 1) * 100, 6) if previous > 0 else 0.0
        history.append({
            "date": day, "as_of": now.isoformat(), "equity": equity,
            "nav": _round(equity / initial) if initial > 0 else 0,
            "cash": state["cash"], "unrealized_pnl": state.get("unrealized_pnl", 0),
            "realized_pnl": state.get("realized_pnl", 0), "fees": state.get("fees", 0),
            "drawdown_pct": state["drawdown_pct"], "price_source": source,
        })
        # One latest observation per market date, not one point per poll.
        state["equity_history"] = history

    def mark_to_market(
        self, *, market: str, quotes: dict[str, dict[str, Any]], expected_updated_at: str,
        max_quote_age_seconds: int = 120, now: datetime | None = None,
    ) -> dict[str, Any]:
        current = now or _now()
        self.root.mkdir(parents=True, exist_ok=True)
        with _PAPER_LOCK, FileLock(str(self.root / "paper_ledger.lock"), timeout=10):
            if not self._state_path().exists():
                return {"status": "no_ledger", "updated": False}
            state = self._load_or_create({})
            markets = {row.get("market") for row in state["processed_handoffs"].values()}
            if markets - {market}:
                raise FactorLabPaperError("paper_ledger_market_mismatch")
            bound = state.get("market") or next(iter(markets), None)
            if bound != market:
                raise FactorLabPaperError("paper_ledger_market_mismatch")
            state["market"] = bound
            if state.get("updated_at") != expected_updated_at:
                return {"status": "ledger_changed", "updated": False}
            if current < datetime.fromisoformat(state["updated_at"]):
                raise FactorLabPaperError("paper_valuation_time_regression")
            symbols = list(state["positions"])
            if not symbols:
                return {"status": "no_positions", "updated": False}
            try:
                prices, timestamps = validate_quote_prices(quotes, symbols, now=current, max_age_seconds=max_quote_age_seconds)
            except ValueError as exc:
                raise FactorLabPaperError(str(exc)) from exc
            previous = state.get("valuation") or {}
            policy = self._risk_config()["policy"]
            for symbol, stamp in timestamps.items():
                old_stamp = (previous.get("quote_timestamps") or {}).get(symbol)
                if old_stamp and datetime.fromisoformat(stamp) < datetime.fromisoformat(old_stamp):
                    raise FactorLabPaperError(f"paper_quote_time_regression:{symbol}")
            if timestamps == previous.get("quote_timestamps") and all(prices[symbol] == state["positions"][symbol]["market_price"] for symbol in symbols):
                was_tripped = bool((state.get("risk") or {}).get("tripped"))
                if self._check_risk(state, current, policy) and not was_tripped:
                    state["updated_at"] = current.isoformat()
                    self._write_json(self._state_path(), state)
                    return {"status": "risk_blocked", "updated": True, "risk": state["risk"]}
                return {"status": "unchanged_quotes", "updated": False, "as_of": previous.get("as_of")}
            state.setdefault("peak_equity", max(float(state["initial_capital"]), float(state["equity"])))
            self._mark_to_market(state, prices)
            state["valuation"] = {"as_of": current.isoformat(), "price_source": "broker_quote", "quote_timestamps": timestamps}
            self._record_equity(state, now=current, source="broker_quote")
            self._check_risk(state, current, policy)
            state["updated_at"] = current.isoformat()
            self._write_json(self._state_path(), state)
            return {"status": "marked", "updated": True, "as_of": current.isoformat(), "equity": state["equity"]}

    def backfill_daily_closes(
        self,
        *,
        market: str,
        sessions: list[dict[str, str]],
        closes: dict[str, dict[str, float]],
    ) -> dict[str, Any]:
        """Append missing daily NAV points without changing Paper trades or position ownership."""
        self.root.mkdir(parents=True, exist_ok=True)
        with _PAPER_LOCK, FileLock(str(self.root / "paper_ledger.lock"), timeout=10):
            if not self._state_path().exists():
                return {"status": "no_ledger", "updated": False, "dates": []}
            state = self._load_or_create({})
            if state.get("market") != market:
                raise FactorLabPaperError("paper_ledger_market_mismatch")
            history = list(state.get("equity_history") or [])
            if not history:
                return {"status": "no_history_anchor", "updated": False, "dates": []}
            anchor = str(history[-1].get("date") or "")
            if not anchor:
                raise FactorLabPaperError("paper_equity_history_invalid")
            symbols = sorted(state.get("positions") or {})
            if not symbols:
                return {"status": "no_positions", "updated": False, "dates": []}

            # Current holdings are only a valid historical portfolio while no
            # later Paper handoff changed them. Do not invent a holdings timeline.
            changed_after_anchor = [
                row for row in (state.get("processed_handoffs") or {}).values()
                if isinstance(row, dict) and str(row.get("processed_at") or "")[:10] > anchor
            ]
            if changed_after_anchor:
                return {"status": "position_timeline_required", "updated": False, "dates": []}

            written: list[str] = []
            last_as_of = ""
            for session in sorted(sessions, key=lambda row: str(row.get("date") or "")):
                day = str(session.get("date") or "")
                as_of = str(session.get("as_of") or "")
                if not day or not as_of or day <= anchor:
                    continue
                prices = closes.get(day) if isinstance(closes.get(day), dict) else {}
                if any(_safe_float(prices.get(symbol)) <= 0 for symbol in symbols):
                    continue
                try:
                    marked_at = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
                except ValueError:
                    raise FactorLabPaperError("paper_backfill_session_timestamp_invalid")
                self._mark_to_market(state, {symbol: _safe_float(prices[symbol]) for symbol in symbols})
                self._record_equity(state, now=marked_at, source="broker_daily_close")
                self._check_risk(state, marked_at, self._risk_config()["policy"])
                anchor = day
                written.append(day)
                last_as_of = as_of
            if not written:
                return {"status": "no_complete_price_days", "updated": False, "dates": []}
            state["valuation"] = {"as_of": last_as_of, "price_source": "broker_daily_close", "quote_timestamps": {}}
            state["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._write_json(self._state_path(), state)
            return {"status": "backfilled", "updated": True, "dates": written, "equity": state["equity"]}

    def consume(self, handoff: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(handoff, dict):
            raise FactorLabPaperError("paper_handoff_invalid")
        if str(handoff.get("mode") or "") != "paper":
            raise FactorLabPaperError("paper_handoff_mode_invalid")
        if bool(handoff.get("execution_allowed")) or bool(handoff.get("live_execution_allowed")):
            raise FactorLabPaperError("paper_handoff_must_be_non_executable")
        if not bool(handoff.get("dry_run_required")):
            raise FactorLabPaperError("paper_handoff_dry_run_required")
        handoff_id = str(handoff.get("handoff_id") or "").strip()
        if not handoff_id:
            raise FactorLabPaperError("paper_handoff_id_missing")
        requested_id = str(request.get("handoff_id") or handoff_id).strip()
        if requested_id != handoff_id:
            raise FactorLabPaperError("paper_handoff_id_mismatch")
        market = str(request.get("market") or handoff.get("market") or "").strip().lower()
        if self.market and self.market != market:
            raise FactorLabPaperError("paper_ledger_market_mismatch")
        if market != str(handoff.get("market") or "").strip().lower():
            raise FactorLabPaperError("paper_handoff_market_mismatch")
        max_exposure = _safe_float(request.get("max_total_exposure"), 1.0)
        min_cash_ratio = _safe_float(request.get("min_cash_ratio"), 0.0)
        if not 0.0 <= max_exposure <= 1.0 or not 0.0 <= min_cash_ratio <= 1.0:
            raise FactorLabPaperError("paper_risk_limits_invalid")
        supplied_prices = request.get("prices") if isinstance(request.get("prices"), dict) else {}
        prices = {str(symbol).strip().upper(): _safe_float(value) for symbol, value in supplied_prices.items() if _safe_float(value) > 0}
        price_source = str(request.get("price_source") or "handoff_reference").strip().lower()
        if price_source not in {"provided_open", "handoff_reference", "broker_quote"}:
            raise FactorLabPaperError("paper_price_source_invalid")
        targets = handoff.get("target_positions") if isinstance(handoff.get("target_positions"), list) else []
        if self.market:
            suffixes = {"us": {"US"}, "hk": {"HK"}, "cn": {"SH", "SZ"}}[market]
            if any(str(row.get("symbol") or "").upper().rsplit(".", 1)[-1] not in suffixes for row in targets):
                raise FactorLabPaperError("paper_target_market_mismatch")
        signals = handoff.get("signals") if isinstance(handoff.get("signals"), list) else []
        signal_by_symbol = {
            str(row.get("symbol") or "").strip().upper(): row
            for row in signals
            if isinstance(row, dict) and str(row.get("symbol") or "").strip()
        }
        self.root.mkdir(parents=True, exist_ok=True)
        with _PAPER_LOCK, FileLock(str(self.root / "paper_ledger.lock"), timeout=10):
            current_time = _now().isoformat()
            state = self._load_or_create(request)
            existing_markets = {str(row.get("market")) for row in state["processed_handoffs"].values()}
            if existing_markets - {market} or state.get("market", market) != market:
                raise FactorLabPaperError("paper_ledger_market_mismatch")
            state["market"] = market
            self._account_metadata(state)
            processed = state["processed_handoffs"].get(handoff_id)
            if isinstance(processed, dict):
                return {"ok": True, "duplicate": True, "result": processed, "ledger": state}
            policy = self._risk_config()["policy"]
            if (state.get("risk") or {}).get("tripped"):
                return {"ok": True, "status": "risk_blocked", "risk": state["risk"], "handoff_id": handoff_id}
            if policy["enabled"] and price_source != "broker_quote":
                raise FactorLabPaperError("paper_risk_requires_broker_quotes")
            created_at = str(handoff.get("created_at") or "")
            if state.get("last_source_created_at") and created_at <= state["last_source_created_at"]:
                raise FactorLabPaperError("paper_handoff_superseded")

            targets = [dict(row) for row in targets]
            symbols = [str(row.get("symbol") or "").strip().upper() for row in targets]
            if not symbols or len(set(symbols)) != len(symbols) or "" in symbols:
                raise FactorLabPaperError("paper_targets_invalid")
            # Each handoff replaces the whole portfolio, including exits.
            for symbol, row in state["positions"].items():
                if symbol not in symbols:
                    targets.append({"symbol": symbol, "target_quantity": 0, "target_weight": 0, "reference_price": row.get("market_price")})
            lot_sizes = request.get("lot_sizes") or {}
            for target in targets:
                symbol = str(target["symbol"]).strip().upper()
                target["symbol"] = symbol
                if price_source != "handoff_reference" and prices.get(symbol, 0) <= 0:
                    raise FactorLabPaperError(f"paper_price_missing:{symbol}")
                sizing = lot_adjustment(max(0, _safe_int(target.get("target_quantity"))), lot_sizes.get(symbol, 1 if market == "us" else None))
                if sizing["lot_size"] is None:
                    raise FactorLabPaperError(f"paper_lot_size_missing:{symbol}")
                target.update(sizing)
            mark_prices = {row["symbol"]: prices.get(row["symbol"], _safe_float(row.get("reference_price"))) for row in targets}
            if policy["enabled"]:
                timestamps = request.get("quote_timestamps") or {}
                quotes = {symbol: {"price": price, "timestamp": timestamps.get(symbol)} for symbol, price in mark_prices.items()}
                try:
                    validate_quote_prices(quotes, list(mark_prices), now=datetime.fromisoformat(current_time),
                                          max_age_seconds=request.get("max_quote_age_seconds", 120))
                    for symbol, stamp in timestamps.items():
                        previous_stamp = ((state.get("valuation") or {}).get("quote_timestamps") or {}).get(symbol)
                        if previous_stamp and datetime.fromisoformat(stamp) < datetime.fromisoformat(previous_stamp):
                            raise ValueError("paper_quote_time_regression")
                except ValueError as exc:
                    raise FactorLabPaperError(str(exc)) from exc
            self._mark_to_market(state, mark_prices)
            if self._check_risk(state, datetime.fromisoformat(current_time), policy):
                state["valuation"] = {"as_of": current_time, "price_source": price_source, "quote_timestamps": request.get("quote_timestamps") or {}}
                self._record_equity(state, now=datetime.fromisoformat(current_time), source=price_source)
                state["updated_at"] = current_time
                self._write_json(self._state_path(), state)
                return {"ok": True, "status": "risk_blocked", "risk": state["risk"], "handoff_id": handoff_id}
            targets.sort(key=lambda row: row["target_quantity"] - _safe_int(state["positions"].get(row["symbol"], {}).get("quantity")))

            initial = _safe_float(state.get("initial_capital"))
            commission_bps = max(0.0, min(500.0, _safe_float(state["pricing"].get("commission_bps"), 5.0)))
            slippage_bps = max(0.0, min(500.0, _safe_float(state["pricing"].get("slippage_bps"), 5.0)))
            before_equity = _safe_float(state.get("equity"), initial)
            before_cash = _safe_float(state.get("cash"))
            fills: list[dict[str, Any]] = []
            requested_notional = 0.0
            filled_notional = 0.0
            total_fees = 0.0
            partial_count = 0
            for target in targets:
                if not isinstance(target, dict):
                    raise FactorLabPaperError("paper_target_position_invalid")
                symbol = str(target.get("symbol") or "").strip().upper()
                desired = max(0, _safe_int(target.get("target_quantity")))
                current_row = state["positions"].get(symbol) if isinstance(state["positions"].get(symbol), dict) else {}
                current = max(0, _safe_int(current_row.get("quantity")))
                delta = desired - current
                reference_price = _safe_float(target.get("reference_price"))
                trade_price = prices[symbol] if price_source != "handoff_reference" else reference_price
                if trade_price <= 0:
                    fills.append({"symbol": symbol, "status": "skipped", "reason": "price_unavailable", "requested_quantity": abs(delta), "filled_quantity": 0})
                    partial_count += int(delta != 0)
                    continue
                requested_notional += abs(delta) * trade_price
                if delta == 0:
                    fills.append({"symbol": symbol, "status": "no_change", "requested_quantity": 0, "filled_quantity": 0, "price": _round(trade_price, 6)})
                    continue
                direction = "buy" if delta > 0 else "sell"
                execution_price = trade_price * (1.0 + slippage_bps / 10000.0) if delta > 0 else trade_price * (1.0 - slippage_bps / 10000.0)
                quantity = abs(delta)
                if delta > 0:
                    reserve = max(0.0, before_equity * min_cash_ratio)
                    available_cash = max(0.0, _safe_float(state.get("cash")) - reserve)
                    unit_cost = execution_price * (1.0 + commission_bps / 10000.0)
                    quantity = min(quantity, floor(available_cash / unit_cost) if unit_cost > 0 else 0)
                    if max_exposure < 1.0:
                        current_exposure = sum(
                            max(0, _safe_int(row.get("quantity"))) * max(0.0, _safe_float(row.get("market_price")))
                            for row in state["positions"].values()
                            if isinstance(row, dict)
                        )
                        allowed_value = max(0.0, before_equity * max_exposure - current_exposure)
                        quantity = min(quantity, floor(allowed_value / unit_cost) if unit_cost > 0 else 0)
                # Full exits may liquidate residual odd lots; buys use board lots.
                if delta > 0:
                    quantity = quantity // target["lot_size"] * target["lot_size"]
                filled = max(0, quantity)
                gross = filled * execution_price
                fee = gross * commission_bps / 10000.0
                if filled <= 0:
                    fills.append({"symbol": symbol, "status": "skipped", "reason": "cash_or_exposure_limit", "direction": direction, "requested_quantity": abs(delta), "filled_quantity": 0, "price": _round(execution_price, 6)})
                    partial_count += 1
                    continue
                if delta > 0:
                    old_qty = current
                    old_avg = _safe_float(current_row.get("average_price"))
                    new_qty = old_qty + filled
                    new_avg = ((old_qty * old_avg) + gross + fee) / new_qty if new_qty > 0 else 0.0
                    state["cash"] = _round(_safe_float(state.get("cash")) - gross - fee, 2)
                    state["positions"][symbol] = {"symbol": symbol, "quantity": new_qty, "average_price": _round(new_avg, 6), "market_price": _round(trade_price, 6), "updated_at": current_time}
                else:
                    old_avg = _safe_float(current_row.get("average_price"))
                    new_qty = current - filled
                    state["cash"] = _round(_safe_float(state.get("cash")) + gross - fee, 2)
                    state["realized_pnl"] = _round(_safe_float(state.get("realized_pnl")) + filled * (execution_price - old_avg) - fee, 2)
                    if new_qty > 0:
                        state["positions"][symbol] = {"symbol": symbol, "quantity": new_qty, "average_price": _round(old_avg, 6), "market_price": _round(trade_price, 6), "updated_at": current_time}
                    else:
                        state["positions"].pop(symbol, None)
                total_fees += fee
                filled_notional += gross
                if filled < abs(delta):
                    partial_count += 1
                fills.append({
                    "symbol": symbol,
                    "signal_id": signal_by_symbol.get(symbol, {}).get("signal_id"),
                    "idempotency_key": signal_by_symbol.get(symbol, {}).get("idempotency_key"),
                    "status": "simulated" if filled == abs(delta) else "partial",
                    "direction": direction,
                    "requested_quantity": abs(delta),
                    "filled_quantity": filled,
                    "price": _round(execution_price, 6),
                    "reference_price": _round(trade_price, 6),
                    "gross_notional": _round(gross, 2),
                    "fee": _round(fee, 4),
                })
            state["fees"] = _round(_safe_float(state.get("fees")) + total_fees, 2)
            mark_prices = dict(prices)
            for target in targets:
                if isinstance(target, dict):
                    symbol = str(target.get("symbol") or "").strip().upper()
                    mark_prices.setdefault(symbol, _safe_float(target.get("reference_price")))
            self._mark_to_market(state, mark_prices)
            final_status = "reconciled" if partial_count == 0 else "partial"
            reconciliation = [reconciliation_row(row,
                _safe_int(state["positions"].get(row["symbol"], {}).get("quantity")),
                mark_prices[row["symbol"]], _safe_float(state.get("equity"))) for row in targets]
            result = {
                "handoff_id": handoff_id,
                "market": market,
                "status": final_status,
                "allocation_status": "constrained" if any(row["original_quantity_gap"] != 0 for row in reconciliation) else "quantity_aligned",
                "lot_adjusted_count": sum(row["rounding_removed_quantity"] > 0 for row in reconciliation),
                "below_one_lot_count": sum(row["rounding_reason"] == "below_one_lot" for row in reconciliation),
                "processed_at": current_time,
                "price_source": price_source,
                "dry_run": True,
                "execution_allowed": False,
                "fills": fills,
                "target_count": len(targets),
                "fill_count": sum(1 for row in fills if row.get("status") in {"simulated", "partial"}),
                "partial_count": partial_count,
                "requested_notional": _round(requested_notional, 2),
                "filled_notional": _round(filled_notional, 2),
                "fees": _round(total_fees, 4),
                "before_cash": _round(before_cash, 2),
                "after_cash": _round(_safe_float(state.get("cash")), 2),
                "before_equity": _round(before_equity, 2),
                "after_equity": _round(_safe_float(state.get("equity")), 2),
                "rebalance_id": (handoff.get("source") or {}).get("rebalance_id") if isinstance(handoff.get("source"), dict) else None,
                "reconciliation": reconciliation,
            }
            state["processed_handoffs"][handoff_id] = result
            state["last_handoff_id"] = handoff_id
            state["last_source_created_at"] = created_at
            state["last_rebalance_id"] = result.get("rebalance_id")
            state["updated_at"] = current_time
            state["valuation"] = {"as_of": current_time, "price_source": price_source, "quote_timestamps": request.get("quote_timestamps") or {}}
            self._record_equity(state, now=datetime.fromisoformat(current_time), source=price_source)
            self._check_risk(state, datetime.fromisoformat(current_time), policy)
            self._write_json(self._state_path(), state)
            self._append_event({"event": "paper_handoff_consumed", "created_at": current_time, **result})
            return {"ok": True, "duplicate": False, "result": result, "ledger": state}

    def snapshot(self) -> dict[str, Any]:
        state = self._read_json(self._state_path())
        if not state:
            if self._state_path().exists():
                raise FactorLabPaperError("paper_ledger_corrupt")
            return self._account_metadata(self._initial_state(100000.0, 5.0, 5.0))
        return self._account_metadata(state)

    def events(self, limit: int = 50) -> list[dict[str, Any]]:
        # The atomically committed ledger is authoritative if the process
        # exited after saving fills but before appending the JSONL audit tail.
        state = self.snapshot()
        committed = state.get("processed_handoffs", {})
        if committed:
            rows = [{"event": "paper_handoff_consumed", "created_at": row.get("processed_at"), **row} for row in committed.values()]
            return sorted(rows, key=lambda row: str(row.get("processed_at", "")), reverse=True)[:max(1, min(500, int(limit)))]
        path = self._events_path()
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        value = json.loads(line)
                        if isinstance(value, dict):
                            rows.append(value)
                    except Exception:
                        continue
        except Exception:
            return []
        return rows[-max(1, min(500, int(limit))) :][::-1]
