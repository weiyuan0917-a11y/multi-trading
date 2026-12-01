from types import SimpleNamespace

import pytest

import launcher


FUNDAMENTALS = "/auto-trader/pair-research/fundamentals"


@pytest.mark.parametrize("advertised,ready", [(None, False), ("get", False), ("post", True)])
def test_healthy_agent_must_serve_current_pair_api(monkeypatch, capsys, advertised, ready):
    paths = {p: {m: {}} for p, m in launcher.REQUIRED_API_PATHS.items() if p != FUNDAMENTALS}
    if advertised:
        paths[FUNDAMENTALS] = {advertised: {}}
    spec = {"paths": paths}
    assert launcher._api_spec_has_required_paths(spec, launcher.BACKEND_IDENTITY_PATHS)
    monkeypatch.setenv("LONGPORT_BACKEND_READY_WAIT_SECONDS", "6")
    monkeypatch.setattr(launcher, "_start_backend_logged", lambda *a: SimpleNamespace(poll=lambda: None))
    monkeypatch.setattr(launcher, "_is_http_healthy", lambda *a, **kw: True)
    monkeypatch.setattr(launcher, "_http_get_json", lambda *a, **kw: spec)
    monkeypatch.setattr(launcher.time, "sleep", lambda n: None)
    assert launcher._ensure_backend_running(["python"], False, {}, startup_message="STARTED_OK") == (ready, True)
    output = capsys.readouterr().out
    assert ("STARTED_OK" in output) is ready
    if not ready:
        assert FUNDAMENTALS in output


def test_unidentified_active_listener_is_not_restarted(monkeypatch, tmp_path):
    monkeypatch.setattr(launcher, "FRONTEND_DIR", tmp_path)
    monkeypatch.setattr(launcher, "_get_python_cmd", lambda: ["python"])
    monkeypatch.setattr(launcher, "_subprocess_env_with_user_secrets", lambda env: {})
    monkeypatch.setattr(launcher, "_resolve_backend_pids", lambda port: ([], []))
    monkeypatch.setattr(launcher, "_is_port_open", lambda port: True)
    monkeypatch.setattr(launcher, "_stop_auto_trader_before_backend_restart", lambda: pytest.fail("stopped workers"))
    monkeypatch.setattr(launcher, "_ensure_backend_running", lambda *a, **kw: pytest.fail("spawned duplicate API"))
    assert launcher.run_force_restart_backend() == 1
