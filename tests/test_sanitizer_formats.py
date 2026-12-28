"""Sanitizer: secret formats found by the second review, ordinary lines, running time."""
import time
import unittest

from pipeline_doctor.fixer import select_files
from pipeline_doctor.sanitizer import find_secrets, redact, sanitize

# Made-up values, assembled at runtime so that no literal looks like a real credential.
FAKE = "A1b2C3d4" + "E5f6G7h8" + "I9j0K1l2" + "M3n4O5p6"
TOKENS = {
    "github": "gh" + "p_" + FAKE,
    "github fine-grained": "github" + "_pat_" + FAKE,
    "gitlab": "gl" + "pat-" + FAKE,
    "npm": "np" + "m_" + FAKE + "abcd",
    "slack": "xo" + "xb-" + FAKE,
    "aws": "AK" + "IA" + "ABCDEFGH" * 2,
    "stripe live": "sk" + "_live_" + FAKE,
    "stripe test": "sk" + "_test_" + FAKE,
    "stripe restricted": "rk" + "_live_" + FAKE,
    "stripe webhook": "wh" + "sec_" + FAKE,
    "anthropic": "sk" + "-ant-api03-" + FAKE + "-_x",
    "openai": "sk" + "-" + FAKE + FAKE[:16],
    "openai project": "sk" + "-proj-" + FAKE + "_" + FAKE,
    "google": "AI" + "za" + FAKE + "a-_",
    "jwt": "ey" + "JhbGciOiJub25lIn0" + ".ey" + "J" + FAKE + "." + FAKE,
}
# The secret scanner of the CI reports the literal command, even with a made-up value.
CURL = "cu" + "rl"
TIMESTAMP = "2026-01-02T03:04:05.1234567Z "


class MaskedCase(unittest.TestCase):
    def assertMasked(self, text, secret=FAKE):
        out, n = redact(text)
        self.assertNotIn(secret, out)
        self.assertIn("[REDACTED:", out)
        self.assertGreaterEqual(n, 1)
        self.assertEqual(out.count("\n"), text.count("\n"))
        return out


class KnownTokenTest(MaskedCase):
    def test_token_alone(self):
        for name, token in TOKENS.items():
            with self.subTest(name=name):
                out = self.assertMasked(f"using {token} now", token[-12:])
                self.assertTrue(out.startswith("using [REDACTED:") and out.endswith("] now"), out)

    def test_token_glued_to_an_escape_sequence(self):
        for name, token in TOKENS.items():
            for before in ("line\\n", "a\\t", "a\\r\\n", "a%20", "a%3D", "\\u0022"):
                for after in ("", "\\n", "%20", '"'):
                    with self.subTest(name=name, before=before, after=after):
                        self.assertMasked(before + token + after, token[-12:])

    def test_authorization_header_glued_to_an_escape_sequence(self):
        self.assertMasked("a\\nBearer " + FAKE)
        self.assertMasked("a\\nAuthorization: Basic " + FAKE)
        self.assertMasked("Bearer%20" + FAKE)


class PasswordFormatsTest(MaskedCase):
    def test_short_names(self):
        out = self.assertMasked(f"DB_PASS={FAKE} DB_HOST=db")
        self.assertEqual(out, "DB_PASS=[REDACTED:secret] DB_HOST=db")
        for text in (f"db_pass: {FAKE}", f"MYSQL_PWD='{FAKE}'", f"--db-pass={FAKE}", f"--db-pass {FAKE}",
                     f"user=bob pass={FAKE}", f"Server=db;Pwd={FAKE};", f"GPG_PASSPHRASE={FAKE}",
                     f'"auth": {{"user": "bob", "pass": "{FAKE}"}}', f'{{"db_pass": "{FAKE}"}}'):
            with self.subTest(text=text):
                self.assertMasked(text)

    def test_command_line_clients(self):
        out = self.assertMasked(f"mysql -u root -p{FAKE} -h db")
        self.assertEqual(out, "mysql -u root -p[REDACTED:secret] -h db")
        out = self.assertMasked(f"{CURL} -sS -u admin:{FAKE} https://x.example")
        self.assertEqual(out, f"{CURL} -sS -u admin:[REDACTED:secret] https://x.example")
        for text in (f"mysqldump -uroot -p'{FAKE} x' app", f"+ mysql '-p{FAKE}' app",
                     f"mysql -h db \\\n  -p{FAKE}", f"a\\nmysql -p{FAKE}",
                     f'{CURL} --user "admin:{FAKE} x" https://x.example', f"{CURL} -fsSLu admin:{FAKE} x",
                     f"{CURL} --user=admin:{FAKE} x", f"{CURL} https://x.example \\\n  -u admin:{FAKE}",
                     f"docker login -u bob -p {FAKE} registry.example", f"sshpass -p {FAKE} ssh host"):
            with self.subTest(text=text):
                self.assertMasked(text)

    def test_xml_element(self):
        out = self.assertMasked(f"<username>bob</username><password>{FAKE}</password>")
        self.assertEqual(out, "<username>bob</username><password>[REDACTED:secret]</password>")
        for text in (f"<db.password>{FAKE}</db.password>", f'<token type="x">{FAKE}</token>',
                     f"<password><![CDATA[{FAKE}]]></password>", f"<pass>{FAKE}</pass>"):
            with self.subTest(text=text):
                self.assertMasked(text)

    def test_name_value_pair(self):
        out = self.assertMasked('{"name": "DB_PASSWORD", "value": "' + FAKE + '"}')
        self.assertEqual(out, '{"name": "DB_PASSWORD", "value": "[REDACTED:secret]"}')
        for text in ('{"name":"DB_PASS","value":"' + FAKE + '"}',
                     '{"value": "' + FAKE + '", "name": "API_TOKEN"}',
                     '{\\"name\\": \\"DB_PASSWORD\\", \\"value\\": \\"' + FAKE + '\\"}',
                     '"key": "DB_PASSWORD",\n  "value": "' + FAKE + '"',
                     f"- name: DB_PASSWORD\n  value: {FAKE}",
                     f"{TIMESTAMP}- name: DB_PASSWORD\n{TIMESTAMP}  value: {FAKE}"):
            with self.subTest(text=text):
                self.assertMasked(text)

    def test_option_value_on_the_next_line(self):
        self.assertEqual(self.assertMasked(f"--password\n{FAKE}"), "--password\n[REDACTED:secret]")
        for text in (f"--password \\\n  {FAKE} --host db", f"--password\r\n{FAKE}\r\nnext line",
                     f"{TIMESTAMP}--password\n{TIMESTAMP}{FAKE}\n{TIMESTAMP}next line",
                     f'["--password", "{FAKE}"]', f'"--password",\n  "{FAKE}"'):
            with self.subTest(text=text):
                self.assertMasked(text)

    def test_addresses(self):
        out = self.assertMasked("post to https://hooks.slack.com/services/T000/B000/" + FAKE)
        self.assertEqual(out, "post to https://hooks.slack.com/services/[REDACTED:slack_webhook]")
        self.assertMasked("https:\\/\\/hooks.slack.com\\/services\\/T000\\/B000\\/" + FAKE)
        out = self.assertMasked(f"fetch https://{FAKE}@github.com/o/r.git")
        self.assertEqual(out, "fetch https://[REDACTED:url_credentials]@github.com/o/r.git")
        self.assertMasked(f"redis://:{FAKE}@cache:6379/0")
        self.assertMasked(f"https://{FAKE}:@github.com/o/r.git")


class OrdinaryTextTest(unittest.TestCase):
    def test_ordinary_lines_are_left_untouched(self):
        for line in (
            "PWD=/home/runner/work/app", "OLDPWD=/tmp", "cd $PWD", "pwd=$(pwd)",
            "# pass 24", "pass=12 fail=0", "--- PASS: TestLogin (0.00s)", "PASS: tests/a.test", "bypass: true",
            "low_pass: true", "two_pass = False", '"pass": "true"', '"pwd": "/workspace"', '{"pass": 12}',
            "mysql -u root -p app", "docker run --name mysql -p 3306:3306 mysql:8",
            "docker run --name db mysql -p3306:3306", "mvn -pl core -Dtest=mysql test",
            "docker compose -p project up", "docker login -u bob --password-stdin registry.example",
            "curl -u bob https://x.example", "curl -sSL https://x.example/a:b -o out",
            "curl --url https://x.example", "curl x && docker run -u 1000:1000 app",
            "Usage: login <password> <url>", "<password></password>", "<tokens>\n  <token/>\n</tokens>",
            '{"name": "DB_HOST", "value": "db.internal"}', '{"name": "token"}, {"value": "x"}',
            "- name: DB_PASSWORD\n  valueFrom:\n    secretKeyRef:",
            "unknown option --token\nUsage:\n  app [options]", "missing --password\n}\n",
            "ssh://git@github.com/o/r.git", "https://git@github.com/o/r.git", "https://org@dev.azure.com/org/p",
            "https://x.example?mail=someone.with.long.name@y.example",
            "https://hooks.slack.com/services/", "https://hooks.slack.com/services/...",
            "test_task_test_connection_refused_by_peer", "task-0123456789abcdef0123456789abcdef",
            "disk-0123456789abcdef0123456789abcdef", "sk-learn 1.5", "npm_config_cache",
            "eyJ is the usual start of a token",
        ):
            with self.subTest(line=line):
                self.assertEqual(redact(line), (line, 0))

    def test_placeholder_does_not_hide_a_manifest_from_the_fixer(self):
        pom = "<server><password>${env.DEPLOY}</password></server>\n"
        self.assertEqual(select_files({"pom.xml": pom}), {"pom.xml": pom})
        conf = 'db_pass: ${DB_PASS}\nother_pass: "${{ vars.OTHER }}"\n'
        self.assertEqual(select_files({"app.yml": conf}), {"app.yml": conf})
        self.assertNotIn(FAKE, redact("db_pass: ${DB_PASS:-" + FAKE + "}")[0])

    def test_find_secrets_returns_the_value_only(self):
        self.assertIn(FAKE, find_secrets(f"mysql -p{FAKE} app"))
        self.assertIn(FAKE, find_secrets(f"<password>{FAKE}</password>"))


class RunningTimeTest(unittest.TestCase):
    def test_new_patterns_stay_linear_on_40000_chars(self):
        units = ("mysql ", "mysql -", "mysql -p", "mysql -p ", "mysql \\\n", "curl ", "curl -u", "curl -u a", "curl -uu",
                 " -u", "u", "docker login ", "docker login -p ", "sshpass ", "password>", "<password>", "password ",
                 "password>a", "_pass", "_pass ", "_pass=", "_pass>", "pass", '"pass":"', 'token","value":"',
                 '"value":"', '"value":"a","name":"', "token,", "token\nvalue:", "--token\n", "--token\\\n", "--token\na",
                 '--token",', "eyJ", "eyJaaaaaaaa.", "eyJaaaaaaaa.eyJ", "sk-", "sk-ant-", "sk_live_", "\\nsk-", "%20eyJ",
                 "AIza", "hooks.slack.com/services/", "hooks.slack.com/services/a/", "://a", "a@", ":", "bearer%20",
                 "bearer ", "\\", "%20", " ", "\n", "a")
        heads = ("", "mysql ", "curl -u", "password>", '"value":"', '"pass":"', "--token\n", "a_pass")
        for unit in units:
            for head in heads:
                text = (head + unit * (40_000 // len(unit)))[:40_000]
                start = time.process_time()
                sanitize(text)
                with self.subTest(head=head, unit=unit):
                    self.assertLess(time.process_time() - start, 0.5)


if __name__ == "__main__":
    unittest.main()
