import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "mcp_server"))
from mcp_server import mcp_extensions


def test_real_option_replay_mcp_tool(monkeypatch) -> None:
    calls = []

    class Service:
        @staticmethod
        def run_candidate_real_option_replay(run_id, candidate_id, *, dual_real=False):
            calls.append((run_id, candidate_id, dual_real))
            return {"ok": True}

    monkeypatch.setattr(mcp_extensions, "_agent_strategy_lab_service_module", lambda: Service)

    tools = {tool.name: tool for tool in mcp_extensions.get_agent_strategy_lab_tools()}
    assert tools["agent_strategy_lab_real_option_replay"].inputSchema["required"] == ["run_id", "candidate_id"]

    result = asyncio.run(mcp_extensions.agent_strategy_lab_real_option_replay({
        "run_id": "run-1",
        "candidate_id": "candidate-1",
        "drive_mode": "dual_real",
    }))
    assert json.loads(result[0].text) == {"ok": True}
    assert calls == [("run-1", "candidate-1", True)]
