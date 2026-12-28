"""Sanitizer: token formats known to gitleaks 8.30.1, secrets it does not cover, ordinary lines."""
import json
import time
import unittest

from pipeline_doctor.fixer import select_files
from pipeline_doctor.sanitizer import find_secrets, redact, sanitize


def chars(n, alphabet="Ab3dE6gH1jK4mN7pQ2sT5vW8xY0zC9f"):
    """Made-up value of `n` characters, built at runtime: no literal here looks like a credential."""
    return (alphabet * (n // len(alphabet) + 1))[:n]


def hexa(n):
    return chars(n, "3f9a0c7be15d28640ab7")


def upper(n):
    return chars(n, "K7QX2MB4ZT6WN3PV5RJ")


def lower(n):
    return chars(n, "k7qx2mb4zt6wn3pv5rj")


# (first half of the prefix, second half, rest), lengths taken from the rules of gitleaks 8.30.1.
TOKENS = [
    ("A", "3-", f"{upper(6)}-{upper(11)}-{upper(5)}-{upper(5)}-{upper(5)}"),
    ("A", "3-", f"{upper(6)}-{upper(6)}-{upper(5)}-{upper(5)}-{upper(5)}-{upper(5)}"),
    ("ops_", "eyJ", chars(250)), ("p8", "e-", lower(32)), ("AGE-SECRET", "-KEY-1", upper(58)), ("LT", "AI", chars(20)),
    ("AK", "Cp", chars(69)), ("cm", "Vmd", chars(59)), ("ATA", "TT3", chars(186)),
    ("authress", "_", f"{lower(12)}.{lower(5)}.acc_{lower(12)}.{lower(40)}"),
    ("AK", "IA", upper(16)), ("AS", "IA", upper(16)), ("AB", "IA", upper(16)), ("AC", "CA", upper(16)), ("A3", "TK", upper(16)),
    ("AB", "SK", chars(109)), ("bedrock-", "api-key-", "YmVkcm9jay5h" + "bWF6b25hd3MuY29t"), ("4b", "1d", chars(38)),
    ("CLO", "JARS_", lower(60)), ("v1", ".0-", f"{hexa(24)}-{hexa(146)}"), ("da", "pi", hexa(32)),
    ("doo", "_v1_", hexa(64)), ("dop", "_v1_", hexa(64)), ("dor", "_v1_", hexa(64)), ("dp", ".pt.", lower(43)),
    ("duffel", "_test_", lower(43)), ("dt0", "c01.", f"{lower(24)}.{lower(64)}"), ("EZ", "AK", lower(54)), ("EZ", "TK", lower(54)),
    ("EA", "AC", lower(100)), ("FLWSECK", "_TEST-", hexa(12)), ("FLWSECK", "_TEST-", hexa(32) + "-X"), ("FLWPUBK", "_TEST-", hexa(32) + "-X"),
    ("fo", "1_", chars(43)), ("fm", "1a_", chars(100)), ("fm", "2_", chars(100)), ("fio", "-u-", lower(64)), ("AI", "za", chars(35)),
    ("gh", "p_", chars(36)), ("gh", "o_", chars(36)), ("gh", "u_", chars(36)), ("gh", "s_", chars(36)), ("gh", "r_", chars(36)),
    ("github", "_pat_", chars(82)), ("gl", "pat-", chars(20)), ("gl", "pat-", f"{chars(27)}.{lower(9)}"), ("gl", "cbt-", f"64_{chars(20)}"),
    ("gl", "dt-", chars(20)), ("gl", "ffct-", chars(20)), ("gl", "ft-", chars(20)), ("gl", "imt-", chars(25)), ("gl", "agent-", chars(50)),
    ("gl", "oas-", chars(64)), ("gl", "ptt-", hexa(40)), ("GR13", "48941", chars(20)), ("gl", "rt-", chars(20)),
    ("gl", "rt-t1_", f"{chars(27)}.{lower(9)}"), ("gl", "soat-", chars(20)), ("_gitlab", "_session=", lower(32)),
    ("eyJ", "rIjoi", chars(70)), ("gl", "c_", chars(32)), ("gl", "sa_", f"{chars(32)}_{hexa(8)}"),
    ("pa", "t.", f"{chars(22)}.{hexa(24)}.{chars(20)}"), ("HRKU", "-AA", chars(58)), ("h", "f_", chars(34, "kqxmbztwnpvrj")),
    ("api", "_org_", chars(34, "kqxmbztwnpvrj")), ("ic", "o-", chars(32)), ("s-s4", "t2ud-", hexa(64)), ("lin", "_api_", lower(40)),
    ("nt", "n_", "12345678901" + chars(35)), ("np", "m_", lower(36)), ("AP", "I-", upper(26)),
    ("sk-ant", "-api03-", chars(93) + "AA"), ("sk-ant", "-admin01-", chars(93) + "AA"),
    ("sk-pr", "oj-", chars(58) + "T3Blbk" + "FJ" + chars(58)), ("s", "k-", chars(20) + "T3Blbk" + "FJ" + chars(20)),
    ("sha", "256~", chars(43)), ("pp", "lx-", chars(48)), ("pscale", "_tkn_", chars(32)), ("pscale", "_oauth_", chars(32)),
    ("pscale", "_pw_", chars(32)), ("PM", "AK-", f"{hexa(24)}-{hexa(34)}"), ("pn", "u_", chars(36)), ("pu", "l-", hexa(40)),
    ("pypi", "-AgEIcHlwaS5vcmc", chars(50)), ("rd", "me_", lower(70)), ("ruby", "gems_", hexa(48)), ("tk", "-us-", chars(48)),
    ("S", "G.", chars(66)), ("xkey", "sib-", f"{hexa(64)}-{lower(16)}"), ("sntr", "ys_eyJpYXQiO", chars(60) + "LCJyZWdpb25fdXJs" + chars(20) + "_" + chars(43)),
    ("sntr", "yu_", hexa(64)), ("sm", "_aat_", chars(16)), ("sm", "_pat_", chars(16)), ("sm", "_sat_", chars(16)),
    ("shippo", "_live_", hexa(40)), ("shp", "at_", hexa(32)), ("shp", "ca_", hexa(32)), ("shp", "pa_", hexa(32)), ("shp", "ss_", hexa(32)),
    ("xa", "pp-1-", f"{upper(11)}-1234567890-{lower(32)}"), ("xo", "xb-", f"12345678901-12345678901-{chars(24)}"),
    ("xo", "xe-1-", upper(146)), ("xo", "xo-", f"12-34-56-{hexa(20)}"), ("xo", "xp-", f"12345678901-12345678901-12345678901-{hexa(32)}"),
    ("sg", "p_", hexa(40)), ("sg", "p_local_", hexa(40)), ("EA", "AA", chars(22)), ("sq0", "atp-", chars(22)),
    ("sk", "_test_", chars(10)), ("rk", "_prod_", chars(30)), ("S", "K", hexa(32)), ("hv", "b.", chars(138)), ("hv", "s.", chars(90)),
    ("s", ".", lower(24)),
]
# No prefix: only the start of the value stays visible.
UNPREFIXED = [f"ab~8{'Q'}~" + chars(31), lower(14) + ".atlas" + "v1." + chars(60), chars(6) + "_" + chars(29) + "_m" + "mk"]
FAKE = chars(32)
KEY_BEGIN, KEY_END = ("-----" + word + " RSA PRIVATE " + "KEY-----" for word in ("BEGIN", "END"))
TIMESTAMP = "2026-01-02T03:04:05.1234567Z "


class KnownFormatsTest(unittest.TestCase):
    def test_every_format_is_masked(self):
        for first, second, rest in TOKENS:
            token = first + second + rest
            for text in (f"using {token} now", f'"{token}"', f"line\\n{token}\\n", f"x%3D{token}", f"({token})"):
                with self.subTest(prefix=first + second, text=text[:12]):
                    out, n = redact(text)
                    self.assertNotIn(rest[:10], out)
                    self.assertNotIn(rest[-6:], out)
                    self.assertEqual(n, 1)

    def test_formats_without_a_prefix(self):
        for token in UNPREFIXED:
            with self.subTest(token=token[:8]):
                self.assertNotIn(token[-20:], redact(f"using {token} now")[0])

    def test_find_secrets_lists_the_tokens(self):
        token = "gl" + "dt-" + chars(20)
        self.assertIn(token, find_secrets(f"using {token} now"))

    def test_words_that_look_like_a_prefix(self):
        for line in (
            "hf_hub_download failed: 404", "API-VERSION: 2026-01-01", "SG.1 rack unreachable", "s.getOwnPropertyDescriptor;",
            "commit " + hexa(40), "sha256:" + "4b1d" + hexa(60), "sha512-" + chars(86) + "==", "pip install hf_transfer",
            "xapp-config-loader started", "sm_pattern_matching_engine_v2", "compat.version.check", "dapihelper", "SKIPPED 3 tests",
            "task_sk_test_connection", "npm_lifecycle_event=test", "the _mmk suffix", "v1.0-rc.1",
        ):
            with self.subTest(line=line):
                self.assertEqual(redact(line), (line, 0))


class NamedSecretTest(unittest.TestCase):
    def assertMasked(self, text, expected=None):
        out, _ = redact(text)
        self.assertNotIn(FAKE[:12], out)
        self.assertEqual(out.count("\n"), text.count("\n"))
        if expected is not None:
            self.assertEqual(out, expected)

    def test_uppercase_key_names(self):
        self.assertMasked(f"ALGOLIA_ADMIN_KEY={FAKE} next", "ALGOLIA_ADMIN_KEY=[REDACTED:secret] next")
        for text in (f"  ENCRYPTION_KEY: {FAKE}", f'export SIGNING_KEY="{FAKE}"', json.dumps({"SIGNING_KEY": FAKE}),
                     json.dumps(json.dumps({"SIGNING_KEY": FAKE}))):
            with self.subTest(text=text):
                self.assertMasked(text)

    def test_azure_npm_and_docker(self):
        self.assertMasked(f"AccountName=a;AccountKey={FAKE}==;EndpointSuffix=x", "AccountName=a;AccountKey=[REDACTED:secret];EndpointSuffix=x")
        self.assertMasked(f"SharedAccessKeyName=root;SharedAccessKey={FAKE}=")
        self.assertMasked(f"//registry.example/:_auth={FAKE}")
        self.assertMasked(json.dumps({"auths": {"r.example": {"auth": FAKE}}}))
        self.assertMasked(json.dumps(json.dumps({"auth": FAKE})))

    def test_password_lists(self):
        self.assertMasked(json.dumps({"password": [FAKE, FAKE]}), '{"password": ["[REDACTED:secret]", "[REDACTED:secret]"]}')
        self.assertMasked(f"password:\n  - {FAKE}\n  - {FAKE}\nuser: bob",
                          "password:\n  - [REDACTED:secret]\n  - [REDACTED:secret]\nuser: bob")
        for text in (json.dumps({"db_password": [FAKE]}, indent=2), f"passwords: [{FAKE}, {FAKE}]",
                     f"{TIMESTAMP}password:\n{TIMESTAMP}  - {FAKE}\n", f'"db_pass": ["{FAKE}"]'):
            with self.subTest(text=text):
                self.assertMasked(text)

    def test_authorization_header_with_any_scheme(self):
        self.assertMasked(f"curl -H 'Authorization: token {FAKE}' https://x.example",
                          "curl -H 'Authorization: token [REDACTED:authorization]' https://x.example")
        for text in (f"Authorization: ApiKey {FAKE}", f"authorization: {FAKE}", json.dumps({"Authorization": f"Token {FAKE}"}),
                     f'Authorization: Digest username="bob", response="{FAKE}"', f"> Authorization: AWS4-HMAC-SHA256 Credential=a, Signature={FAKE}"):
            with self.subTest(text=text):
                self.assertMasked(text)

    def test_private_key_without_its_last_line(self):
        self.assertMasked(f"a\n{KEY_BEGIN}\n{FAKE}{FAKE}\n{FAKE}\nexit 1".replace("\n", "\\n"), "a\\n[REDACTED:private_key]\\nexit 1")
        out, n = redact(f"{TIMESTAMP}{KEY_BEGIN}\n{TIMESTAMP}Proc-Type: 4,ENCRYPTED\n{TIMESTAMP}\n{TIMESTAMP}{FAKE}{FAKE}\n{TIMESTAMP}{FAKE}\n{TIMESTAMP}exit 1")
        self.assertEqual((out, n), (f"{TIMESTAMP}[REDACTED:private_key]\n{TIMESTAMP}exit 1", 1))

    def test_unfinished_key_does_not_hide_the_log_up_to_the_next_key(self):
        out, n = redact(f"{KEY_BEGIN}\n{FAKE}{FAKE}\nuseful line\n{KEY_BEGIN}\n{FAKE}\n{KEY_END}\nend")
        self.assertEqual((out, n), ("[REDACTED:private_key]\nuseful line\n[REDACTED:private_key]\nend", 2))

    def test_ordinary_lines(self):
        for line in (
            "tokenizer=bert-base-uncased", "max_tokens: 4096", '"max_tokens": 4096,', "tokens_used=812 cost=0", "Tokenizing: done",
            "CACHE_KEY=Linux-node-22-3f2a9c0b7d5e4f1a", "FOREIGN_KEY=user_identifier", "PRIMARY_KEY: identifier", "SSH_KEY_PATH=/home/runner/.ssh/id",
            "DEPLOY_KEY: /home/runner/.ssh/id_ed25519", "SIGNING_KEY: ${{ vars.SIGNING_KEY }}", "SIGNING_KEY=$SIGNING_KEY_FILE",
            "SIGNING_KEY = process.env.SIGNING_KEY", "SOME_KEY: true", "ANALYSIS_KEY: .github/workflows/codeql.yml:analyze",
            '"auth": "required"', "basic_auth=false", "Authorization: missing header", "Authorization: token $GITHUB_TOKEN",
            "password:\n  - name: DB\n    value: x", '"password": [true, 12]', f"expected {KEY_BEGIN}", "steps:\n  - checkout",
        ):
            with self.subTest(line=line):
                self.assertEqual(redact(line), (line, 0))

    def test_ordinary_manifest_is_still_offered_to_the_fixer(self):
        text = "SIGNING_KEY = os.environ.get('SIGNING_KEY')\nMAX_TOKENS: 4096\n"
        self.assertEqual(select_files({"settings.py": text}), {"settings.py": text})


class RunningTimeTest(unittest.TestCase):
    def test_new_patterns_stay_linear(self):
        units = [first + second for first, second, _ in TOKENS] + [
            "\\", "\t", " ", "\\n", "\n", "a ", "a/", "=", '="', "_KEY", "_KEY=", "_KEY: a.", "a.", "authorization:", "authorization: a ", "_auth=",
            '"auth":', "accountkey=", "password:", "password:[", 'password:["', "password: [a, ", "password:\n- ", "\n- ", "- a\n", '","', "tokens",
            "tokens ", KEY_BEGIN, KEY_BEGIN + "\n", KEY_BEGIN + " ", "eyJ" + "a" * 8 + "."]
        heads = ("", KEY_BEGIN, KEY_BEGIN + "\n", "password:", "password:[", "password:\n- a", "authorization:", "authorization: a", "_KEY=", '"auth":"', "eyJ")
        size = 30_000
        for unit in dict.fromkeys(units):
            for head in heads:
                text = (head + unit * (size // len(unit) + 1))[:size]
                start = time.process_time()
                sanitize(text)
                with self.subTest(head=head, unit=unit):
                    self.assertLess(time.process_time() - start, 0.4)


if __name__ == "__main__":
    unittest.main()
