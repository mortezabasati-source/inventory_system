"""Timeout recovery, preserved evidence, and compact SDK payload regressions."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

import httpx
import pandas as pd
from google import genai
from google.genai import types

from modules.analytics_agent import answer_question, compact_tool_result
from modules.analytics_tools import AnalysisError, AnalysisTools
from test_analytics import response, snapshot


def upstream_error(code):
    exc = RuntimeError("sensitive-upstream-details-xyz")
    exc.code = code
    return exc


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.sleep = patch("modules.analytics_agent.sleep").start()
        self.addCleanup(patch.stopall)
        self.tools = AnalysisTools(snapshot())
        self.client = Mock()

    def ask(self):
        return answer_question("Visa produktion", [], self.tools, "fake-key", "fake-model", client=self.client)

    def test_temporary_server_errors_retry_model_without_rerunning_tools(self):
        for code in (500, 502, 503, 504):
            with self.subTest(code=code):
                self.client.models.generate_content.side_effect = [
                    response(calls=[("production", {})]), upstream_error(code), response("3 st.")]
                self.sleep.reset_mock()
                with patch.object(self.tools, "execute", wraps=self.tools.execute) as execute:
                    result = self.ask()
                self.assertFalse(result["partial"])
                self.assertEqual(result["evidence"][0]["rows"][0]["Quantity_Produced"], 3)
                execute.assert_called_once_with("production", {})
                self.sleep.assert_called_once_with(1)

    def test_repeated_timeout_preserves_evidence_as_partial_answer(self):
        self.client.models.generate_content.side_effect = [
            response(calls=[("production", {})]), upstream_error(504), upstream_error(504)]
        result = self.ask()
        self.assertTrue(result["partial"])
        self.assertIn("inte ett fullständigt AI-svar", result["answer"])
        self.assertEqual(result["evidence"][0]["rows"][0]["Quantity_Produced"], 3)
        self.assertNotIn("sensitive", result["answer"])
        self.assertEqual(self.client.models.generate_content.call_count, 3)
        self.sleep.assert_called_once()

    def test_no_evidence_and_exhausted_retry_still_reports_error(self):
        self.client.models.generate_content.side_effect = [upstream_error(504), upstream_error(504)]
        with self.assertRaises(AnalysisError) as caught:
            self.ask()
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertEqual(self.client.models.generate_content.call_count, 2)

    def test_retry_is_shared_across_rounds_not_reset_per_call(self):
        self.client.models.generate_content.side_effect = [
            upstream_error(503), response(calls=[("production", {})]), upstream_error(504)]
        result = self.ask()
        self.assertTrue(result["partial"])
        self.assertEqual(self.client.models.generate_content.call_count, 3)
        self.sleep.assert_called_once()

    def test_auth_model_and_quota_errors_are_never_retried(self):
        for code in (400, 401, 403, 404, 429):
            with self.subTest(code=code):
                self.client.reset_mock()
                self.client.models.generate_content.side_effect = upstream_error(code)
                self.sleep.reset_mock()
                with self.assertRaises(AnalysisError):
                    self.ask()
                self.assertEqual(self.client.models.generate_content.call_count, 1)
                self.sleep.assert_not_called()

    def test_transport_timeout_is_retried(self):
        self.client.models.generate_content.side_effect = [
            httpx.ReadTimeout("sensitive-transport-xyz"), response(calls=[("production", {})]), response("3 st.")]
        self.assertFalse(self.ask()["partial"])
        self.sleep.assert_called_once()

    def test_retry_consumes_request_budget_and_leaves_final_summary(self):
        self.client.models.generate_content.side_effect = [
            upstream_error(504), response(calls=[("production", {"limit": 1})]),
            response(calls=[("production", {"limit": 2})]), response("3 st.")]
        with patch("modules.analytics_agent.MAX_AI_REQUESTS", 4):
            self.assertFalse(self.ask()["partial"])
        self.assertEqual(self.client.models.generate_content.call_count, 4)
        self.assertEqual(self.client.models.generate_content.call_args.kwargs["config"].tool_config.function_calling_config.mode, "NONE")

    def test_invalid_response_keeps_successful_evidence(self):
        self.client.models.generate_content.side_effect = [response(calls=[("production", {})]), response()]
        result = self.ask()
        self.assertTrue(result["partial"])
        self.assertEqual(len(result["evidence"]), 1)
        self.sleep.assert_not_called()

    def test_permanent_model_error_keeps_evidence_without_retry(self):
        self.client.models.generate_content.side_effect = [response(calls=[("production", {})]), upstream_error(403)]
        result = self.ask()
        self.assertTrue(result["partial"])
        self.assertEqual(len(result["evidence"]), 1)
        self.sleep.assert_not_called()

    def test_real_sdk_retries_same_payload_then_sends_compact_result(self):
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return httpx.Response(504, json={"error": {"code": 504, "message": "sensitive-error-xyz", "status": "DEADLINE_EXCEEDED"}})
            part = {"functionCall": {"name": "production", "args": {}}} if len(requests) == 2 else {"text": "3 st."}
            return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}]})

        with genai.Client(api_key="fake-key", http_options=types.HttpOptions(
                retry_options=types.HttpRetryOptions(attempts=1), client_args={"transport": httpx.MockTransport(handle)})) as client:
            data = snapshot()
            data["frames"]["Production_Log"].loc[1] = ["2026-10-02", "P2", 4]
            result = answer_question("Visa produktion", [], AnalysisTools(data), "fake-key", "fake-model", client=client)
        self.assertFalse(result["partial"])
        self.assertEqual(len(requests), 3)
        self.assertEqual(requests[0], requests[1])
        function = next(part["functionResponse"] for content in requests[2]["contents"]
                        for part in content["parts"] if "functionResponse" in part)
        compact = function["response"]
        self.assertEqual(dict(zip(compact["columns"], compact["rows"][0])), result["evidence"][0]["rows"][0])


class PayloadTests(unittest.TestCase):
    def test_compact_rows_are_lossless_and_do_not_change_evidence(self):
        data = snapshot()
        data["frames"]["Production_Log"].loc[1] = ["2026-10-02", "P2", 4]
        original = AnalysisTools(data).execute("production", {})
        saved = copy.deepcopy(original)
        compact = compact_tool_result(original)
        reconstructed = [dict(zip(compact["columns"], row)) for row in compact["rows"]]
        self.assertEqual(reconstructed, original["rows"])
        self.assertEqual(compact["totals"], original["totals"])
        self.assertEqual(compact["warnings"], original["warnings"])
        self.assertEqual(original, saved)

    def test_small_payloads_are_not_expanded(self):
        original = AnalysisTools(snapshot()).execute("production", {})
        self.assertLessEqual(len(json.dumps(compact_tool_result(original))), len(json.dumps(original)))

    def test_catalog_payload_is_materially_smaller(self):
        data = snapshot()
        data["frames"]["Products"] = pd.DataFrame([
            {"Produkt_id": f"P{i:03}", "Produkt_namn": f"Product {i}", "Utpris": 30} for i in range(73)])
        original = AnalysisTools(data).execute("products", {})
        compact = compact_tool_result(original)
        self.assertLess(len(json.dumps(compact)), .7 * len(json.dumps(original)))

    def test_production_includes_names_and_totals_over_all_pages(self):
        data = snapshot()
        data["frames"]["Products"].loc[1] = ["P2", "Second bread", 40]
        data["frames"]["Production_Log"].loc[1] = ["2026-10-02", "P2", 10]
        result = AnalysisTools(data).execute("production", {"limit": 1})
        self.assertEqual(result["rows"][0]["Produkt_namn"], "Bread")
        self.assertEqual(result["totals"][0]["Value"], 13)
        self.assertEqual(result["totals"][0]["Unit"], "st")
        self.assertTrue(result["truncated"])
        self.assertIn("Products", result["sources"])

    def test_missing_or_ambiguous_names_do_not_block_production(self):
        data = snapshot()
        data["frames"]["Products"].loc[1] = ["P1", "Ambiguous bread", 40]
        result = AnalysisTools(data).execute("production", {})
        self.assertIsNone(result["rows"][0]["Produkt_namn"])
        self.assertEqual(result["rows"][0]["Quantity_Produced"], 3)
        del data["frames"]["Products"]
        result = AnalysisTools(data).execute("production", {})
        self.assertEqual(result["totals"][0]["Value"], 3)
