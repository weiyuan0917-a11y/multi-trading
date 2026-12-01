from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.factor_lab_paper import FactorLabPaperLedgerStore
from api.factor_lab_sizing import LotPreviewBody, lot_adjustment, preview_lots


def hk_request():
    return {"market": "hk", "capital": 100000, "targets": [
        {"symbol": symbol, "target_quantity": quantity, "reference_price": price, "target_weight": .2}
        for symbol, quantity, price in [("00941.HK", 253, 79.05), ("00002.HK", 260, 76.85),
            ("00006.HK", 335, 59.6), ("00388.HK", 50, 393.8), ("01299.HK", 262, 76.05)]]}


LOTS = dict(zip([row["symbol"] for row in hk_request()["targets"]], [500, 500, 500, 100, 200]))


def test_hk_preview_matches_consumption_without_changing_original_targets(tmp_path):
    body = hk_request()
    original = deepcopy(body)
    preview = preview_lots(LotPreviewBody.model_validate(body), LOTS)
    assert [row["target_quantity"] for row in preview["rows"]] == [0, 0, 0, 0, 200]
    assert preview["below_one_lot_count"] == 4
    assert preview["adjusted_count"] == 5
    assert preview["estimated_cash"] == 84790
    assert preview["rows"][0]["weight_deviation_pp"] == -20
    assert preview["rows"][-1]["weight_deviation_pp"] == pytest.approx(-4.79)
    assert body == original
    handoff = {"handoff_id": "FLH-LOTS", "market": "hk", "mode": "paper", "execution_allowed": False,
               "live_execution_allowed": False, "dry_run_required": True, "target_positions": body["targets"]}
    store = FactorLabPaperLedgerStore(tmp_path, "hk")
    request = {"market": "hk", "lot_sizes": LOTS, "initial_capital": 100000}
    first = store.consume(handoff, request)
    report = first["result"]
    assert report["status"] == "reconciled"
    assert report["allocation_status"] == "constrained"
    assert report["below_one_lot_count"] == 4
    assert report["fill_count"] == 1
    for row, estimated in zip(report["reconciliation"], preview["rows"]):
        assert row["target_quantity"] == estimated["target_quantity"]
        assert row["remaining_quantity"] == 0
        assert row["original_quantity_gap"] == row["requested_target_quantity"] - row["actual_quantity"]
    filled = report["reconciliation"][-1]
    assert filled["actual_weight"] == pytest.approx(200 * 76.05 / first["ledger"]["equity"])
    assert filled["weight_deviation_pp"] == pytest.approx((filled["actual_weight"] - .2) * 100)
    duplicate = FactorLabPaperLedgerStore(tmp_path, "hk").consume(handoff, request)
    assert duplicate["duplicate"]
    assert duplicate["result"] == report
    assert duplicate["ledger"] == first["ledger"]


@pytest.mark.parametrize("invalid", [None, 0, -1, 1.5, True, "bad", float("nan")])
def test_unknown_lot_is_not_reported_as_zero(invalid):
    assert lot_adjustment(253, invalid)["target_quantity"] is None
    lots = {**LOTS, "00941.HK": invalid}
    preview = preview_lots(LotPreviewBody.model_validate(hk_request()), lots)
    assert preview["status"] == "incomplete"
    assert preview["rows"][0]["executable_weight"] is None
    assert preview["estimated_cash"] is None


@pytest.mark.parametrize("quantity,lot,rounded,reason", [(0, 500, 0, "zero_target"), (500, 500, 500, "unchanged"),
    (501, 500, 500, "rounded_to_lot"), (100, 1, 100, "unchanged"), (99, 100, 0, "below_one_lot")])
def test_lot_boundaries(quantity, lot, rounded, reason):
    sizing = lot_adjustment(quantity, lot)
    assert sizing["target_quantity"] == rounded
    assert sizing["rounding_reason"] == reason


def test_preview_is_read_only_and_static_info_failure_is_visible(monkeypatch):
    from api import main
    calls = []
    monkeypatch.setattr(main, "ensure_contexts", lambda **kw: calls.append(kw) or (object(), None))
    monkeypatch.setattr(main, "broker_get_static_info", lambda ctx, symbols: [SimpleNamespace(symbol=s, lot_size=LOTS[s]) for s in symbols])
    def forbidden(*args, **kwargs):
        raise AssertionError("preview must not open ledgers, fetch quotes or publish")
    monkeypatch.setattr(main, "_factor_lab_paper_ledger_for_owner", forbidden)
    monkeypatch.setattr(main, "_factor_lab_handoff_store_for_owner", forbidden)
    monkeypatch.setattr(main, "broker_get_quotes", forbidden)
    assert main.auto_trader_factor_lab_lot_preview(hk_request(), owner_id="alice")["status"] == "ready"
    assert calls == [{"owner_id": "alice"}]
    monkeypatch.setattr(main, "broker_get_static_info", lambda *args: (_ for _ in ()).throw(RuntimeError("offline")))
    assert main.auto_trader_factor_lab_lot_preview(hk_request(), owner_id="alice")["status"] == "incomplete"


def test_manual_hk_consume_loads_lots_but_duplicate_needs_no_broker(tmp_path, monkeypatch):
    from api import main
    from api.schemas_auto_trader import FactorLabPaperConsumeBody
    handoff = {"handoff_id": "FLH-LOTS", "market": "hk", "mode": "paper", "execution_allowed": False,
               "live_execution_allowed": False, "dry_run_required": True, "target_positions": hk_request()["targets"]}
    ledger = FactorLabPaperLedgerStore(tmp_path, "hk")
    monkeypatch.setattr(main, "_factor_lab_handoff_store_for_owner", lambda _: SimpleNamespace(get=lambda _: handoff))
    monkeypatch.setattr(main, "_factor_lab_paper_ledger_for_owner", lambda *args: ledger)
    monkeypatch.setattr(main, "_factor_lab_lot_sizes", lambda *args, **kw: LOTS)
    request = FactorLabPaperConsumeBody(market="hk")
    first = main.auto_trader_factor_lab_consume_paper_handoff("FLH-LOTS", request, owner_id="alice")
    assert first["result"]["below_one_lot_count"] == 4
    def forbidden(*args, **kwargs):
        raise AssertionError("duplicate must not fetch lots")
    monkeypatch.setattr(main, "_factor_lab_lot_sizes", forbidden)
    assert main.auto_trader_factor_lab_consume_paper_handoff("FLH-LOTS", request, owner_id="alice")["duplicate"]


def test_preview_route_identity_and_invalid_inputs(monkeypatch):
    from api.routers import auto_trader as routes
    calls = []
    monkeypatch.setattr(routes.rt, "auto_trader_factor_lab_lot_preview", lambda body, **kw: calls.append(kw) or {"ok": True})
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app) as client:
        path = "/auto-trader/research/factor-lab/lot-preview"
        assert client.post(path, json=hk_request()).status_code == 200
        assert client.post(path, json={**hk_request(), "market": "us"}).status_code == 422
        assert client.post(path, json={**hk_request(), "targets": []}).status_code == 422
        assert client.post(path, json={**hk_request(), "capital": -1}).status_code == 422
    assert calls == [{"owner_id": "local"}]
    with pytest.raises(ValidationError):
        LotPreviewBody.model_validate({**hk_request(), "capital": float("nan")})
