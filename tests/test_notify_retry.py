"""An alert that could not be sent waits in the journal and leaves later, once."""
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from pipeline_doctor import agent, fixflow, journal_view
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
        self.ask = mock.Mock(return_value=DIAGNOSIS)
        self.builds = [7]
        for name, value in (
            ("list_runs", lambda *a, **k: self.runs),
            ("list_jobs", lambda *a, **k: [{"id": 7, "conclusion": "failure"}]),
            ("job_log", self.job_log),
            ("list_failed_builds", lambda *a, **k: self.builds),
            ("console_log", self.job_log),
            ("ask_ollama", self.ask),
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

    def _survives_leaving_the_list(self, one_pass, table):
        self.send.side_effect = OSError("down")
        one_pass(minutes=5)
        self.runs, self.builds = [], []
        for _ in range(12):
            one_pass(minutes=5)
        self.send.side_effect = None
        self.assertEqual(one_pass(minutes=5), 1)
        self.assertEqual(self.statuses(table), ["diagnosed"])
        # The stored message is sent as is: the log is not read again, the model is not asked again.
        self.assertEqual(self.job_log.call_count, 1)
        self.assertEqual(self.ask.call_count, 1)
        self.assertEqual(self.send.call_args, self.send.call_args_list[0])
        self.assertEqual(one_pass(minutes=5), 0)

    def test_github_alert_leaves_after_the_run_left_the_list(self):
        self._survives_leaving_the_list(self.github_pass, "diagnostics")

    def test_jenkins_alert_leaves_after_the_build_left_the_list(self):
        self._survives_leaving_the_list(self.jenkins_pass, "jenkins_diagnostics")

    def _gives_up(self, one_pass, table):
        self.send.side_effect = OSError("down")
        one_pass()
        one_pass(minutes=23 * 60)
        self.assertEqual(self.statuses(table), ["notify_error"])
        one_pass(minutes=60)
        self.assertEqual(self.statuses(table), ["notify_failed"])
        self.send.side_effect = None
        self.assertEqual(one_pass(), 0)
        self.assertEqual(self.send.call_count, 3)

    def test_github_alert_is_abandoned_after_a_day(self):
        self._gives_up(self.github_pass, "diagnostics")
        conn = journal_view.open_readonly(self.db)
        self.addCleanup(conn.close)
        self.assertIn("notify_failed", journal_view.format_table(journal_view.list_diagnostics(conn)))

    def test_jenkins_alert_is_abandoned_after_a_day(self):
        self._gives_up(self.jenkins_pass, "jenkins_diagnostics")

    def _queue(self, *run_ids):
        self.send.side_effect = OSError("down")
        self.runs = [dict(self.runs[0], id=run_id) for run_id in run_ids]
        self.github_pass()
        self.send.reset_mock()
        self.runs = []

    def test_resending_stops_at_the_first_failure(self):
        self._queue(101, 102, 103)
        self.github_pass()
        self.assertEqual(self.send.call_count, 1)

    def test_message_that_slack_always_refuses_does_not_hold_back_the_others(self):
        self._queue(101, 102, 103)

        def refuse_101(webhook, payload):
            if "/runs/101" in json.dumps(payload):
                raise OSError("400 invalid_blocks")

        self.send.side_effect = refuse_101
        self.github_pass(minutes=5)
        self.github_pass(minutes=5)
        self.assertEqual(self.statuses(), ["diagnosed", "diagnosed", "notify_error"])

    def test_alerts_leave_while_github_is_down(self):
        self._queue(101)
        self.send.side_effect = None
        with mock.patch.object(agent, "list_runs", side_effect=OSError("503")), self.assertRaises(OSError):
            self.github_pass()
        self.assertEqual(self.statuses(), ["diagnosed"])

    def test_each_source_and_repository_sends_its_own_alerts(self):
        self._queue(101)
        self.send.side_effect = None
        self.builds = []
        self.jenkins_pass()
        with contextlib.redirect_stderr(io.StringIO()):
            agent.poll_once("other/r", "t", "ci.yml", self.db, HOOK)
        self.send.assert_not_called()

    def test_agent_killed_while_recording_a_failed_alert_does_not_send_it_twice(self):
        self.send.side_effect = OSError("down")
        with mock.patch.object(agent, "record", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.github_pass()
        self.send.reset_mock(side_effect=True)
        self.github_pass()
        self.github_pass()
        self.assertEqual(self.statuses(), ["diagnosed"])
        self.send.assert_called_once()

    def test_agent_killed_while_recording_a_resent_alert_stays_consistent(self):
        self._queue(101)
        self.send.side_effect = None
        with mock.patch.object(agent, "set_status", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.github_pass()
        self.github_pass()
        self.assertEqual(self.statuses(), ["diagnosed"])
        self.assertEqual(self.ask.call_count, 1)

    def test_stored_message_is_already_clean(self):
        secret = "A1b2C3d4" * 4
        self.job_log.return_value = f"password={secret}\nboom"
        self._queue(101)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            dump = "\n".join(conn.iterdump())
        self.assertIn("[REDACTED:secret]", dump)
        self.assertNotIn(secret, dump)

    def test_dry_run_does_not_consume_attempts(self):
        self.send.side_effect = OSError("down")
        self.github_pass()
        for _ in range(6):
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


class FixAnnouncementTest(RetryCase):
    """The message about a fix waits in the journal too. The model, GitHub and the fork are replaced."""

    URL = "https://github.com/o/r/pull/7"

    def setUp(self):
        super().setUp()
        self.runs = [dict(self.runs[0], head_sha="abc", head_repository={"full_name": "o/r"})]
        answer = {"edits": [{"path": "app.py", "search": "a = 1", "replace": "a = 2"}], "summary": "s", "confidence": 0.9}
        self.open_pr = mock.Mock(return_value=(7, self.URL))
        for target, name, value in (
            (fixflow, "send", self.send), (fixflow, "_default_ask", lambda *a: answer), (fixflow.fixer, "eligibility", lambda *a, **k: None),
            (fixflow.fixer, "candidate_paths", lambda *a: ["app.py"]), (fixflow.github, "branch_sha", lambda *a: "abc"),
            (fixflow.github, "open_fix_prs", lambda *a: []), (fixflow.github, "get_tree", lambda *a: ({"app.py": "100644"}, False)),
            (fixflow.github, "get_file", lambda *a: "a = 1\n"), (fixflow.github_write, "sync_fork", mock.Mock()),
            (fixflow.github_write, "commit_files", mock.Mock()), (fixflow.github_write, "create_branch", mock.Mock()),
            (fixflow.github_write, "open_draft_pr", self.open_pr),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fixes(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return conn.execute("SELECT status, pr_url FROM fix_proposals").fetchall()

    def messages(self):
        return ["fix" if "a = 2" in json.dumps(call.args[1]) else "alert" for call in self.send.call_args_list]

    def test_refused_message_leaves_later_once(self):
        for mode, row in (("pr", ("pr_opened", self.URL)), ("propose", ("proposed", None))):
            with self.subTest(mode=mode):
                self.db += mode
                settings = FixSettings(mode=mode, read_token="t", fork="bot/r", write_token="w")
                self.send.side_effect = OSError("down")
                self.github_pass(minutes=5, fix=settings)
                self.github_pass(minutes=5, fix=settings)
                self.assertEqual(self.fixes(), [row])
                self.send.reset_mock(side_effect=True)
                self.github_pass(minutes=5, fix=settings)
                self.assertEqual(self.messages(), ["alert", "fix"])
                self.assertEqual(self.URL in json.dumps(self.send.call_args.args[1]), mode == "pr")
                self.github_pass(minutes=5, fix=settings)
                self.assertEqual(self.send.call_count, 2)
                self.assertEqual((self.fixes(), self.statuses()), ([row], ["diagnosed"]))
        self.open_pr.assert_called_once()

    def test_accepted_message_is_not_sent_again(self):
        settings = FixSettings(mode="propose", read_token="t", fork=None, write_token=None)
        for _ in range(3):
            self.github_pass(minutes=5, fix=settings)
        self.assertEqual(self.messages(), ["alert", "fix"])

    def test_agent_killed_while_sending_keeps_the_address(self):
        settings = FixSettings(mode="pr", read_token="t", fork="bot/r", write_token="w")
        self.send.side_effect = [None, KeyboardInterrupt]
        with self.assertRaises(KeyboardInterrupt):
            self.github_pass(fix=settings)
        self.send.reset_mock(side_effect=True)
        self.github_pass(minutes=5, fix=settings)
        self.assertEqual((self.messages(), self.fixes()), (["fix"], [("pr_opened", self.URL)]))

    def test_abandoned_after_a_day_keeps_the_address(self):
        settings = FixSettings(mode="pr", read_token="t", fork="bot/r", write_token="w")
        self.send.side_effect = OSError("down")
        self.github_pass(fix=settings)
        self.github_pass(minutes=25 * 60, fix=settings)
        self.send.reset_mock(side_effect=True)
        self.github_pass(fix=settings)
        self.send.assert_not_called()
        self.assertEqual(self.fixes(), [("pr_opened", self.URL)])


class UnreadableLogTest(RetryCase):
    """The agent runs every 5 minutes; an unreadable log is read five times within two hours."""

    def _read_times(self, one_pass):
        times = []
        for minute in range(0, 300, 5):
            before = self.job_log.call_count
            one_pass(minutes=5)
            self.runs, self.builds = [], []    # the build leaves the list at once
            if self.job_log.call_count > before:
                times.append(minute)
            if minute < 120:
                self.send.assert_not_called()
        return times

    def _alert_without_diagnosis(self, one_pass, table, link):
        self.job_log.side_effect = OSError("gone")
        self.assertEqual(self._read_times(one_pass), [0, 5, 20, 55, 120])
        self.assertEqual(self.statuses(table), ["log_failed"])
        self.send.assert_called_once()
        self.ask.assert_not_called()
        text = json.dumps(self.send.call_args.args[1])
        self.assertIn("Journal illisible", text)
        self.assertIn(link, text)

    def test_github_alert_without_diagnosis_after_two_hours(self):
        self._alert_without_diagnosis(self.github_pass, "diagnostics", "https://github.com/o/r/actions/runs/101")

    def test_jenkins_alert_without_diagnosis_after_two_hours(self):
        self._alert_without_diagnosis(self.jenkins_pass, "jenkins_diagnostics", f"{JENKINS}/job/app/7/")

    def test_two_hours_hold_with_rare_passes(self):
        self.job_log.side_effect = OSError("gone")
        for minutes in (0, 50, 70):
            self.github_pass(minutes=minutes)
        self.assertEqual(self.statuses(), ["log_failed"])

    def test_log_readable_again_after_the_run_left_the_list(self):
        self.runs = [dict(self.runs[0], head_sha="abc", head_repository={"full_name": "o/r", "private": True})]
        settings = FixSettings(mode="propose", read_token="t", fork=None, write_token=None)
        self.job_log.side_effect = [OSError("503"), "boom"]
        with mock.patch.object(agent, "run_fix") as run_fix:
            self.github_pass(fix=settings)
            self.runs = []
            self.assertEqual(self.github_pass(fix=settings), 1)
        self.assertEqual(self.statuses(), ["diagnosed"])
        self.send.assert_called_once()
        run = run_fix.call_args.args[2]
        self.assertEqual((run["id"], run["head_branch"], run["head_sha"], run["head_repository"]["full_name"]),
                         (101, "main", "abc", "o/r"))

    def test_alert_without_diagnosis_waits_for_slack(self):
        self.job_log.side_effect = self.send.side_effect = OSError("down")
        for _ in range(30):
            self.github_pass(minutes=5)
        self.assertEqual(self.statuses(), ["notify_error"])
        self.send.side_effect = None
        self.github_pass(minutes=5)
        self.assertEqual(self.statuses(), ["log_failed"])

    def test_clock_set_back_does_not_block_the_retry(self):
        self.job_log.side_effect = [OSError("503"), "boom"]
        self.github_pass()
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
