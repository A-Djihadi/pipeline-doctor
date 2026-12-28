"""One pass at a time: two overlapping passes would send every alert twice."""
import contextlib
import io
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from pipeline_doctor import agent

try:
    import fcntl
except ImportError:
    fcntl = None

SRC = os.path.join(os.path.dirname(__file__), "..", "src")
SLOW_PASS = """
import sys, time
from pipeline_doctor import agent
def poll_once(*args, **kwargs):
    print("started", flush=True)
    time.sleep(60)
agent.poll_once = poll_once
sys.exit(agent.main(["--once"]))
"""


@unittest.skipIf(fcntl is None, "POSIX only")
class SinglePassTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"PD_REPO": "o/r", "GITHUB_TOKEN": "made-up", "PD_DB": tmp.name + "/j.db", "PD_SOURCES": "github",
                                           "PD_FIX_MODE": "off", "PYTHONPATH": SRC})
        env.start()
        self.addCleanup(env.stop)

    def slow_pass(self):
        process = subprocess.Popen([sys.executable, "-c", SLOW_PASS], stdout=subprocess.PIPE, text=True)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.assertEqual(process.stdout.readline(), "started\n")
        return process

    def main(self, *args):
        err = io.StringIO()
        with mock.patch.object(agent, "poll_once") as poll, contextlib.redirect_stderr(err):
            code = agent.main(["--once", *args])
        return code, poll.call_count, err.getvalue()

    def test_second_pass_leaves_at_once(self):
        self.slow_pass()
        code, polls, err = self.main()
        self.assertEqual((code, polls), (0, 0))
        self.assertEqual(err.count("\n"), 1)
        self.assertIn("autre passage", err)

    def test_killed_pass_does_not_block_the_next(self):
        process = self.slow_pass()
        process.send_signal(signal.SIGKILL)
        process.wait()
        self.assertEqual(self.main(), (0, 1, ""))

    def test_passes_in_a_row(self):
        self.assertEqual([self.main()[:2] for _ in range(2)], [(0, 1), (0, 1)])

    def test_dry_run_neither_waits_nor_writes(self):
        self.assertEqual(self.main("--dry-run")[:2], (0, 1))
        self.assertEqual(os.listdir(os.path.dirname(os.environ["PD_DB"])), [])
        self.slow_pass()
        self.assertEqual(self.main("--dry-run")[:2], (0, 1))

    def test_lock_that_cannot_be_written_is_reported(self):
        os.environ["PD_DB"] = os.path.dirname(os.environ["PD_DB"]) + "/missing/j.db"
        code, polls, err = self.main()
        self.assertEqual((code, polls), (1, 0))
        self.assertIn("j.db.lock", err)


if __name__ == "__main__":
    unittest.main()
