from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import qqq_0dte_quote_collector as routes


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def test_telemetry_route_forwards_owner_day_and_limit(monkeypatch):
    received: list[dict] = []

    def telemetry(**kwargs):
        received.append(kwargs)
        return {"ok": True, "owner_id": kwargs["owner_id"]}

    monkeypatch.setattr(routes.rt, "qqq_0dte_quote_collector_telemetry", telemetry)

    response = _client().get(
        "/strategy/qqq-0dte/quote-collector/telemetry"
        "?day=2026-09-17&limit=500",
        headers={"X-MT-Local-Owner": "  another-owner  "},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "owner_id": "local"}
    assert received == [{"day": "2026-09-17", "owner_id": "local", "limit": 500}]


def test_telemetry_route_rejects_limit_outside_bounded_range():
    client = _client()

    assert client.get(
        "/strategy/qqq-0dte/quote-collector/telemetry?limit=0",
        headers={"X-MT-Local-Owner": "alice"},
    ).status_code == 422
    assert client.get(
        "/strategy/qqq-0dte/quote-collector/telemetry?limit=501",
        headers={"X-MT-Local-Owner": "alice"},
    ).status_code == 422


def test_process_and_metrics_routes_are_independent(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def process_status(**kwargs):
        calls.append(("process", kwargs))
        return {"ok": True, "runtime": {"worker_running": True}}

    def flow_metrics(**kwargs):
        calls.append(("metrics", kwargs))
        return {"ok": True, "flow": {"available": True}}

    monkeypatch.setattr(routes.rt, "qqq_0dte_quote_collector_process_status", process_status)
    monkeypatch.setattr(routes.rt, "qqq_0dte_quote_collector_runtime", flow_metrics)

    client = _client()
    headers = {"X-MT-Local-Owner": "  another-owner  "}
    process = client.get("/strategy/qqq-0dte/quote-collector/process-status", headers=headers)
    assert process.status_code == 200
    assert process.json()["runtime"]["worker_running"] is True
    assert calls == [("process", {"owner_id": "local"})]

    metrics = client.get("/strategy/qqq-0dte/quote-collector/flow-metrics?instance=1dte", headers=headers)
    assert metrics.status_code == 200
    assert metrics.json()["flow"]["available"] is True
    assert calls[-1] == ("metrics", {"owner_id": "local", "instance": "1dte"})
    assert client.get("/strategy/qqq-0dte/quote-collector/flow-metrics?instance=2dte", headers=headers).status_code == 422
