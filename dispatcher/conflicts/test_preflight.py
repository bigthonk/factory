import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from itertools import combinations

from dispatcher.conflicts.paths import overlap, pattern
from dispatcher.conflicts.preflight import preflight
from dispatcher.plan import SAMPLE, plan

REPLAY = Path(__file__).with_name("queue.json")


def task(issue, *writes, reads=(), **extra):
    return dict(issue=issue, reads=list(reads), writes=list(writes), **extra)


def queue(*tasks, **extra):
    return {"tasks": list(tasks), "active_prs": [], "claims": [], **extra}


def report(snapshot):
    return preflight(snapshot)["repositories"][0]


class PathTests(unittest.TestCase):
    def test_witnesses(self):
        for left, right, expected in [
            (".", "./src//a/", "src/a"),
            ("src/a", "src/ab", None),
            ("src/*", "src/a/b", None),
            ("src/*/", "src/a/b", "src/a/b"),
            ("src/**/file", "src/file", "src/file"),
            ("src/**/file", "src/a/b/file", "src/a/b/file"),
            ("src/?/file", "src/ab/file", None),
            ("src/*.py", "src/*.js", None),
            ("src/a*.py", "src/*b.?y", "src/ab.py"),
            ("**/foo/*/test.py", "src/**/foo/bar/*.py", "src/foo/bar/test.py"),
            ("*/x", "*/x", "x/x"),
            ("*/x", "x", "x/x"),
            (".*", ".*", ".x"),
            ("a", "A", None),
        ]:
            with self.subTest(left=left, right=right):
                self.assertEqual(overlap(pattern(left), pattern(right)), expected)
                self.assertEqual(overlap(pattern(right), pattern(left)), expected)

    def test_invalid_scopes(self):
        for scope in ("../a", "./x/../a", "/a", "C:a", "./C:/a", "a\\b",
                      "a\0b", " a", "a ", "a[]", "{a,b}", "x**"):
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                preflight(queue(task("a", scope)))

    def test_pr_paths_are_literal(self):
        pr = {"number": 1, "files": [{"filename": "data/*.csv"}]}
        result = report(queue(task("a", "data/input.csv"), task("b", "data/*"),
                              active_prs=[pr]))
        self.assertEqual(result["held"], {"b": ["pr:1"]})
        self.assertEqual(result["collisions"][-1]["path"], "data/*.csv")


class PreflightTests(unittest.TestCase):
    def test_replay(self):
        snapshot = json.loads(REPLAY.read_text())
        result = preflight(snapshot)
        api, web = result["repositories"]
        self.assertEqual(api["held"], {"07": ["pr:41"], "08": ["pr:41"],
                                       "09": ["claim:cleanup"], "13": ["missing_declaration"]})
        self.assertEqual(web["held"], {"07": ["claim:theme"], "15": ["claim:theme"]})
        self.assertEqual(api["stale_claims"], ["claim:cleanup"])
        rename = [(c["path"], c["right"]["mode"]) for c in api["collisions"]
                  if c["right"]["source"] == "pr:41"]
        self.assertEqual(rename, [("old/tool.py", "previous_filename"), ("new/tool.py", "writes")])

        # Independent oracle from the fixture, including every hard task pair.
        pairs = {
            "demo/api": {"01-02", "01-04", "01-14", "02-04", "03-04", "04-15",
                         "05-06", "10-12", "11-12"},
            "demo/web": {"01-02", "03-04", "03-05", "03-06", "04-05", "04-06",
                         "08-10", "09-10", "11-13", "14-15"},
        }
        for repo in (api, web):
            hard = {(c["left"]["source"][5:] + "-" + c["right"]["source"][5:])
                    for c in repo["collisions"] if c["kind"] == "hard"
                    and c["right"]["source"].startswith("task:")}
            self.assertEqual(hard, pairs[repo["repo"]])
        seen = []
        for batch in result["batches"]:
            keys = [(row["repo"], row["issue"]) for row in batch]
            seen.extend(keys)
            for (r, i), (s, j) in combinations(keys, 2):
                if r == s:
                    self.assertNotIn("-".join(sorted([i, j])), pairs[r])
        expected = [(r["repo"], f"{i:02}") for r in (api, web)
                    for i in range(1, 16) if f"{i:02}" not in r["held"]]
        self.assertCountEqual(seen, expected)
        self.assertEqual((result["proposed"], result["batched"]), (30, 24))
        self.assertEqual(result["widths"], [13, 8, 3])

    def test_order_independent_and_read_only(self):
        snapshot = json.loads(REPLAY.read_text())
        original = copy.deepcopy(snapshot)
        result = preflight(snapshot)
        self.assertEqual(snapshot, original)
        snapshot["repositories"].reverse()
        for repo in snapshot["repositories"]:
            repo["tasks"].reverse()
        self.assertEqual(result, preflight(snapshot))

    def test_planner_export(self):
        snapshot = json.loads(SAMPLE.read_text())
        proposals = plan(snapshot)["assigned"]
        self.assertEqual(preflight(snapshot)["batches"], [])
        self.assertEqual(report(snapshot)["unknown_active"], ["active_prs"])
        snapshot.update(assigned=proposals, active_prs=[])
        self.assertEqual([r["issue"] for r in preflight(snapshot)["batches"][0]],
                         ["search", "icons", "changelog"])
        snapshot["active_prs"] = [{"number": 2, "files": [{"filename": "web/icons/edit.svg"}]}]
        self.assertEqual(report(snapshot)["held"], {"icons": ["pr:2"]})

    def test_aging_then_wait_then_id(self):
        result = preflight(queue(task("b", ".", priority=0), task("a", ".", priority=0),
                                 task("c", ".", priority=1, waited=4), task("d", ".", priority=1)))
        self.assertEqual([b[0]["issue"] for b in result["batches"]], list("cabd"))

    def test_all_evidence_including_shared_reads(self):
        result = report(queue(task("a", "src/*", reads=["tests"]),
                              task("b", "src/a", "src/b", reads=["tests/all"])))
        shared, first, second = result["collisions"]
        self.assertEqual(shared["kind"], "shared_read")
        self.assertEqual(first, dict(path="src/a", example=True, kind="hard",
                                     left=dict(source="task:a", mode="writes", claim="src/*"),
                                     right=dict(source="task:b", mode="writes", claim="src/a")))
        self.assertEqual(second["path"], "src/b")

    def test_same_issue_and_missing_proposal(self):
        result = report(queue(task("a", "src"), task("b", "docs"),
                              claims=[task("a", "other")],
                              active_prs=[{"number": 9, "issue": "b", "files": []}],
                              assigned=[{"issue": i} for i in "abc"]))
        self.assertEqual(result["held"], {"a": ["claim:a"], "b": ["pr:9"],
                                          "c": ["missing_declaration"]})

    def test_missing_declarations_are_not_read_only(self):
        snapshot = queue(task("a"), {"issue": "b", "reads": ["tests"]},
                         task("c", reads=["tests"]), task("d", reads=["tests"]))
        self.assertEqual(report(snapshot)["held"], {"a": ["missing_declaration"],
                                                     "b": ["missing_declaration"]})
        self.assertEqual(preflight(snapshot)["widths"], [2])

    def test_incomplete_active_evidence_is_local(self):
        for gap in ({"claims": None}, {"claims": [task("a")]}, {"active_prs": None},
                    {"active_prs": [{"number": 8}]},
                    {"active_prs": [{"number": 8, "files": [{"filename": "x", "status": "renamed"}]}]}):
            with self.subTest(gap=gap):
                a = queue(task("b", "y"), repo="Demo/A", **gap)
                b = queue(task("b", "y"), repo="demo/b")
                result = preflight({"repositories": [a, b]})
                self.assertTrue(result["repositories"][0]["unknown_active"])
                self.assertEqual(result["batches"], [[{"repo": "demo/b", "issue": "b"}]])

    def test_invalid_queues(self):
        for export in (queue(task("a", "x"), task("a", "y")),
                       queue(active_prs=[{"number": 1, "files": [{"filename": "../x"}]}]),
                       queue(task("a", "x", write=["y"])), queue(claims=False),
                       {"repositories": [queue(repo="demo/A"), queue(repo="demo/a")]}):
            with self.subTest(export=export), self.assertRaises(ValueError):
                preflight(export)

    def test_cli_offline(self):
        with tempfile.TemporaryDirectory() as home:
            def run(path, stdin=""):
                return subprocess.run([sys.executable, "-B", "-m", "dispatcher.conflicts", path],
                                      text=True, input=stdin, capture_output=True,
                                      env={"HOME": home, "PYTHONUTF8": "1"})

            output = run(REPLAY)
            self.assertEqual(output.returncode, 0, output.stderr)
            self.assertEqual(json.loads(output.stdout)["widths"], [13, 8, 3])
            self.assertEqual(run("-", REPLAY.read_text()).stdout, output.stdout)
            bad = run("-", '{"tasks":[],"tasks":[]}')
            self.assertEqual((bad.returncode, bad.stdout), (2, ""))
            self.assertEqual(list(Path(home).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
