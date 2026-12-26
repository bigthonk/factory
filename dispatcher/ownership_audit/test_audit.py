import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dispatcher.ownership_audit.audit import audit


SAMPLE = Path(__file__).resolve().with_name("sample.json")


def cohort(*changes):
    tasks, prs = [], []
    for number, (writes, files) in enumerate(changes, 1):
        issue = str(number)
        tasks.append(dict(issue=issue, reads=[], writes=writes))
        prs.append(dict(number=number, issue=issue, files=files, files_complete=True))
    return dict(repo="demo/test", generated=[], tasks=tasks, landed_prs=prs)


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.export = json.loads(SAMPLE.read_text(encoding="utf-8"))

    def test_fixed_cohort(self):
        report = audit(self.export)
        self.assertTrue(report["advisory"])
        self.assertEqual(report["summary"], dict(pairs=15, scored=15, unknown=0,
                         confirmed=1, missed=1, over_broad=1, disjoint=12, precision=0.5))
        pairs = {tuple(p["issues"]): p for p in report["pairs"]}
        self.assertEqual({k: p["result"] for k, p in pairs.items() if p["result"] != "disjoint"},
                         {("alpha", "beta"): "missed", ("guide", "move"): "over_broad",
                          ("patch", "remove"): "confirmed"})
        missed = pairs["alpha", "beta"]
        self.assertEqual(missed["predicted_writes"], [])
        self.assertEqual(missed["shared_writes"], ["manifest.json"])
        self.assertEqual(missed["review_overlap"], ["manifest.json"])
        self.assertEqual(pairs["guide", "move"]["review_overlap"], ["docs/style.md"])
        self.assertIsNone(pairs["patch", "remove"]["review_overlap"])
        self.assertEqual(pairs["patch", "remove"]["shared_writes"], ["legacy/helper.py"])
        issues = {i["issue"]: i for i in report["issues"]}
        self.assertEqual(issues["alpha"]["outside_writes"], ["manifest.json"])
        self.assertEqual(issues["alpha"]["suggested_writes"], ["manifest.json", "src/a/view.py"])
        self.assertEqual(issues["guide"]["unused_writes"], ["notes"])
        self.assertEqual(issues["guide"]["suggested_writes"], ["docs/start.md"])
        self.assertEqual(issues["move"]["files"], ["docs/api/new.md", "docs/api/old.md"])

    def test_repo_generated_policy_and_order(self):
        self.assertEqual(audit(dict(repo="LOCAL", generated=[], tasks=[]))["repo"], "local")
        original = copy.deepcopy(self.export)
        result = audit(self.export)
        self.assertEqual(self.export, original)
        self.assertEqual(result["issues"][0]["ignored_generated"], ["build/index.json"])
        for pr in self.export["landed_prs"]:
            pr["files"].reverse()
        self.export["tasks"].reverse()
        self.export["landed_prs"].reverse()
        self.assertEqual(audit(self.export), result)
        self.export.update(repo="demo/other", generated=[])
        self.assertEqual(audit(self.export)["summary"]["missed"], 2)

    def test_rename_endpoints_and_generated_transition(self):
        data = cohort((["new"], [dict(filename="new//a", status="renamed",
                                     previous_filename="old/./a")]),
                      (["old"], [dict(filename="old/a")]),
                      (["new"], [dict(filename="new/a")]))
        result = audit(data)
        self.assertEqual([p["result"] for p in result["pairs"]],
                         ["missed", "confirmed", "disjoint"])
        data["generated"] = ["new"]
        self.assertEqual(audit(data)["issues"][0]["files"], ["old/a"])
        data["generated"] = ["old"]
        self.assertEqual(audit(data)["issues"][0]["files"], ["new/a"])

    def test_missing_information_never_proves_disjoint_or_over_broad(self):
        data = cohort((["a"], [dict(filename="a", status="renamed")]),
                      (["a"], []), (["b"], []))
        for missing in [dict(files=[dict(filename="a", status="renamed")], files_complete=True),
                        dict(files=None, files_complete=True), dict(files=[]),
                        dict(files=[], files_complete=False), {}]:
            with self.subTest(missing=missing):
                data["landed_prs"][0] = dict(issue="1", number=1, **missing)
                result = audit(data)
                self.assertEqual(result["summary"]["unknown"], 2)
                self.assertEqual(result["summary"]["disjoint"], 1)
                self.assertIsNone(result["summary"]["precision"])
                self.assertIsNone(result["pairs"][0]["shared_writes"])
                self.assertEqual(result["pairs"][2]["shared_writes"], [])
                self.assertIsNone(result["issues"][0]["unused_writes"])
                self.assertIsNone(result["issues"][0]["suggested_writes"])
        data["landed_prs"][0].update(files=[], files_complete=True)
        self.assertEqual(audit(data)["summary"]["over_broad"], 1)
        data["landed_prs"] = None
        self.assertEqual(audit(data)["summary"]["unknown"], 3)

    def test_partial_positive_evidence_survives(self):
        self.export["landed_prs"][0]["files_complete"] = False
        result = audit(self.export)
        self.assertEqual(result["summary"]["unknown"], 5)
        self.assertEqual(result["pairs"][0]["shared_writes"], ["manifest.json"])
        self.assertEqual(result["issues"][0]["outside_writes"], ["manifest.json"])
        self.export["tasks"].pop(0)
        result = audit(self.export)
        self.assertFalse(result["issues"][0]["declaration_complete"])
        self.assertIsNone(result["issues"][0]["outside_writes"])
        self.assertEqual(result["pairs"][0]["result"], "unknown")

    def test_reads_are_not_writes_and_reviews_are_separate(self):
        data = cohort((["bin"], [dict(filename="lib/x")]), (["lib"], []))
        data["tasks"][0]["reads"] = ["lib"]
        data["landed_prs"][0]["review_paths"] = ["lib/x", "tests/a"]
        data["landed_prs"][1]["review_paths"] = []
        result = audit(data)
        pair = result["pairs"][0]
        self.assertEqual(pair["predicted_writes"], [])
        self.assertEqual(pair["hard_conflicts"][0]["left"]["mode"], "reads")
        self.assertEqual(pair["review_overlap"], [])
        self.assertEqual(result["issues"][0]["review_outside_scope"], ["tests/a"])
        self.assertEqual(result["issues"][0]["outside_writes"], ["lib/x"])

    def test_literal_globs_copies_and_unchanged_files(self):
        data = cohort((["src/*.py"], [dict(filename="src/*.py", status="copied",
                                           previous_filename="src/original.py"),
                                     dict(filename="src/y.py", status="unchanged")]),
                      (["src/y.py"], [dict(filename="src/y.py"), dict(filename="src/original.py")]))
        result = audit(data)
        self.assertEqual(result["issues"][0]["files"], ["src/*.py"])
        self.assertIsNone(result["issues"][0]["suggested_writes"])
        self.assertEqual(result["pairs"][0]["shared_writes"], [])

    def test_malformed_exports(self):
        cases = [dict(generated=["../build"]), dict(repo="demo/one/more"),
                 dict(tasks=self.export["tasks"] * 2), dict(extra=True)]
        for change in cases:
            with self.subTest(change=change), self.assertRaises(ValueError):
                audit({**self.export, **change})
        for change in [dict(number=2), dict(files_complete=1), dict(review_paths=["../x"]),
                       dict(files=[dict(filename="/x")]), dict(files=[dict(filename="x", status="bad")])]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                data = copy.deepcopy(self.export)
                data["landed_prs"][0].update(change)
                audit(data)

    def test_cli(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"HOME": home, "PYTHONNOUSERSITE": "1"}
            if "SYSTEMROOT" in os.environ:
                env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

            def run(path, raw=None):
                return subprocess.run([sys.executable, "-m", "dispatcher.ownership_audit", path],
                                      input=raw, text=True, capture_output=True,
                                      cwd=SAMPLE.parents[2], env=env)

            for result in (run(SAMPLE), run("-", json.dumps(self.export))):
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), audit(self.export))
            error = run("-", '{"tasks":[],"tasks":[],"repo":"local","generated":[]}')
            self.assertEqual(error.returncode, 2)
            self.assertEqual(error.stdout, "")
            self.assertEqual(list(Path(home).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
