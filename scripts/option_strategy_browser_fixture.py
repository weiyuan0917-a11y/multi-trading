"""Loopback-only, disposable API fixture for strategy-center browser acceptance."""
from __future__ import annotations

import argparse
import json
import tempfile
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from api.services.strategy_plan_config_service import editor_state
from api.services.agent_strategy_lab_service import _strategy_config_fingerprint
from api.services.strategy_workspace_service import build_strategy_workspace_overview, build_strategy_workspace_snapshot
from api.services.strategy_version_service import append_evidence, append_release, append_runtime_activation, create_strategy_version

OWNER = "workspace-qa"
TOKEN = "disposable-workspace-browser-test-token"
SCENARIOS = {"normal", "empty", "unavailable", "stale", "rollback"}


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def seed(root: Path) -> dict[str, dict]:
    runs = {}
    approvals = []
    for instance in ("0dte", "1dte"):
        strategy = {"strategy_variant": "opening_orb_retest_pro", "symbol": "QQQ.US",
                    "orb_retest_take_profit_return": 0.35, "max_trades_per_day": 2}
        config_hash = _strategy_config_fingerprint(strategy)
        config = {"owner_id": OWNER, "account_id": f"qa-paper-{instance}", "dry_run": True,
                  "broker_provider": "test", "strategy_config": strategy,
                  "strategy_release": {"release_id": f"qa-release-{instance}", "run_id": f"qa-run-{instance}",
                                       "candidate_id": "plan_1", "config_hash": config_hash}}
        write(root / f"data/owners/{OWNER}/qqq_{instance}/live_worker_config.json", config)
        candidate = {"candidate_id": "plan_1", "title": f"QA {instance} candidate", "reasoning": [],
                     "strategy_config": strategy, "strategy_config_patch": {"orb_retest_take_profit_return": 0.35},
                     "validation": {"passed": instance == "1dte", "mode": "real_option_walk_forward",
                                    "summary": {"closed_trades": 12}, "rows": [], "blockers": []}}
        runs[instance] = {"owner_id": OWNER, "instance": instance, "run_id": f"qa-run-{instance}",
                          "status": "completed", "created_at": stamp(), "request": {"instance": instance},
                          "data_quality": {"ok": True, "checks": [], "current_config": config},
                          "candidates": [candidate], "pipeline": [], "approvals": []}
        approvals.append({"owner_id": OWNER, "instance": instance, "approval_id": f"qa-release-{instance}",
                          "run_id": f"qa-run-{instance}", "candidate_id": "plan_1", "approved_at": stamp()})
        version = create_strategy_version(owner_id=OWNER, instance=instance, plan_id=f"qa-plan-{instance}",
                                          config=strategy, origin="test", source_ref="browser_fixture", operation="submit",
                                          idempotency_key=f"qa-version-{instance}", root=root)
        evidence = append_evidence(owner_id=OWNER, instance=instance, version_id=version["version_id"], candidate_id="plan_1",
                                   kind="real_option_replay", result=candidate["validation"], source_ref="browser_fixture",
                                   idempotency_key=f"qa-evidence-{instance}", root=root)
        release = append_release(owner_id=OWNER, instance=instance, version_id=version["version_id"],
                                 legacy_release_id=f"qa-release-{instance}", plan_id=version["plan_id"],
                                 approval_id=f"qa-release-{instance}", candidate_id="plan_1", account_id=config["account_id"],
                                 broker_provider="test", execution_environment="paper", evidence_ids=[evidence["evidence_id"]],
                                 config_hash=config_hash, source_ref="browser_fixture", idempotency_key=f"qa-release-{instance}", root=root)
        append_runtime_activation(owner_id=OWNER, instance=instance, version_id=version["version_id"], release_id=release["release_id"],
                                  legacy_release_id=f"qa-release-{instance}", session_id=f"qa-session-{instance}", worker_target_id=f"qa-worker-{instance}",
                                  actual_config_hash=config_hash if instance == "1dte" else "qa-old-hash", loaded_at=stamp(), heartbeat_at=stamp(),
                                  idempotency_key=f"qa-activation-{instance}", root=root)
    lab = root / f"data/owners/{OWNER}/agent_strategy_lab"
    write(lab / "runs.json", {"runs": list(runs.values())})
    write(lab / "approvals.json", {"approvals": approvals})
    return runs


def make_handler(root: Path, runs: dict[str, dict], log_path: Path, frontend_port: int):
    state = {"scenario": "normal"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def respond(self, status: int, payload: dict):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            origin = self.headers.get("Origin", "")
            if origin in {f"http://localhost:{frontend_port}", f"http://127.0.0.1:{frontend_port}"}:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-MT-Local-Owner")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS, POST")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            with log_path.open("a", encoding="utf-8") as log:
                log.write(json.dumps({"at": stamp(), "method": self.command, "path": self.path,
                                      "status": status, "scenario": state["scenario"]}) + "\n")

        def do_OPTIONS(self):
            self.respond(200, {})

        def do_POST(self):
            self.respond(405, {"detail": "fixture_rejects_strategy_writes"})

        def do_PUT(self):
            self.respond(405, {"detail": "fixture_rejects_strategy_writes"})

        do_PATCH = do_PUT
        do_DELETE = do_PUT

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            path = url.path
            instance = query.get("instance", ["0dte"])[0]
            if path == "/health":
                self.respond(200, {"ok": True, "agent": "browser-acceptance-fixture"})
                return
            if path == "/__qa__/scenario":
                scenario = query.get("name", [state["scenario"]])[0]
                if scenario not in SCENARIOS:
                    self.respond(400, {"detail": "unknown_fixture_scenario"})
                    return
                state["scenario"] = scenario
                self.respond(200, {"scenario": scenario})
                return
            if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                self.respond(401, {"detail": "test_session_required"})
                return
            if path == "/auth/me":
                self.respond(200, {"ok": True, "user": {"username": OWNER, "email": "workspace-qa@example.invalid",
                                                      "plan": "premium", "role": "user", "is_admin": False}})
                return
            if instance not in runs:
                self.respond(400, {"detail": "unsupported_instance"})
                return
            scenario = state["scenario"]
            if scenario == "unavailable" and path in {"/agent-strategy-lab/workspace-snapshot", "/agent-strategy-lab/workspace-overview", "/agent-strategy-lab/runtime-monitor"}:
                self.respond(503, {"detail": "fixture_read_unavailable"})
                return
            run = runs[instance]
            if path == "/agent-strategy-lab/workspace-snapshot":
                self.respond(200, build_strategy_workspace_snapshot(owner_id=OWNER, instance=instance, root=root))
            elif path == "/agent-strategy-lab/workspace-overview":
                payload = build_strategy_workspace_overview(owner_id=OWNER, root=root)
                if scenario == "empty":
                    payload["strategies"] = []
                    payload["summary"] = dict.fromkeys(payload["summary"], 0)
                self.respond(200, payload)
            elif path == "/agent-strategy-lab/workspace-recovery":
                self.respond(200, {"ok": True, "owner_id": OWNER, "instance": instance, "unresolved_count": 0, "operations": []})
            elif path == "/agent-strategy-lab/workspace-evidence-policy":
                self.respond(200, {"ok": True, "owner_id": OWNER, "instance": instance, "releases": []})
            elif path == "/agent-strategy-lab/workspace-evidence-policy/config":
                self.respond(200, {"source": "default", "revision": 0, "default": {"max_age_days": 30}})
            elif path == "/agent-strategy-lab/runtime-monitor":
                matched = instance == "1dte"
                config_hash = run["data_quality"]["current_config"]["strategy_release"]["config_hash"]
                self.respond(200, {"ok": True, "owner_id": OWNER, "instance": instance,
                                   "generated_at": "2020-01-01T00:00:00Z" if scenario == "stale" else stamp(),
                                   "state": "rolled_back" if scenario == "rollback" else "running",
                                   "identity": {"release_id": f"qa-release-{instance}", "config_hash": config_hash},
                                   "deployment": {"version_loaded": matched, "actual_release_id": f"qa-release-{instance}" if matched else "qa-old-release",
                                                  "actual_config_hash": config_hash if matched else "qa-old-hash"},
                                   "health": {"process_alive": True, "heartbeat": {"fresh": True}},
                                   "risk": {"reasons": ["rollback_pending_worker_confirmation"] if scenario == "rollback" else [],
                                            "open_entries_allowed": False, "exit_management_allowed": True}})
            elif path == "/agent-strategy-lab/status":
                self.respond(200, {"ok": True, "instance": instance, "last_run": None if scenario == "empty" else run,
                                   "data_quality": run["data_quality"], "approval_history": [], "deployment": {}})
            elif path == "/agent-strategy-lab/runs":
                self.respond(200, {"ok": True, "items": [] if scenario == "empty" else [run]})
            elif path.startswith("/agent-strategy-lab/runs/"):
                run_id = path.rsplit("/", 1)[-1]
                selected = next((row for row in runs.values() if row["run_id"] == run_id), None)
                self.respond(200 if selected else 404, {"ok": bool(selected), "run": selected})
            elif path == "/agent-strategy-lab/plan-config":
                self.respond(200, editor_state(owner_id=OWNER, instance=instance, root=root))
            elif path in {"/agent-strategy-lab/matrix/snapshots", "/agent-strategy-lab/daily-research"}:
                self.respond(200, {"ok": True, "items": [], "automation": {"enabled": False}})
            elif path == "/agent-strategy-lab/shadow-journal/latest":
                self.respond(200, {"ok": False, "result": None})
            elif path == "/setup/accounts":
                self.respond(200, {"accounts": [], "items": []})
            elif path == "/setup/config":
                self.respond(200, {"ok": True, "config": {}, "routing": {}})
            elif path.startswith("/license/"):
                self.respond(200, {"ok": True, "owner_id": OWNER, "valid": True, "license": {"owner_id": OWNER, "plan": "premium", "status": "active"}})
            else:
                self.respond(404, {"detail": "unimplemented_fixture_endpoint"})

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8021)
    parser.add_argument("--frontend-port", type=int, default=3021)
    parser.add_argument("--log", type=Path, required=True)
    args = parser.parse_args()
    args.log.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="strategy-browser-qa-") as directory:
        root = Path(directory)
        server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(root, seed(root), args.log, args.frontend_port))
        print(f"Disposable fixture: http://127.0.0.1:{args.port}; test user: {OWNER}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()


if __name__ == "__main__":
    main()
