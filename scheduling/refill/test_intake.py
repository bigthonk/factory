"""Offline tests for the opt-in refill pass."""
from copy import deepcopy
from dataclasses import replace
import unittest
from unittest.mock import Mock

from scheduling.refill.intake import refill
from scheduling.refill.quota_replay import compare, fixture, replay
from scheduling.resume_gate.gate import Gate, Reading


def available(scope):
    return Reading(scope, 60, "available", True)


def selected(result):
    return [row["attempt"] for row in result["decisions"] if row["reason"] == "eligible"]


class Intake(unittest.TestCase):
    def setUp(self):
        self.snapshot = fixture(60)
        self.first, self.healthy = self.snapshot.backlog
        self.review = self.snapshot.resumes[-1]
        self.held = Reading(self.first.scope, 60, "quota_exhausted", True, 65)
        self.readings = {self.held.scope: self.held,
                         self.review.scope: available(self.review.scope),
                         self.healthy.scope: available(self.healthy.scope)}

    def test_restart_and_recovery(self):
        result = replay()
        self.assertTrue(result["matching_decisions"])
        self.assertEqual(result["restart_minute"], 61)
        self.assertEqual(result["model_calls"], 0)
        self.assertEqual((result["cold_checks"], result["gated_checks"],
                          result["skipped_checks"]), (30, 7, 23))
        rows = result["passes"]
        self.assertEqual([row["cold"]["checks"] for row in rows], [14, 14, 2])
        self.assertEqual([row["gated"]["checks"] for row in rows], [3, 2, 2])
        for row in rows:
            self.assertEqual(row["cold"]["decisions"], row["gated"]["decisions"])
            self.assertEqual(row["eligible_backlog_missed"], 0)
            self.assertEqual(row["gated"]["stop"], "filled")
            self.assertEqual(row["gated"]["review"], dict(free=1, selected=1, left=0))
        for row in rows[:2]:
            self.assertEqual(selected(row["gated"]), ["attempt-11", "proposal-b"])
        self.assertEqual(selected(rows[2]["gated"]), ["attempt-0", "attempt-11"])

    def test_short_scan_misses_eligible_backlog_even_when_decisions_match(self):
        row = compare(self.snapshot, 60, self.readings, Gate(), limit=13)
        self.assertTrue(row["matching_decisions"])
        self.assertEqual(row["eligible_backlog_missed"], 1)
        self.assertEqual(row["confirmed_missed"], ["proposal-b"])
        self.assertEqual(row["audit_checks"], 14)
        self.assertEqual(row["gated"]["stop"], "limit")
        self.assertEqual(row["gated"]["checks"], 2)
        self.assertEqual(row["gated"]["skipped_checks"], 11)
        self.assertEqual(row["gated"]["build"]["left"], 1)
        self.assertEqual(row["gated"]["review"]["left"], 0)

    def test_missing_recovery_can_hide_a_backlog_proposal(self):
        gate = Gate()
        gate.scan(60, [self.first], self.readings.get)
        snap = replace(fixture(61), resumes=(), review_slots=0)
        readings = {c.scope: Reading(c.scope, 61, "available", True) for c in snap.backlog}
        row = compare(snap, 61, readings, gate)
        self.assertFalse(row["matching_decisions"])
        self.assertEqual(row["confirmed_missed"], ["proposal-a"])
        self.assertEqual(selected(row["gated"]), ["proposal-b"])
        # Notices must reach the gate even with zero capacity.
        refill(replace(snap, build_slots=0), 61, readings.get, gate=gate,
               recoveries=[readings[self.first.scope]])
        self.assertTrue(compare(snap, 61, readings, gate)["matching_decisions"])

    def test_lease_binding_and_claim_paths_survive_holds(self):
        snap = self.snapshot
        apple = snap.bundle["projects"]["demo/apple"]
        apple["assignments"]["data"][0]["id"] = "replacement"
        apple["assignments"]["data"][1]["expires"] = 60  # PR still claims work-01
        apple["dispatcher"]["data"]["capacity"] = 20
        backlog = tuple(replace(self.healthy, attempt_id=f"new-{n}",
                                work=replace(self.healthy.work, repo="demo/apple",
                                             key=f"work-{n:02}")) for n in (3, 14, 15))
        snap = replace(snap, resumes=snap.resumes[:3] + snap.resumes[4:], backlog=backlog)
        before = deepcopy(snap)
        check = Mock(side_effect=self.readings.get)
        result = refill(snap, 60, check, gate=Gate())
        self.assertEqual(snap, before)
        reasons = [d["reason"] for d in result["decisions"]]
        self.assertEqual(reasons[:2], ["ownership_mismatch"] * 2)
        self.assertEqual(reasons[-3:], ["claimed", "blocked", "eligible"])
        self.assertEqual(check.call_count, 3)
        self.assertEqual(selected(result), ["attempt-11", "new-15"])

    def test_backlog_batch_protects_budget_paths_and_project_capacity(self):
        snap = replace(self.snapshot, resumes=(), review_slots=0, build_slots=3)
        dispatcher = snap.bundle["projects"]["demo/berry"]["dispatcher"]["data"]
        third = replace(self.healthy, attempt_id="proposal-c",
                        work=replace(self.healthy.work, key="work-02"))
        snap = replace(snap, backlog=snap.backlog + (third,))
        dispatcher["tasks"][1]["writes"] = ["parts/0/file"]
        self.assertEqual(selected(refill(snap, 60, available)), ["proposal-a", "proposal-c"])
        # The first route is held, so its overlapping alternative now fits.
        self.assertEqual(selected(refill(snap, 60, self.readings.get, gate=Gate())),
                         ["proposal-b", "proposal-c"])
        dispatcher["budget_remaining"] = 1
        self.assertEqual(selected(refill(snap, 60, available)), ["proposal-a"])
        dispatcher.update(budget_remaining=None, capacity=1)
        self.assertEqual(selected(refill(snap, 60, available)), ["proposal-a"])

    def test_controls_before_hold_and_no_borrowing_review_slots(self):
        first, second, third, fourth = self.snapshot.resumes[:4]
        resumes = (first, replace(second, authorized=False),
                   replace(third, offer=replace(third.offer, provider="other")),
                   replace(fourth, offer=replace(fourth.offer, extra_cents=1)),
                   replace(self.review, independent=False))
        check = Mock(side_effect=self.readings.get)
        result = refill(replace(self.snapshot, resumes=resumes), 60, check, gate=Gate())
        self.assertEqual([d["reason"] for d in result["decisions"]],
                         ["held", "denied", "provider_mismatch", "included_only",
                          "not_independent", "held", "eligible"])
        self.assertEqual(result["stop"], "end")
        self.assertEqual(result["review"]["left"], 1)
        self.assertEqual(result["skipped_checks"], 1)
        self.assertEqual(check.call_count, 2)

    def test_missing_is_not_exhausted_or_zero(self):
        partial = fixture(60)
        partial.bundle["projects"]["demo/apple"]["assignments"]["complete"] = False
        for snap in (replace(self.snapshot, observed=59), replace(self.snapshot, backlog=None),
                     replace(self.snapshot, review_slots=None), partial):
            row = compare(snap, 60, self.readings, Gate())
            self.assertEqual(row["gated"]["stop"], "unknown")
            self.assertIsNone(row["gated"]["review"])
            self.assertIsNone(row["eligible_backlog_missed"])
            self.assertEqual(row["gated"]["checks"], 0)
        del self.readings[self.first.scope]
        row = compare(self.snapshot, 60, self.readings, Gate())
        self.assertIsNone(row["eligible_backlog_missed"])
        self.assertEqual(row["gated"]["skipped_checks"], 0)
        self.assertEqual(row["gated"]["decisions"][0]["reason"], "unknown")
        self.assertEqual(selected(row["gated"]), ["attempt-11", "proposal-b"])

    def test_scope_and_duplicate_guards(self):
        outside = replace(self.first, work=replace(self.first.work, repo="demo/other"))
        for backlog in ((outside,), (self.first, self.first),
                        (replace(self.first, attempt_id="attempt-0"),), (self.review,)):
            with self.assertRaises(ValueError):
                refill(replace(self.snapshot, resumes=(), backlog=backlog), 60, available)
        for limit in (-1, True):
            with self.assertRaises(ValueError):
                refill(self.snapshot, 60, available, limit=limit)
        check = Mock()
        self.assertEqual(refill(self.snapshot, 60, check, limit=0)["stop"], "limit")
        check.assert_not_called()
