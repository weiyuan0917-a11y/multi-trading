from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.factor_lab import FactorLabError
from api.factor_lab_handoff import FactorLabHandoffError, FactorLabPaperHandoffStore
from api.factor_lab_strategy import FactorStrategyStore, calendar_for, signal_schedule


NOW = datetime(2026, 9, 15, 21, tzinfo=timezone.utc)


def source():
    return {"ok": True, "market": "us", "snapshot_id": "research-original", "artifact_hash": "a" * 64,
        "generated_at": "2026-09-11T00:00:00+00:00", "approval": {"execution_allowed": False},
        "shadow_plan": {"as_of": "2026-09-10", "status": "shadow_only", "target_positions": [{"symbol": "C.US"}, {"symbol": "B.US"}],
            "data_check": {"version": "closed_cross_section_v1", "status": "ready", "as_of": "2026-09-10",
                           "requested_top_k": 2, "available_count": 3, "universe_count": 3,
                           "missing_symbols": [], "invalid_factor_symbols": []}},
        "selected_factors": [{"id": "momentum_2", "family": "momentum", "params": {"window": 2},
                             "source": "template", "direction": 1, "weight": 1.0}],
        "config": {"initial_capital": 100000, "top_k": 2, "rebalance_days": 2},
        "data_manifest": {"symbols": ["A.US", "B.US", "C.US"]},
        "split": {"test": {"start": "2026-01-01", "end": "2026-09-09"}},
        "portfolio_backtest": {"ok": True, "metrics": {"trading_days": 60, "sharpe_ratio": 1.2, "max_drawdown_pct": 5}}}


def bars(symbol, days, kline):
    assert kline == "1d" and days >= 120
    sessions = calendar_for("us").sessions_in_range("2026-08-01", "2026-09-18")
    slope = {"A.US": 1, "B.US": 2, "C.US": 3}[symbol]
    return [{"date": day.date().isoformat(), "open": 100 + index * slope,
             "close": 101 + index * slope, "volume": 100000} for index, day in enumerate(sessions)]


@pytest.fixture
def frozen(tmp_path):
    store = FactorStrategyStore(tmp_path, "us")
    snapshot = source()
    result = store.freeze(snapshot, snapshot, now=NOW)
    return store, result["strategy"]["strategy_id"]


def publish_request(strategy, signal):
    return {"market": "us", "strategy_id": strategy, "snapshot_id": signal["snapshot_id"],
            "artifact_hash": signal["artifact_hash"], "confirmation": "PUBLISH_PAPER_ONLY"}


def test_freeze_is_immutable_idempotent_and_preserves_research(frozen):
    store, key = frozen
    original = store._version_path(key).read_bytes()
    assert store.freeze(source(), source(), now=NOW)["duplicate"]
    updated = source()
    updated["selected_factors"][0]["params"]["window"] = 3
    assert store.freeze(updated, updated, now=NOW)["strategy"]["strategy_id"] != key
    assert store._version_path(key).read_bytes() == original
    assert len(store.list()) == 2
    assert not (store.owner_root / "latest.us.json").exists()
    assert not (store.owner_root / "factor_registry.json").exists()
    assert not (store.owner_root / "paper_ledger.json").exists()


def test_refresh_keeps_factors_universe_and_original_backtest(frozen):
    store, key = frozen
    result = store.refresh(key, bars, now=NOW)
    assert result["as_of"] == "2026-09-14"
    assert result["latest_completed_date"] == "2026-09-15"
    assert result["next_signal_date"] == "2026-09-16"
    snapshot = result["snapshot"]
    assert snapshot["portfolio_backtest"] == source()["portfolio_backtest"]
    assert not snapshot["strategy_source"]["backtest_recomputed"]
    assert snapshot["selected_factors"] == store.get(key)["payload"]["factors"]
    assert snapshot["data_manifest"]["symbols"] == ["A.US", "B.US", "C.US"]
    assert [row["symbol"] for row in snapshot["shadow_plan"]["target_positions"]] == ["C.US", "B.US"]
    assert all(row["target_weight"] == 0.5 for row in snapshot["shadow_plan"]["target_positions"])
    assert not snapshot["approval"]["execution_allowed"]


def test_repeat_refresh_does_not_refetch_or_change_signal(frozen):
    store, key = frozen
    first = store.refresh(key, bars, now=NOW)
    def forbidden(*args):
        raise AssertionError("cached signal must be reused")
    again = store.refresh(key, forbidden, now=NOW)
    assert again["duplicate"] and again["snapshot"] == first["snapshot"]


def test_calendar_excludes_intraday_and_close_grace_period(frozen):
    store, key = frozen
    payload = store.get(key)["payload"]
    for minute in (0, 14):
        result = signal_schedule(payload, datetime(2026, 9, 14, 20, minute, tzinfo=timezone.utc))
        assert result["status"] == "waiting" and result["next_signal_date"] == "2026-09-14"
    result = signal_schedule(payload, datetime(2026, 9, 14, 20, 15, tzinfo=timezone.utc))
    assert result["status"] == "ready" and result["as_of"] == "2026-09-14"


def test_waiting_does_not_fetch_or_create_signal(frozen):
    store, key = frozen
    response = store.refresh(key, lambda *args: pytest.fail("not due"), now=datetime(2026, 9, 11, 21, tzinfo=timezone.utc))
    assert response["snapshot"] is None and response["status"] == "waiting"
    assert not (store.root / "signals").exists()


@pytest.mark.parametrize("failure", ["missing", "nan", "error"])
def test_incomplete_cross_section_is_rejected_without_signal(frozen, failure):
    store, key = frozen
    def fetch(symbol, days, kline):
        result = bars(symbol, days, kline)
        if symbol == "B.US":
            if failure == "missing":
                return [row for row in result if row["date"] != "2026-09-14"]
            if failure == "error":
                raise RuntimeError("feed unavailable")
            for row in result:
                if row["date"] == "2026-09-14":
                    row["close"] = float("inf")
        return result
    with pytest.raises(FactorLabError, match="strategy_data_incomplete:B.US"):
        store.refresh(key, fetch, now=NOW)
    assert not (store.root / "signals").exists()


def test_publish_is_manual_idempotent_and_carries_strategy_provenance(frozen):
    store, key = frozen
    snapshot = store.refresh(key, bars, now=NOW)["snapshot"]
    handoffs = FactorLabPaperHandoffStore(store.owner_root)
    assert handoffs.list() == []
    req = publish_request(key, snapshot)
    first = store.publish(req, now=NOW)
    assert not first["duplicate"]
    assert first["handoff"]["source"]["strategy"]["strategy_id"] == key
    assert first["handoff"]["source"]["as_of"] == "2026-09-14"
    assert not first["handoff"]["live_execution_allowed"]
    assert store.publish(req, now=NOW)["duplicate"]
    assert len(handoffs.list()) == 1


def test_publication_rechecks_original_backtest_and_age(frozen):
    store, key = frozen
    snapshot = store.refresh(key, bars, now=NOW)["snapshot"]
    req = publish_request(key, snapshot)
    with pytest.raises(FactorLabHandoffError, match="test_period_too_short"):
        store.publish({**req, "min_test_days": 100}, now=NOW)
    with pytest.raises(FactorLabError, match="research_stale"):
        store.publish({**req, "max_research_age_days": 1}, now=NOW)
    assert FactorLabPaperHandoffStore(store.owner_root).list() == []


def test_new_rebalance_date_rejects_previous_preview(frozen):
    store, key = frozen
    old = store.refresh(key, bars, now=NOW)["snapshot"]
    later = datetime(2026, 9, 16, 21, tzinfo=timezone.utc)
    new = store.refresh(key, bars, now=later)["snapshot"]
    assert old["snapshot_id"] != new["snapshot_id"]
    with pytest.raises(FactorLabError, match="signal_changed"):
        store.publish(publish_request(key, old), now=later)
    assert store.publish(publish_request(key, new), now=later)["ok"]


def test_corrupt_version_or_signal_fails_closed(frozen):
    store, key = frozen
    signal = store.refresh(key, bars, now=NOW)["snapshot"]
    path = store.root / "signals" / key / "2026-09-14.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(FactorLabError, match="signal_corrupt"):
        store.publish(publish_request(key, signal), now=NOW)
    store._version_path(key).write_text("{}", encoding="utf-8")
    with pytest.raises(FactorLabError, match="missing_or_corrupt"):
        store.get(key)


def test_source_mismatch_paths_and_owner_market_are_isolated(frozen, tmp_path):
    store, key = frozen
    with pytest.raises(FactorLabError, match="source_changed"):
        store.freeze(source(), {**source(), "snapshot_id": "stale"})
    with pytest.raises(FactorLabError, match="id_invalid"):
        store.get("../../latest.us")
    assert FactorStrategyStore(tmp_path, "hk").list() == []
    assert FactorStrategyStore(tmp_path / "other-owner", "us").list() == []


def test_strategy_routes_validate_and_use_local_owner(monkeypatch):
    from api.routers import auto_trader as module
    calls = []
    monkeypatch.setattr(module.rt, "auto_trader_factor_lab_strategies", lambda action, market, body=None, **kw:
                        calls.append((action, market, body, kw)) or {"ok": True})
    app = FastAPI()
    app.include_router(module.router)
    root = "/auto-trader/research/factor-lab/strategies"
    with TestClient(app) as client:
        assert client.get(root + "?market=hk").status_code == 200
        assert client.get(root + "?market=bad").status_code == 422
        assert client.post(root + "/refresh", json={"market": "us", "strategy_id": "../bad"}).status_code == 422
        assert client.post(root + "/freeze", json={key: source()[key] for key in ("market", "snapshot_id", "artifact_hash")}).status_code == 200
        assert client.post(root + "/refresh", json={"market": "us", "strategy_id": "FLSV-" + "a" * 24}, headers={"X-MT-Local-Owner": "other"}).status_code == 200
    assert [row[0] for row in calls] == ["list", "freeze", "refresh"]
    assert all(row[3]["owner_id"] == "local" for row in calls)


def test_zero_weight_factor_is_preserved_without_changing_scores(tmp_path):
    snapshot = source()
    snapshot["selected_factors"].append({"id": "unused", "family": "momentum", "params": {"window": 504},
        "source": "template", "direction": 1, "weight": 0})
    store = FactorStrategyStore(tmp_path, "us")
    key = store.freeze(snapshot, snapshot)["strategy"]["strategy_id"]
    out = store.refresh(key, bars, now=NOW)["snapshot"]
    assert len(out["selected_factors"]) == 2
    assert out["selected_factors"][1]["weight"] == 0
    assert out["shadow_plan"]["target_positions"][0]["symbol"] == "C.US"


def test_runtime_freeze_refresh_publish_and_worker_consumption(tmp_path, monkeypatch):
    from api import main, factor_lab_strategy as module
    from api.factor_lab import FactorLabStore
    from api.factor_lab_paper import FactorLabPaperLedgerStore

    class TimedStore(FactorStrategyStore):
        def refresh(self, strategy_id, fetch_bars, **kwargs):
            return super().refresh(strategy_id, fetch_bars, now=NOW)
        def publish(self, request, **kwargs):
            return super().publish(request, now=NOW)
    monkeypatch.setattr(module, "FactorStrategyStore", TimedStore)
    monkeypatch.setattr(main, "_factor_lab_store_for_owner", lambda owner: FactorLabStore(tmp_path / owner))
    monkeypatch.setattr(main, "_FACTOR_PAPER_SCHEDULERS", {})
    owners = []
    def trader(owner):
        owners.append(owner)
        return SimpleNamespace(_fetch_bars=bars)
    monkeypatch.setattr(main, "_auto_trader_service_for_owner", trader)
    monkeypatch.setattr(main, "_generate_factor_lab_llm_proposals", lambda **kwargs: pytest.fail("frozen strategy must not mine again"))
    snapshot = source()
    path = tmp_path / "alice" / "latest.us.json"
    FactorLabPaperLedgerStore._write_json(path, snapshot)
    before = path.read_bytes()
    version = main.auto_trader_factor_lab_strategies("freeze", "us", {
        key: snapshot[key] for key in ("snapshot_id", "artifact_hash")}, owner_id="alice")["strategy"]
    key = version["strategy_id"]
    assert main.auto_trader_factor_lab_strategies("list", "us", owner_id="bob")["strategies"] == []
    signal = main.auto_trader_factor_lab_strategies("refresh", "us", {"strategy_id": key}, owner_id="alice")["snapshot"]
    result = main.auto_trader_factor_lab_strategies("publish", "us", publish_request(key, signal), owner_id="alice")
    assert result["handoff"]["source"]["strategy"]["research_snapshot_id"] == "research-original"
    monkeypatch.setattr(main, "_factor_lab_broker_quote_payload", lambda symbols, **kw: {
        symbol: {"price": 100, "timestamp": datetime.now(timezone.utc).isoformat(), "lot_size": 1} for symbol in symbols})
    consumed = main.auto_trader_factor_lab_run_paper_worker(body={"market": "us", "force": True}, owner_id="alice")
    assert consumed["consumed"] == 1
    repeated = main.auto_trader_factor_lab_run_paper_worker(body={"market": "us", "force": True}, owner_id="alice")
    assert repeated["consumed"] == 0
    assert path.read_bytes() == before
    assert owners == ["alice"]
