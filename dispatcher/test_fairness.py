"""Offline evidence for the local opportunity history."""
import json
import unittest
from copy import deepcopy
from dataclasses import replace

from dispatcher.fairness import BuildSlot, Poll, example, history
from scheduling.refill.quota_replay import fixture
from scheduling.resume_gate.gate import Reading


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = fixture(60)
        self.resume = self.snapshot.resumes[0]
        self.first, self.last = self.snapshot.backlog
        self.slot = BuildSlot("codex", ("demo/apple", "demo/berry"), None)
        self.readings = {c.scope: Reading(c.scope, 60, "available", True)
                         for c in (self.first, self.last)}
        self.dispatcher = self.snapshot.bundle["projects"]["demo/berry"]["dispatcher"]["data"]

    def poll(self, *claims, slots=None):
        if slots is None:
            slots = (self.slot,)
        snapshot = replace(self.snapshot, backlog=claims, build_slots=len(slots))
        return Poll(60, snapshot, self.readings, slots)

    def decision(self, poll):
        issue, = history([poll])["issues"]
        row, = issue["polls"]
        self.assertEqual(issue["missed"], int(row["outcome"] == "bypassed"))
        return row

    def test_replay_reports_only_two_confirmed_bypasses(self):
        polls = example()
        before = deepcopy(polls)
        report = history(reversed(polls))
        self.assertEqual(report, history(polls))
        self.assertEqual(before, polls)
        self.assertTrue(report["dry_run"])
        self.assertFalse(report["complete"])
        self.assertEqual((report["polls"], report["duplicates"]), (5, 1))
        self.assertEqual([gap["first"] for gap in report["gaps"]], [63, 64])
        self.assertEqual(report["oldest_missed"], 62)
        item, = report["issues"]
        self.assertEqual((item["missed"], item["oldest_missed"]), (2, 62))
        self.assertEqual([(p["minute"], p["outcome"], p["reason"]) for p in item["polls"]],
                         [(60, "no_opportunity", "held"), (61, "deferred", "slots_taken"),
                          (62, "bypassed", "unexplained"), (65, "bypassed", "unexplained")])
        self.assertEqual(item["polls"][1]["higher"],
                         [dict(project="demo/apple", issue="work-00", source="resume")])
        for claim in (self.resume, self.last):
            for label in (claim.account, claim.window, claim.attempt_id):
                self.assertNotIn(label, json.dumps(report))

    def test_capacity_is_build_provider_and_project_specific(self):
        for slots in ((), (replace(self.slot, provider="other"),),
                      (replace(self.slot, projects=("demo/apple",)),)):
            with self.subTest(slots=slots):
                row = self.decision(self.poll(self.first, slots=slots))
                self.assertEqual(row["reason"], "no_compatible_slot")
                self.assertEqual(row["outcome"], "no_opportunity")

    def test_only_consumed_compatible_slots_explain_deferral(self):
        busy = replace(self.slot, started=self.resume.attempt_id)
        for second, expected in ((self.slot, "bypassed"),
                                 (replace(self.slot, provider="other"), "deferred")):
            row = self.decision(self.poll(self.first, slots=(busy, second)))
            self.assertEqual(row["outcome"], expected)
            self.assertEqual(len(row["higher"]), 1)
        row = self.decision(self.poll(self.first, slots=(
            replace(busy, projects=("demo/apple",)), self.slot)))
        self.assertEqual((row["outcome"], row["higher"]), ("bypassed", []))

    def test_actual_claim_order_and_successful_start(self):
        for claims, expected in (((self.first, self.last), "deferred"),
                                 ((self.last, self.first), "bypassed")):
            slot = replace(self.slot, started=self.first.attempt_id)
            result = history([self.poll(*claims, slots=(slot,))])
            rows = {item["issue"]: item["polls"][0] for item in result["issues"]}
            self.assertEqual(rows["work-00"]["outcome"], "started")
            self.assertEqual(rows["work-01"]["outcome"], expected)
            self.assertTrue(result["complete"])

    def test_project_budget_can_bind_despite_a_spare_slot(self):
        self.dispatcher["budget_remaining"] = 1
        slots = (replace(self.slot, started=self.first.attempt_id), self.slot)
        report = history([self.poll(self.first, self.last, slots=slots)])
        later = report["issues"][1]["polls"][0]
        self.assertEqual((later["outcome"], later["reason"]), ("deferred", "project_limit"))
        self.assertEqual(later["higher"][0]["issue"], self.first.work.key)
        self.assertIsNone(report["oldest_missed"])

    def test_planner_and_claim_controls_apply_before_counting(self):
        self.assertEqual(self.decision(self.poll(replace(self.first, authorized=False)))["reason"],
                         "denied")
        self.dispatcher["capacity"] = 0
        self.assertEqual(self.decision(self.poll(self.first))["reason"], "does_not_fit")
        self.dispatcher["capacity"] = 2
        self.dispatcher["tasks"][0]["requires"] = ["pending"]
        self.assertEqual(self.decision(self.poll(self.first))["reason"], "blocked")

    def test_missing_is_distinct_from_no_opportunities(self):
        poll = self.poll(self.first)
        empty = history([self.poll()])
        self.assertTrue(empty["complete"])
        self.assertEqual(empty["issues"], [])
        self.assertFalse(history([])["complete"])
        for partial in (replace(poll, snapshot=None), replace(poll, slots=None),
                        replace(poll, slots=()), replace(poll, minute=59),
                        replace(poll, snapshot=replace(poll.snapshot, backlog=None))):
            result = history([partial])
            self.assertFalse(result["complete"])
            self.assertTrue(result["gaps"])
            self.assertIsNone(result["oldest_missed"])
        for readings in (None, {}, {self.first.scope: Reading(self.first.scope, 59,
                                                              "available", True)}):
            result = history([replace(poll, readings=readings)])
            self.assertFalse(result["complete"])
            self.assertEqual(result["unknown"], 1)
            self.assertEqual(result["issues"][0]["missed"], 0)

    def test_conflicting_or_unverified_starts_cannot_explain_a_miss(self):
        busy = replace(self.slot, started=self.resume.attempt_id)
        poll = self.poll(self.last, slots=(busy,))
        with self.assertRaises(ValueError):
            history([poll, self.poll(self.last)])
        for slots in ((busy, busy), (replace(busy, started="unknown"),),
                      (replace(busy, started=self.snapshot.resumes[-1].attempt_id),)):
            with self.assertRaises(ValueError):
                history([self.poll(self.last, slots=slots)])
        self.readings.pop(self.resume.scope)
        result = history([poll])
        self.assertIn("starts", result["gaps"][0]["reason"])
        self.assertIsNone(result["oldest_missed"])

    def test_project_and_issue_identity_survives_attempt_changes(self):
        apple = replace(self.last, work=replace(self.last.work, repo="demo/apple"),
                        attempt_id="another")
        project = self.snapshot.bundle["projects"]["demo/apple"]
        project["assignments"]["data"] = []
        project["prs"]["data"] = []
        poll = self.poll(apple, self.last)
        poll = replace(poll, snapshot=replace(poll.snapshot, resumes=()))
        later = example()[2]
        later = replace(later, snapshot=replace(later.snapshot, backlog=(
            replace(self.last, attempt_id="fresh"),)))
        result = history([poll, later])
        self.assertEqual([(i["project"], i["issue"], i["missed"]) for i in result["issues"]],
                         [("demo/berry", "work-01", 2), ("demo/apple", "work-01", 1)])
        self.assertEqual(result["oldest_missed"], 60)

    def test_priority_filter_keeps_earlier_competitors(self):
        self.dispatcher["tasks"][0]["priority"] = 2
        self.dispatcher["tasks"][1]["priority"] = 0
        slot = replace(self.slot, started=self.first.attempt_id)
        poll = self.poll(self.first, self.last, slots=(slot,))
        self.assertEqual(self.decision(poll)["outcome"], "deferred")
        self.assertEqual(len(history([poll], max_priority=2)["issues"]), 2)
