from __future__ import annotations

import json
import os
import sys
import unittest
from contextlib import nullcontext
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from api import main  # noqa: E402
from api.factor_lab import prepare_factor_feasibility_report  # noqa: E402
from api.schemas_auto_trader import FactorLabRunBody  # noqa: E402

from test_factor_lab import _bars_by_symbol, _request  # noqa: E402


class _FakeResponse:
    def __init__(self, payload: dict):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self) -> bytes:
        return json.dumps(self.payload).encode("utf-8")


class TestFactorLabLlm(unittest.TestCase):
    def test_llm_factor_generation_is_normalized_and_metered(self):
        response = _FakeResponse(
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "factors": [
                                        {
                                            "id": "medium momentum",
                                            "family": "momentum",
                                            "params": {"window": 40},
                                            "direction": 1,
                                            "hypothesis": "Medium-term relative strength persists.",
                                        },
                                        {
                                            "id": "unsafe",
                                            "family": "python_eval",
                                            "params": {},
                                            "direction": 1,
                                        },
                                    ]
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 80, "total_tokens": 200},
            }
        )
        config = {
            "provider": "openai",
            "model": "test-model",
            "api_key": "test-key",
            "base_url": "https://example.invalid/v1",
            "timeout": 5.0,
        }
        with patch.object(main, "_factor_lab_llm_config", return_value=config), patch.object(
            main.urllib.request, "urlopen", return_value=response
        ):
            proposals, meta = main._generate_factor_lab_llm_proposals(
                count=2,
                market="us",
                context="test context",
                owner_id="owner",
            )

        self.assertEqual(1, len(proposals))
        self.assertEqual("llm_medium_momentum", proposals[0]["id"])
        self.assertEqual("llm", proposals[0]["source"])
        self.assertEqual("test-model", proposals[0]["model"])
        self.assertEqual("completed", meta["status"])
        self.assertEqual(200, meta["usage"]["total_tokens"])
        self.assertEqual(1, len(meta["rejected"]))

    def test_missing_llm_configuration_degrades_to_templates(self):
        with patch.object(
            main,
            "_factor_lab_llm_config",
            return_value={"provider": "openai", "model": "", "api_key": "", "base_url": "", "timeout": 5.0},
        ):
            proposals, meta = main._generate_factor_lab_llm_proposals(
                count=3,
                market="us",
                context="",
                owner_id=None,
            )

        self.assertEqual([], proposals)
        self.assertEqual("unavailable", meta["status"])
        self.assertEqual("llm_provider_or_api_key_not_configured", meta["reason"])

    def test_llm_generation_uses_preflight_bounds_and_rejects_out_of_range_response(self):
        response = _FakeResponse(
            {
                "choices": [{"message": {"content": json.dumps({"factors": [
                    {"id": "too long", "family": "momentum", "params": {"window": 120}, "direction": 1},
                    {"id": "usable", "family": "momentum", "params": {"window": 20}, "direction": 1},
                ]})}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            }
        )
        preflight = {
            "status": "degraded",
            "summary": {"requested_symbols": 6},
            "families": {
                "momentum": {
                    "status": "degraded",
                    "parameter_bounds": {"window": {"min": 2, "max": 40}},
                    "required_fields": ["close"],
                    "required_window": "window + 1",
                    "usable_symbol_count": 6,
                },
            },
            "fields": {"close": {"coverage": 1.0}},
            "unsupported_research_requirements": [{"category": "fundamental_financial_data", "reason": "no fundamentals"}],
        }
        sent = []
        config = {"provider": "openai", "model": "test-model", "api_key": "test-key", "base_url": "https://example.invalid/v1", "timeout": 5.0}

        def fake_urlopen(request, **_kwargs):
            sent.append(json.loads(request.data.decode("utf-8")))
            return response

        with patch.object(main, "_factor_lab_llm_config", return_value=config), patch.object(
            main.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            proposals, meta = main._generate_factor_lab_llm_proposals(
                count=2, market="us", context="请考虑基本面", owner_id="owner", feasibility_report=preflight
            )

        self.assertEqual(["llm_usable"], [row["id"] for row in proposals])
        self.assertTrue(any("data_preflight" in row for row in meta["rejected"]))
        self.assertEqual(["momentum"], meta["preflight"]["supported_families"])
        prompt = sent[0]["messages"][1]["content"]
        self.assertIn("window 2..40", prompt)
        self.assertIn("cannot satisfy", prompt)

    def test_llm_call_is_skipped_when_preflight_has_no_computable_family(self):
        report = {"status": "blocked", "families": {"momentum": {"status": "blocked"}}}
        with patch.object(main.urllib.request, "urlopen", side_effect=AssertionError("LLM must not be called")):
            proposals, meta = main._generate_factor_lab_llm_proposals(
                count=3, market="us", context="", owner_id="owner", feasibility_report=report
            )
        self.assertEqual([], proposals)
        self.assertEqual("blocked_by_data_preflight", meta["status"])

    def test_llm_call_is_skipped_when_research_requirement_has_no_proxy_confirmation(self):
        request = _request()
        request.update({"llm_context": "请结合财报净利润和新闻舆情", "llm_generate_count": 2})
        report = prepare_factor_feasibility_report(
            bars_by_symbol=_bars_by_symbol(), request=request
        )
        self.assertEqual("blocked", report["research_requirement_status"])
        with patch.object(main.urllib.request, "urlopen", side_effect=AssertionError("LLM must not be called")):
            proposals, meta = main._generate_factor_lab_llm_proposals(
                count=2, market="us", context=request["llm_context"], owner_id="owner", feasibility_report=report
            )
        self.assertEqual([], proposals)
        self.assertEqual("blocked_by_research_requirement", meta["status"])
        self.assertEqual("research_requirement_not_supported_by_current_data", meta["reason"])

    def test_quarterly_profit_margin_and_market_cap_skip_llm_in_strict_mode(self):
        request = _request()
        request.update({"llm_context": "公司季度利润率、市值", "llm_generate_count": 5})
        report = prepare_factor_feasibility_report(
            bars_by_symbol=_bars_by_symbol(), request=request
        )
        self.assertEqual("blocked", report["research_requirement_status"])
        with patch.object(main.urllib.request, "urlopen", side_effect=AssertionError("LLM must not be called")):
            proposals, meta = main._generate_factor_lab_llm_proposals(
                count=5, market="us", context=request["llm_context"], owner_id="owner", feasibility_report=report
            )
        self.assertEqual([], proposals)
        self.assertEqual("blocked_by_research_requirement", meta["status"])
        self.assertEqual(0, meta["generated"])

    def test_main_adapter_uses_owner_scoped_store_and_never_enables_execution(self):
        bars = _bars_by_symbol()
        payload = _request()
        body = FactorLabRunBody.model_validate(payload)

        class _FakeTrader:
            calls = 0

            def get_config(self):
                return {"universe": {"us": list(bars)}}

            def _fetch_bars(self, symbol, _days, _kline):
                self.calls += 1
                return bars[symbol]

        trader = _FakeTrader()
        with TemporaryDirectory() as temp_dir, patch.object(main, "ROOT", temp_dir), patch.object(
            main, "_auto_trader_service_for_owner", return_value=trader
        ), patch.object(main, "longport_history_priority", return_value=nullcontext()), patch.object(
            main, "emit_metric"
        ):
            result = main.auto_trader_factor_lab_run(body, owner_id="../Owner One")

            expected_root = os.path.join(temp_dir, "data", "owners", "ownerone", "factor_lab")
            self.assertTrue(os.path.isfile(os.path.join(expected_root, "latest.us.json")))
            self.assertFalse(result["approval"]["execution_allowed"])
            self.assertFalse(result["shadow_plan"]["execution_allowed"])
            self.assertEqual(len(bars), trader.calls)
            self.assertIn("feasibility", result)
            self.assertEqual(0, result["feasibility"]["llm_generation_plan"]["requested"])
            self.assertEqual(0, result["feasibility"]["llm_generation_plan"]["token_spend"])

    def test_preflight_is_owner_scoped_and_does_not_call_llm(self):
        bars = _bars_by_symbol()
        body = FactorLabRunBody.model_validate(_request())

        class _FakeTrader:
            def get_config(self):
                return {"universe": {"us": list(bars)}}

            def _fetch_bars(self, symbol, _days, _kline):
                return bars[symbol]

        with patch.object(main, "_auto_trader_service_for_owner", return_value=_FakeTrader()), patch.object(
            main, "longport_history_priority", return_value=nullcontext()
        ), patch.object(main, "emit_metric"), patch.object(
            main, "_generate_factor_lab_llm_proposals", side_effect=AssertionError("preflight must not call LLM")
        ):
            result = main.auto_trader_factor_lab_preflight(body, owner_id="alice")

        self.assertTrue(result["ok"])
        self.assertEqual(0, result["llm_generation"]["token_spend"])
        self.assertEqual(1, result["feasibility"]["candidate_summary"]["total"])
        self.assertEqual(result["llm_generation"], result["feasibility"]["llm_generation_plan"])

    def test_preflight_route_scopes_identity_and_forwards_body(self):
        from api.routers import auto_trader as routes

        calls = []
        with patch.object(routes, "get_local_context", return_value=SimpleNamespace(owner_id="local")), patch.object(
            routes.rt,
            "auto_trader_factor_lab_preflight",
            side_effect=lambda **kwargs: calls.append(kwargs) or {"ok": True},
        ):
            app = FastAPI()
            app.include_router(routes.router)
            with TestClient(app) as client:
                response = client.post("/auto-trader/research/factor-lab/preflight", json={"market": "us"})

        self.assertEqual(200, response.status_code)
        self.assertEqual("local", calls[0]["owner_id"])
        self.assertEqual("us", calls[0]["body"]["market"])


if __name__ == "__main__":
    unittest.main()
