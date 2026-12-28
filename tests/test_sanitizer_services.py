"""Sanitizer: token formats that gitleaks does not know alone, and encrypted tokens (JWE)."""
import time
import unittest

from pipeline_doctor.sanitizer import redact, sanitize
from test_sanitizer_formats import FAKE, MaskedCase

# Made-up values, assembled at runtime so that no literal looks like a real credential.
HEX = "0123456789abcdef" * 4
UUID = "-".join((HEX[:8], HEX[:4], HEX[:4], HEX[:4], HEX[:12]))
AN43 = FAKE + FAKE[:11]
TOKENS = {
    "docker hub": ("dckr" + "_pat_" + FAKE[:27], "dckr" + "_oat_" + FAKE),
    "sonarqube": tuple(prefix + "_" + HEX[:40] for prefix in ("squ", "sqp", "sqa")),
    "google": ("ya" + "29." + FAKE * 4 + "-_x", "GOC" + "SPX-" + FAKE[:28]),
    "langfuse": ("sk" + "-lf-" + UUID,),
    "langsmith": tuple("lsv2" + kind + HEX[:32] + "_" + HEX[:10] for kind in ("_pt_", "_sk_")),
    "groq": ("gs" + "k_" + FAKE + FAKE[:20],),
    "xai": ("xa" + "i-" + FAKE * 2 + FAKE[:16],),
    "nvidia": ("nv" + "api-" + FAKE + "-_" + FAKE[:30],),
    "replicate": ("r" + "8_" + FAKE + FAKE[:5],),
    "supabase": ("sb" + "p_" + HEX[:40], "sb" + "_secret_" + FAKE[:22] + "_" + FAKE[:8]),
    "tailscale": tuple("ts" + f"key-{kind}-" + FAKE[:17] + "-" + FAKE for kind in ("auth", "api", "client", "scim", "webhook")),
    "bitbucket": ("AT" + "BB" + FAKE,),
    "figma": ("fi" + "gd_" + FAKE + "-_" + FAKE[:6],),
    "hubspot": ("pa" + "t-eu1-" + UUID, "pa" + "t-na1-" + UUID),
    "posthog": ("ph" + "x_" + AN43,),
    "nuget": ("oy" + "2" + AN43.lower(),),
    "doppler": ("dp" + ".st." + AN43, "dp" + ".st.dev_a." + AN43, *("dp" + f".{kind}." + AN43 for kind in ("ct", "pt", "sa", "said", "scim", "audit"))),
}
HEADER = "ey" + "JhbGciOiJkaXIiLCJlbmMiOiJBMjU2R0NNIn0"


class MoreTokensTest(MaskedCase):
    def test_token_alone(self):
        for service, tokens in TOKENS.items():
            for token in tokens:
                with self.subTest(service=service, token=token[:9]):
                    out = self.assertMasked(f"using {token} now", token[-6:])
                    self.assertRegex(out, r"\Ausing \[REDACTED:\w+\] now\Z")
                    for text in (f"log\\n{token}", f"X-Any: '{token}'", f"a={token}&b=1"):
                        self.assertMasked(text, token[-6:])

    def test_names_that_look_like_a_prefix_stay_readable(self):
        for line in ("squ_ and sqp_ prefixes", "squash_merge_message_title_for_the_default_branch", "gsk_prefix_is_expected_here_for_the_key_of_groq", "ya29 queue",
                     "dp.start.the_long_name_of_a_method_in_some_module()", "pat-eu1 region", "tskey-auth-expired", "phx_new_project_generator started", "oy2 is a name",
                     "r8_shrinker_configuration_file_for_release.pro", "sb_secret_key_rotation_procedure", "nvapi-sdk 1.2", "xa" + "i-sdk==1.4.0", "ATBB ticker", "lsv2_pt_ prefix"):
            with self.subTest(line=line):
                self.assertEqual(redact(line), (line, 0))


class EncryptedTokenTest(MaskedCase):
    def test_five_parts_masked_together(self):
        for key in ("", FAKE, FAKE * 10, HEADER):
            token = ".".join((HEADER, key, FAKE[:16], FAKE * 5, FAKE[:22]))
            with self.subTest(key=key[:8]):
                self.assertEqual(redact(f"received {token} end")[0], "received [REDACTED:jwt] end")
                self.assertEqual(redact(f"log\\n{token}")[0], "log\\n[REDACTED:jwt]")

    def test_signed_token_followed_by_text(self):
        token = ".".join((HEADER, "ey" + "J" + FAKE, FAKE))
        self.assertEqual(redact(f"received {token}. Then a.b")[0].count("[REDACTED:jwt]"), 1)

    def test_other_dotted_text_stays_readable(self):
        for line in ("eyJhbGciOi.is.the.start.of a token", "org.example.some.long.package.name"):
            self.assertEqual(redact(line), (line, 0))


class RunningTimeTest(unittest.TestCase):
    def test_new_formats_stay_linear(self):
        for unit in ("eyJaaaaaaaa.", "eyJaaaaaaaa..", "eyJ", "\\neyJa", "a.", "dp.st.", "dp.st.aaa.", "tskey-auth-", "tskey-auth-a-", "pat-eu1-", "oy2", "sk-lf-",
                     "ya29.", "lsv2_pt_", "sb_secret_", "ATBB", "r8_"):
            for head in ("", "eyJaaaaaaaa.", "eyJaaaaaaaa.a.aaaaaaaaaaaaaaaa."):
                text = (head + unit * 40_000)[:40_000]
                start = time.process_time()
                sanitize(text)
                self.assertLess(time.process_time() - start, 0.5, (head, unit))


if __name__ == "__main__":
    unittest.main()
