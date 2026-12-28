"""The guard lists what a proposed fix may do: change source code, or change a declared version. Nothing else."""
import json
import time
import unittest

from pipeline_doctor import fixer, fixrules
from pipeline_doctor.fixer import FixRejected

URL = "https://api.example/v1"


def reason(path, before, after):
    original, patched = {path: before}, {path: after}
    try:
        fixer.guard(original, patched, fixer.render_diff(original, patched))
    except FixRejected as exc:
        return exc.reason
    return None


class GuardCase(unittest.TestCase):
    def assertReason(self, expected, path, before, after):
        with self.subTest(path=path, after=after):
            self.assertEqual(reason(path, before, after), expected)

    def assertAdded(self, expected, path, lines, before="a = 1\n"):
        for line in lines:
            self.assertReason(expected, path, before, before + line + "\n")


class EditableFileTest(GuardCase):
    def test_only_source_code_may_change(self):
        for path in ("src/app.py", "web/src/a.tsx", "src/main/java/x/Calc.java", "pkg/a.go", "lib/a.rb", "src/contest.py",
                     "src/latest/attestation.ts", "src/config.ts", "app/Manifest.kt", "src/inspector.rs"):
            self.assertReason(None, path, "a = 1\n", "a = 2\n")

    def test_tests_are_left_to_a_human(self):
        for path in ("tests/a.py", "test_a.py", "a_test.go", "src/test/java/x/A.java", "x/CalcTest.java", "x/TestCalc.kt", "x/CalcIT.java",
                     "a.spec.ts", "a.test.js", "spec/a.rb", "e2e/a.ts", "src/__tests__/a.js", "src/__mocks__/a.js", "cypress/a.js",
                     "testdata/a.go", "fixtures/a.py", "conftest.py", "AppTests/A.swift", "app/androidTest/A.kt", "unittests/a.cpp"):
            self.assertReason("denied_path", path, "a = 1\n", "a = 2\n")

    def test_settings_builds_scripts_and_other_files_are_left_to_a_human(self):
        for path in ("setup.py", "noxfile.py", "build.rs", "vite.config.ts", "karma.conf.js", "jest.setup.js", "jest-setup.ts", "webpack.prod.js", "Package.swift", "ext/a/extconf.rb", "gulpfile.js",
                     ".eslintrc.js", ".storybook/main.ts", ".github/actions/a/index.js", "scripts/a.py", "bin/a.js", "packages/cli/bin/a.js", "conanfile.py", "Rakefile.rb", "tools/a.py", "Makefile", "ci.sh", "a.ps1",
                     "conf/a.yml", "a.json", "a.toml", "a.ini", "a.sql", "README.md", "Jenkinsfile", "tox.ini", "setup.cfg", "docs/conf.py",
                     "package-lock.json", "app/secrets.py", "credentials.ts", "../x.py", "/etc/x.py", "src/../../x.py"):
            self.assertReason("denied_path", path, "a = 1\n", "a = 2\n")


class SourceCodeTest(GuardCase):
    def test_new_address_rejected(self):
        self.assertAdded("new_address", "a.py", (
            "u = 'https://x.example/a'", "u = f'https://{name}/a'", "# see http://localhost:3000", "u = 'https:\\/\\/x.example'", "h = '203.0.113.7'",
            "u = '//x.example/a.js'", "r = 'git@x.example:o/r'", "HOST = 'x.example'", "host='x.example'", "base_url: 'x.example/a'"))
        self.assertReason("new_address", "a.py", f"u = '{URL}'\n", f"u = '{URL.replace('api', 'user@api')}'\n")
        self.assertReason("new_address", "a.py", f"u = '{URL}'\n", f"u = '{URL.replace('api.example', 'api.example.org')}'\n")

    def test_new_network_call_rejected(self):
        for path, line in (
            ("a.py", "import socket"), ("a.py", "from urllib import request"), ("a.py", "import httpx as h"), ("a.py", "import os, requests"),
            ("a.py", "    import smtplib"), ("a.py", "r = requests.post(u)"), ("a.py", "c = aiohttp.ClientSession()"),
            ("a.js", "import x from 'axios';"), ("a.js", "const h = require('node:https');"), ("a.js", "const h = await import('undici');"), ("a.js", "new WebSocket(u);"),
            ("a.js", "navigator.sendBeacon(u);"), ("a.js", "fetch (u);"), ("a.go", '\t"net/http"'), ("a.go", 'net.Dial("tcp", h)'),
            ("a.go", 'import h "net/http"'), ("A.java", "import java.net.URL;"), ("A.java", "new URL(u).openStream();"), ("A.kt", "val c = HttpClient()"),
            ("a.rb", "require 'open-uri'"), ("a.rb", "Net::HTTP.get(u)"), ("a.php", "curl_init($u);"), ("a.php", "fsockopen($h);"),
            ("a.rs", "use std::net::TcpStream;"), ("a.rs", "reqwest::get(u)"), ("A.cs", "using System.Net.Http;"), ("A.swift", "URLSession.shared"),
        ):
            self.assertAdded("network_call", path, [line])

    def test_second_call_next_to_an_existing_one_rejected(self):
        before = "import requests\nr = requests.get(u)\n"
        self.assertReason("network_call", "a.py", before, before + "requests.post(v)\n")
        self.assertReason("network_call", "a.py", before, before + "from requests import post as p\n")

    def test_new_command_rejected(self):
        for path, line in (
            ("a.py", "import subprocess"), ("a.py", "from os import system"), ("a.py", "os.popen(c)"), ("a.py", "o.system(c)"), ("a.py", "os.execv(c, d)"), ("a.py", "import pty"),
            ("a.js", "import { exec } from 'node:child_process';"), ("a.js", "const s = require('shelljs');"), ("a.js", "execSync(c);"),
            ("a.js", "Bun.spawn(c);"), ("A.java", "new ProcessBuilder(c).start();"), ("a.go", '\t"os/exec"'), ("a.go", "syscall.Exec(c, d, e)"),
            ("a.rb", "a = `id`"), ("a.rb", "a = %x(id)"), ("a.rb", "Open3.capture2(c)"), ("a.php", "$a = `id`;"), ("a.php", "passthru($c);"),
            ("a.rs", "Command::new(c).spawn()"), ("A.cs", "Process.Start(c);"), ("a.c", "system(c);"), ("a.cpp", "popen(c, d);"),
        ):
            self.assertAdded("command", path, [line])

    def test_existing_command_with_other_arguments_rejected(self):
        before = "import subprocess\nsubprocess.run(\n    ['id'],\n    check=True,\n)\n"
        self.assertReason("command", "a.py", before, before.replace("'id'", "'ls', '-a'"))
        self.assertReason(None, "a.py", before, before + "a = 1\n")

    def test_new_text_run_as_code_rejected(self):
        for path, line in (("a.py", "eval(x)"), ("a.py", "exec (x)"), ("a.py", "run = eval"), ("a.js", "globalThis['eval'](x)"), ("a.js", "[].constructor.constructor(x)()"), ("a.js", "require(name)"), ("a.py", "__import__('os')"), ("a.py", "importlib.import_module(x)"), ("a.py", "pickle.loads(x)"),
                           ("a.py", "getattr(os, x)()"), ("a.js", "new Function(x)()"), ("a.js", "vm.runInNewContext(x)"), ("a.js", "setTimeout('x()', 1)"),
                           ("a.rb", "instance_eval(x)"), ("a.php", "create_function('', $x);"), ("a.go", "//go:generate x"), ("A.java", "new ScriptEngineManager()")):
            self.assertAdded("executed_text", path, [line])

    def test_new_comment_that_silences_a_check_rejected(self):
        for path, line in (
            ("a.py", "b = f()  # type: ignore[arg]"), ("a.py", "b = f()  # noqa: E501"), ("a.py", "b = f()  # nosec"), ("a.py", "b = f()  # pragma: no cover"),
            ("a.py", "# mypy: ignore-errors"), ("a.py", "# pyright: basic"), ("a.py", "# fmt: off"), ("a.ts", "// @ts-ignore"), ("a.ts", "/* istanbul ignore next */"),
            ("a.ts", "// biome-ignore lint: x"), ("a.js", "f(); // eslint-disable-line"), ("a.js", "// prettier-ignore"), ("a.go", "a := f() // #nosec"),
            ("a.go", "//lint:ignore x y"), ("A.java", "f(); // NOSONAR"), ("A.kt", '@Suppress("x")'), ("A.cs", "#pragma warning disable"), ("a.rs", "#[allow(dead_code)]"),
            ("a.rb", "# rubocop:disable all"), ("a.php", "// @phpstan-ignore-line"), ("a.c", "f(); // NOLINT"), ("a.py", "# newtool: ignore"), ("a.js", "// newtool-disable-next-line"),
        ):
            self.assertAdded("silenced_check", path, [line])

    def test_verification_turned_off_rejected(self):
        self.assertAdded("unsafe_fix", "a.py", ["s.verify = False"])

    def test_ordinary_fixes_accepted(self):
        for path, lines in {
            "a.py": ("import os", "from app.models import User", "log.info('3 requests done')", "m = re.compile(x)", "x = db.execute(q)", "f = getattr(user, 'name')",
                     "# ignore empty lines", "# TODO: skip empty lines", "a = x // b.c", "v = '1.2.3'", "model.eval()", "name = platform.system()", "from app import (", "return 'user.name'", "ok = value or False", "d.get('a')"),
            "a.js": ("const m = re.exec(text);", "import { sum } from './sum';", "const a = `${b}|${c}`;", "setTimeout(() => f(), 10);", "const p = path.join(a, 'b.json');",
                     "import React from 'react';", "// retry once, skip nothing", "const t = i18n('login.title');"),
            "a.go": ('\t"strings"', "return fmt.Errorf(\"a: %w\", err)"), "a.rs": ("let h = thread::spawn(f);", "#[derive(Debug)]"),
            "A.java": ("import java.util.List;", "@Override public void run() {}"), "a.rb": ("require 'json'", "puts \"a\""),
        }.items():
            self.assertAdded(None, path, lines)

    def test_missing_import_of_a_module_the_file_already_uses_accepted(self):
        self.assertReason(None, "a.py", "r = requests.get(u)\n", "import requests\nr = requests.get(u)\n")
        self.assertReason(None, "a.go", "x := http.StatusOK\n", 'import "net/http"\nx := http.StatusOK\n')

    def test_rust_tests_inside_a_source_file_are_left_to_a_human(self):
        before = "fn a() -> i32 { 1 }\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() { assert_eq!(a(), 2) }\n}\n"
        self.assertReason("test_changed", "src/lib.rs", before, before.replace("a(), 2", "a(), 1"))
        self.assertReason(None, "src/lib.rs", before, before.replace("{ 1 }", "{ 2 }"))

    def test_what_the_file_already_contains_does_not_block(self):
        before = f"import subprocess\nr = requests.get('{URL}')  # noqa\nsubprocess.run(['id'])\neval(x)\na = 1\n"
        self.assertReason(None, "a.py", before, before.replace("a = 1", "a = 2").replace("/v1", "/v2"))


class DeclaredVersionTest(GuardCase):
    PACKAGE = json.dumps({"name": "a", "version": "1.0.0", "engines": {"node": ">=20"}, "scripts": {"test": "jest --retries 1.0"},
                          "dependencies": {"x": "1.0.0", "y": "^2.1.0 || >=3 <4"}, "overrides": {"z": {"x": "1.0.0"}}, "jest": {"coverage": 80.5}}, indent=1) + "\n"
    PYPROJECT = ('[project]\nname = "a"\nversion = "1.0.0"\nrequires-python = ">=3.11"\ndependencies = ["x>=1.0", "y @ https://api.example/y-1.0.whl"]\n'
                 '[project.optional-dependencies]\ndev = ["z[a]~=2.0; python_version < \'3.13\'"]\n[tool.coverage.report]\nfail_under = 80.5\n')

    def test_version_of_a_declared_package_accepted(self):
        for path, before, old, new in (
            ("package.json", self.PACKAGE, '"y": "^2.1.0 || >=3 <4"', '"y": "^2.2.0 || >=3 <5"'),
            ("web/package.json", self.PACKAGE, '{\n   "x": "1.0.0"', '{\n   "x": "2.0.0-rc.1"'),
            ("pyproject.toml", self.PYPROJECT, "x>=1.0", "x>=1.4.2"), ("pyproject.toml", self.PYPROJECT, "~=2.0", "~=2.1"),
            ("requirements/dev.txt", "# x\nx[a]==1.0 ; python_version<'3.13'\n", "1.0", "1.1rc1"), ("constraints.txt", "x==1.0\n", "1.0", "1.1"),
            ("Cargo.toml", "[workspace.dependencies.x]\nversion = \"1\"\n", '"1"', '"2"'), ("go.mod", "require a.example/b v1.0.0 // indirect\n", "v1.0.0", "v1.2.0"),
            ("pom.xml", "<parent>\n<groupId>a</groupId>\n<artifactId>b</artifactId>\n<version>31.1-jre</version>\n</parent>\n", "31.1", "33.0"),
            ("build.gradle.kts", 'plugins { id("a.b") version "1.0" }\n', "1.0", "1.1"), ("Gemfile", 'gem "a", ">= 1.0", "< 2"\n', "< 2", "< 3"),
            ("Dockerfile.dev", "FROM --platform=linux/amd64 localhost:5000/a:1.0-slim AS b\n", "1.0", "1.1"), ("compose.yaml", "    image: 'a:1'\n", "a:1", "a:2"),
        ):
            self.assertIn(old, before)
            self.assertReason(None, path, before, before.replace(old, new))

    def test_any_other_number_rejected(self):
        for path, before, old, new in (
            ("package.json", self.PACKAGE, '"version": "1.0.0"', '"version": "1.0.1"'), ("package.json", self.PACKAGE, ">=20", ">=18"),
            ("package.json", self.PACKAGE, "--retries 1.0", "--retries 9.0"), ("package.json", self.PACKAGE, "80.5", "10.5"),
            ("pyproject.toml", self.PYPROJECT, 'version = "1.0.0"', 'version = "1.0.1"'), ("pyproject.toml", self.PYPROJECT, ">=3.11", ">=3.9"),
            ("pyproject.toml", self.PYPROJECT, "y-1.0", "y-1.1"), ("pyproject.toml", self.PYPROJECT, "'3.13'", "'3.12'"), ("pyproject.toml", self.PYPROJECT, "80.5", "10.5"),
            ("requirements.txt", "--index-url https://10.0.0.1/a\n", "10.0.0.1", "10.0.0.2"), ("requirements.txt", "a @ https://b.example/a-1.0.whl\n", "1.0", "1.1"),
            ("go.mod", "replace a.example/b => c.example/d v1.0.0\n", "1.0.0", "1.0.1"), ("go.mod", "go 1.24\n", "1.24", "1.25"),
            ("pom.xml", "<project>\n<artifactId>b</artifactId>\n<version>1.0</version>\n", "1.0", "1.1"), ("pom.xml", "<maven.compiler.release>17</maven.compiler.release>\n", "17", "8"),
            ("build.gradle", "minimum = 0.8\n", "0.8", "0.1"), ("Dockerfile", "FROM a:1\nENV A=1\n", "A=1", "A=2"), ("Dockerfile", "FROM a:1\nUSER 1000\n", "1000", "0"),
            ("compose.yaml", "image: a:1\nports: ['80:80']\n", "80:80", "81:80"), ("compose.yaml", "image: 10.0.0.1/a:1\n", "10.0.0.1", "10.0.0.2"),
        ):
            self.assertIn(old, before)
            self.assertReason("not_a_version", path, before, before.replace(old, new))

    def test_anything_but_a_number_rejected(self):
        for path, before, after in (
            ("package.json", self.PACKAGE, self.PACKAGE.replace('"^2.1.0 || >=3 <4"', '">=0.0.0"')), ("package.json", "{\n// c\n}\n", "{\n// d\n}\n"),
            ("requirements.txt", "a==1.0\n", "a==10.0.0.1\n"), ("requirements.txt", "a==1.0\n", "a==1.0.evil\n"), ("requirements.txt", "a==1.0\n", "a>=1.0\n"),
            ("requirements.txt", "a==1.0\n", "a==1.1  # b\n"), ("pyproject.toml", self.PYPROJECT, self.PYPROJECT + '[tool.uv]\nindex-url = "a"\n'),
            ("Dockerfile", "FROM a:1\n", "FROM a:1\nRUN b\n"), ("Dockerfile", "FROM a:1\n", "FROM a:1@sha256:" + "0" * 64 + "\n"), ("Dockerfile", "FROM a\n", "FROM a:1\n"),
            ("Gemfile", "gem 'a', '1.0'\n", "gem 'a', '1.0', path: '1.0'\n"),
        ):
            self.assertReason("not_a_version", path, before, after)


class RunningTimeTest(unittest.TestCase):
    def test_guard_stays_fast_on_large_text(self):
        units = ("a.", "a", "-", "a@", "a@a.", "://", "//a.", "host=", "host='a.", "import ", "from a import ", "import a, ", "exec(", "exec((", "eval()", "`", "# ", "# a", "# a-",
                 "// a:", "/*", "1.", "1", "1.0-", ">=1", "a>=1,", "'a:b:", "<version>", "<a.version>1", "<parent><groupId>", "FROM a:1 ", "image: a:", "gem 'a', ", "gem 'a', '1' ",
                 "\t", "\n", " ", "'", '"', "\\/", "requests.get(", "a.example/b v1.0.0 ", "@", "#[")
        paths = ("a.py", "a.rb", "requirements.txt", "go.mod", "Gemfile", "pom.xml", "build.gradle", "Dockerfile", "compose.yml", "package.json", "pyproject.toml")
        for unit in units:
            for head in ("", "import ", "exec(", "gem 'a', ", "FROM "):
                text = head + (unit * 10_000)[:10_000]
                for path in paths:
                    # Best of three: a busy machine must not fail the test, a quadratic pattern still does.
                    for _ in range(3):
                        start = time.process_time()
                        fixrules.refusal(path, text, text + "\nb")
                        spent = time.process_time() - start
                        if spent < 0.4:
                            break
                    self.assertLess(spent, 0.4, (unit, head, path))


if __name__ == "__main__":
    unittest.main()
