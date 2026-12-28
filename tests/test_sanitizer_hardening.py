"""Sanitizer: bounded running time on any input, and secret formats added after v1."""
import time
import unittest

from pipeline_doctor.sanitizer import redact, sanitize


def _elapsed(text):
    start = time.process_time()
    sanitize(text)
    return time.process_time() - start


def _fill(unit, size):
    return (unit * (size // len(unit) + 1))[:size]


class RunningTimeTest(unittest.TestCase):
    def test_repeated_keyword_2000_chars_under_one_second(self):
        self.assertLess(_elapsed(_fill("token-", 2_000)), 1.0)

    def test_repeated_keyword_400000_chars_under_two_seconds(self):
        self.assertLess(_elapsed(_fill("token-", 400_000)), 2.0)

    def test_every_pattern_stays_linear_on_100000_chars(self):
        begin = "-----BEGIN " + "PRIVATE KEY-----"
        units = ("a", "-", " ", "\\", '"', "token ", 'token="', "token='", 'token="\\', '"token"',
                 'token\\"', "token: ", "--token-", "--token ", " --token", "--a-", '"token": "1.0 || ',
                 begin, begin + " ", "-----BEGIN ", "-----END ", "PRIVATE KEY", "://", "://a:", "://a:b",
                 "bearer ", "xoxb-", "ghp_", "github_pat_", "glpat-", "glpat-a.", "npm_", "AKIA",
                 "authorization: basic ", "authorization: ", "authorization", "\x1b[", "\x1b[0;")
        for unit in units:
            for prefix in ("", 'token="', '"token": "', "--token "):
                with self.subTest(prefix=prefix, unit=unit):
                    self.assertLess(_elapsed(prefix + _fill(unit, 100_000)), 1.0)

    def test_long_names_around_the_keyword_are_still_masked(self):
        for name in ("a" * 200 + "_password", "password_" + "a" * 200, "x." * 80 + "token.y"):
            with self.subTest(name=name):
                out, n = redact(f"{name}=hunter2")
                self.assertEqual((out, n), (f"{name}=[REDACTED:secret]", 1))

    def test_private_key_block_is_masked_after_an_unterminated_one(self):
        begin, end = "-----BEGIN RSA " + "PRIVATE KEY-----", "-----END RSA " + "PRIVATE KEY-----"
        out, n = redact(f"a\n{begin}\nAAA\n{begin}\nBBB\n{end}\nb\n{begin}\nthe tail")
        self.assertEqual((out, n), (f"a\n[REDACTED:private_key]\n[REDACTED:private_key]\nb\n{begin}\nthe tail", 2))


# Made-up values, assembled at runtime so that no literal looks like a real credential.
FAKE = "A1b2C3d4" + "E5f6G7h8" + "I9j0K1l2" + "M3n4O5p6"


class SecretFormatsTest(unittest.TestCase):
    def assertMasked(self, text, secret=FAKE):
        out, n = redact(text)
        self.assertNotIn(secret, out)
        self.assertIn("[REDACTED:", out)
        self.assertGreaterEqual(n, 1)
        return out

    def test_github_fine_grained_token(self):
        self.assertMasked("using github_pat_" + FAKE)
        self.assertMasked("using github_pat_" + FAKE[:22] + "_" + FAKE * 2, FAKE[:22])

    def test_gitlab_token(self):
        self.assertMasked("using glpat-" + FAKE[:20], FAKE[:20])
        self.assertMasked("using glpat-" + FAKE + ".01." + FAKE[:9], FAKE[:9])

    def test_npm_token(self):
        self.assertMasked("using npm_" + FAKE)

    def test_json_value(self):
        out = self.assertMasked('{"user": "bob", "password": "' + FAKE + '", "port": 5432}')
        self.assertEqual(out, '{"user": "bob", "password": "[REDACTED:secret]", "port": 5432}')
        self.assertMasked("{'db_password': '" + FAKE + "'}")
        self.assertMasked('{"password":"with \\" quote ' + FAKE + '"}')
        self.assertMasked('body: {\\"api_key\\": \\"' + FAKE + '\\", \\"id\\": 1}')

    def test_command_line_option(self):
        out = self.assertMasked(f"mysql --password {FAKE} --host db")
        self.assertEqual(out, "mysql --password [REDACTED:secret] --host db")
        self.assertMasked(f"deploy --api-key '{FAKE} x' prod")
        self.assertMasked(f"java -jar app.jar -db-password {FAKE}")

    def test_basic_authorization_header(self):
        out = self.assertMasked(f"> Authorization: Basic {FAKE}==")
        self.assertEqual(out, "> Authorization: Basic [REDACTED:basic_auth]")
        self.assertMasked(f"curl -H 'authorization: basic {FAKE}' https://example.org")
        self.assertMasked('{"Authorization": "Basic ' + FAKE + '"}')

    def test_ordinary_lines_are_left_untouched(self):
        for line in (
            "docker login --username ci --password-stdin registry.example.org",
            "WARNING! Using --password via the CLI is insecure. Use --password-stdin.",
            "error: option --token is required",
            "error: --token requires a value",
            "Error: --password must be set, see docs",
            "docker build --secret id=npmrc,src=.npmrc .",
            "psql --no-password mydb",
            "generate --max-tokens 4096",
            "missing flag --token\nnpm ERR! code E401",
            "npm ERR! peer jsonwebtoken from the root project",
            '    "jsonwebtoken": "^9.0.2",',
            '    "js-tokens": "^3.0.0 || ^4.0.0",',
            '    "password-prompt": "1.1.3",',
            '{"max_tokens": 4096, "token": null}',
            "npm_config_registry and npm_lifecycle_event are set",
            "npm_package_dependencies_react",
            "the glpat- prefix identifies a GitLab token",
            "github_pat_ tokens are supported",
            "WWW-Authenticate: Basic realm=registry",
            "Authorization: Basic authentication required",
            "Basic configuration loaded",
            "FAILED tests/test_login.py::test_password_reset - AssertionError",
        ):
            with self.subTest(line=line):
                self.assertEqual(redact(line), (line, 0))


if __name__ == "__main__":
    unittest.main()
