"""candidate_paths: same answers as the original expression, in linear time."""
import random
import re
import time
import unittest

from pipeline_doctor import fixer
from pipeline_doctor.fixer import candidate_paths

TREE = {"src/app/a.py": "100644", "a/b/c.ts": "100644", "package.json": "100644", "x/a.py": "100644"}


class RunningTimeTest(unittest.TestCase):
    def test_built_logs_of_12000_chars(self):
        for unit in ("a", ".", "/", "a/", "../", "a.", "a.p", ".py", "a.py/", "a/a.py", "\\", "-", "error a/", "a.json", "é/", "a.py ", "x\n"):
            for head, tail in (("", ""), ("error ", ".py"), ("", "/c.ts")):
                log = head + (unit * 12_000)[:12_000] + tail
                with self.subTest(unit=unit, head=head):
                    start = time.process_time()
                    candidate_paths(log, TREE, "tests")
                    self.assertLess(time.process_time() - start, 0.3)

    def test_many_distinct_files(self):
        tree = {f"d{i}/f{i}.py": "100755" for i in range(4_000)}
        log = " ".join(tree)
        start = time.process_time()
        self.assertEqual(candidate_paths(log, tree, "tests"), [])
        self.assertLess(time.process_time() - start, 1.0)


class SameAnswersTest(unittest.TestCase):
    def test_tokens_match_the_original_expression(self):
        original = re.compile(r"[\w./\\-]+\.(?:" + fixer._EXT + ")")
        rnd = random.Random(5)
        pieces = ("a", "src", "/", "\\", ".", "..", "-", ".py", ".pyi", ".pyx", ".json", ".json5", ".ts", ".tsx", ".c", ".cpp", ".foo", " ",
                  ":", "\n", "é", "(", "[12,5]")
        for _ in range(20_000):
            text = "".join(rnd.choices(pieces, k=rnd.randint(1, 12)))
            self.assertEqual(list(fixer._path_tokens(text)), original.findall(text), repr(text))

    def test_long_runner_prefix_still_resolves(self):
        log = "error in " + "/very/long/prefix" * 50 + "/src/app/a.py:3"
        self.assertEqual(candidate_paths(log, TREE, "tests"), ["src/app/a.py"])

    def test_ambiguous_name_is_still_ignored(self):
        self.assertEqual(candidate_paths("error a.py:3", TREE, "tests"), [])


if __name__ == "__main__":
    unittest.main()
