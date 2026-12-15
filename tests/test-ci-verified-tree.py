"""ci_verified_tree.py skips only with positive, matching evidence."""
import importlib.util
import sys
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("ci_verified_tree", sys.argv.pop(1))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

TREE = "a" * 40


def fake(pulls, runs, notes):
    def api(path):
        if path.endswith("/pulls"):
            return pulls
        if "/check-runs?" in path:
            return [{"check_runs": runs}]
        if path.endswith("/annotations"):
            return notes
        raise AssertionError(path)
    return api


GOOD_RUN = {"id": 7, "name": "CI gate", "conclusion": "success",
            "app": {"slug": "github-actions"}}
PULL = [{"number": 5, "head": {"sha": "b" * 40}}]
NOTE = [{"title": "verified-tree", "message": TREE}]


class Tests(unittest.TestCase):
    def check(self, pulls=PULL, runs=(GOOD_RUN,), notes=NOTE, tree=TREE):
        return mod.verified("o/r", "c" * 40, tree, fake(pulls, list(runs), notes))

    def test_match(self):
        self.assertIn("#5", self.check())

    def test_no_pull_request(self):
        self.assertIsNone(self.check(pulls=[]))

    def test_different_tree(self):
        self.assertIsNone(self.check(tree="d" * 40))

    def test_failed_or_foreign_gate(self):
        self.assertIsNone(self.check(runs=[{**GOOD_RUN, "conclusion": "failure"}]))
        self.assertIsNone(self.check(runs=[{**GOOD_RUN, "app": {"slug": "evil"}}]))
        self.assertIsNone(self.check(runs=[{**GOOD_RUN, "name": "other"}]))

    def test_wrong_annotation_title(self):
        self.assertIsNone(self.check(notes=[{"title": "x", "message": TREE}]))


if __name__ == "__main__":
    unittest.main()
