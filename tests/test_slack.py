"""Slack payloads: text the agent did not write must stay plain text."""
import unittest

from pipeline_doctor import slack

HOSTILE = "a & b ``` <!channel> <https://example.org|label> &lt;"
ESCAPED = "a &amp; b \u02cb\u02cb\u02cb &lt;!channel&gt; &lt;https://example.org|label&gt; &amp;lt;"
URL = "https://github.com/o/r/actions/runs/1"


def _texts(payload):
    out = []
    for block in payload["blocks"]:
        out += [obj["text"] for obj in block.get("fields", []) + [block.get("text")] if obj]
    return out


class UntrustedTextTest(unittest.TestCase):
    def assertInert(self, payload, expected_count, links):
        texts = _texts(payload)
        joined = "\n".join(texts)
        self.assertEqual(joined.count(ESCAPED), expected_count)
        self.assertNotIn("&amp;amp;", joined)
        for link in links:
            self.assertIn(link, joined)
            joined = joined.replace(link, "")
        self.assertNotIn("<", joined)
        for text in texts:  # only the agent's own fences remain
            if "`" in text:
                self.assertTrue(text.startswith("```") and text.endswith("```"))
                self.assertEqual(text.count("`"), 6)

    def test_log_payload(self):
        payload = slack.build_payload(HOSTILE, HOSTILE, HOSTILE, 1, URL, 0, HOSTILE)
        self.assertInert(payload, 4, [f"<{URL}|#1>"])

    def test_diagnosis_payload(self):
        diagnosis = {"cause": HOSTILE, "fix": HOSTILE, "evidence": [HOSTILE, HOSTILE], "confidence": 0.9}
        payload = slack.build_diagnosis_payload(HOSTILE, HOSTILE, HOSTILE, 1, URL, 0, diagnosis, HOSTILE)
        self.assertInert(payload, 8, [f"<{URL}|#1>"])

    def test_fix_payload(self):
        pr = "https://github.com/o/r/pull/2"
        payload = slack.build_fix_payload(HOSTILE, 1, URL, "proposed", None, HOSTILE, HOSTILE, pr)
        self.assertInert(payload, 3, [f"<{URL}|#1>", f"<{pr}|{pr}>"])

    def test_link_target_cannot_close_the_link(self):
        payload = slack.build_payload("r", "CI", "b", 1, "https://j.example/a?x=1&y=2|z>w", 0, "log")
        self.assertIn("<https://j.example/a?x=1&amp;y=2%7Cz&gt;w|#1>", "\n".join(_texts(payload)))

    def test_plain_text_is_not_turned_into_links(self):
        payload = slack.build_diagnosis_payload("r", "CI", "b", 1, URL, 0, {"cause": "c"}, "log")
        for block in payload["blocks"]:
            for obj in block.get("fields", []) + [block.get("text")]:
                if obj and obj["type"] == "mrkdwn":
                    self.assertIs(obj["verbatim"], True)


class LengthTest(unittest.TestCase):
    def test_escaped_text_respects_slack_limits(self):
        big = "<&>" * 5000
        diagnosis = {"cause": big, "fix": big, "evidence": [big] * 9, "confidence": 0.9}
        for payload in (
            slack.build_payload(big, big, big, 1, URL, 0, big),
            slack.build_diagnosis_payload(big, big, big, 1, URL, 0, diagnosis, big),
            slack.build_fix_payload(big, 1, URL, "proposed", None, big, big),
        ):
            for block in payload["blocks"]:
                limit = 150 if block["type"] == "header" else 3000
                if block.get("text"):
                    self.assertLessEqual(len(block["text"]["text"]), limit)
                for field in block.get("fields", []):
                    self.assertLessEqual(len(field["text"]), 2000)

    def test_cut_never_splits_an_entity(self):
        for size in range(1, 12):
            self.assertRegex(slack.escape("<&>`x" * 3, size), r"\A(?:&(?:amp|lt|gt);|\u02cb|x)*\Z")
            self.assertRegex(slack.escape("<&>`x" * 3, size, tail=True), r"\A(?:&(?:amp|lt|gt);|\u02cb|x)*\Z")
        self.assertEqual(slack.escape("ab<c", 5, tail=True), "&lt;c")
        self.assertEqual(slack.escape("a<bc", 5), "a&lt;")


if __name__ == "__main__":
    unittest.main()
