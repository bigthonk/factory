"""Synthetic integration checks with no live repositories or assignments."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from examples.dependency_reversal import evaluate
from examples.dependency_reversal.__main__ import (
    ASSIGNED, CONTROL, QUEUED, SERVICE, history, scenario,
)
from examples.retained_finding.demo import SCOPE, inputs
from scheduling.dependency_frontier.frontier import frontier


class ReversalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = tempfile.TemporaryDirectory()
        cls.addClassCleanup(home.cleanup)
        cls.example, cls.revisions = history(Path(home.name).resolve())

    def check(self, *args):
        return evaluate(self.example.repo, *args, **SCOPE)

    def test_replay_at_every_first_parent_tip(self):
        git = self.example.git
        self.assertEqual(git("rev-list", "--first-parent", "-4", "HEAD").splitlines(),
                         self.revisions[::-1])
        expected = [
            ("large", "retained", "passed"),
            ("small", "reversal", "reverted"),
            ("large", "unknown", None),
            ("large", "restoration", "passed"),
        ]
        for slot, (value, state, result) in enumerate(expected, 1):
            with self.subTest(slot=slot):
                tip = self.revisions[slot - 1]
                self.assertEqual(json.loads(git("show", tip + ":pool.json"))["pool"], value)
                args = scenario(self.revisions[:slot])
                frozen = deepcopy(args)
                # Dispatcher-only scheduling never sees the revert.
                baseline = frontier(args[3], [SCOPE["repository"]])
                self.assertEqual(set(baseline["roots"]), {QUEUED, CONTROL})
                replay = self.check(*args)
                self.assertEqual(args, frozen)
                report = replay["frontier"]
                check = report["acceptance"][SERVICE]
                self.assertEqual(replay["finding"], state)
                self.assertEqual(check["latest_revision"], tip)
                self.assertEqual(check["conditions"]["pool-size"]["result"], result)
                self.assertEqual(report["unknown"], slot == 3)
                ready = slot in (1, 4)
                self.assertEqual(check["completed"], ready)
                self.assertEqual(set(report["roots"]), {QUEUED, CONTROL} if ready else {CONTROL})
                self.assertEqual(replay["review_claims"], [] if ready else [ASSIGNED])
                self.assertIn("in_progress", report["issues"][ASSIGNED]["holds"])
                for issue in (QUEUED, ASSIGNED):
                    self.assertEqual(report["issues"][issue]["waiting_on"],
                                     {} if ready else {SERVICE: "landed"})
                if slot >= 3:
                    self.assertEqual(check["conditions"]["pool-size"]["previous"],
                                     dict(revision=self.revisions[1], result="reverted"))
        self.assertEqual(self.example.head(), self.revisions[-1])
        self.assertEqual(git("status", "--porcelain"), "")

    def test_fresh_trial_and_other_mandatory_results_are_both_required(self):
        for missing in ("pool-api", "pool-size"):
            plan, trials, mapping, snapshot, evidence = scenario(self.revisions)
            if missing == "pool-api":
                evidence["history"][SERVICE].pop()
            else:
                del plan["rules"][self.revisions[-1]], trials[self.revisions[-1]]
            replay = self.check(plan, trials, mapping, snapshot, evidence)
            report = replay["frontier"]
            self.assertTrue(report["unknown"])
            self.assertEqual(list(report["roots"]), [CONTROL])
            self.assertEqual(replay["review_claims"], [ASSIGNED])
            conditions = report["acceptance"][SERVICE]["conditions"]
            self.assertIsNone(conditions[missing]["result"])
            self.assertEqual(conditions[missing]["previous"]["revision"], self.revisions[1])

    def test_original_mismatch_fails_at_landing_without_opening_a_window(self):
        # Use the small tree as the original landing for a separate inventory.
        replay = self.check(*scenario(self.revisions[1:2]))
        report = replay["frontier"]
        self.assertEqual(replay["finding"], "reverted_at_landing")
        self.assertFalse(report["unknown"])
        self.assertEqual(list(report["roots"]), [CONTROL])
        self.assertEqual(replay["review_claims"], [ASSIGNED])
        check = report["acceptance"][SERVICE]
        self.assertEqual(check["conditions"]["pool-size"], dict(result="failed", previous=None))

        replay = self.check(*scenario(self.revisions[1:3]))
        report = replay["frontier"]
        self.assertTrue(report["unknown"])
        self.assertEqual(list(report["roots"]), [CONTROL])
        condition = report["acceptance"][SERVICE]["conditions"]["pool-size"]
        self.assertIsNone(condition["result"])
        self.assertEqual(condition["previous"]["result"], "failed")

    def test_replacement_and_explicit_failure_are_known_holds(self):
        plan, trials = inputs(self.example.revisions)
        _, _, mapping, snapshot, evidence = scenario(self.example.revisions)
        replay = self.check(plan, trials, mapping, snapshot, evidence)
        report = replay["frontier"]
        self.assertFalse(report["unknown"])
        self.assertEqual(list(report["roots"]), [CONTROL])
        self.assertEqual(replay["review_claims"], [ASSIGNED])
        check = report["acceptance"][SERVICE]
        self.assertEqual(check["conditions"]["pool-size"]["result"], "superseded")

        args = scenario(self.revisions)
        args[-1]["history"][SERVICE][-1]["results"]["pool-api"] = "failed"
        report = self.check(*args)["frontier"]
        self.assertFalse(report["unknown"])
        self.assertEqual(list(report["roots"]), [CONTROL])

    def test_unavailable_sources_never_grant_credit(self):
        for key in ("history", "requirements", "completed", "queue", "outcomes"):
            args = scenario(self.revisions)
            source = args[-1] if key in args[-1] else args[3]
            source[key] = None
            replay = self.check(*args)
            report = replay["frontier"]
            self.assertTrue(report["unknown"])
            self.assertIn(key, report["missing_sources"])
            self.assertNotIn(QUEUED, report["roots"] or {})
            if key in ("queue", "outcomes"):
                self.assertIsNone(replay["review_claims"])

    def test_transitive_claims_cycles_and_unrelated_assignments(self):
        args = scenario(self.revisions[:2])
        snapshot = args[3]
        queued, assigned, control = snapshot["queue"]
        assigned["requires"] = [QUEUED]
        queued["requires"].append(ASSIGNED)
        other = "sample/pools#24"
        snapshot["queue"].append(dict(control, issue=other))
        snapshot["outcomes"][other] = "in_progress"
        replay = self.check(*args)
        self.assertEqual(replay["review_claims"], [ASSIGNED])
        self.assertEqual(list(replay["frontier"]["roots"]), [CONTROL])

    def test_unrelated_landing_retains_its_own_acceptance_gate(self):
        args = scenario(self.revisions[:2])
        snapshot, evidence = args[3:]
        other = "sample/pools#25"
        snapshot["queue"][2]["requires"] = [other]
        snapshot["outcomes"][other] = "landed"
        snapshot["completed"].append(other)
        self.assertEqual(self.check(*args)["frontier"]["roots"], {})
        evidence["requirements"][other] = dict(revision="r1", mandatory=["pool-size"])
        evidence["history"][other] = [dict(revision="r1", results={"pool-size": "passed"})]
        self.assertEqual(list(self.check(*args)["frontier"]["roots"]), [CONTROL])

    def test_mapping_scope_and_pin_checked_before_observing(self):
        with patch("examples.dependency_reversal.follow") as observer:
            for invalid in (dict(revisions=[]), dict(rules={})):
                args = scenario(self.revisions)
                args[0].update(invalid)
                with self.assertRaises(ValueError):
                    self.check(*args)
            for field in ("issue", "condition", "writer", "original", "artifact",
                          "evidence", "expected"):
                args = scenario(self.revisions)
                args[2][field] = "other/pools#11" if field == "issue" else "other"
                with self.subTest(field=field), self.assertRaises(ValueError):
                    self.check(*args)
            args = scenario(self.revisions)
            args[-1]["requirements"][SERVICE]["revision"] = self.revisions[0]
            with self.assertRaises(ValueError):
                self.check(*args)
            args = scenario(self.revisions)
            args[-1]["history"]["other/pools#11"] = []
            with self.assertRaises(ValueError):
                self.check(*args)
            observer.assert_not_called()

    def test_no_fabricated_results_or_reordered_history(self):
        args = scenario(self.revisions)
        rows = args[-1]["history"][SERVICE]
        rows.reverse()
        with self.assertRaises(ValueError):
            self.check(*args)
        rows.reverse()
        rows[1]["results"]["pool-size"] = "passed"
        with self.assertRaises(ValueError):
            self.check(*args)

    def test_access_boundary_and_no_raw_observations(self):
        args = scenario(self.revisions[:2])
        args[3]["queue"][0]["requires"].append("outside/pools#11")
        result = self.check(*args)
        self.assertIn("inaccessible_predecessor",
                      result["frontier"]["issues"][QUEUED]["unknowns"])
        for private in ("outside", "private-fixture", "limit-r2", "pool.json", "large", "small"):
            self.assertNotIn(private, json.dumps(result))
        for key in ("project", "repository", "vault"):
            with self.assertRaises(ValueError):
                evaluate(self.example.repo, *args, **dict(SCOPE, **{key: "other/pools"}))
