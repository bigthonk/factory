"""Synthetic per-slot diagnostics against the existing refill and stall adapters."""
from copy import deepcopy
from dataclasses import replace
import json
import unittest

from scheduling.idle.eligibility import diagnose
from scheduling.idle.eligibility_replay import example, replay
from scheduling.refill.intake import refill
from scheduling.refill.quota_replay import fixture
from scheduling.resume_gate.gate import Gate, Reading


class Eligibility(unittest.TestCase):
    def setUp(self):
        self.snapshot, self.observations, self.readings = example()
        self.roles = {"second": "build"}
        self.capacity = self.observations["capacity"]["data"]
        self.slot = self.capacity["slots"]["second"]
        self.processes = self.observations["processes"]["data"]
        self.last = self.snapshot.backlog[-1]

    def report(self, limit=35):
        return diagnose(self.snapshot, self.observations, 60, self.readings,
                        limit=limit, roles=self.roles)

    def row(self, limit=35):
        return self.report(limit)["slots"]["second"]

    def test_replay_against_real_bounded_refill(self):
        bounded = refill(self.snapshot, 60, self.readings.get, gate=Gate(), limit=35)
        self.assertEqual(bounded["stop"], "limit")
        self.assertEqual(bounded["build"]["left"], 1)
        self.assertEqual((bounded["checks"], bounded["skipped_checks"]), (1, 34))
        reports = replay()
        for result in reports.values():
            self.assertEqual(result["stall_status"], "unused_eligible_capacity")
            self.assertEqual(result["model_calls"], 0)
            self.assertNotIn(self.last.account, json.dumps(result))
            self.assertNotIn(self.snapshot.resumes[0].account, json.dumps(result))
        short, held, missing = [reports[name]["slots"]["second"]
                                for name in ("short_scan", "all_held", "missing")]
        self.assertEqual(short["reason"], "scan_cutoff")
        self.assertIs(short["exhausted"], False)
        self.assertEqual(short["first_eligible"], dict(position=36, project="demo/berry",
                                                       issue="work-24", source="backlog"))
        self.assertEqual(short["held_by_scope"], [dict(first_position=1, rows=35)])
        self.assertEqual((short["local_checks"], short["skipped_checks"]), (2, 34))
        self.assertEqual(held["reason"], "hard_provider_block")
        self.assertIs(held["exhausted"], True)
        self.assertEqual(held["held_by_scope"], [dict(first_position=1, rows=36)])
        self.assertEqual((held["local_checks"], held["skipped_checks"]), (1, 35))
        self.assertEqual(missing["reason"], "unknown")
        self.assertIsNone(missing["exhausted"])
        self.assertIsNone(missing["first_eligible"])
        self.assertEqual((missing["local_checks"], missing["skipped_checks"]), (2, 34))

    def test_in_window_and_empty_are_distinct_and_inputs_unchanged(self):
        inputs = (self.snapshot, self.observations, self.readings)
        before = deepcopy(inputs)
        self.assertEqual(self.row(36)["reason"], "eligible_in_window")
        self.assertEqual(inputs, before)
        self.snapshot = replace(self.snapshot, resumes=(), backlog=())
        row = self.row(0)
        self.assertEqual(row["reason"], "queue_exhausted")
        self.assertIs(row["exhausted"], True)
        self.assertEqual(row["local_checks"], 0)

    def test_earlier_unknown_cannot_establish_first_or_exhaustion(self):
        first = self.snapshot.backlog[0]
        self.snapshot = replace(self.snapshot, resumes=(), backlog=(first, self.last))
        for reading in (None, Reading(first.scope, 59, "available", True),
                        Reading(first.scope, 60, "quota_exhausted", False),
                        self.readings[self.last.scope]):
            self.readings[first.scope] = reading
            row = self.row(1)
            self.assertEqual(row["reason"], "unknown")
            self.assertIsNone(row["first_eligible"])
            self.assertIsNone(row["exhausted"])
            self.assertEqual(row["held_by_scope"], [])

    def test_independent_review_and_build_have_separate_slots_and_holds(self):
        review = fixture(60).resumes[-1]
        self.roles["third"] = "review"
        self.processes["third"] = dict(role="idle")
        self.capacity["slots"]["third"] = deepcopy(self.slot)
        self.readings[review.scope] = Reading(review.scope, 60, "available", True)
        for independent, expected in ((False, "missing_independent_reviewer"),
                                      (None, "unknown"), (True, "eligible_in_window")):
            resumes = self.snapshot.resumes[:11] + (replace(review, independent=independent),)
            self.snapshot = replace(self.snapshot, resumes=resumes, review_slots=1)
            rows = self.report(36)["slots"]
            self.assertEqual(rows["third"]["reason"], expected)
            self.assertEqual(rows["third"]["local_checks"], int(independent is True))
            self.assertEqual(rows["second"]["reason"], "scan_cutoff")
            self.assertEqual(rows["second"]["first_eligible"]["position"], 37)
            self.assertEqual(rows["second"]["held_by_scope"], [dict(first_position=1, rows=35)])
        self.capacity["pressure"]["reviewers_free"] = 0
        rows = self.report()["slots"]
        self.assertEqual(rows["second"]["reason"], "missing_independent_reviewer")
        self.assertEqual(rows["third"]["first_eligible"]["position"], 12)
        self.snapshot = replace(self.snapshot, review_slots=0)
        self.assertEqual(self.report()["slots"]["third"]["reason"], "role_full")

    def test_pins_sharing_and_project_route_are_mandatory(self):
        self.slot["borrowers"] = []
        row = self.row()
        self.assertEqual(row["held_by_scope"], [dict(first_position=1, rows=11)])
        self.assertNotIn("demo/berry", json.dumps(row))
        self.slot["borrowers"] = ["demo/berry"]
        routes = self.capacity["routes"]
        routes["demo/berry"]["providers"] = []
        self.assertIsNone(self.row()["first_eligible"])
        routes["demo/berry"]["providers"] = ["codex", "other"]
        changed = replace(self.last, work=replace(self.last.work, provider="other"),
                          offer=replace(self.last.offer, provider="other"))
        self.readings[changed.scope] = Reading(changed.scope, 60, "available", True)
        self.snapshot = replace(self.snapshot, resumes=(), backlog=(changed,))
        self.assertEqual(self.row()["reason"], "hard_provider_block")
        self.assertEqual(self.row()["local_checks"], 0)

    def test_borrower_before_home_keeps_refill_order_across_cutoff(self):
        apple = self.snapshot.bundle["projects"]["demo/apple"]
        apple["queue"]["data"]["work-15"] = "approved"
        apple["dispatcher"]["data"]["capacity"] = 20
        home = replace(self.last, attempt_id="home",
                       work=replace(self.last.work, repo="demo/apple", key="work-15"))
        self.snapshot = replace(self.snapshot, backlog=self.snapshot.backlog + (home,))
        for limit, reason in ((35, "scan_cutoff"), (36, "eligible_in_window")):
            row = self.row(limit)
            self.assertEqual(row["reason"], reason)
            self.assertEqual(row["first_eligible"]["position"], 36)
            self.assertEqual(row["first_eligible"]["project"], "demo/berry")
        self.slot["borrowers"] = []
        self.assertEqual(self.row(36)["first_eligible"]["position"], 37)

    def test_busy_lease_not_reused_and_permitted_borrower_keeps_position(self):
        first = self.snapshot.resumes[0]
        self.slot.update(home="demo/berry", borrowers=["demo/apple"])
        self.readings[first.scope] = Reading(first.scope, 60, "available", True)
        self.assertEqual(self.row()["first_eligible"]["project"], "demo/apple")
        self.processes["busy"] = dict(role="checks", project=first.work.repo, issue=first.work.key)
        self.capacity["slots"]["busy"] = deepcopy(self.slot)
        result = self.report(0)
        self.assertEqual(set(result["slots"]), {"second"})
        self.assertEqual(result["slots"]["second"]["first_eligible"]["position"], 2)

    def test_refill_controls_before_scope_reuse_and_window_isolation(self):
        a, b, c, d = self.snapshot.resumes[:4]
        d = replace(d, window="other")
        self.readings[d.scope] = Reading(d.scope, 60, "quota_exhausted", True)
        resumes = (a, replace(b, authorized=False), replace(c, attempt_id="wrong"), d)
        self.snapshot = replace(self.snapshot, resumes=resumes, backlog=())
        row = self.row()
        self.assertEqual(row["decisions"], dict(held=2, denied=1, ownership_mismatch=1))
        self.assertEqual(row["held_by_scope"], [dict(first_position=1, rows=1),
                                               dict(first_position=4, rows=1)])
        self.assertEqual(row["local_checks"], 2)

    def test_claim_controls_do_not_establish_a_provider_block(self):
        offer = self.last.offer
        cases = {
            "denied": replace(self.last, authorized=False),
            "inactive": replace(self.last, active=False),
            "provider_mismatch": replace(self.last, offer=replace(offer, provider="other")),
            "invalid_demand": replace(self.last, offer=replace(offer, amount=0)),
            "included_only": replace(self.last, offer=replace(offer, extra_cents=1)),
        }
        for reason, claim in cases.items():
            with self.subTest(reason=reason):
                self.snapshot = replace(self.snapshot, resumes=(), backlog=(claim,))
                row = self.row()
                self.assertEqual(row["reason"], "claim_blocked")
                self.assertEqual(row["decisions"], {reason: 1})
                self.assertEqual(row["held_by_scope"], [])
                self.assertEqual(row["local_checks"], 0)

    def test_dispatcher_and_pool_constraints_before_witness(self):
        dispatcher = self.snapshot.bundle["projects"]["demo/berry"]["dispatcher"]["data"]
        dispatcher["budget_remaining"] = 0
        self.snapshot = replace(self.snapshot, resumes=(), backlog=(self.last,))
        self.assertEqual(self.row()["decisions"], {"blocked": 1})
        dispatcher["budget_remaining"] = 1
        pool = self.capacity["pools"]["shared"]
        pool["remaining"] = pool["review_reserve"]
        self.assertEqual(self.row()["reason"], "hard_provider_block")
        pool["remaining"] = None
        self.assertEqual(self.row()["reason"], "unknown")
        pool["remaining"] = 8
        self.capacity["pressure"]["build_slots"] = 0
        stop = self.row()
        self.assertEqual(stop["reason"], "global_cap")
        self.assertEqual((stop["local_checks"], stop["skipped_checks"]), (0, 0))
        self.assertEqual(stop["held_by_scope"], [])
        self.assertEqual(stop["decisions"], {})
        self.capacity["pressure"]["build_slots"] = 1
        self.capacity["routes"]["demo/berry"]["turns"] = 2
        self.assertEqual(self.row()["reason"], "unknown")

    def test_unknown_snapshot_role_and_failed_intake(self):
        self.roles = {}
        self.assertEqual(self.row()["reason"], "unknown")
        self.roles["second"] = "build"
        self.snapshot = replace(self.snapshot, observed=59, resumes=None)
        self.assertEqual(self.row()["reason"], "unknown")
        self.assertIn("candidates", self.report()["refill_gaps"])
        self.observations["intake"]["data"] = False
        self.assertEqual(self.row()["reason"], "blocked_intake")
        self.observations["processes"]["complete"] = False
        self.assertIsNone(self.report()["slots"])

    def test_unfiltered_validation(self):
        with self.assertRaises(ValueError):
            self.report(True)
        self.slot["borrowers"] = []
        self.snapshot = replace(self.snapshot, backlog=(self.last, self.last))
        with self.assertRaises(ValueError):
            self.report()
