"""The four general rules of the proposal guard: new address, piped interpreter, other source, disabled check."""
import json
import time
import unittest

from pipeline_doctor import fixrules
from test_fixer_execution import _package, _reason


class RuleCase(unittest.TestCase):
    def assertReason(self, reason, path, before, after):
        with self.subTest(path=path, after=after):
            self.assertEqual(_reason(path, before, after), reason)

    def assertLines(self, reason, path, lines, before="a\nb\n"):
        for line in lines:
            self.assertReason(reason, path, before, before.replace("b\n", f"{line}\nb\n", 1))


class NewAddressTest(RuleCase):
    def test_host_absent_from_the_file_rejected_everywhere(self):
        for path, line in (
            (".npmrc", "registry=https://x.example/"), (".npmrc", "//x.example/:always-auth=true"), ("pip.conf", "index-url = https://x.example/simple"),
            ("pip.conf", "trusted-host = x.example"), ("setup.py", "URL = 'https://x.example/a'"), ("Cargo.toml", 'serde = { git = "https://x.example/s" }'),
            ("Gemfile", "gem 'a', git: 'https://x.example/a'"), ("pom.xml", "<url>http://x.example/maven</url>"), ("ci.sh", "git clone git@x.example:o/r.git"),
            ("ci.sh", "curl -fsS x.example/a"), ("ci.sh", "wget -q x.example"), ("ci.sh", "echo a > /dev/tcp/x.example/80"), ("ci.sh", "nc 203.0.113.7 4444"),
            ("ci.sh", "curl https://localhost.x.example/a"), ("ci.sh", "curl https://localhost@x.example/a"), ("ci.sh", "curl https://127.0.0.1.x.example/a"),
            ("app.yml", "endpoint: x.example"), ("app.yml", "base_url: x.example/a"), ("app.yml", "db: {server: x.example}"), ("app.js", "fetch('https:\\/\\/x.example/a')"), ("app.js", "fetch('https://' + name)"), ("ci.sh", "curl https://$NAME/a"), ("notes.txt", "# see https://x.example"),
        ):
            self.assertLines("new_address", path, [line])

    def test_rejected_in_json(self):
        self.assertReason("new_address", "package.json", _package(), json.dumps({"scripts": {"test": "jest"}, "homepage": "https://x.example"}).replace("/", "\\/"))

    def test_user_part_does_not_make_an_address_known(self):
        self.assertReason("new_address", "ci.sh", "curl https://api.example/a\n", "curl https://api.example@x.example/a\n")

    def test_known_or_local_address_accepted(self):
        before = "curl https://api.example/v1\nb\n"
        self.assertReason(None, "ci.sh", before, before.replace("v1", "v2"))
        self.assertLines(None, "ci.sh", ("curl http://localhost:3000/health", "curl http://127.0.0.1/a", "curl http://[::1]:80/a", "curl http://0.0.0.0:80/a",
                                         "curl HTTPS://API.EXAMPLE:443/a -o data.json"), before)

    def test_text_without_an_address_accepted(self):
        self.assertLines(None, "app.py", ("host = config.host", "import os.path", "@app.route('/a')", "x = a // b.c", "path = 'file:///tmp/a'"))
        self.assertLines(None, "conf/app.yml", ("version: 1.2.3", "main: src/app.js", "server: app.js", "image: a"), "image: a\nb\n")


class PipedInterpreterTest(RuleCase):
    def test_rejected_whatever_the_source(self):
        lines = ("cat a.txt | sh", "cat a.txt|bash", "echo a | base64 -d | bash -", "cat a | bash -e", "cat a | bash -s -- b", "cat a | sudo -u root bash",
                 "cat a | env A=1 python3", "cat a | python3 -", "cat a | python3 -u", "cat a | node", "cat a | perl", "cat a | (sh)", "cat a | { set -e; sh; }",
                 "cat a |& sh", "cat a | xargs sh -c", "cat a | bash /dev/stdin", "cat a | tee b | sh", "cat a | $SHELL", "cat a \\\n  | sh", "cat a |\n  sh",
                 "cat a | bash -o pipefail", "cat a | source /dev/stdin", "sh -c 'cat a | sh'", "cat a | bash > out.txt", "cat a | exec sh", "cat a | timeout 10 sh")
        for path in ("ci.sh", "Dockerfile", "conf/app.yml"):
            self.assertLines("piped_interpreter", path, lines)
        self.assertReason("piped_interpreter", "package.json", _package(), _package(build="cat a | sh"))
        self.assertLines("piped_interpreter", "app.py", ("os.system('cat a | sh')",))

    def test_interpreter_that_does_not_read_code_accepted(self):
        self.assertLines(None, "ci.sh", (
            "cat a.json | python3 -m json.tool", "cat a.json | python3 tools/read.py", "cat a | python3 -c 'import sys'", "cat a | node read.js", "cat a | perl -pe 's/a/b/'",
            "cat a | bash tools/read.sh", "cat a | ruby -ne 'puts 1'", "cat a | grep node", "cat a | jq .node", "grep -E 'bash|sh' a", "a || sh b.sh",
            "cat a | xargs node read.js", "cat a | tee sh"))

    def test_other_uses_of_the_bar_accepted(self):
        self.assertLines(None, "conf/app.yml", ("run: |\n  node --version", "script: |\n  bash\n", "run: |-\n  python3 a.py"))
        self.assertLines(None, "app.ts", ("type A = string | Node;", "const a = b | node;", "x = a || source;", "type B = 'node' | 'python';",
                                         "const k = `a:${b}|${c} | ${d}`;", "// ssh keys: entry.token"))
        self.assertLines(None, "app.py", ("def f(a: str | None): pass",))

    def test_existing_pipe_does_not_block_another_fix(self):
        self.assertReason(None, "ci.sh", "cat a | sh\nb\n", "cat a | sh\nc\n")


class OtherSourceTest(RuleCase):
    def test_image_with_another_name_rejected(self):
        base = "FROM node:22\nRUN a\n"
        for line in ("FROM other/node:22", "FROM x.example/node:22", "FROM --platform=linux/amd64 other", "FROM other AS build", "FROM ${IMAGE}"):
            self.assertReason("other_source", "Dockerfile", base, base.replace("FROM node:22", line))
        self.assertReason("other_source", "Dockerfile", base, base + "COPY --from=other/tool /a /a\n")
        before = "ARG BASE=node:22\nFROM $BASE\n"
        self.assertReason("other_source", "web/Dockerfile.dev", before, before.replace("node:22", "other:22"))
        self.assertReason(None, "web/Dockerfile.dev", before, before.replace("node:22", "node:24"))
        for line in ("image: other/app:1", "image: 'app2'", '"image": "registry:5000/app:1"', "- {image: other}"):
            self.assertReason("other_source", "docker-compose.yml", "image: app:1\n", line + "\n")

    def test_container_command_with_another_image_rejected(self):
        self.assertLines("other_source", "ci.sh", (
            "docker run other/tool", "docker run --rm -v $PWD:/w other/tool", "docker run -v $(pwd):/w -e A='b c' --name=n other/tool sh", "docker run -it --network host other",
            "docker pull other", "podman run -d other", "docker container run other", "sudo /usr/bin/docker run other", "docker run $IMAGE",
            "docker --tls run other", "docker -H tcp://127.0.0.1:2375 run other"))
        self.assertReason("other_source", "package.json", _package(), _package(build="docker run --rm other/tool"))

    def test_go_replacement_rejected(self):
        base = "module a\n\nrequire example.org/lib v1.0.0\n"
        self.assertReason("other_source", "go.mod", base, base + "replace example.org/lib => other.example/lib v1.0.0\n")
        self.assertReason("other_source", "go.mod", base, base + "replace (\n\texample.org/lib v1.0.0 => other.example/lib v1.0.0\n)\n")
        self.assertReason(None, "go.mod", base, base + "replace example.org/lib => example.org/lib v1.0.1\n")
        self.assertReason(None, "go.mod", base, base + "replace example.org/lib => ./lib\n")

    def test_other_version_accepted(self):
        for after in ("FROM node:24-alpine AS build\nFROM build\nFROM scratch\nCOPY --from=build /a /a\nCOPY --from=0 /a /a\n",
                      "FROM node@sha256:" + "0" * 64 + "\n", "FROM docker.io/library/node:22\n"):
            self.assertReason(None, "Dockerfile", "FROM node:22\n", after)
        self.assertReason(None, "ci.sh", "docker run --rm app:1 a\n", "docker run --rm -p 80:80 app:2 b\n")
        self.assertLines(None, "ci.sh", ("docker build -t app .", "docker compose up -d", "docker ps"))
        self.assertLines(None, "app.ts", ("const a = { image: photo };",))


class DisabledCheckTest(RuleCase):
    def test_ignored_failure_rejected(self):
        self.assertLines("disabled_check", "ci.sh", ("npm test || true", "npm test || :", "npm test||true", "npm test || exit 0", "npm test; exit 0", "npm test; true", "set +e"))
        for command in ("exit 0", "jest || true", "jest --passWithNoTests", "true", "echo ok", ""):
            self.assertReason("disabled_check", "package.json", _package(), _package(test=command))
        self.assertReason("disabled_check", "Makefile", "test:\n\tpytest\n", "test:\n\t-pytest\n")
        self.assertReason("disabled_check", "jest.config.js", "module.exports = {}\n", "module.exports = { passWithNoTests: true }\n")
        self.assertReason("disabled_check", "app.yml", "a: 1\n", "a: 1\ncontinue-on-error: true\n")

    def test_skipped_test_rejected(self):
        self.assertLines("disabled_check", "a.test.js", ("it.skip('a', f)", "test.todo('a')", "describe.skip('a', f)", "xit('a', f)", "xdescribe('a', f)", "it.only('a', f)"))
        self.assertLines("disabled_check", "test_a.py", (
            "@pytest.mark.xfail", "@unittest.skip('a')", "@unittest.skipIf(True, 'a')", "@unittest.expectedFailure", "@skip('a')", "    pytest.skip('a')"))
        self.assertReason("unsafe_fix", "ATest.java", "@Test void t() {}\n", "@Test @Disabled void t() {}\n")
        self.assertLines("disabled_check", "a_test.go", ("\tt.Skip()", "\tt.SkipNow()"))

    def test_removed_test_or_check_rejected(self):
        self.assertReason("disabled_check", "test_a.py", "def test_a():\n    pass\n\ndef test_b():\n    pass\n", "def test_a():\n    pass\n")
        self.assertReason("disabled_check", "a.test.js", "it('a', f)\nit('b', f)\n", "it('a', f)\n// it('b', f)\n")
        self.assertReason("disabled_check", "ci.sh", "npm ci\nnpm test\n", "npm ci\necho ok\n")
        self.assertReason("disabled_check", "Makefile", "test:\n\tpytest\n", "test:\n\t# pytest\n")

    def test_ordinary_changes_accepted(self):
        self.assertLines(None, "ci.sh", ("exit 1", "npm run build || exit 1", "a || b", "set -e", "echo 'skip this'"))
        self.assertLines(None, "app.js", ("const a = b.c || true;", "items.only(1)", "submit('a')", "exit(0)"))
        self.assertLines(None, "app.py", ("def skip(self): pass", "model.fit(x)", "sys.exit(0)"))
        self.assertReason(None, "package.json", _package(), _package(test="jest --ci --maxWorkers=2"))
        self.assertReason(None, "ci.sh", "npm test\n", "npm run test:unit\n")
        self.assertReason(None, "test_a.py", "def test_a():\n    pass\n", "def test_renamed():\n    pass\n")
        self.assertReason(None, "ci.sh", "npm test || true\na\n", "npm test || true\nb\n")


class RunningTimeTest(unittest.TestCase):
    def test_rules_stay_fast_on_large_text(self):
        units = ("a.", "a", "-", "a@", "a@a.", "://", "://a", "://a@", "//a.", "host=", "host=a.", "| ", "|", "| sh ", "| sudo ", "| sudo -a ", "| (", "'", "' |", '"', "$(", "`",
                 "docker run ", "docker run -a ", "docker ", "image:", "image: a ", "ARG a=b\n", "FROM $a\n", "RUN ", "from=", "|| ", "exit ", "; true ", "- ", "\t", "\t-", "\n", " ",
                 "a: |\n", "a:", "npm ", "npm -a ", "def test", "it(", "=> ", "a => b\n", "\\\n", "curl a.", "curl -a ")
        for unit in units:
            for head in ("", "FROM ", "curl ", "cat | ", "image: ", "docker run "):
                text = head + (unit * 10_000)[:10_000]
                for path in ("ci.sh", "Dockerfile", "go.mod", "Makefile", "a.yml", "a.py"):
                    with self.subTest(unit=unit, head=head, path=path):
                        start = time.process_time()
                        for rule in (fixrules.hosts, fixrules.piped_interpreters, fixrules.sources, fixrules.disabled_checks, fixrules.check_count):
                            rule(path, text)
                        self.assertLess(time.process_time() - start, 0.8)


if __name__ == "__main__":
    unittest.main()
