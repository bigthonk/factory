"""Synthetic, offline checks from the repository root."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review import route
from review.finding_history.ledger import SAMPLE, ledger


def table(events, brief=False):
    return ledger(events, brief)["issues"]["table"]


def held(events):
    return [item["id"] for item in table(events, True)["unresolved"]]


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.events = route.load(SAMPLE)
        self.first = self.events[:5]
        self.retest = self.first[-1]["fixed"][0]

    def test_omission_and_other_test_do_not_clear_same_file_blocker(self):
        self.assertEqual(held(self.first[:4]), ["empty", "width"])
        self.assertEqual(held(self.first), ["empty"])
        row = table(self.first)
        self.assertEqual(row["rounds"][-1]["findings"], 0)
        self.assertEqual(row["findings"]["width"]["status"], "fixed")
        self.assertEqual(row["findings"]["empty"]["history"][-1]["kind"], "claimed")
        self.retest["id"] = "empty"
        self.assertEqual(held(self.first), ["empty", "width"])
        attempt = table(self.first)["findings"]["empty"]["history"][-1]
        self.assertFalse(attempt["linked"])
        self.assertFalse(attempt["closed"])

    def test_alias_retest_and_fifth_round_regression(self):
        self.assertEqual(held(self.events[:8]), [])
        row = table(self.events)
        self.assertEqual(row["unresolved"], [dict(id="empty", severity="blocker", report="r5")])
        self.assertFalse(row["last_review_complete"])
        self.assertIsNone(row["rounds"][-1]["verdict"])
        history = row["findings"]["empty"]["history"]
        self.assertEqual([x["kind"] for x in history],
                         ["report", "claimed", "report", "claimed", "retest", "report"])
        self.assertEqual([x["revision"] for x in history], list("abbccd"))
        self.assertEqual([x["reported_as"] for x in history], ["empty"] * 2 + ["zero"] * 4)
        attempt = history[-2]
        self.assertEqual((attempt["event"], attempt["retest_of"]), ("r4", "r3"))
        self.assertTrue(attempt["closed"] and attempt["independent"])
        self.assertTrue(history[-1]["reopened"])

    def test_missing_review_is_distinct_from_empty_and_missing_result_from_failed(self):
        self.assertIsNone(table(self.first[:4])["last_review_complete"])
        self.assertTrue(table(self.first)["last_review_complete"])
        del self.first[-1]["findings"]
        row = table(self.first)
        self.assertIsNone(row["rounds"][-1]["findings"])
        self.assertFalse(row["last_review_complete"])
        self.assertEqual(held(self.first), ["empty", "width"])
        self.first[-1]["findings"] = []
        for result in (None, False):
            self.retest["passed"] = result
            history = table(self.first)["findings"]["width"]["history"]
            self.assertIs(history[-1]["passed"], result)
            self.assertFalse(history[-1]["closed"])

    def test_no_closure_without_matching_positive_independent_retest(self):
        for edit in ({"reviewer": " WRITER "}, {"revision": "a"}, {"verdict": None}):
            with self.subTest(edit=edit):
                self.assertIn("width", held(self.first[:-1] + [dict(self.first[-1], **edit)]))
        for edit in ({"retest_of": "check"}, {"retest_of": None}, {"evidence": None},
                     {"evidence": self.first[1]["findings"][1]["evidence"]}):
            with self.subTest(edit=edit):
                changed = dict(self.first[-1], fixed=[dict(self.retest, **edit)])
                self.assertIn("width", held(self.first[:-1] + [changed]))
        for value in (False, None):
            self.first[1]["findings"][1]["reproducible"] = value
            self.assertIn("width", held(self.first))

    def test_same_head_and_stale_review(self):
        self.assertIn("width", held(self.first[:2] + [dict(self.first[-1], revision="a")]))
        later = dict(self.events[8], minute=3)
        self.assertIn("width", held(self.first[:-1] + [later, self.first[-1]]))

    def test_unlinked_rename_creates_separate_defect(self):
        del self.events[5]["findings"][0]["same_as"]
        self.assertEqual(held(self.events[:8]), ["empty"])

    def test_weaker_alias_cannot_replace_blocker_reproduction(self):
        renamed = self.events[5]["findings"][0]
        renamed.update(severity="nit", evidence=self.first[1]["findings"][1]["evidence"])
        self.events[7]["fixed"][0]["evidence"] = self.retest["evidence"]
        self.assertEqual(table(self.events[:8])["unresolved"],
                         [dict(id="empty", severity="blocker", report="r1")])

    def test_author_or_changed_command_cannot_redirect_retest(self):
        for reviewer, command in ((" WRITER ", "different"), ("writer", "table --rows 0"),
                                  ("other", "different")):
            with self.subTest(reviewer=reviewer, command=command):
                events = copy.deepcopy(self.events[:8])
                events[5]["reviewer"] = reviewer
                events[5]["findings"][0]["evidence"] = dict(command=command, observed="before")
                fix = events[7]["fixed"][0]
                fix["evidence"] = dict(command=command, observed="after")
                self.assertEqual(table(events)["unresolved"],
                                 [dict(id="empty", severity="blocker", report="r1")])
                fix.update(retest_of="r1", evidence=self.events[7]["fixed"][0]["evidence"])
                self.assertEqual(held(events), [])

    def test_author_cannot_supply_even_the_first_confirmed_target(self):
        self.events[1]["reviewer"] = "writer"
        self.assertEqual(held(self.first), ["empty", "width"])
        self.assertEqual(held(self.events[:8]), ["width"])

    def test_unconfirmed_repeat_preserves_original_reproduction(self):
        for reproduced in (None, False):
            events = copy.deepcopy(self.events[:8])
            repeat = events[5]["findings"][0]
            del repeat["evidence"]
            repeat["reproducible"] = reproduced
            self.assertEqual(table(events)["unresolved"][0]["report"], "r1")
            events[7]["fixed"][0]["retest_of"] = "r1"
            self.assertEqual(held(events), [])

    def test_negative_observation_does_not_reopen_fixed_defect(self):
        repeat = self.events[-1]["findings"][0]
        repeat["reproducible"] = False
        repeat["evidence"]["observed"] = "empty table"
        row = table(self.events)
        self.assertEqual(row["unresolved"], [])
        observation = row["findings"]["empty"]["history"][-1]
        self.assertEqual(observation["status"], "fixed")
        self.assertFalse(observation["reproducible"])
        self.assertFalse(observation["reopened"])

    def test_regression_requires_a_report_instead_of_a_failed_fix_entry(self):
        regression = self.events[-1]["findings"][0]
        failed = dict(id="zero", retest_of="r3", passed=False, evidence=regression["evidence"])
        review = dict(self.events[-1], findings=[], fixed=[failed], verdict="changes-requested")
        with self.assertRaisesRegex(ValueError, "report a regression as a finding"):
            ledger(self.events[:-1] + [review])

    def test_limits_and_adjudication(self):
        extra = dict(self.events[8], id="repair", revision="e", minute=10)
        review = dict(copy.deepcopy(self.events[7]), id="r6", revision="e", minute=11)
        fix = review["fixed"][0]
        fix["retest_of"] = "r5"
        events = self.events + [extra, review]
        self.assertEqual(held(events), ["empty"])
        ruling = dict(id="ruling", kind="adjudication", issue="table", minute=12,
                      revision="e", adjudicator="judge",
                      decisions=[dict(fix, decision="fixed", reason="Verified empty output")])
        self.assertEqual(held(events + [ruling]), [])
        self.assertEqual(held(events + [dict(ruling, adjudicator="reader")]), ["empty"])
        ruling["decisions"][0]["retest_of"] = "r1"
        self.assertEqual(held(events + [ruling]), ["empty"])

    def test_only_explicit_independent_ruling_can_dismiss_or_uphold(self):
        decision = dict(id="zero", decision="dismiss", reason="Outside the requirement")
        ruling = dict(id="dismiss", kind="adjudication", issue="table", minute=10,
                      revision="d", adjudicator="judge", decisions=[decision])
        self.assertEqual(held(self.events + [ruling]), [])
        uphold = dict(ruling, id="uphold", decisions=[dict(decision, decision="uphold")])
        row = table(self.events + [ruling, uphold])
        self.assertTrue(row["findings"]["empty"]["history"][-1]["reopened"])
        self.assertEqual(row["unresolved"][0]["id"], "empty")

    def test_canonical_conflicts_are_errors(self):
        for alias in (dict(same_as="unknown"), dict(id="width"), dict(id="bad label")):
            events = copy.deepcopy(self.events)
            events[5]["findings"][0].update(alias)
            with self.assertRaises(ValueError):
                ledger(events)
        self.events[6]["claimed"].append(dict(id="empty"))
        with self.assertRaises(ValueError):
            ledger(self.events)

    def test_issues_and_redeliveries(self):
        other = [dict(e, issue="other", id="other-" + e["id"], minute=20) for e in self.events[:2]]
        self.assertEqual(ledger(self.events), ledger(self.events * 2))
        result = ledger(self.events + other)["issues"]
        self.assertEqual(len(result["other"]["unresolved"]), 2)
        self.assertEqual(result["table"], table(self.events))
        for bad in ([], self.events[1:], self.events + [dict(other[0], minute=1)],
                    self.events + [dict(self.events[-1], minute=10)]):
            with self.assertRaises(ValueError):
                ledger(bad)

    def test_legacy_router_export_stays_conservative(self):
        events = route.load(route.SAMPLE)
        regular = route.route(events)["issues"]
        result = ledger(events)["issues"]
        self.assertEqual(list(regular), list(result))
        self.assertEqual([f["id"] for f in result["late-blocker"]["unresolved"]],
                         ["empty-input", "wide-names"])
        self.assertEqual(result["repeated-nits"]["unresolved"], [])

    def test_cli_outputs_only_references_and_rejects_malformed_input(self):
        with tempfile.TemporaryDirectory() as home:
            def run(*args):
                return subprocess.run([sys.executable, "-m", "review.finding_history.ledger", *args],
                                      env={"HOME": home}, text=True, capture_output=True)

            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), ledger(self.events))
            for private in ("writer", "reader", "table.py", "crash", "table --", "three columns"):
                self.assertNotIn(private, result.stdout)
            self.assertEqual(json.loads(run("--brief").stdout), ledger(self.events, True))
            bad = Path(home) / "hidden-data"
            duplicate = ('{"id":"hidden-data","id":"end","kind":"landed",'
                         '"issue":"table","minute":12}')
            for line in (duplicate, '{"id":"hidden-data"}', "{"):
                bad.write_text(SAMPLE.read_text(encoding="utf-8") + line, encoding="utf-8")
                error = run(str(bad))
                self.assertEqual((error.returncode, error.stdout), (2, ""))
                self.assertNotIn("hidden-data", error.stderr)
