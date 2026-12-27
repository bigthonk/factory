"""Synthetic acceptance histories for prerequisites of the decision branches."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scheduling.dependency_frontier.evidence import reconcile
from scheduling.dependency_frontier.frontier import frontier


HERE = Path(__file__).parent
REPOS = ["demo/product"]
SERVICE, UI, REPLAY = [f"demo/product#{i}" for i in range(1077, 1080)]
OTHER = "demo/library#1077"
CONDITION = "replay-verdict"


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = json.loads((HERE / "branches.json").read_text(encoding="utf-8"))
        self.evidence = json.loads((HERE / "acceptance.json").read_text(encoding="utf-8"))
        self.history = self.evidence["history"][SERVICE]
        self.request = self.evidence["requirements"][SERVICE]

    def report(self):
        return reconcile(self.snapshot, self.evidence, REPOS)

    def test_partial_then_fully_verified_then_reverted(self):
        original = copy.deepcopy(self.snapshot)
        # The bare dispatcher completion would release both even at r1 and r3.
        self.assertEqual(set(frontier(self.snapshot, REPOS)["roots"]), {UI, REPLAY})
        for count, expected in [(1, set()), (2, {UI, REPLAY}), (3, set())]:
            self.request["revision"] = f"r{count}"
            self.evidence["history"][SERVICE] = self.history[:count]
            before = copy.deepcopy(self.evidence)
            result = self.report()
            self.assertEqual(self.evidence, before)
            self.assertEqual(self.snapshot, original)
            self.assertEqual(set(result["roots"]), expected)
            check = result["acceptance"][SERVICE]
            self.assertEqual(check["completed"], bool(expected))
            self.assertEqual(result["unknown"], count == 1)
            for issue in (UI, REPLAY):
                self.assertEqual(result["issues"][issue]["excluded"], not expected)
            condition = check["conditions"][CONDITION]
            if count == 1:
                self.assertIsNone(condition["result"])
                self.assertEqual(check["unknowns"], ["result_missing"])
            elif count == 2:
                self.assertEqual(condition["result"], "passed")
            else:
                self.assertEqual(condition, dict(result="reverted",
                                                 previous=dict(revision="r2", result="passed")))

    def test_partial_replacement_and_recovery(self):
        self.request["revision"] = "r4"
        self.history.append(dict(revision="r4", results={"record-verdict": "passed"}))
        check = self.report()["acceptance"][SERVICE]
        self.assertFalse(check["verified"])
        self.assertEqual(check["conditions"][CONDITION],
                         dict(result=None, previous=dict(revision="r3", result="reverted")))
        self.history[-1]["results"][CONDITION] = "passed"
        self.assertEqual(set(self.report()["roots"]), {UI, REPLAY})
        self.request["revision"] = "r5"
        self.history.append(dict(revision="r5", results={CONDITION: "superseded"}))
        check = self.report()["acceptance"][SERVICE]
        self.assertFalse(check["verified"])
        self.assertIsNone(check["conditions"]["record-verdict"]["result"])
        self.assertEqual(check["conditions"][CONDITION],
                         dict(result="superseded", previous=dict(revision="r4", result="passed")))

    def test_current_revision_must_match_even_with_all_passes(self):
        self.history.pop()
        for target in ("r1", "r3"):
            self.request["revision"] = target
            result = self.report()
            check = result["acceptance"][SERVICE]
            self.assertEqual(result["roots"], {})
            self.assertTrue(result["unknown"])
            self.assertEqual(check["unknowns"], ["revision_mismatch"])
            self.assertEqual(check["latest_revision"], "r2")

    def test_separate_prerequisites_same_number_and_condition(self):
        self.snapshot["queue"][1]["requires"] = [OTHER]
        self.snapshot["outcomes"][OTHER] = "landed"
        self.snapshot["completed"].append(OTHER)
        self.evidence["requirements"][OTHER] = self.request
        self.evidence["history"][OTHER] = [
            dict(revision="r3", results={"record-verdict": "passed", CONDITION: "passed"})]
        result = reconcile(self.snapshot, self.evidence, REPOS + ["demo/library"])
        self.assertEqual(set(result["roots"]), {REPLAY})
        self.assertFalse(result["acceptance"][SERVICE]["verified"])
        self.assertTrue(result["acceptance"][OTHER]["verified"])
        self.snapshot["queue"][1]["requires"].append(SERVICE)
        self.assertEqual(reconcile(self.snapshot, self.evidence, REPOS + ["demo/library"])["roots"], {})

    def test_unavailable_empty_and_negative_observations(self):
        for source in ("history", "requirements"):
            for value in (None, {}, {SERVICE: None}):
                result = reconcile(self.snapshot, dict(self.evidence, **{source: value}), REPOS)
                self.assertEqual(result["roots"], {})
                self.assertTrue(result["unknown"])
                self.assertEqual(result["missing_sources"], [source] if value is None else [])
                self.assertIn(source + "_missing", result["acceptance"][SERVICE]["unknowns"])
        for outcome in (None, "failed", "superseded", "reverted"):
            self.history[-1]["results"][CONDITION] = outcome
            result = self.report()
            self.assertEqual(result["roots"], {})
            self.assertEqual(result["unknown"], outcome is None)
            self.assertEqual(result["acceptance"][SERVICE]["conditions"][CONDITION]["result"],
                             outcome)

    def test_passes_do_not_grant_landing_or_dispatcher_completion(self):
        self.history.pop()
        self.request["revision"] = "r2"
        for completed in (None, []):
            result = reconcile(dict(self.snapshot, completed=completed), self.evidence, REPOS)
            self.assertEqual(result["roots"], {})
            self.assertTrue(result["acceptance"][SERVICE]["verified"])
            self.assertEqual(result["unknown"], completed is None)
        for outcome in ("closed_without_landing", "merged_elsewhere", "reopened", None):
            self.snapshot["outcomes"][SERVICE] = outcome
            result = self.report()
            self.assertEqual(result["roots"], {})
            self.assertIn("completion_conflict", result["issues"][UI]["unknowns"])
        self.snapshot["outcomes"][SERVICE] = "reopened"
        self.snapshot["queue"].append(dict(self.snapshot["queue"][0], issue=SERVICE, requires=[]))
        self.evidence["history"] = {}
        self.assertEqual(self.report()["roots"], {})

    def test_scope_and_redaction(self):
        self.snapshot["queue"][0]["requires"].append(OTHER)
        result = self.report()
        self.assertNotIn("library", json.dumps(result))
        self.assertIn("inaccessible_predecessor", result["issues"][UI]["unknowns"])
        for source in ("requirements", "history"):
            rows = self.evidence[source]
            rows[OTHER] = rows[SERVICE]
            with self.assertRaises(ValueError):
                self.report()
            del rows[OTHER]

    def test_malformed_declarations_fail_closed(self):
        for mandatory in ([], [CONDITION, CONDITION], [" "], "passed"):
            self.request["mandatory"] = mandatory
            with self.assertRaises(ValueError):
                self.report()
        self.request["mandatory"] = [CONDITION]
        duplicate = dict(revision="r3", results={CONDITION: "passed"})
        for row in (duplicate, dict(title="passed"), dict(revision="", results={}),
                    dict(revision="r4", results={CONDITION: True}),
                    dict(revision="r4", results={CONDITION: "merged"})):
            self.history.append(row)
            with self.assertRaises(ValueError):
                self.report()
            self.history.pop()

    def test_cli_requires_scope_and_rejects_invalid_evidence_privately(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "evidence.json"

            def run(*args):
                return subprocess.run([sys.executable, "-m", "scheduling.dependency_frontier",
                                       str(HERE / "branches.json"), "--evidence", str(path), *args],
                                      env=dict(os.environ, HOME=home, PYTHONNOUSERSITE="1"),
                                      text=True, capture_output=True)

            path.write_text(json.dumps(self.evidence), encoding="utf-8")
            self.assertEqual(run().returncode, 2)
            result = run("--repo", REPOS[0])
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout), self.report())
            self.evidence["history"][OTHER] = []
            for text in (json.dumps(self.evidence), '{"library":1,"library":2}', 'null'):
                path.write_text(text, encoding="utf-8")
                result = run("--repo", REPOS[0])
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("snapshot or evidence", result.stderr)
                self.assertNotIn("library", result.stderr)
                self.assertNotIn(home, result.stderr)
