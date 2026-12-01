from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import qqq_daily_research as routes


def client():
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


def test_daily_research_uses_fixed_local_owner(monkeypatch):
    received = []
    def archive(**kw):
        received.append(kw)
        return {"ok": True, "report": {"session_date": kw["session_date"], "revision": 1}}
    monkeypatch.setattr(routes.research, "archive_daily_research", archive)
    c = client()
    response = c.post("/daily-research/archive", json={"session_date": "2026-09-17"})
    assert response.status_code == 200
    assert received[0]["owner_id"] == "local"
    assert c.post("/daily-research/archive", json={"owner_id": "bobby"}).status_code == 422
    assert c.post("/daily-research/automation", json={"enabled": "false"}).status_code == 422


def test_report_export_uses_scoped_archive_and_safe_name(monkeypatch):
    received = []
    def get(**kw):
        received.append(kw)
        return {"ok": True, "report": {"session_date": kw["session_date"], "summary": {"quality_status": "insufficient"}}}
    monkeypatch.setattr(routes.research, "get_daily_research", get)
    response = client().get("/daily-research/2026-09-17/export?revision=1")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert received == [{"owner_id": "local", "session_date": "2026-09-17", "revision": 1}]
    assert response.json()["summary"]["quality_status"] == "insufficient"


def test_walk_forward_uses_identity_and_is_read_only(monkeypatch):
    received = []

    def build(**kw):
        received.append(kw)
        return {"research_only": True, "owner_id": kw["owner_id"], "history": {"status": "ready"}}

    monkeypatch.setattr(routes.walk_forward, "build_opportunity_walk_forward", build)
    response = client().get("/daily-research/walk-forward?end_date=2026-09-17&train_sessions=12&test_sessions=3&min_samples=7")
    assert response.status_code == 200
    assert response.json()["research_only"] is True
    assert received == [{"owner_id": "local", "end_date": "2026-09-17", "train_sessions": 12, "test_sessions": 3, "min_samples": 7}]
