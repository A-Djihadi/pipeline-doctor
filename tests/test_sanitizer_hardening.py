"""Sanitizer: bounded running time on any input, and secret formats added after v1."""
import time
import unittest

from pipeline_doctor.sanitizer import redact, sanitize


def _elapsed(text):
    start = time.perf_counter()
    sanitize(text)
    return time.perf_counter() - start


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
            for prefix in ("", "token", 'token="', '"token": "', "--token ", "authorization: basic ",
                           "glpat-", "://a:", "-----BEGIN "):
                with self.subTest(prefix=prefix, unit=unit):
                    self.assertLess(_elapsed(prefix + _fill(unit, 100_000)), 1.0)

    def test_long_names_around_the_keyword_are_still_masked(self):
        for name in ("a" * 200 + "_password", "password_" + "a" * 200, "x." * 80 + "token.y"):
            with self.subTest(name=name):
                out, n = redact(f"{name}=hunter2")
                self.assertEqual((out, n), (f"{name}=[REDACTED:secret]", 1))

    def test_private_key_block_is_masked_after_an_unterminated_one(self):
        begin, end = "-----BEGIN RSA " + "PRIVATE KEY-----", "-----END RSA " + "PRIVATE KEY-----"
        out, n = redact(f"a\n{begin}\nAAA\n{begin}\nBBB\n{end}\nb\n{begin}\ntail")
        self.assertEqual((out, n), (f"a\n[REDACTED:private_key]\nb\n{begin}\ntail", 1))


if __name__ == "__main__":
    unittest.main()
