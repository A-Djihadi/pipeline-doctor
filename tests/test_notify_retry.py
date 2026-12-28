"""A failed Slack notification is retried on later passes, a bounded number of times."""
import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from pipeline_doctor import agent, fixflow, journal, journal_view
from pipeline_doctor.fixflow import FixSettings

HOOK = "https://hooks.example/x"
DIAGNOSIS = {"category": "tests", "cause": "c", "evidence": ["boom"], "fix": "f", "confidence": 0.9}
FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "journal-c8f42e9.sql")
JENKINS = "https://jenkins.lan"


class RetryCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "diag.db")
        self.runs = [{"id": 101, "name": "CI", "head_branch": "main", "conclusion": "failure"}]
        self.send = mock.Mock()
        self.now = 1_800_000_000.0
        clock = mock.patch("time.time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.job_log = mock.Mock(return_value="boom")
        for name, value in (
            ("list_runs", lambda *a, **k: self.runs),
            ("list_jobs", lambda *a, **k: [{"id": 7, "conclusion": "failure"}]),
            ("job_log", self.job_log),
            ("list_failed_builds", lambda *a, **k: [7]),
            ("console_log", self.job_log),
            ("ask_ollama", lambda *a, **k: DIAGNOSIS),
            ("send", self.send),
        ):
            patcher = mock.patch.object(agent, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def github_pass(self, minutes=180, **kwargs):
        """One pass, `minutes` after the previous one. By default any retry is due."""
        self.now += minutes * 60
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            return agent.poll_once("o/r", "t", "ci.yml", self.db, HOOK, **kwargs)

    def jenkins_pass(self, minutes=180):
        self.now += minutes * 60
        with contextlib.redirect_stderr(io.StringIO()):
            return agent.poll_jenkins_once(JENKINS, ["app"], "u", "t", self.db, HOOK)

    def statuses(self, table="diagnostics"):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return [row[0] for row in conn.execute(f"SELECT status FROM {table} ORDER BY 1")]


class NotifyRetryTest(RetryCase):
    def _recovers(self, one_pass, table):
        self.send.side_effect = OSError("down")
        self.assertEqual(one_pass(), 1)
        self.assertEqual(self.statuses(table), ["notify_error"])
        self.send.side_effect = None
        self.assertEqual(one_pass(), 1)
        self.assertEqual(self.statuses(table), ["diagnosed"])
        self.assertEqual(one_pass(), 0)
        self.assertEqual(self.send.call_count, 2)  # one failure, one delivery, never a second alert

    def test_github_alert_is_sent_once_slack_is_back(self):
        self._recovers(self.github_pass, "diagnostics")

    def test_jenkins_alert_is_sent_once_slack_is_back(self):
        self._recovers(self.jenkins_pass, "jenkins_diagnostics")

    def _gives_up(self, one_pass, table):
        self.send.side_effect = OSError("down")
        for _ in range(journal.MAX_NOTIFY_ATTEMPTS + 3):
            one_pass()
        self.assertEqual(self.send.call_count, journal.MAX_NOTIFY_ATTEMPTS)
        self.assertEqual(self.statuses(table), ["notify_failed"])

    def test_github_attempts_are_bounded(self):
        self._gives_up(self.github_pass, "diagnostics")
        conn = journal_view.open_readonly(self.db)
        self.addCleanup(conn.close)
        self.assertIn("notify_failed", journal_view.format_table(journal_view.list_diagnostics(conn)))

    def test_jenkins_attempts_are_bounded(self):
        self._gives_up(self.jenkins_pass, "jenkins_diagnostics")

    def _unreadable_log(self, one_pass, table):
        self.send.side_effect = OSError("down")
        one_pass()
        self.job_log.side_effect = OSError("log expired")
        for _ in range(journal.MAX_NOTIFY_ATTEMPTS + 3):
            one_pass()
        self.assertEqual(self.statuses(table), ["notify_failed"])
        self.assertEqual(self.job_log.call_count, journal.MAX_NOTIFY_ATTEMPTS)

    def test_github_unreadable_log_counts_as_an_attempt(self):
        self._unreadable_log(self.github_pass, "diagnostics")

    def test_jenkins_unreadable_log_counts_as_an_attempt(self):
        self._unreadable_log(self.jenkins_pass, "jenkins_diagnostics")

    def test_unreadable_log_of_a_retry_does_not_block_newer_runs(self):
        self.send.side_effect = OSError("down")
        self.github_pass()
        self.send.side_effect = None
        self.runs = self.runs + [dict(self.runs[0], id=102)]
        self.job_log.side_effect = [OSError("log expired"), "boom"]
        self.assertEqual(self.github_pass(), 1)
        self.assertEqual(self.statuses(), ["diagnosed", "notify_error"])

    def test_dry_run_does_not_consume_attempts(self):
        self.send.side_effect = OSError("down")
        self.github_pass()
        for _ in range(journal.MAX_NOTIFY_ATTEMPTS + 1):
            self.github_pass(dry_run=True)
        self.assertEqual(self.statuses(), ["notify_error"])

    def test_fix_is_not_proposed_again_on_retry(self):
        settings = FixSettings(mode="propose", read_token="t", fork=None, write_token=None)
        self.send.side_effect = OSError("down")
        with mock.patch.object(agent, "run_fix", wraps=fixflow.run_fix) as run_fix:
            self.github_pass(fix=settings)
            self.send.side_effect = None
            self.github_pass(fix=settings)
        self.assertEqual(run_fix.call_count, 1)
        self.assertEqual(self.statuses(), ["diagnosed"])


class SpacingTest(RetryCase):
    """The agent runs every 5 minutes; the five attempts are spread over about two hours."""

    def _attempt_times(self, one_pass, counter):
        times = []
        for minute in range(0, 300, 5):
            before = counter.call_count
            one_pass(minutes=5)
            if counter.call_count > before:
                times.append(minute)
        return times

    def test_github_attempts_cover_two_hours(self):
        self.send.side_effect = OSError("down")
        self.assertEqual(self._attempt_times(self.github_pass, self.send), [0, 5, 20, 55, 120])
        self.assertEqual(self.statuses(), ["notify_failed"])

    def test_jenkins_attempts_cover_two_hours(self):
        self.send.side_effect = OSError("down")
        self.assertEqual(self._attempt_times(self.jenkins_pass, self.send), [0, 5, 20, 55, 120])
        self.assertEqual(self.statuses("jenkins_diagnostics"), ["notify_failed"])

    def test_unreadable_log_attempts_cover_two_hours(self):
        self.job_log.side_effect = OSError("gone")
        self.assertEqual(self._attempt_times(self.github_pass, self.job_log), [0, 5, 20, 55, 120])
        self.assertEqual(self.statuses(), ["log_failed"])

    def test_log_lost_during_an_outage_keeps_the_same_spacing(self):
        self.send.side_effect = OSError("down")
        self.github_pass()
        self.job_log.side_effect = OSError("gone")
        self.assertEqual(self._attempt_times(self.github_pass, self.job_log), [0, 15, 50, 115])
        self.assertEqual(self.statuses(), ["notify_failed"])

    def test_alert_is_sent_after_a_ninety_minute_outage(self):
        self.send.side_effect = OSError("down")
        for _ in range(18):
            self.github_pass(minutes=5)
        self.send.side_effect = None
        for _ in range(12):
            self.github_pass(minutes=5)
        self.assertEqual(self.statuses(), ["diagnosed"])

    def test_clock_set_back_does_not_block_the_retry(self):
        self.send.side_effect = OSError("down")
        self.github_pass()
        self.send.side_effect = None
        self.assertEqual(self.github_pass(minutes=-600), 1)


class ExistingDatabaseTest(RetryCase):
    """tests/fixtures/journal-c8f42e9.sql is the dump of a file written by the agent at c8f42e9."""

    def setUp(self):
        super().setUp()
        with contextlib.closing(sqlite3.connect(self.db)) as conn, open(FIXTURE, encoding="utf-8") as dump:
            conn.executescript(dump.read())

    def test_rows_are_kept_and_pending_alert_is_retried(self):
        self.assertEqual(self.statuses(), ["diagnosed", "notify_error"])
        self.runs = [dict(self.runs[0], id=run_id) for run_id in (1, 2)]
        self.assertEqual(self.github_pass(), 1)
        self.assertEqual(self.statuses(), ["diagnosed", "diagnosed"])
        self.send.assert_called_once()

    def test_pending_jenkins_alert_is_retried(self):
        self.assertEqual(self.statuses("jenkins_diagnostics"), ["notify_error"])
        self.assertEqual(self.jenkins_pass(), 1)
        self.assertEqual(self.statuses("jenkins_diagnostics"), ["diagnosed"])


if __name__ == "__main__":
    unittest.main()
