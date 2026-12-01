import pytest

import launcher


@pytest.mark.parametrize("missing", ["server/app/auth/page_client-reference-manifest.js", "server/app/auth/device-callback/page_client-reference-manifest.js", "server/pages/500.html"])
def test_reject_partial_next_build(monkeypatch, tmp_path, missing):
    monkeypatch.setattr(launcher, "FRONTEND_DIR", tmp_path)
    monkeypatch.setattr(launcher, "_frontend_standalone_available", lambda: False)
    dist = tmp_path / ".next"
    for name in ("BUILD_ID", "server/pages/500.html", *(f"server/app{route}/{filename}" for route in launcher.AUTH_WEB_ROUTES for filename in ("page.js", "page_client-reference-manifest.js"))):
        artifact = dist / name
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("artifact")
    assert launcher._frontend_build_ready()
    (dist / missing).unlink()
    assert not launcher._frontend_build_ready()


@pytest.mark.parametrize("opened, released", [(True, False), (False, True)])
def test_restart_requires_released_port(monkeypatch, opened, released):
    monkeypatch.setattr(launcher, "_is_port_open", lambda _: opened)
    assert launcher._wait_for_frontend_port_release(3010, timeout=0) is released


@pytest.mark.parametrize("bad_route", [None, "/auth", "/auth/device-callback"])
def test_login_readiness_checks_both_routes(monkeypatch, bad_route):
    monkeypatch.setattr(launcher, "_http_status_code", lambda url, **kw: 500 if url == f"http://local{bad_route}" else 200)
    assert launcher._auth_pages_ready("http://local") is (bad_route is None)
