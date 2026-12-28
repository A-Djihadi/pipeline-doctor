"""One build must never stop a pass: the other builds are still handled, and the failure is recorded."""
import contextlib
import sqlite3
import unittest

from pipeline_doctor import journal
from test_notify_retry import RetryCase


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


if __name__ == "__main__":
    unittest.main()
