"""One build must never stop a pass: the other builds are still handled, and the failure is recorded."""
import contextlib
import os
import sqlite3
import unittest
from unittest import mock

import pipeline_doctor
from pipeline_doctor import agent, fixer, journal, slack
from test_notify_retry import DIAGNOSIS, RetryCase

try:
    from pipeline_doctor import graph
except ImportError:  # langgraph not installed: stdlib CI
    graph = None

META = {"model": "m", "model_parameters": {}, "usage": {"input": 1, "output": 1}}


class UnreadableLogTest(RetryCase):
    def setUp(self):
        super().setUp()
        self.runs = [dict(self.runs[0], id=run_id) for run_id in (103, 102, 101)]

    def by_run(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return dict(conn.execute("SELECT run_id, status FROM diagnostics"))

    def test_latest_unreadable_log_does_not_block_older_runs(self):
        self.job_log.side_effect = [OSError("410 Gone"), "boom", "boom"]
        self.assertEqual(self.github_pass(), 2)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.by_run(), {103: "log_error", 102: "diagnosed", 101: "diagnosed"})

    def test_unreadable_log_ends_in_a_visible_final_state(self):
        self.runs = self.runs[:1]
        self.job_log.side_effect = OSError("410 Gone")
        for _ in range(journal.MAX_NOTIFY_ATTEMPTS + 3):
            self.assertEqual(self.github_pass(), 0)
        self.assertEqual(self.job_log.call_count, journal.MAX_NOTIFY_ATTEMPTS)
        self.assertEqual(self.by_run(), {103: "log_failed"})

    def test_log_readable_again_is_diagnosed(self):
        self.runs = self.runs[:1]
        self.job_log.side_effect = [OSError("timeout"), "boom"]
        self.github_pass()
        self.assertEqual(self.github_pass(), 1)
        self.assertEqual(self.by_run(), {103: "diagnosed"})
        self.send.assert_called_once()

    def test_dry_run_records_nothing(self):
        self.job_log.side_effect = OSError("410 Gone")
        self.assertEqual(self.github_pass(dry_run=True), 0)
        self.assertEqual(self.by_run(), {})

    def test_jenkins_unreadable_console_ends_in_a_visible_final_state(self):
        self.job_log.side_effect = OSError("gone")
        for _ in range(journal.MAX_NOTIFY_ATTEMPTS + 3):
            self.jenkins_pass()
        self.assertEqual(self.job_log.call_count, journal.MAX_NOTIFY_ATTEMPTS)
        self.assertEqual(self.statuses("jenkins_diagnostics"), ["log_failed"])


class ModelAnswerTest(RetryCase):
    """Whatever JSON the model returns, the alert is sent once and the pass goes on."""

    ANSWERS = (
        {"confidence": float("inf")}, {"confidence": float("nan")}, {"confidence": 10 ** 400},
        {"confidence": {"value": 1}}, {"confidence": [0.9]}, {"confidence": "high"},
        {"cause": {"text": "x"}}, {"cause": ["x"]}, {"cause": 10 ** 30}, {"cause": "\ud800"},
        {"fix": {"cmd": "x"}}, {"fix": "\udfff"}, {"category": ["tests"]},
        {"evidence": 3}, {"evidence": {"line": "x"}}, {"evidence": "boom"},
        {"evidence": [None, 3, {"a": "\ud800"}, "\ud800"]},
    )

    def one_pass_per_answer(self, one_pass, table):
        whole = [["x"], "x", 3, None, []]
        for answer in [{**DIAGNOSIS, **change} for change in self.ANSWERS] + whole:
            with self.subTest(answer=repr(answer)[:80]):
                self.db = f"{self._tmp.name}/{table}-{id(answer)}.db"
                self.send.reset_mock()
                with mock.patch.object(agent, "ask_ollama", return_value=answer):
                    self.assertEqual(one_pass(), 1)
                    self.assertEqual(one_pass(), 0)
                self.send.assert_called_once()
                expected = "diagnosed" if isinstance(answer, dict) else "llm_error"
                self.assertEqual(self.statuses(table), [expected])

    def test_github_pass_survives_any_answer(self):
        self.one_pass_per_answer(self.github_pass, "diagnostics")

    def test_jenkins_pass_survives_any_answer(self):
        self.one_pass_per_answer(self.jenkins_pass, "jenkins_diagnostics")

    def test_confidence_that_is_not_a_probability_never_allows_a_fix(self):
        for value in (float("inf"), float("nan"), 10 ** 400, 90, True):
            with self.subTest(value=repr(value)[:20]), \
                    mock.patch.object(agent, "ask_ollama", return_value={**DIAGNOSIS, "confidence": value}):
                diagnosis, _, source = agent._diagnose("boom", "boom", "s", {})
                self.assertEqual(fixer.eligibility(diagnosis, "boom", source=source), "low_confidence")

    def test_slack_text_for_an_infinite_confidence(self):
        for value in (float("inf"), float("nan"), 10 ** 400, None):
            payload = slack.build_diagnosis_payload("r", "CI", "b", 1, "https://x.example", 0,
                                                    {"cause": "c", "confidence": value}, "log")
            self.assertIn("confiance inconnue", payload["blocks"][2]["text"]["text"])

    def test_fix_answer_with_an_infinite_confidence(self):
        edits = [{"path": "a", "search": "b", "replace": "c"}]
        for value in (float("inf"), float("nan"), 10 ** 400, True):
            self.assertEqual(fixer.parse_edits({"edits": edits, "confidence": value})[2], 0.0)


class UnexpectedErrorTest(RetryCase):
    def test_error_while_handling_one_run_does_not_block_the_next(self):
        self.runs = [dict(self.runs[0], id=run_id) for run_id in (102, 101)]
        real, calls = agent.sanitize, []

        def sanitize(raw, limit):
            calls.append(raw)
            if len(calls) == 1:
                raise RuntimeError("unexpected")
            return real(raw, limit)

        with mock.patch.object(agent, "sanitize", side_effect=sanitize):
            self.assertEqual(self.github_pass(), 1)
        self.assertEqual(sorted(self.statuses()), ["diagnosed", "log_error"])

    def test_error_while_handling_one_build_does_not_stop_the_jenkins_pass(self):
        with mock.patch.object(agent, "sanitize", side_effect=RuntimeError("unexpected")):
            self.assertEqual(self.jenkins_pass(), 0)
        self.assertEqual(self.statuses("jenkins_diagnostics"), ["log_error"])


@unittest.skipIf(graph is None, "langgraph not installed")
class GraphEngineTest(RetryCase):
    def test_graph_survives_any_answer(self):
        whole = [["x"], "x", 3, None]
        for answer in [{**DIAGNOSIS, **change} for change in ModelAnswerTest.ANSWERS] + whole:
            with self.subTest(answer=repr(answer)[:80]), \
                    mock.patch.dict(os.environ, {"PD_ENGINE": "graph", "LANGFUSE_DISABLED": "1"}), \
                    mock.patch.object(graph, "chat", return_value=(answer, META)):
                self.db = f"{self._tmp.name}/graph-{id(answer)}.db"
                self.send.reset_mock()
                self.assertEqual(self.github_pass(), 1)
                self.send.assert_called_once()

    def test_missing_dependency_is_not_counted_against_the_run(self):
        with mock.patch.dict(os.environ, {"PD_ENGINE": "graph"}), \
                mock.patch.dict("sys.modules", {"pipeline_doctor.graph": None}), \
                mock.patch.object(pipeline_doctor, "graph", create=True):
            del pipeline_doctor.graph
            with self.assertRaises(ImportError):
                self.github_pass()
        self.assertEqual(self.statuses(), [])


if __name__ == "__main__":
    unittest.main()
