"""Offline checks for issue-level matching and fixed observation windows."""
import json
from pathlib import Path
import unittest

from metrics.review_capacity_cost.compare import compare
from metrics.review_capacity_cost.report import ReceiptConflict
from metrics.verified.report import FIXTURES, build, load
from providers.contract import strict_json


REPO = "demo/grove"
FIRST = REPO + "#b1"


class Comparison(unittest.TestCase):
    def setUp(self):
        self.data = strict_json(Path(__file__).with_name("cohorts.json").read_text(encoding="utf-8"))
        self.decisions = self.data["decisions"]
        self.capacity = self.data["capacity"]
        self.jobs = self.capacity["builds"][FIRST]["checks"]["jobs"]
        self.verified = self.data["verified"]
        self.issues = self.verified["issues"]

    def test_overlapping_waits_and_distinct_issue_denominators(self):
        result = compare(self.data)
        self.assertEqual(result["decisions"], 4)
        self.assertEqual(result["matched_pairs"], 1)
        self.assertEqual(result["comparison"], dict(
            wait=dict(decisions=1, observed_issues=3, accepted=1, accepted_candidates=0,
                      repeated_checks=1),
            start=dict(decisions=1, observed_issues=3, accepted=2, accepted_candidates=1,
                       repeated_checks=0)))
        pair, = result["pairs"]
        self.assertEqual(pair["wait"]["reviewer_minutes"], 5)  # [3,6) union [3,8)
        self.assertEqual(pair["start"]["reviewer_minutes"], 8)
        self.assertEqual(pair["wait"]["issues"][0]["repeated"], [2])
        self.assertFalse(pair["wait"]["issues"][1]["accepted"])  # exactly at end
        self.assertFalse(pair["start"]["issues"][1]["accepted"])  # unverified landing
        self.assertEqual([r["candidate"] for r in result["unmatched"]], [8])
        short, = result["incomplete"]
        self.assertEqual(short["candidate"], 10)
        self.assertIn("horizon", short["gaps"])

    def test_consume_verified_report_and_exclude_late_acceptance(self):
        data = json.loads(json.dumps(self.data).replace(REPO, "example/widgets"))
        data.update(verified=build(load(FIXTURES / "outcomes.jsonl"), load(FIXTURES / "log.jsonl")),
                    epoch="2026-01-03T03:55:00Z")
        comparison = compare(data)["comparison"]
        self.assertEqual(comparison["wait"]["accepted"], 1)  # widgets 1 at 04:00
        self.assertEqual(comparison["start"]["accepted"], 0)  # widgets 5 and 6 after 04:16

    def test_exact_window_at_second_precision_and_later_recording(self):
        self.issues[0].update(accepted_at="2026-01-01T00:03:00Z")
        self.issues[1].update(accepted_at="2026-01-01T00:10:59Z")
        self.assertEqual(compare(self.data)["comparison"]["wait"]["accepted"], 2)
        self.issues[0].update(accepted_at="2026-01-01T00:02:59Z")
        self.assert_gap("already_accepted#1")

    def test_duplicate_receipts_and_retry_attempts(self):
        self.issues.append(self.issues[0].copy())
        key = REPO + "#retry"
        self.capacity["builds"][key] = dict(self.capacity["builds"][FIRST],
                                            checks=dict(complete=True, jobs=[]), head_sha="other")
        self.capacity["observations"][key] = self.capacity["observations"][FIRST]
        self.data["attempts"][key] = 1
        wait = compare(self.data)["comparison"]["wait"]
        self.assertEqual((wait["observed_issues"], wait["accepted"], wait["repeated_checks"]), (3, 1, 1))
        self.jobs[2]["started"] = 8
        with self.assertRaises(ReceiptConflict):
            compare(self.data)

    def test_reject_same_receipt_on_another_attempt_of_same_issue(self):
        key = REPO + "#retry"
        self.data["attempts"][key] = 1
        self.capacity["builds"][key] = self.capacity["builds"][FIRST]
        self.capacity["observations"][key] = self.capacity["observations"][FIRST]
        with self.assertRaises(ReceiptConflict):
            compare(self.data)

    def test_later_attempt_cannot_expose_a_base_change_before_completion(self):
        key = REPO + "#retry"
        self.data["attempts"][key] = 1
        self.capacity["observations"][key] = dict(
            ready=11, events=[dict(minute=12, provider="claude", kind="started")])
        checks = dict(complete=True, jobs=[dict(self.jobs[0], id=3, started=8, completed=9),
                                          dict(self.jobs[1], id=4, started=10, completed=11)])
        self.capacity["builds"][key] = dict(self.capacity["builds"][FIRST], completed=11,
                                            changes=[dict(minute=9, base="blue")], checks=checks)
        for complete in (True, False):
            checks["complete"] = complete
            result = compare(self.data)
            self.assertEqual(result["pairs"][0]["wait"]["issues"][0]["repeated"], [2])
        self.capacity["observations"][key]["ready"] = 8
        with self.assertRaises(ValueError):
            compare(self.data)

    def test_only_in_window_repeat_starts_count(self):
        self.jobs.pop()
        self.jobs[-1].update(started=11, completed=12)
        self.assertEqual(compare(self.data)["comparison"]["wait"]["repeated_checks"], 0)
        self.jobs[-1]["started"] = 10
        self.assertEqual(compare(self.data)["comparison"]["wait"]["repeated_checks"], 1)
        self.decisions[0]["minute"] = 5
        self.jobs[-1]["started"] = 4
        self.assertEqual(compare(self.data)["comparison"]["wait"]["repeated_checks"], 0)

    def test_class_and_queue_depth_must_match(self):
        self.decisions[0]["task_class"] = "feature"
        self.decisions[2]["task_class"] = "feature"  # comparable class, different pressure
        result = compare(self.data)
        self.assertEqual(len(result["unmatched"]), 3)
        self.assertIsNone(result["comparison"])
        self.assertEqual(result["matched_pairs"], 0)

    def test_project_is_part_of_match_and_outcome_key(self):
        other = "demo/orchard"
        self.decisions[1]["repository"] = other
        for mapping in (self.capacity["builds"], self.capacity["observations"], self.data["attempts"]):
            for i in (4, 5, 6):
                mapping[f"{other}#b{i}"] = mapping.pop(f"{REPO}#b{i}")
        self.verified["repositories"][other] = self.verified["repositories"][REPO]
        self.assert_gap("outcome#4")
        for row in self.issues[3:6]:
            row["repository"] = other
        result = compare(self.data)
        self.assertIsNone(result["comparison"])
        self.assertEqual(len(result["unmatched"]), 3)

    def test_pairs_without_replacement_in_time_order(self):
        self.decisions[2]["waiting"].append(11)
        self.issues.append(dict(self.issues[6], issue=11))
        key = REPO + "#extra"
        self.capacity["builds"][key] = self.capacity["builds"][REPO + "#b7"]
        self.capacity["observations"][key] = self.capacity["observations"][REPO + "#b7"]
        self.data["attempts"][key] = 11
        self.decisions.reverse()
        result = compare(self.data)
        self.assertEqual(result["matched_pairs"], 1)
        self.assertEqual(result["pairs"][0]["start"]["candidate"], 6)
        self.assertEqual(result["unmatched"][0]["candidate"], 8)

    def assert_gap(self, gap):
        result = compare(self.data)
        self.assertIsNone(result["comparison"])
        self.assertTrue(any(gap in row["gaps"] for row in result["incomplete"]))

    def test_no_usable_pair_on_incomplete_inventory_or_ambiguous_decision(self):
        for field, value, gap in (("complete", False, "inventory"), ("action", None, "decision"),
                                  ("task_class", None, "decision"), ("waiting", [1], "queue")):
            with self.subTest(field=field):
                original = self.decisions[0][field]
                self.decisions[0][field] = value
                self.assert_gap(gap)
                self.decisions[0][field] = original
        self.capacity["observations"][FIRST]["events"][0]["minute"] = 3
        self.assert_gap("queue")

    def test_partial_wait_and_incomplete_job_inventory(self):
        checks = self.capacity["builds"][FIRST]["checks"]
        checks["complete"] = False
        self.assert_gap("checks:" + FIRST)
        checks["complete"] = True
        self.capacity["observations"][FIRST].update(events=[], observed_through=7)
        self.assert_gap("review:" + FIRST)

    def test_unknown_outcomes_and_coverage(self):
        self.issues[2]["state"] = "unclear"
        self.assert_gap("outcome#3")
        self.issues[2]["state"] = "not_landed"
        for through in (None, "2026-01-01T00:20:59Z"):
            self.verified["repositories"][REPO]["observed_through"] = through
            self.assert_gap("outcome_coverage")
        self.data["verified"] = None
        self.assert_gap("outcome#1")

    def test_reject_ambiguous_bindings_or_unsupported_acceptance(self):
        for field, bad in (("evidence", None), ("accepted_at", None), ("pulls", []),
                           ("evidence_recorded_at", "2026-01-01T00:38:00Z")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                compare(dict(self.data, verified=dict(self.verified, issues=[
                    dict(self.issues[0], **{field: bad})])))
        for changes in (dict(window_minutes=True), dict(attempts={}),
                        dict(decisions=self.decisions * 2),
                        dict(verified=dict(self.verified, issues=self.issues + [dict(self.issues[1], issue=1)]))):
            with self.assertRaises(ValueError):
                compare(dict(self.data, **changes))
