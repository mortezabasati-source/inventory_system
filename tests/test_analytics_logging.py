"""Operational traces must be useful, bounded, and free of conversation/data text."""
import io
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from modules import analytics_logging
from modules.analytics_agent import answer_question
from modules.analytics_tools import AnalysisError, AnalysisTools
from test_analytics import response, snapshot


class AssistantLogTests(unittest.TestCase):
    def setUp(self):
        analytics_logging.close_log_file()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "logs" / "assistant.jsonl"
        self.env = patch.dict(os.environ, {"ANALYTICS_LOG_PATH": str(self.path)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(analytics_logging.close_log_file)
        self.stderr = io.StringIO()
        self.redirect = redirect_stderr(self.stderr)
        self.redirect.__enter__()
        self.addCleanup(self.redirect.__exit__, None, None, None)
        self.request_id = "a" * 32

    def records(self):
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    def ask(self, client, data=None):
        return answer_question("sensitive-question-xyz", [{"question": "sensitive-history-xyz", "answer": "old-answer"}],
                               AnalysisTools(data or snapshot()), "sensitive-api-key-xyz", "model", client=client,
                               request_id=self.request_id)

    def test_complete_trace_and_no_text_or_credentials(self):
        data = snapshot()
        data["frames"]["Insatsvara"].loc[0, "Insatsvara"] = "sensitive-cell-xyz"
        client = Mock()
        client.models.generate_content.side_effect = [response(calls=[("materials", {"item_id": "501"})]), response("sensitive-answer-xyz")]
        result = self.ask(client, data)
        records = self.records()
        self.assertEqual(result["request_id"], self.request_id)
        self.assertEqual([row["event"] for row in records], [
            "request_started", "model_request_started", "model_request_finished", "tool_started", "tool_finished",
            "model_payload_prepared",
            "model_request_started", "model_request_finished", "analysis_completed", "request_finished"])
        self.assertEqual({row["request_id"] for row in records}, {self.request_id})
        tool = next(row for row in records if row["event"] == "tool_finished")
        self.assertEqual(tool["tool"], "materials")
        self.assertEqual(tool["argument_names"], ["item_id"])
        self.assertEqual(tool["row_count"], 1)
        self.assertIn("duration_ms", tool)
        self.assertEqual(tool["sources"], ["Insatsvara"])
        self.assertNotIn("sensitive-", self.path.read_text() + self.stderr.getvalue())
        self.assertNotIn('"501"', self.path.read_text())

    def test_tool_failure_and_recovery_are_visible_without_raw_arguments(self):
        client = Mock()
        client.models.generate_content.side_effect = [
            response(calls=[("production", {"sensitive-parameter-xyz": "sensitive-value-xyz"})]),
            response("No tool"), response(calls=[("production", {})]), response("3 st")]
        self.ask(client)
        records = self.records()
        failed = next(row for row in records if row["event"] == "tool_failed")
        self.assertEqual(failed["error_code"], "invalid_arguments")
        self.assertEqual(failed["unknown_argument_count"], 1)
        self.assertEqual(failed["argument_names"], [])
        self.assertIn("recovery_requested", [row["event"] for row in records])
        self.assertNotIn("sensitive-", self.path.read_text() + self.stderr.getvalue())

    def test_model_failure_has_status_without_upstream_exception_text(self):
        client = Mock()
        error = RuntimeError("sensitive-upstream-xyz")
        error.code = 429
        client.models.generate_content.side_effect = error
        with self.assertRaises(AnalysisError):
            self.ask(client)
        records = self.records()
        failed = next(row for row in records if row["event"] == "model_request_failed")
        self.assertEqual(failed["status_code"], 429)
        self.assertEqual(records[-1]["event"], "request_failed")
        self.assertNotIn("sensitive-", self.path.read_text() + self.stderr.getvalue())

    def test_cache_hits_and_stalled_finalization_are_recorded(self):
        client = Mock()
        client.models.generate_content.return_value = response(calls=[("production", {})])
        self.ask(client)
        records = self.records()
        tools = [row for row in records if row["event"] == "tool_finished"]
        self.assertEqual([row["cache_hit"] for row in tools], [False, True, True])
        final_request = [row for row in records if row["event"] == "model_request_started"][-1]
        self.assertTrue(final_request["finalizing"])
        self.assertEqual(final_request["reason"], "stalled")
        self.assertEqual(records[-2]["reason"], "budget_fallback")

    def test_clarification_records_reason_without_question(self):
        client = Mock()
        client.models.generate_content.return_value = response(calls=[("request_clarification", {"question": "sensitive-clarification-xyz"})])
        self.ask(client)
        self.assertEqual(self.records()[-2]["reason"], "clarification")
        self.assertNotIn("sensitive-", self.path.read_text() + self.stderr.getvalue())

    def test_retry_and_partial_completion_are_logged_without_exception_text(self):
        client = Mock()
        error = RuntimeError("sensitive-upstream-xyz")
        error.code = 504
        client.models.generate_content.side_effect = [response(calls=[("production", {})]), error, error]
        with patch("modules.analytics_agent.sleep"):
            result = self.ask(client)
        records = self.records()
        self.assertTrue(result["partial"])
        retries = [row for row in records if row["event"] == "model_retry_scheduled"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]["status_code"], 504)
        self.assertEqual(retries[0]["error_code"], "upstream_timeout")
        self.assertEqual(records[-2]["reason"], "model_unavailable")
        self.assertTrue(records[-1]["partial"])
        self.assertNotIn("sensitive-", self.path.read_text() + self.stderr.getvalue())

    def test_rotation_keeps_bounded_backups(self):
        with patch.object(analytics_logging, "MAX_BYTES", 1024), patch.object(analytics_logging, "BACKUP_COUNT", 2):
            for index in range(40):
                analytics_logging.log_event("request_started", self.request_id, history_turns=index)
        files = list(self.path.parent.glob("assistant.jsonl*"))
        self.assertEqual(len(files), 3)
        for file in files:
            self.assertLessEqual(file.stat().st_size, 1024)
            for line in file.read_text().splitlines():
                json.loads(line)
        self.assertEqual(self.records()[-1]["history_turns"], 39)

    def test_file_creation_failure_keeps_analysis_working_and_logs_to_stderr(self):
        blocked = Path(self.temp.name) / "blocked"
        blocked.write_text("a file, not a directory")
        with patch.dict(os.environ, {"ANALYTICS_LOG_PATH": str(blocked / "assistant.jsonl")}):
            client = Mock()
            client.models.generate_content.side_effect = [response(calls=[("production", {})]), response("3 st")]
            self.assertEqual(self.ask(client)["evidence"][0]["rows"][0]["Quantity_Produced"], 3)
        events = [json.loads(line)["event"] for line in self.stderr.getvalue().splitlines()]
        self.assertEqual(events.count("log_write_failed"), 1)
        self.assertIn("request_finished", events)

    def test_parallel_requests_do_not_duplicate_or_interleave_json_lines(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda index: analytics_logging.log_event("request_started", f"{index:032x}"), range(40)))
        records = self.records()
        self.assertEqual(len(records), 40)
        self.assertEqual(len({row["request_id"] for row in records}), 40)

    def test_arbitrary_payloads_are_discarded(self):
        analytics_logging.log_event("tool_finished", self.request_id, tool="production", prompt="sensitive-prompt-xyz",
                                    response="sensitive-response-xyz", error="sensitive-error-xyz", rows=[{"secret": "xyz"}],
                                    sources=["Production_Log", "sensitive-source-xyz"], argument_names=["product_id", "sensitive-key-xyz"])
        record = self.records()[0]
        self.assertEqual(record["sources"], ["Production_Log"])
        self.assertEqual(record["argument_names"], ["product_id"])
        self.assertNotIn("sensitive-", self.path.read_text() + self.stderr.getvalue())
