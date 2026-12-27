"""Offline verification of bounded progress, priority and restart handling."""
from dataclasses import replace
import json
import unittest

from scheduling.refill.bounded import compare_poll, poll
from scheduling.refill.bounded_replay import observations, replay
from scheduling.refill.quota_replay import fixture
from scheduling.resume_gate.gate import Reading


def selected(result):
    return [d["attempt"] for d in result["decisions"] if d["reason"] == "eligible"]


def run_page(snapshot, cursor=None, limit=13, readings=None):
    if readings is None:
        readings = observations(snapshot)
    return compare_poll(snapshot, snapshot.observed, readings, queue_id="demo",
                        limit=limit, cursor=cursor)


class Bounded(unittest.TestCase):
    def setUp(self):
        self.cursor = run_page(fixture(60))["cursor"]
        self.next = replace(fixture(61), review_slots=0)

    def test_short_scan_restart_and_ownership_feedback(self):
        report = replay()
        self.assertEqual(report["restart_minute"], 61)
        self.assertEqual(report["model_calls"], 0)
        rows = report["passes"]
        self.assertEqual([r["start"] for r in rows], [0, 13, 0, 13])
        self.assertEqual([len(r["decisions"]) for r in rows], [13, 1, 13, 1])
        self.assertEqual([r["eligible_missed"] for r in rows], [1, 0, 0, 0])
        self.assertEqual(rows[0]["confirmed_missed"], ["proposal-b"])
        self.assertEqual([selected(r) for r in rows], [["attempt-11"], ["proposal-b"], [], []])
        self.assertEqual(rows[1]["position"], "resumed")
        self.assertIsNone(rows[1]["cursor"])
        self.assertEqual(rows[3]["decisions"][0]["reason"], "claimed")
        self.assertEqual(rows[3]["stop"], "end")
        self.assertEqual([r["checks"] for r in rows], [2, 1, 1, 0])
        self.assertEqual([r["audit_checks"] for r in rows], [14, 13, 12, 12])

    def test_one_row_pages_and_unlimited_comparison_cover_both_roles(self):
        snapshot = fixture(60)
        cursor = None
        seen = []
        for index in range(14):
            row = run_page(snapshot, cursor, limit=1)
            self.assertEqual(row["start"], index)
            self.assertEqual(len(row["decisions"]), 1)
            self.assertLessEqual(row["checks"], 1)
            if index == 0:
                self.assertEqual(row["confirmed_missed"], ["attempt-11", "proposal-b"])
            if selected(row):
                seen.extend(selected(row))
                snapshot = replace(snapshot, review_slots=0)
            cursor = row["cursor"]
        self.assertEqual(seen, ["attempt-11", "proposal-b"])
        self.assertIsNone(cursor)

    def test_front_arrival_and_same_length_reorder(self):
        snapshot = self.next
        urgent = replace(snapshot.backlog[1], attempt_id="urgent",
                         work=replace(snapshot.backlog[1].work, key="work-02"))
        inserted = replace(snapshot, backlog=(urgent,) + snapshot.backlog)
        reordered = replace(snapshot, backlog=snapshot.backlog[::-1])
        for changed, expected in ((inserted, "urgent"), (reordered, "proposal-b")):
            row = run_page(changed, self.cursor)
            self.assertEqual((row["position"], row["start"]), ("queue_changed", 0))
            self.assertEqual(selected(row), [expected])
            self.assertEqual(row["eligible_missed"], 0)
            self.assertEqual(len(row["decisions"]), 13)

    def test_new_first_resume_runs_within_one_row(self):
        snapshot = self.next
        apple = snapshot.bundle["projects"]["demo/apple"]
        apple["assignments"]["data"].append(
            dict(id="urgent", issue="work-15", reads=[], writes=["parts/15"], expires=66))
        first = snapshot.resumes[0]
        urgent = replace(first, attempt_id="urgent", account="healthy",
                         work=replace(first.work, key="work-15"))
        inserted = replace(snapshot, resumes=(urgent,) + snapshot.resumes)
        row = run_page(inserted, self.cursor, limit=1, readings=observations(snapshot))
        self.assertEqual((row["position"], row["start"]), ("queue_changed", 0))
        self.assertEqual(selected(row), ["urgent"])
        self.assertEqual(row["checks"], 1)

    def test_early_recovery_and_pinned_route_change_preempt_tail(self):
        snapshot = self.next
        readings = observations(snapshot)
        scope = snapshot.resumes[0].scope
        readings[scope] = Reading(scope, 61, "available", True)
        row = run_page(snapshot, self.cursor, limit=1, readings=readings)
        self.assertEqual(row["position"], "eligibility_changed")
        self.assertEqual(selected(row), ["attempt-0"])
        moved = replace(snapshot.resumes[0], account="healthy")
        changed = replace(snapshot, resumes=(moved,) + snapshot.resumes[1:])
        row = run_page(changed, self.cursor, limit=1, readings=observations(snapshot))
        self.assertEqual(row["position"], "eligibility_changed")
        self.assertEqual(selected(row), ["attempt-0"])

    def test_recheck_lease_controls_and_newly_open_review_slot(self):
        snapshot = self.next
        apple = snapshot.bundle["projects"]["demo/apple"]
        apple["assignments"]["data"][0]["expires"] = 61
        row = run_page(snapshot, self.cursor, limit=1)
        self.assertEqual(row["position"], "eligibility_changed")
        self.assertEqual(row["decisions"][0]["reason"], "ownership_mismatch")
        previous = run_page(replace(fixture(60), review_slots=0))
        current = fixture(61)
        review = current.resumes[-1]
        denied = replace(current, resumes=current.resumes[:-1] + (replace(review, independent=False),))
        row = run_page(denied, previous["cursor"])
        self.assertEqual(row["position"], "eligibility_changed")
        self.assertEqual(row["decisions"][11]["reason"], "not_independent")
        self.assertEqual(row["review"]["left"], 1)
        row = run_page(current, row["cursor"])
        self.assertEqual(row["position"], "eligibility_changed")
        self.assertEqual(selected(row), ["attempt-11"])
        self.assertEqual(row["build"]["left"], 1)

    def test_recheck_dispatcher_and_avoid_borrowing(self):
        previous = fixture(60)
        previous.bundle["projects"]["demo/berry"]["queue"]["data"]["work-00"] = "blocked"
        readings = observations(previous)
        previous = replace(previous, resumes=(), review_slots=0)
        scope = previous.backlog[0].scope
        readings[scope] = Reading(scope, 60, "available", True)
        first = run_page(previous, limit=1, readings=readings)
        current = replace(self.next, resumes=())
        readings[scope] = Reading(scope, 61, "available", True)
        row = run_page(current, first["cursor"], limit=1, readings=readings)
        self.assertEqual(row["position"], "eligibility_changed")
        self.assertEqual(selected(row), ["proposal-a"])
        row = run_page(replace(self.next, build_slots=0, review_slots=1), self.cursor)
        self.assertEqual(selected(row), [])
        self.assertEqual(row["review"]["left"], 1)
        self.assertEqual(row["decisions"][0]["reason"], "role_full")

    def test_partial_inputs_and_missing_quota_are_unknown(self):
        for snapshot in (replace(self.next, resumes=None), replace(self.next, build_slots=None)):
            row = run_page(snapshot, self.cursor, readings={})
            self.assertEqual(row["stop"], "unknown")
            self.assertIsNone(row["cursor"])
            self.assertIsNone(row["eligible_missed"])
        readings = observations(self.next)
        scope = self.next.resumes[0].scope
        readings[scope] = Reading(scope, 60, "quota_exhausted", True)
        row = run_page(self.next, self.cursor, readings=readings)
        self.assertEqual(row["position"], "eligibility_changed")
        self.assertEqual(row["decisions"][0]["reason"], "unknown")
        self.assertIsNone(row["eligible_missed"])
        self.assertEqual(row["confirmed_missed"], ["proposal-b"])
        readings[scope] = Reading(scope, 61, "available", True)
        self.assertEqual(selected(run_page(self.next, row["cursor"], readings=readings)),
                         ["attempt-0"])

    def test_reject_bad_cursor_and_validate_entire_input(self):
        state = json.loads(self.cursor)
        for cursor in ("", "{}", self.cursor[:-1], json.dumps(dict(state, version=2)),
                       json.dumps(dict(state, next=True)), json.dumps(dict(state, next=14)),
                       json.dumps(dict(state, minute=62)), json.dumps(dict(state, queue="0" * 64))):
            with self.assertRaises(ValueError):
                run_page(self.next, cursor)
        with self.assertRaises(ValueError):
            poll(self.next, 61, {}, limit=1, queue_id="different", cursor=self.cursor)
        with self.assertRaises(ValueError):
            run_page(replace(self.next, resumes=self.next.resumes * 2), self.cursor)
        for limit in (-1, True, None):
            with self.assertRaises(ValueError):
                run_page(self.next, self.cursor, limit)
        row = poll(self.next, 61, observations(self.next), queue_id="demo",
                   limit=0, cursor=self.cursor)
        self.assertEqual((row["checks"], row["decisions"]), (0, []))
        self.assertEqual(json.loads(row["cursor"])["next"], 13)
