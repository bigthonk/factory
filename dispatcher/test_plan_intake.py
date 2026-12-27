"""Synthetic, one-pass intake through the local planner."""
import json
import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

from dispatcher.plan import plan_intake
from scheduling.idle.eligibility_replay import example
from scheduling.refill.intake import refill
from scheduling.refill.quota_replay import fixture
from scheduling.resume_gate.gate import Reading


class IntakePlanTests(unittest.TestCase):
    def setUp(self):
        self.snapshot, _, self.readings = example()
        self.first, *_, self.last = self.snapshot.backlog

    def preview(self, snapshot, rows=36, lookups=2):
        evidence = Mock()
        evidence.get.side_effect = self.readings.get
        result = plan_intake(snapshot, 60, evidence, row_limit=rows, lookup_limit=lookups)
        self.assertEqual(result["checks"], evidence.get.call_count)
        self.assertLessEqual(result["checks"], lookups)
        self.assertLessEqual(result["rows"], rows)
        self.assertEqual(result["model_calls"], 0)
        self.assertTrue(result["dry_run"])
        return result

    def test_admits_row_36_in_one_pass(self):
        before = deepcopy(self.snapshot)
        result = self.preview(self.snapshot)
        self.assertEqual(self.snapshot, before)
        self.assertEqual(result["stop"], "filled")
        self.assertTrue(result["complete"])
        self.assertEqual((result["rows"], result["checks"], result["skipped_checks"]),
                         (36, 2, 34))
        self.assertEqual(result["build"], dict(free=1, selected=1, left=0))
        self.assertEqual(result["assigned"], [dict(source="backlog", repo="demo/berry",
                         issue="work-24", role="build", attempt="proposal-24",
                         provider="codex", reason="eligible")])
        reference = refill(self.snapshot, 60, self.readings.get)
        self.assertEqual(result["decisions"], reference["decisions"])
        for claim in (self.first, self.last):
            self.assertNotIn(claim.account, json.dumps(result))

    def test_all_held_finishes_even_after_last_lookup(self):
        held = replace(self.last, account=self.first.account)
        snapshot = replace(self.snapshot, backlog=self.snapshot.backlog[:-1] + (held,))
        result = self.preview(snapshot, lookups=1)
        self.assertTrue(result["complete"])
        self.assertEqual(result["stop"], "end")
        self.assertEqual(result["assigned"], [])
        self.assertEqual(result["build"]["left"], 1)
        self.assertEqual((result["checks"], result["skipped_checks"]), (1, 35))
        self.assertEqual([row["reason"] for row in result["decisions"]], ["held"] * 36)

    def test_each_bound_reports_partial_coverage(self):
        for rows, lookups, stop, count, probes in (
                (35, 2, "row_limit", 35, 1), (36, 1, "lookup_limit", 36, 1),
                (0, 2, "row_limit", 0, 0), (36, 0, "lookup_limit", 1, 0)):
            with self.subTest(rows=rows, lookups=lookups):
                result = self.preview(self.snapshot, rows, lookups)
                self.assertFalse(result["complete"])
                self.assertEqual(result["assigned"], [])
                self.assertEqual((result["stop"], result["rows"], result["checks"]),
                                 (stop, count, probes))
                if stop == "lookup_limit":
                    self.assertEqual(result["decisions"][-1]["reason"], stop)
        for bad in (-1, True, None, 1.5):
            with self.assertRaises(ValueError):
                self.preview(self.snapshot, rows=bad)
            with self.assertRaises(ValueError):
                self.preview(self.snapshot, lookups=bad)

    def test_incomplete_evidence_is_not_exhaustion(self):
        reading = self.readings[self.last.scope]
        for invalid in (None, replace(reading, observed=59), replace(reading, authoritative=False),
                        replace(reading, scope=self.first.scope)):
            self.readings[self.last.scope] = invalid
            result = self.preview(self.snapshot)
            self.assertEqual(result["assigned"], [])
            self.assertEqual(result["decisions"][-1]["reason"], "unknown")
            self.assertFalse(result["complete"])
            self.assertEqual(result["checks"], 2)
        missing = self.preview(replace(self.snapshot, resumes=None))
        self.assertFalse(missing["complete"])
        self.assertEqual(missing["gaps"], {"candidates": "missing"})
        self.assertIsNone(missing["build"])
        empty = self.preview(replace(self.snapshot, resumes=(), backlog=()), 0, 0)
        self.assertTrue(empty["complete"])
        self.assertEqual(empty["build"]["left"], 1)

    def test_scope_changes_and_claim_controls_precede_hold_reuse(self):
        a, b, c, d, e, f, g = self.snapshot.resumes[:7]
        other = replace(e, work=replace(e.work, provider="other"),
                        offer=replace(e.offer, provider="other"))
        later = replace(g, window="later")
        self.readings[other.scope] = Reading(other.scope, 60, "quota_exhausted", True)
        self.readings[later.scope] = Reading(later.scope, 60, "available", True)
        resumes = (a, replace(b, authorized=False), replace(c, attempt_id="wrong"),
                   replace(d, offer=other.offer), other, f, later)
        snapshot = replace(self.snapshot, resumes=resumes)
        result = self.preview(snapshot, lookups=3)
        self.assertEqual([d["reason"] for d in result["decisions"]],
                         ["held", "denied", "ownership_mismatch", "provider_mismatch",
                          "held", "held", "eligible"])
        self.assertEqual((result["checks"], result["skipped_checks"]), (3, 1))
        self.assertEqual(result["assigned"][0]["attempt"], later.attempt_id)

    def test_resumes_first_and_review_capacity_is_protected(self):
        snapshot = fixture(60)
        build, review = snapshot.resumes[0], snapshot.resumes[-1]
        for claim in (build, review):
            self.readings[claim.scope] = Reading(claim.scope, 60, "available", True)
        for independent, reason in ((True, "eligible"), (False, "not_independent"),
                                    (None, "unknown")):
            resumes = (build, replace(review, independent=independent))
            result = self.preview(replace(snapshot, resumes=resumes))
            self.assertEqual(result["assigned"][0]["attempt"], build.attempt_id)
            self.assertEqual(result["decisions"][1]["reason"], reason)
            self.assertEqual(result["review"]["left"], int(independent is not True))
            self.assertEqual(result["complete"], independent is not None)
            self.assertTrue(all(row["reason"] == "role_full" for row in result["decisions"][2:]))

    def test_build_hold_does_not_cover_an_independent_review(self):
        snapshot = fixture(60)
        review = snapshot.resumes[-1]
        self.readings[review.scope] = Reading(review.scope, 60, "available", True)
        result = self.preview(snapshot, lookups=3)
        self.assertEqual([row["attempt"] for row in result["assigned"]],
                         [review.attempt_id, "proposal-b"])
        self.assertEqual((result["checks"], result["skipped_checks"]), (3, 11))

    def test_backlog_keeps_supplied_priority_and_batch_path_constraints(self):
        snapshot = replace(self.snapshot, resumes=(), build_slots=2,
                           backlog=(self.last, self.first, self.snapshot.backlog[1]))
        dispatcher = snapshot.bundle["projects"]["demo/berry"]["dispatcher"]["data"]
        dispatcher["tasks"][24].update(priority=0, writes=["parts/0"])
        self.readings[self.first.scope] = Reading(self.first.scope, 60, "available", True)
        result = self.preview(snapshot)
        self.assertEqual([row["issue"] for row in result["assigned"]], ["work-24", "work-01"])
        self.assertEqual(result["decisions"][1]["reason"], "does_not_fit")
        self.assertEqual(result["checks"], 2)

    def test_only_holds_are_cached_and_bound_preserves_prior_admissions(self):
        snapshot = replace(self.snapshot, resumes=(), build_slots=2)
        self.readings[self.first.scope] = Reading(self.first.scope, 60, "available", True)
        result = self.preview(snapshot, lookups=1)
        self.assertEqual([row["reason"] for row in result["decisions"]],
                         ["eligible", "lookup_limit"])
        self.assertEqual(result["build"]["left"], 1)
        self.assertFalse(result["complete"])
        result = self.preview(snapshot)
        self.assertEqual([row["issue"] for row in result["assigned"]], ["work-00", "work-01"])
        del self.readings[self.first.scope]
        result = self.preview(snapshot)
        self.assertEqual([row["reason"] for row in result["decisions"]],
                         ["unknown", "unknown", "lookup_limit"])
        self.assertEqual(result["assigned"], [])
        self.assertEqual(result["skipped_checks"], 0)
