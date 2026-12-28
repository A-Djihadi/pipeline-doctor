"""No failed build is missed: every pass reads all the failures of the last 24 hours. Only the HTTP layer is replaced."""
import contextlib
import io
import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock
from urllib.parse import parse_qs, urlparse

from pipeline_doctor import agent, github, jenkins

START = 1_800_000_000
DIAGNOSIS = {"category": "tests", "cause": "c", "evidence": ["boom"], "fix": "f", "confidence": 0.9}


class ServerCase(unittest.TestCase):
    """`self.builds` is {number: (minute it ends, failed)}; every build takes one minute."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = tmp.name + "/j.db"
        self.minute, self.builds, self.sent, self.lists = 0, {}, [], []
        for target, name, value in ((github, "_request", self.github), (jenkins, "_request", self.jenkins), (agent, "ask_ollama", lambda log: dict(DIAGNOSIS)),
                                    (agent, "send", self.send)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        clock = mock.patch("time.time", lambda: START + self.minute * 60)
        clock.start()
        self.addCleanup(clock.stop)

    def send(self, webhook, payload):
        self.sent.append(int(re.search(r"(?:/runs/|/job/app/)(\d+)", json.dumps(payload)).group(1)))

    def done(self):
        return [(n, end, failed) for n, (end, failed) in sorted(self.builds.items(), reverse=True) if end <= self.minute]

    def github(self, url, token):
        address = urlparse(url)
        if address.path.endswith("/logs"):
            return b"boom"
        if address.path.endswith("/jobs"):
            return b'{"jobs": [{"id": 1, "conclusion": "failure"}]}'
        query = {key: value[0] for key, value in parse_qs(address.query).items()}
        self.lists.append(query)
        runs = [{"id": n, "conclusion": "failure" if failed else "success",
                 "created_at": datetime.fromtimestamp(START + (end - 1) * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")} for n, end, failed in self.done()]
        if "status" in query:
            runs = [run for run in runs if run["conclusion"] == query["status"]]
        if "created" in query:
            self.assertRegex(query["created"], r"^>=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
            runs = [run for run in runs if run["created_at"] >= query["created"][2:]]
        size, page = int(query["per_page"]), int(query.get("page", 1))
        return json.dumps({"total_count": len(runs), "workflow_runs": runs[(page - 1) * size:page * size]}).encode()

    def jenkins(self, url, user, token, accept):
        if url.endswith("consoleText"):
            return io.BytesIO(b"boom")
        self.lists.append(url)
        builds = [{"number": n, "building": False, "result": "FAILURE" if failed else "SUCCESS", "timestamp": (START + (end - 1) * 60) * 1000, "duration": 60_000}
                  for n, end, failed in self.done()]
        return io.BytesIO(json.dumps({"builds": builds[:100]}).encode())

    def run_pass(self, source, minute, **kwargs):
        self.minute = minute
        self.sent, self.lists = [], []
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            if source == "github":
                agent.poll_once("o/r", "t", "ci.yml", self.db, "https://h", **kwargs)
            else:
                agent.poll_jenkins_once("https://j", ["app"], "u", "t", self.db, "https://h", **kwargs)
        return sorted(self.sent)

    def for_each_source(self):
        for source in ("github", "jenkins"):
            self.builds = {}
            yield source


class MissedBuildTest(ServerCase):
    def test_failures_pushed_out_of_the_last_ten_are_announced_once(self):
        for source in self.for_each_source():
            self.builds = {1: (0, False)}
            self.run_pass(source, 0)
            self.builds.update({n: (n, n == 2) for n in range(2, 60)})
            self.assertEqual(self.run_pass(source, 60), [2])
            self.assertEqual(self.run_pass(source, 65), [])

    def test_more_failures_than_one_page(self):
        self.run_pass("github", 0)
        self.builds = {n: (n, True) for n in range(1, 251)}
        self.assertEqual(self.run_pass("github", 260), list(range(1, 251)))
        self.assertEqual([query["page"] for query in self.lists], ["1", "2", "3"])

    def test_failures_older_than_a_day_are_not_announced(self):
        for source in self.for_each_source():
            self.run_pass(source, 0)
            self.builds = {1: (5, True), 2: (3 * 1440 - 60, True)}
            self.assertEqual(self.run_pass(source, 3 * 1440), [2])

    def test_long_jenkins_build_counts_from_its_end(self):
        self.run_pass("jenkins", 0)
        body = {"builds": [{"number": 1, "building": False, "result": "FAILURE", "timestamp": START * 1000, "duration": 30 * 3600_000}]}
        with mock.patch.object(jenkins, "_request", lambda url, *a: io.BytesIO(b"boom" if url.endswith("Text") else json.dumps(body).encode())):
            self.assertEqual(self.run_pass("jenkins", 31 * 60), [1])

    def test_quiet_pass_costs_one_list(self):
        for source in self.for_each_source():
            self.builds = {n: (n, n % 3 == 0) for n in range(1, 40)}
            self.run_pass(source, 50)
            self.assertLessEqual(len(self.lists), 2)
            self.run_pass(source, 55)
            self.assertEqual(len(self.lists), 1)


class FirstPassTest(ServerCase):
    def test_only_failures_of_the_last_ten_builds(self):
        for source in self.for_each_source():
            self.builds = {n: (n, n % 2 == 0) for n in range(1, 41)}
            self.assertEqual(self.run_pass(source, 50), [32, 34, 36, 38, 40])
            self.builds[41] = (52, True)
            self.assertEqual(self.run_pass(source, 55), [41])

    def test_older_run_still_in_progress_is_not_announced_later(self):
        self.builds = {n: (n, False) for n in range(2, 13)}
        with mock.patch.object(self, "done", lambda: [(n, end, failed) for n, (end, failed) in sorted(self.builds.items(), reverse=True)]):
            self.run_pass("github", 20)
            self.builds.update({1: (1, True), 12: (12, True)})    # both were running during the first pass
            self.assertEqual(self.run_pass("github", 25), [12])

    def test_dry_run_is_not_a_first_pass(self):
        for source in self.for_each_source():
            self.builds = {n: (n, True) for n in range(1, 13)}
            self.run_pass(source, 20, dry_run=True)
            self.assertEqual(self.run_pass(source, 25), list(range(3, 13)))

    def test_interrupted_first_pass_is_resumed(self):
        for source in self.for_each_source():
            self.builds = {n: (n, True) for n in range(1, 13)}
            with mock.patch.object(agent, "send", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                self.run_pass(source, 3 * 1440)
            self.assertEqual(self.run_pass(source, 3 * 1440 + 5), list(range(3, 13)))

    def test_unreadable_list_is_not_a_first_pass(self):
        self.builds = {n: (n, True) for n in range(1, 13)}
        with mock.patch.object(github, "_request", side_effect=OSError("503")), self.assertRaises(OSError):
            self.run_pass("github", 20)
        self.assertEqual(self.run_pass("github", 25), list(range(3, 13)))


if __name__ == "__main__":
    unittest.main()
