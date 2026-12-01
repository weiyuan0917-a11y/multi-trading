import json
import os
import sys
import types
import unittest
from unittest.mock import patch

longbridge_mod = types.ModuleType("longbridge")
openapi_mod = types.ModuleType("longbridge.openapi")
dummy = type("_LongbridgeDummy", (), {})
for name in [
    "AdjustType",
    "Config",
    "ContentContext",
    "OrderSide",
    "OrderType",
    "Period",
    "QuoteContext",
    "TimeInForceType",
    "TradeContext",
    "TradeSessions",
]:
    setattr(openapi_mod, name, dummy)
with patch.dict(sys.modules, {"longbridge": longbridge_mod, "longbridge.openapi": openapi_mod}):
    import api.main as main
    from api.research_data_provider import TradingAgentsClient


class _FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self) -> bytes:
        return json.dumps({"choices": [{"message": {"content": "今天偏中性，等待突破确认。"}}]}).encode("utf-8")


class TradingAgentsChatCompletionTests(unittest.TestCase):
    def test_openai_compatible_chat_completion(self) -> None:
        captured = {}

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["timeout"] = timeout
            captured["body"] = json.loads(req.data.decode("utf-8"))
            captured["auth"] = req.headers.get("Authorization")
            return _FakeResponse()

        cfg = {
            "provider": "openai",
            "api_key": "test-key",
            "base_url": "https://example.test/v1",
            "model": "gpt-test-mini",
            "timeout": 20,
        }
        with patch.object(main, "_tradingagents_chat_model_config", return_value=cfg), patch.object(main.urllib.request, "urlopen", fake_urlopen):
            answer = main._call_tradingagents_chat_completion(
                symbol="NVDA.US",
                market="us",
                user_question="今天看涨还是看跌？",
                report_markdown="# report",
                action="hold",
                confidence=0.55,
            )

        self.assertEqual(answer, "今天偏中性，等待突破确认。")
        self.assertEqual(captured["url"], "https://example.test/v1/chat/completions")
        self.assertEqual(captured["body"]["model"], "gpt-test-mini")
        self.assertEqual(captured["body"]["messages"][1]["role"], "user")
        self.assertIn("今天看涨还是看跌", captured["body"]["messages"][1]["content"])
        self.assertEqual(captured["auth"], "Bearer test-key")

    def test_missing_key_returns_none(self) -> None:
        cfg = {
            "provider": "openai",
            "api_key": "",
            "base_url": "https://example.test/v1",
            "model": "gpt-test-mini",
            "timeout": 20,
        }
        with patch.object(main, "_tradingagents_chat_model_config", return_value=cfg):
            answer = main._call_tradingagents_chat_completion(
                symbol="NVDA.US",
                market="us",
                user_question="今天看涨还是看跌？",
                report_markdown="# report",
            )
        self.assertIsNone(answer)

    def test_cn_chat_prompt_requires_public_v2_evidence(self) -> None:
        captured = {}

        def fake_urlopen(req, timeout=0):
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse()

        cfg = {
            "provider": "openai",
            "api_key": "test-key",
            "base_url": "https://example.test/v1",
            "model": "gpt-test-mini",
            "timeout": 20,
        }
        with patch.object(main, "_tradingagents_chat_model_config", return_value=cfg), patch.object(main.urllib.request, "urlopen", fake_urlopen):
            answer = main._call_tradingagents_chat_completion(
                symbol="603776.SH",
                market="cn",
                user_question="永安行怎么看？",
                report_markdown="# report\n\n## Fundamental snapshot v2\n\n## 事件摘要\n\n## 公司公告\n\n## 数据源诊断",
            )

        self.assertEqual(answer, "今天偏中性，等待突破确认。")
        self.assertIn("Fundamental snapshot v2", captured["body"]["messages"][0]["content"])
        self.assertIn("公司公告", captured["body"]["messages"][0]["content"])

    def test_agent_event_recorder_updates_task_view(self) -> None:
        task_id = "ta_test_events"
        main._TRADINGAGENTS_TASKS[task_id] = {"task_id": task_id, "status": "running"}
        try:
            main._record_tradingagents_agent_event(
                task_id,
                {
                    "kind": "agent_status",
                    "agent": "Market Analyst",
                    "team": "Analyst Team",
                    "status": "in_progress",
                    "ts": "2026-05-12T00:00:00",
                },
            )
            main._record_tradingagents_agent_event(
                task_id,
                {
                    "kind": "report_section",
                    "agent": "Market Analyst",
                    "section": "market_report",
                    "content": "Market report text",
                    "ts": "2026-05-12T00:00:01",
                },
            )
            view = main._tradingagents_task_status_view(main._TRADINGAGENTS_TASKS[task_id])
        finally:
            main._TRADINGAGENTS_TASKS.pop(task_id, None)

        self.assertEqual(view["agent_statuses"]["Market Analyst"]["status"], "in_progress")
        self.assertEqual(view["latest_report_section"]["section"], "market_report")
        self.assertEqual(len(view["agent_events"]), 2)

    def test_tradingagents_analyze_applies_local_owner_env(self) -> None:
        calls: list[str] = []

        def fake_apply(owner_id, root=None):
            calls.append(str(owner_id))

        def fake_run(task_id):
            with main._TRADINGAGENTS_TASKS_LOCK:
                task = main._TRADINGAGENTS_TASKS[task_id]
                task["status"] = "done"
                task["result"] = {"available": True}

        body = main.TradingAgentsAnalyzeBody(
            symbol="QQQ.US",
            market="us",
            question="full report",
            async_run=False,
        )
        with (
            patch("config.user_env_store.apply_light_session_env_for_user", fake_apply),
            patch.object(main, "require_entitlement") as require_entitlement,
            patch.object(main, "_run_tradingagents_task", fake_run),
        ):
            require_entitlement.return_value = types.SimpleNamespace(owner_id="shenweiyuan")
            resp = main.tradingagents_analyze(body, x_local_owner="shenweiyuan")

        self.assertTrue(resp["ok"])
        self.assertEqual(calls, ["shenweiyuan"])
        self.assertEqual(resp["task"]["input"]["owner_id"], "shenweiyuan")
        require_entitlement.assert_called_once()

    def test_direct_default_fastapi_header_is_ignored(self) -> None:
        self.assertIsNone(main._optional_request_owner_id())

    def test_tradingagents_worker_passes_owner_to_client(self) -> None:
        calls: list[str] = []
        owners: list[str] = []

        def fake_apply(owner_id, root=None):
            calls.append(str(owner_id))

        class FakeClient:
            def __init__(self, owner_id=None):
                owners.append(str(owner_id or ""))

            def insights(self, *_args, **_kwargs):
                return [
                    {
                        "available": True,
                        "action": "hold",
                        "confidence": 0.5,
                        "decision_text": "ok",
                        "research_report_markdown": "# report",
                        "data_diagnostics": {"owner_id": "alice"},
                    }
                ]

        task_id = "ta_test_owner_client"
        main._TRADINGAGENTS_TASKS[task_id] = {
            "task_id": task_id,
            "status": "pending",
            "input": {"symbol": "QQQ.US", "market": "us", "question": "", "owner_id": "alice"},
        }
        try:
            with (
                patch("config.user_env_store.apply_light_session_env_for_user", fake_apply),
                patch.object(main, "TradingAgentsClient", FakeClient),
            ):
                main._run_tradingagents_task(task_id)
            result = main._TRADINGAGENTS_TASKS[task_id]["result"]
        finally:
            main._TRADINGAGENTS_TASKS.pop(task_id, None)

        self.assertEqual(calls, ["alice"])
        self.assertEqual(owners, ["alice"])
        self.assertEqual(result["data_diagnostics"]["owner_id"], "alice")

    def test_tradingagents_internal_broker_calls_include_owner_header(self) -> None:
        captured = {}

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                if "history-bars" in captured["url"]:
                    return json.dumps({"items": [{"date": "2026-05-28", "close": 100}]}).encode("utf-8")
                return json.dumps({"available": True, "last": 100, "prev_close": 99}).encode("utf-8")

        def fake_urlopen(req, timeout=0):
            captured["url"] = req.full_url
            captured["owner"] = req.headers.get("X-mt-local-owner") or req.headers.get("X-MT-Local-Owner")
            return FakeResponse()

        client = TradingAgentsClient(owner_id="alice")
        with patch("api.research_data_provider.urllib.request.urlopen", fake_urlopen):
            rows = client._longbridge_history_items("QQQ", "us", days=30)
            quote = client._longbridge_quote("QQQ", "us")

        self.assertEqual(captured["owner"], "alice")
        self.assertEqual(rows[0]["date"], "2026-05-28")
        self.assertTrue(quote["available"])

    def test_internal_history_header_resolves_owner(self) -> None:
        owners: list[str | None] = []

        def fake_fetch(symbol, days, kline, _skip_gateway=False, owner_id=None, **kwargs):
            owners.append(owner_id)
            return []

        with (
            patch.object(main, "_gateway_get_json", return_value=None),
            patch.object(main, "_fetch_bars_calendar_days", fake_fetch),
            patch.object(main, "require_local_identity") as require_local_identity,
        ):
            require_local_identity.return_value = types.SimpleNamespace(owner_id="alice")
            resp = main.internal_longport_history_bars(symbol="QQQ.US", x_local_owner="alice")

        self.assertEqual(resp["symbol"], "QQQ.US")
        self.assertEqual(owners, ["alice"])
        require_local_identity.assert_called_once()

    def test_internal_history_fresh_bypasses_server_cache(self) -> None:
        calls: list[dict] = []

        def fake_fetch(symbol, days, kline, _skip_gateway=False, owner_id=None, **kwargs):
            calls.append(
                {
                    "symbol": symbol,
                    "days": days,
                    "kline": kline,
                    "owner_id": owner_id,
                    **kwargs,
                }
            )
            return [
                main.Bar(
                    date=main.coerce_bar_datetime("2026-05-29T22:07:00"),
                    open=1.0,
                    high=1.0,
                    low=1.0,
                    close=1.0,
                    volume=1.0,
                )
            ]

        with (
            patch.object(main, "_gateway_get_json", return_value={"items": [{"date": "2026-05-28", "close": 100}]}),
            patch.object(main, "_fetch_bars_calendar_days", fake_fetch),
            patch.object(main, "require_local_identity") as require_local_identity,
        ):
            require_local_identity.return_value = types.SimpleNamespace(owner_id="alice")
            resp = main.internal_longport_history_bars(symbol="QQQ.US", days=2, kline="1m", fresh=True, x_local_owner="alice")

        self.assertEqual(resp["source"], "broker_sdk_fresh")
        self.assertEqual(resp["days"], 2)
        self.assertEqual(resp["item_date_timezone"], "UTC")
        self.assertEqual(resp["item_date_semantics"], "normalized_utc_wall_clock")
        self.assertEqual(resp["items"][0]["date"], "2026-05-29T22:07:00")
        self.assertEqual(calls[0]["owner_id"], "alice")
        self.assertEqual(calls[0]["use_server_kline_cache"], False)
        self.assertEqual(calls[0]["bypass_mem_cache"], True)


if __name__ == "__main__":
    unittest.main()
