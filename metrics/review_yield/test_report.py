"""Offline checks against the hand-counted ledger in README.md."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from metrics.review_yield.report import report
from review import route

SAMPLE = Path(__file__).with_name("events.jsonl")


def feature(events):
    return report(events)["by_task_type"][0]


class YieldTests(unittest.TestCase):
    def setUp(self):
        self.events = route.load(SAMPLE)

    def test_hand_counted_rounds(self):
        group = feature(self.events)
        self.assertEqual(group["task_type"], "feature")
        columns = ("round", "new_verified", "verified_per_minute", "repeats",
                   "recurrences", "late_blockers", "verified_on_repeat",
                   "missing_review_verdicts", "missing_finding_verdicts")
        actual = [tuple(row[key] for key in columns) for row in group["rounds"]]
        self.assertEqual(actual, [
            (1, 1, 0.2,   0, 0, 0, 0, 0, 0),
            (2, 0, None,  2, 0, 0, 0, 1, 1),
            (3, 1, None,  1, 0, 0, 0, 0, 0),
            (4, 0, 0.0,   3, 1, 0, 1, 0, 0),
            (5, 1, 0.125, 2, 0, 1, 0, 0, 0),
        ])
        self.assertEqual(group["total"], dict(
            reviews=5, timed_reviews=4, known_minutes=19, new_verified=3,
            verified_per_minute=None, new_unconfirmed=1, repeats=8, recurrences=1,
            repeated_nits=4, late_blockers_reported=1, late_blockers=1,
            verified_on_repeat=1, missing_review_verdicts=1,
            missing_finding_verdicts=1, missing_finding_lists=0))

    def test_rename_repair_and_regression(self):
        issue = report(self.events)["issues"]["table"]
        findings = issue["findings"]
        self.assertEqual(set(findings), {"empty", "style", "extra", "bounds", "large"})
        self.assertEqual(findings["extra"]["first_round"], 3)
        self.assertEqual(findings["bounds"]["first_round"], 2)
        self.assertEqual(findings["bounds"]["first_verified_round"], 4)
        self.assertIsNone(findings["style"]["first_verified_round"])
        self.assertEqual(findings["empty"]["decisions"], [
            dict(round=3, revision="c", event="e6", decision="fixed", reported_as="no-rows",
                 applied=True, evidence=True, status="fixed")])
        rows = issue["rounds"]
        empty = [f for r in rows for f in r["findings"] if f["id"] == "empty"]
        self.assertEqual([f["recurrence"] for f in empty], [False, False, True, False])
        self.assertEqual([f["previous_severity"] for f in empty],
                         [None, "blocker", "should-fix", "blocker"])
        self.assertTrue(empty[1]["reproducible"])
        self.assertIsNone(rows[1]["findings"][-1]["reproducible"])
        self.assertEqual(sum(f["id"] == "style" and f["repeat"]
                             for row in rows for f in row["findings"]), 4)

    def test_unaccepted_fix_and_omission_do_not_create_recurrence(self):
        self.events[5]["reviewer"] = "WRITER"
        issue = report(self.events)["issues"]["table"]
        decision = issue["findings"]["empty"]["decisions"][0]
        self.assertFalse(decision["applied"])
        self.assertEqual(decision["status"], "open")
        self.assertFalse(issue["rounds"][3]["findings"][0]["recurrence"])
        del self.events[5]["fixed"]
        self.assertEqual(feature(self.events)["total"]["recurrences"], 0)

    def test_adjudication_preserves_router_authority_and_round(self):
        decision = dict(id="e10", issue="table", minute=28, kind="adjudication",
                        adjudicator="writer", revision="d", decisions=[
                            dict(id="no-rows", decision="dismiss", reason="outside criteria")])
        accepted = dict(decision, id="e11", adjudicator="third")
        result = report(self.events + [decision, accepted])["issues"]["table"]
        actions = result["findings"]["empty"]["decisions"][1:]
        self.assertEqual([(a["applied"], a["round"], a["status"]) for a in actions],
                         [(False, 5, "open"), (True, 5, "dismissed")])
        self.assertEqual(len(result["rounds"]), 5)

    def test_late_boundary_and_limit(self):
        self.events[5]["findings"][0]["severity"] = "blocker"
        self.assertEqual(feature(self.events)["total"]["late_blockers"], 2)
        revised = dict(self.events[6], id="e10", minute=28, revision="e")
        sixth = dict(self.events[5], id="e11", minute=30, revision="e", findings=[])
        result = report(self.events + [revised, sixth])
        self.assertFalse(result["issues"]["table"]["findings"]["empty"]["decisions"][-1]["applied"])
        control = report(self.events[:-1] + [revised, sixth])
        self.assertTrue(control["issues"]["table"]["findings"]["empty"]["decisions"][-1]["applied"])

    def test_rates_pool_minutes_only_within_type_and_round(self):
        start, review = self.events[:2]
        events = [start, dict(start, id="b", issue="second"),
                  dict(start, id="c", issue="third", task_type="fix"), review,
                  dict(review, id="d", issue="second", minutes=15),
                  dict(review, id="e", issue="third", minutes=None)]
        first, second = report(events)["by_task_type"]
        self.assertEqual(first["issues"], 2)
        self.assertEqual(first["rounds"][0]["verified_per_minute"], 0.1)
        self.assertEqual(second["total"]["new_verified"], 1)
        self.assertIsNone(second["total"]["verified_per_minute"])
        events[-2]["minutes"] = None
        self.assertIsNone(feature(events)["rounds"][0]["verified_per_minute"])

    def test_unknowns_are_not_negatives(self):
        start, review = self.events[:2]
        finding = review["findings"][0]
        for changes, expected in [
                (dict(verdict=None), None), (dict(reproducible=None), None),
                (dict(reproducible=False), 0), (dict(verdict="rejected"), 0),
                (dict(verdict=None, reproducible=False), 0),
                (dict(verdict="rejected", reproducible=None), 0),
                (dict(scope="out"), 0), (dict(severity="nit"), 0)]:
            with self.subTest(changes=changes):
                row = dict(review, findings=[dict(finding, **changes)])
                self.assertEqual(feature([start, row])["total"]["verified_per_minute"], expected)
        review["findings"] = []
        self.assertEqual(feature([start, review])["total"]["verified_per_minute"], 0)
        del review["findings"]
        self.assertIsNone(feature([start, review])["total"]["verified_per_minute"])
        review.update(minutes=0, findings=[])
        total = feature([start, review])["total"]
        self.assertEqual(total["timed_reviews"], 1)
        self.assertIsNone(total["verified_per_minute"])

    def test_stale_and_author_reports_use_time_but_get_no_credit(self):
        start, review, revision = self.events[:3]
        for events in ([start, revision, dict(review, minute=7)],
                       [start, dict(review, reviewer="writer")]):
            total = feature(events)["total"]
            self.assertEqual(total["known_minutes"], 5)
            self.assertEqual(total["new_verified"], 0)

    def test_router_sample_without_local_extensions(self):
        events = route.load(route.SAMPLE)
        group = feature(events)
        self.assertIsNone(group["task_type"])
        self.assertEqual(group["total"]["missing_review_verdicts"], 11)
        self.assertIsNone(group["total"]["verified_per_minute"])
        self.assertEqual(group["total"]["new_unconfirmed"], 3)
        self.assertEqual(group["total"]["late_blockers_reported"], 1)
        self.assertEqual(group["total"]["late_blockers"], 0)

    def test_exact_redelivery_only(self):
        self.assertEqual(report(self.events * 2), report(self.events))
        for conflict in (dict(self.events[0], minute=False), dict(self.events[1], minutes=6)):
            with self.assertRaises(ValueError):
                report(self.events + [conflict])

    def test_null_alias_leaves_existing_bindings_alone(self):
        expected = report(self.events)
        for index in (1, 7):
            self.events[index]["findings"][0]["same_as"] = None
        self.assertEqual(report(self.events), expected)

    def test_start_cannot_carry_finding_data(self):
        for field in ("findings", "fixed", "decisions"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                report([dict(self.events[0], **{field: []})])

    def test_reject_invalid_links_and_evidence(self):
        start, review = self.events[:2]
        finding, style = review["findings"]
        for findings in ([dict(finding, same_as="absent")],
                         [dict(finding, same_as="style")],
                         [finding, dict(style, same_as="empty")],
                         [dict(finding, evidence=None)], [dict(finding, reproducible=1)],
                         [dict(finding, verdict="maybe")]):
            with self.subTest(findings=findings), self.assertRaises(ValueError):
                report([start, review, dict(review, id="next", findings=findings)])
        for minutes in (True, -1, "4"):
            with self.assertRaises(ValueError):
                report([start, dict(review, minutes=minutes)])

    def test_cli_no_raw_evidence_or_identity_even_on_failure(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "input.jsonl"
            for invalid in (False, True):
                start, review = self.events[:2]
                start["author"] = "hidden-author"
                review["reviewer"] = "hidden-reviewer"
                finding = review["findings"][0]
                finding.update(claim="hidden-claim", evidence=dict(
                    command="hidden-command", observed="hidden-result"))
                if invalid:
                    review["revision"] = "hidden/invalid"
                path.write_text("\n".join(map(json.dumps, [start, review])), encoding="utf-8")
                run = subprocess.run([sys.executable, "-m", "metrics.review_yield.report", str(path)],
                                     capture_output=True, text=True, env={"HOME": home})
                self.assertEqual(run.returncode, 2 if invalid else 0)
                self.assertNotIn("hidden", run.stdout + run.stderr)
                self.assertNotIn(home, run.stdout + run.stderr)
                if invalid:
                    self.assertEqual(run.stdout, "")
                else:
                    self.assertEqual(json.loads(run.stdout), report([start, review]))
