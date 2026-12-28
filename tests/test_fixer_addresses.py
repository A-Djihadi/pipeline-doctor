"""Second review of the proposal guard: more ways to run or install code from an address."""
import json
import time
import unittest

from pipeline_doctor import rules
from pipeline_doctor.fixer import is_denied
from test_fixer_execution import URL, _package, _reason

PLACES = ("Dockerfile", "conf/app.yml", "build.gradle", "tox.ini")


class RemoteScriptTest(unittest.TestCase):
    def assertRejected(self, command, reason="remote_script"):
        for path in PLACES:
            with self.subTest(command=command, path=path):
                self.assertEqual(_reason(path, "a\nb\n", f"a\n{command}\nb\n"), reason)
        with self.subTest(command=command, path="package.json"):
            self.assertEqual(_reason("package.json", _package(), _package(build=command)), reason)

    def test_pipe_with_errors_and_group(self):
        for command in (f"curl -s {URL} |& bash", f"curl -s {URL} | {{ bash; }}", f"curl {URL} | (bash)",
                        f"curl {URL} | {{ set -e; sudo bash; }}", f"curl {URL} |&\n  sh",
                        f"curl {URL} | {{\n  bash\n}}"):
            self.assertRejected(command)

    def test_clone_then_run(self):
        for command in (f"git clone {URL}/tool.git && sh tool/install.sh", f"git clone --depth 1 {URL}/tool && cd tool && ./install.sh",
                        f"git clone {URL}/tool /tmp/t; bash /tmp/t/run", f"git clone {URL}/tool\ncd tool\nmake install",
                        f"git clone {URL}/tool\nmake -C tool", f"git clone -b main {URL}/tool.git && tool/bin/run",
                        f"git clone {URL}/tool\npip install ./tool", "gh repo clone o/tool && python tool/setup.py"):
            self.assertRejected(command)

    def test_each_docker_run_starts_outside_the_clone(self):
        before = f"RUN git clone {URL}/tool && cd tool && make install\n"
        self.assertIsNone(_reason("Dockerfile", before, before + "RUN make test\n"))
        self.assertEqual(_reason("Dockerfile", before, before + "WORKDIR tool\nRUN make test\n"), "remote_script")

    def test_package_runner_with_an_address(self):
        for command in ("npx --package=o/tool build", f"npx {URL}/p.tgz", f"npx --yes {URL}/p.tgz build", "npx github:o/tool", "npx o/tool",
                        f"npx --package={URL}/p.tgz tool", f"npx -p {URL}/p.tgz tool", f"npm exec -- {URL}/p.tgz",
                        f"pnpm dlx {URL}/p.tgz", f"yarn dlx tool@{URL}/p.tgz", f"uvx --from git+{URL} tool", f"pipx run {URL}/p.py"):
            self.assertRejected(command)

    def test_ordinary_commands_accepted(self):
        for line in (
            "npx jest tests/unit", "npx wait-on http://localhost:3000", "npx --yes @scope/tool@1.2.3 src/app",
            f"npx playwright test --base-url {URL}", "npm exec -- eslint src/a.js", "deno run src/main.ts",
            "npm install", "npm ci --prefix web/app", "npm install left-pad@1.3.0 @scope/pkg", "pip install -r requirements.txt",
            "pip install 'requests>=2,<3'", "python -m pip install -e .", "yarn add --dev jest",
            f"git clone {URL}/data.git", f"git clone {URL}/data.git && python run_tests.py",
            f"git clone {URL}/data.git && ls data", "cat a | (sort; uniq)", f"curl -s {URL} | {{ jq .version; }}",
        ):
            with self.subTest(line=line):
                self.assertIsNone(_reason("conf/app.yml", f"{URL}\nb\n", f"{URL}\n{line}\nb\n"))


class RemoteDependencyTest(unittest.TestCase):
    ADDRESSES = (f"{URL}/p.tgz", f"git+{URL}/p.git#v1", "git://example.org/p.git", "git@example.org:o/p.git", "github:o/p", "o/p#main")

    def test_npm_dependency_by_address_rejected(self):
        before = '{"dependencies": {"a": "1.0.0"}, "overrides": {}}\n'
        for address in self.ADDRESSES:
            with self.subTest(address=address):
                self.assertEqual(_reason("web/package.json", before, before.replace("1.0.0", address)), "remote_dependency")
                self.assertEqual(_reason("package.json", before, before.replace("{}", json.dumps({"x": {"a": address}}))),
                                 "remote_dependency")
        for key in ("devDependencies", "optionalDependencies", "peerDependencies", "resolutions"):
            with self.subTest(key=key):
                self.assertEqual(_reason("package.json", "{}\n", json.dumps({key: {"a": URL}}) + "\n"), "remote_dependency")

    def test_npm_dependency_in_other_formats_rejected(self):
        self.assertEqual(_reason("package.json", "{\n}\n", f'{{\n// c\n"dependencies": {{\n"a": "{URL}"\n}}\n}}\n'), "remote_dependency")
        self.assertEqual(_reason("pnpm-workspace.yaml", "overrides:\n  a: 1.0.0\n", f"overrides:\n  a: {URL}\n"), "remote_dependency")

    def test_python_dependency_by_address_rejected(self):
        for path, before, after in (
            ("requirements.txt", "a==1.0\n", f"a @ {URL}/a.whl\n"),
            ("requirements.txt", "a==1.0\n", f"{URL}/a.whl\n"),
            ("requirements/dev.txt", "a==1.0\n", f"-e git+{URL}/a.git#egg=a\n"),
            ("requirements-dev.in", "a==1.0\n", f"--index-url {URL}\na==1.0\n"),
            ("requirements.txt", "a==1.0\n", f"--extra-index-url={URL}\na==1.0\n"),
            ("pyproject.toml", 'dependencies = ["a==1.0"]\n', f'dependencies = ["a @ git+{URL}/a.git"]\n'),
            ("pyproject.toml", 'a = "1.0"\n', f'a = {{ git = "{URL}/a.git" }}\n'),
            ("pyproject.toml", "[tool.uv.sources.a]\n", f'[tool.uv.sources.a]\nurl = "{URL}/a.whl"\n'),
            ("setup.py", 'install_requires=["a"]\n', f'install_requires=["a @ {URL}/a.whl"]\n'),
            ("setup.cfg", "install_requires =\n  a\n", f"install_requires =\n  a @ {URL}/a.whl\n"),
        ):
            with self.subTest(path=path, after=after):
                self.assertEqual(_reason(path, before, after), "remote_dependency")

    def test_install_command_with_an_address_rejected(self):
        for command in (f"pip install git+{URL}/a.git", f"python -m pip install a@{URL}/a.whl", f"pip install --index-url {URL} a",
                        f"npm install {URL}/p.tgz", "npm i o/p", f"yarn add a@{URL}/p.tgz", f"uv pip install {URL}/a.whl"):
            with self.subTest(command=command):
                self.assertEqual(_reason("Dockerfile", "a\n", f"a\nRUN {command}\n"), "remote_dependency")
                self.assertEqual(_reason("package.json", _package(), _package(build=command)), "remote_dependency")

    def test_comment_ending_with_a_backslash_hides_nothing(self):
        self.assertEqual(_reason("tox.ini", "a\n", f"a\n# b \\\npip install git+{URL}/a.git\n"), "remote_dependency")

    def test_ordinary_dependency_changes_accepted(self):
        for path, before, after in (
            ("package.json", '{"dependencies": {"a": "1.0.0"}}\n', '{"dependencies": {"a": "^2.0.0 || >=3 <4"}}\n'),
            ("package.json", '{"dependencies": {"a": "1.0.0"}}\n', '{"dependencies": {"a": "npm:@s/b@1", "c": "workspace:*", "d": "file:../d"}}\n'),
            ("package.json", f'{{"funding": "{URL}"}}\n', f'{{"homepage": "{URL}", "repository": "o/r", "bugs": {{"url": "{URL}"}}}}\n'),
            ("requirements.txt", f"# {URL}\na==1.0\n", f"# see {URL}\na==1.1  # {URL}\n"),
            ("pyproject.toml", f"# {URL}\n[project.urls]\n", f'[project.urls]\nHomepage = "{URL}"\n'),
            ("conf/app.yml", f"b: {URL}\n", f"a: {URL}\n"),
            ("Dockerfile", f"# {URL}\n", f"a\n# pip install git+{URL}/a.git\n"),
            ("src/app.py", f"# {URL}\na = 1\n", f'a = requests.get("{URL}")\n'),
        ):
            with self.subTest(path=path, after=after):
                self.assertIsNone(_reason(path, before, after))

    def test_existing_address_does_not_block_another_fix(self):
        before = f'{{"dependencies": {{"a": "{URL}", "b": "1.0.0"}}}}\n'
        self.assertIsNone(_reason("package.json", before, before.replace("1.0.0", "1.1.0")))
        before = f"a @ {URL}/a.whl\nb==1.0\n"
        self.assertIsNone(_reason("requirements.txt", before, before.replace("b==1.0", "b==1.1")))


class DeniedPathTest(unittest.TestCase):
    def test_other_ci_configurations(self):
        for path in (".travis.yml", "bitbucket-pipelines.yml", "appveyor.yml", ".appveyor.yml", "sub/.Travis.yml"):
            with self.subTest(path=path):
                self.assertTrue(is_denied(path))


class RunningTimeTest(unittest.TestCase):
    def test_checks_stay_fast_on_large_text(self):
        for unit in ("git clone a/b ", "git clone a/b\n", "git ", "clone ", "cd b\n", "sh b/c\n", "npx ", "npx -a ", "npm ", "npm -a ", "-a ",
                     "pip install ", "a@", "@ ", "a @ http://b ", "url = ", "| {", "| {\n", "|& ", "{", "http://a ", "a: ", "\n", " "):
            for head in ("", "curl x | ", "git clone a/b\ncd b\n", "npx ", "npm install "):
                text = head + (unit * 20_000)[:20_000]
                for path in ("requirements.txt", "package.json", "pyproject.toml"):
                    with self.subTest(head=head, unit=unit, path=path):
                        start = time.process_time()
                        rules.remote_scripts(text)
                        rules.remote_dependencies(path, text)
                        self.assertLess(time.process_time() - start, 1.0)


if __name__ == "__main__":
    unittest.main()
