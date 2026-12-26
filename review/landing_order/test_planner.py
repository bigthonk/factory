"""Offline replays of fictional head, check and composition observations."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from review.landing_order.planner import plan


HERE = Path(__file__).resolve().parent


class Replay(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((HERE / "sample.json").read_text())
        self.heads = {head["branch"]: head for head in self.data["heads"]}
        self.pin = self.data["snapshot"]
        self.current = self.data["current"]

    def report(self, *branches):
        return dict(base="main", branches=list(branches), status="clean", exit=0,
                    revisions={b: self.pin["revisions"][b] for b in ("main", *branches)},
                    subsets=[], pair=None)

    def held(self):
        return {row["branch"]: (row["state"], row["reason"])
                for row in plan(self.data)["held"]}

    def test_order_and_first_blockers(self):
        original = deepcopy(self.data)
        result = plan(self.data)
        self.assertEqual(result["next_group"], ["schema", "api", "docs"])
        self.assertEqual(result["estimate"], dict(fifo_group=["notes"], fifo_invalidated=3,
                                                 proposed_invalidated=1, saved=2))
        self.assertEqual(result["deferred"], [dict(branch="notes", reason="path_overlap")])
        self.assertEqual(result["held"][1], dict(branch="producer", state="blocked",
                                                reason="composition_failed", report=2, trial=0))
        self.assertEqual(self.held(), {
            "client": ("blocked", "dependency/api"),
            "producer": ("blocked", "composition_failed"),
            "consumer": ("blocked", "composition_failed"),
            "retry": ("blocked", "integration/flaky"),
        })
        self.assertEqual(self.data, original)

    def test_no_pairwise_or_prefix_inference(self):
        self.data["reports"] = [self.report("schema", "api"), self.report("api", "notes"),
                                self.report("notes", "schema")]
        self.assertEqual(plan(self.data)["next_group"], ["notes", "schema"])
        self.data["reports"].reverse()
        self.assertEqual(plan(self.data)["next_group"], ["notes", "schema"])
        self.data["reports"] = [self.report("notes", "api", "client")]
        self.assertEqual(plan(self.data)["next_group"], ["notes"])
        self.assertEqual(plan(self.data)["deferred"][0]["reason"], "needs_composition")

    def test_fifo_also_reuses_exact_receipts(self):
        self.data["reports"].append(self.report("notes", "api"))
        estimate = plan(self.data)["estimate"]
        self.assertEqual(estimate, dict(fifo_group=["notes", "api"], fifo_invalidated=2,
                                        proposed_invalidated=1, saved=1))

    def test_returned_groups_are_independent_copies(self):
        self.data["reports"] = [self.report("notes", "api")]
        original = deepcopy(self.data)
        result = plan(self.data)
        result["next_group"].append("extra")
        self.assertEqual(result["estimate"]["fifo_group"], ["notes", "api"])
        result["estimate"]["fifo_group"].clear()
        self.assertEqual(self.data, original)

    def test_same_file_and_ancestor_even_if_combined_check_passed(self):
        self.data["reports"] = [self.report("notes", "docs")]
        for path, expected in [("guide.md", ["notes"]), ("guide.md/file", ["notes"]),
                               ("guide.md2", ["notes", "docs"])]:
            self.heads["docs"]["paths"] = [path]
            self.assertEqual(plan(self.data)["next_group"], expected)

    def test_unresolved_failure_overrides_clean_and_subset_evidence_counts(self):
        self.data["reports"].insert(0, self.report("consumer", "producer"))
        self.assertIn("consumer", self.held())
        self.data["reports"][-1]["subsets"] = [
            dict(branches=["producer"], status="conflict", at="producer")]
        self.pin["revisions"]["consumer"] = self.current["revisions"]["consumer"] = "new"
        self.assertEqual(self.held()["producer"], ("blocked", "composition_conflict"))
        self.assertEqual(self.held()["consumer"], ("stale", "review"))
        self.assertEqual(plan(self.data)["work"]["stale"], 2)

    def test_inconclusive_is_not_a_failure_or_a_green_group(self):
        receipt = self.data["reports"][0]
        receipt.update(status="inconclusive", reason="check timed out")
        receipt.pop("exit")
        self.data["reports"].append(dict(status="inconclusive", reason="unavailable"))
        result = plan(self.data)
        self.assertEqual(result["next_group"], ["notes"])
        self.assertEqual(result["work"]["inconclusive"], 2)
        self.assertNotIn("schema", self.held())

    def test_flaky_retry_requires_fresh_evidence(self):
        check = self.heads["retry"]["checks"]
        check["results"]["integration"] = "passed"
        check["base"] = "old"
        self.assertEqual(self.held()["retry"], ("stale", "checks"))
        check["base"] = "m1"
        self.assertNotIn("retry", self.held())

    def test_stale_or_unpinned_does_not_bypass_receipt_validation(self):
        stale = self.report("api", "docs")
        stale["revisions"]["main"] = "old"
        for bad in (dict(stale, status="bogus"), dict(stale, exit=1),
                    dict(status="inconclusive", base="other", revisions="invalid"),
                    dict(status="inconclusive", reason="unknown", revisions={})):
            self.data["reports"] = [bad]
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                plan(self.data)

    def test_dependency_cycle_and_unknown_parent(self):
        self.heads["api"]["depends_on"] = ["client"]
        self.assertEqual(self.held()["api"], ("blocked", "dependency/client"))
        self.assertIn("client", self.held())
        self.heads["api"]["depends_on"] = ["missing"]
        self.assertEqual(self.held()["api"], ("unknown", "dependency/missing"))

    def test_parent_landed_in_new_observation(self):
        client = self.heads["client"]
        self.data["heads"] = [client]
        self.pin.update(generation="g2", revisions={"main": "m2", "client": "h5"})
        self.data["current"] = deepcopy(self.pin)
        client["checks"]["base"] = "m2"
        self.assertEqual(self.held()["client"], ("unknown", "dependency/api"))
        client["depends_on"] = []
        self.assertEqual(plan(self.data)["next_group"], ["client"])

    def test_missing_and_negative_evidence(self):
        original = self.heads["notes"]
        for updates, expected in [
                (dict(mergeable=None), ("unknown", "mergeability")),
                (dict(mergeable=False, review=None), ("blocked", "unmergeable")),
                (dict(review=None), ("unknown", "review")),
                (dict(review=dict(revision="h1")), ("unknown", "review_requirements")),
                (dict(review=dict(revision="h1", requirements_met=1)),
                 ("unknown", "review_requirements")),
                (dict(review=dict(revision="h1", requirements_met=False)), ("blocked", "review")),
                (dict(required_checks=[]), ("unknown", "required_checks")),
                (dict(required_checks=["integration", "extra"]), ("unknown", "extra")),
                (dict(checks=None), ("unknown", "checks")),
                (dict(checks=dict(original["checks"], revision="old")), ("stale", "checks")),
                (dict(depends_on=None), ("unknown", "dependencies")),
                (dict(paths=["file/../other"]), ("unknown", "paths")),
                (dict(paths=[]), ("unknown", "paths"))]:
            with self.subTest(updates=updates):
                self.data["heads"][0] = dict(original, **updates)
                self.assertEqual(self.held()["notes"], expected)

    def test_missing_inventory_vs_no_known_compositions(self):
        for heads in (["invalid"], [{"branch": 123}], [self.heads["api"]] * 2):
            with self.subTest(heads=heads), self.assertRaises(ValueError):
                plan(dict(self.data, heads=heads))
        for field in ("heads", "reports"):
            self.assertEqual(plan(dict(self.data, **{field: None}))["status"], "unknown_inventory")
            for value in ({}, "invalid"):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    plan(dict(self.data, **{field: value}))
        self.data.pop("reports")
        self.assertEqual(plan(self.data)["status"], "unknown_inventory")
        self.data["reports"] = []
        self.assertEqual(plan(self.data)["next_group"], ["notes"])
        self.data["heads"].pop()
        self.assertEqual(plan(self.data)["status"], "inconsistent_inventory")

    def test_duplicate_tips_invalidate_the_entire_report(self):
        report = self.report("api", "docs", "schema")
        report.update(status="failed", exit=1,
                      subsets=[dict(branches=["api", "docs"], status="clean", exit=0)])
        report["revisions"]["schema"] = report["revisions"]["docs"]
        self.data["reports"] = [report]
        with self.assertRaises(ValueError):
            plan(self.data)

    def test_scope_and_snapshot_guard_before_scanning_heads(self):
        other_base = self.pin["revisions"].copy()
        other_base["release"] = other_base.pop("main")
        for update, reason in [
                (dict(repo="other"), "scope_mismatch"),
                (dict(base="release", revisions=other_base), "scope_mismatch"),
                (dict(generation="g2"), "stale_snapshot"),
                (dict(revisions=dict(self.pin["revisions"], api="new")), "stale_snapshot"),
                (dict(revisions=None), "unknown_snapshot")]:
            self.data["current"] = dict(self.pin, **update)
            result = plan(self.data)
            self.assertEqual(result["status"], reason)
            self.assertEqual(result["next_group"], [])
            self.assertIsNone(result["estimate"])
            self.assertNotIn("revisions", result)
            self.assertEqual(result["work"]["heads"], 0)
            self.assertEqual(result["work"]["trials"], 0)

    def test_malformed_snapshot_vs_unavailable(self):
        repeated = dict(self.pin["revisions"], api="m1")
        for field in ("snapshot", "current"):
            for value in ("bad", dict(self.pin, revisions=repeated), dict(self.pin, repo=[])):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    plan(dict(self.data, **{field: value}))
            self.assertEqual(plan(dict(self.data, **{field: None}))["status"], "unknown_snapshot")

    def test_advancing_base_and_bounded_recomputation(self):
        self.current["revisions"]["main"] = "m2"
        self.current["generation"] = "g2"
        self.assertEqual(plan(self.data)["status"], "stale_snapshot")
        self.data["snapshot"] = deepcopy(self.current)
        result = plan(self.data)
        self.assertFalse(result["next_group"])
        self.assertEqual(result["work"]["stale"], 3)
        self.assertEqual(self.held()["schema"], ("stale", "checks"))
        for name in ("schema", "api", "docs"):
            self.heads[name]["checks"]["base"] = "m2"
        self.assertEqual(plan(self.data)["next_group"], ["api"])
        receipt = self.report("schema", "api", "docs")
        receipt["revisions"]["main"] = "m2"
        self.data["reports"].append(receipt)
        result = plan(self.data)
        self.assertEqual(result["next_group"], ["schema", "api", "docs"])
        self.assertEqual(result["work"], dict(heads=8, trials=4, stale=3, inconclusive=0))

    def test_many_heads_without_subset_search(self):
        self.data["reports"] = []
        for i in range(500):
            branch = "change-" + str(i)
            head = deepcopy(self.heads["notes"])
            head.update(branch=branch, paths=[branch])
            head["checks"]["revision"] = head["review"]["revision"] = branch
            self.current["revisions"][branch] = self.pin["revisions"][branch] = branch
            self.data["heads"].append(head)
        self.data["reports"].append(self.report(*["change-" + str(i) for i in range(250)]))
        result = plan(self.data)
        self.assertEqual(len(result["next_group"]), 250)
        self.assertEqual(result["work"], dict(heads=508, trials=1, stale=0, inconclusive=0))

    def test_cli_read_only_and_invalid_inputs(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"HOME": home, "USERPROFILE": home, "PYTHONPATH": str(HERE.parents[1])}
            if "SYSTEMROOT" in os.environ:
                env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

            def run(payload):
                return subprocess.run(
                    [sys.executable, "-B", "-m", "review.landing_order"],
                    input=payload, text=True, capture_output=True, cwd=home, env=env)

            good = run(json.dumps(self.data))
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertEqual(json.loads(good.stdout), plan(self.data))
            self.assertEqual(run("{}").returncode, 1)
            self.data["reports"][0]["exit"] = 1
            for bad in ('{"heads": [], "heads": []}', "bad", json.dumps(self.data)):
                error = run(bad)
                self.assertEqual(error.returncode, 2)
                self.assertFalse(error.stdout)
                self.assertNotIn("Traceback", error.stderr)
            self.assertEqual(list(Path(home).iterdir()), [])
