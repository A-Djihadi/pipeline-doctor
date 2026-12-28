"""The documented deployment: the command in deploy/README.md runs, and the unit is sandboxed."""
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
README = (ROOT / "deploy" / "README.md").read_text(encoding="utf-8")
UNIT = (ROOT / "deploy" / "pipeline-doctor.service").read_text(encoding="utf-8")
ENV_FILE = "/etc/pipeline-doctor.env"


def _section(title):
    return README.split(f"## {title}", 1)[1].split("\n## ", 1)[0]


def _cron_lines():
    block = _section("4b.").split("<<'EOF'\n", 1)[1].split("\nEOF", 1)[0]
    return [line for line in block.splitlines() if line and not re.match(r"\w+=|#", line)]


@unittest.skipUnless(shutil.which("sh") and os.name == "posix", "POSIX shell required")
class DocumentedCommandTest(unittest.TestCase):
    def _run(self, command):
        """Run a documented command with made-up values, a dead proxy and no other variable."""
        with tempfile.TemporaryDirectory() as tmp:
            env_file = pathlib.Path(tmp, "agent.env")
            env_file.write_text("PD_REPO=o/r\nGITHUB_TOKEN=made-up\n"
                                f"PD_DB={tmp}/diagnostics.db\n", encoding="utf-8")
            command = (command.replace(ENV_FILE, str(env_file)).replace("/opt/pipeline-doctor", str(ROOT))
                       .replace("/var/lib/pipeline-doctor", tmp).replace("/usr/bin/python3", "python3")
                       .replace("python3", sys.executable).replace("sudo -u pipeline-doctor ", ""))
            result = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=60, cwd=tmp,
                                    env={"PATH": os.environ["PATH"], "https_proxy": "http://127.0.0.1:9"})
            log = pathlib.Path(tmp, "agent.log")
            return result.returncode, result.stderr + (log.read_text() if log.exists() else "")

    def assertReachesGitHub(self, command):
        code, output = self._run(command)
        self.assertNotIn("Variables manquantes", output)
        self.assertIn("[agent] source github", output)  # stopped by the dead proxy, not before
        self.assertEqual(code, 0)

    def test_check_command_passes_the_variables(self):
        self.assertReachesGitHub(_section("5.").split("```bash\n", 1)[1].split("```", 1)[0])

    def test_cron_command_passes_the_variables(self):
        (line,) = _cron_lines()
        self.assertReachesGitHub(line.split(None, 6)[6])


class DedicatedAccountTest(unittest.TestCase):
    def test_nothing_runs_as_root(self):
        (line,) = _cron_lines()
        self.assertEqual(line.split()[5], "pipeline-doctor")
        self.assertIn("\nUser=pipeline-doctor\n", UNIT)

    def test_secret_file_belongs_to_the_account_only(self):
        self.assertIn(f"install -m 600 -o pipeline-doctor -g pipeline-doctor /dev/null {ENV_FILE}", README)


class UnitSandboxTest(unittest.TestCase):
    def test_isolation_directives(self):
        for directive in ("NoNewPrivileges=true", "ProtectSystem=strict", "ProtectHome=true", "PrivateTmp=true",
                          "CapabilityBoundingSet=", "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX"):
            with self.subTest(directive=directive):
                self.assertIn(f"\n{directive}\n", UNIT)

    def test_journal_lives_in_the_only_writable_directory(self):
        self.assertIn("\nStateDirectory=pipeline-doctor\n", UNIT)
        self.assertIn("\nEnvironment=PD_DB=/var/lib/pipeline-doctor/diagnostics.db\n", UNIT)
        self.assertIn("PD_DB=/var/lib/pipeline-doctor/diagnostics.db\n", _section("3."))

    def test_network_stays_available(self):
        for directive in ("PrivateNetwork=", "IPAddressDeny=", "RestrictNetworkInterfaces="):
            self.assertNotIn(directive, UNIT)


if __name__ == "__main__":
    unittest.main()
