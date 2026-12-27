"""Offline replay of requirement-specific finding histories."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review import route
from review.finding_history import ledger, recurrence


def grid(events):
    return recurrence.analyze(events)["issues"]["grid"]


def finding(events, key="empty"):
    return next(row for row in grid(events)["findings"] if row["id"] == key)


class RecurrenceTests(unittest.TestCase):
    def setUp(self):
        self.events = route.load(recurrence.SAMPLE)
        self.fix = self.events[6]["fixed"][0]
        self.later = self.events[-1]["findings"][0]

    def test_distinct_counts_through_quotes_repair_and_recurrence(self):
        before = copy.deepcopy(self.events)
        quotes = finding(self.events[:5])
        self.assertEqual(verify_refs(quotes), [("r1", "v1", "empty"), ("r2", "v1", "zero"),
                                               ("r3", "v2", "zero")])
        self.assertEqual(quotes["category"], "repeated")
        self.assertEqual(finding(self.events[:7])["category"], "resolved")
        row = grid(self.events)
        self.assertFalse(row["missing_data"])
        self.assertEqual(row["counts"], dict(never_resolved=1, reopened=1, repeated=1,
                                             single=1, resolved=0, uncertain=0))
        self.assertEqual([(f["id"], f["requirement"], f["category"]) for f in row["findings"]],
                         [("empty", "rows", "reopened"), ("wide", "width", "never_resolved"),
                          ("heading", "labels", "repeated"), ("columns", "cols", "single")])
        item = finding(self.events)
        self.assertEqual(item["reopenings"], [dict(closure="r4", recurrence="r5")])
        self.assertEqual(item["history"][-2]["retest_of"], "r1")
        self.assertEqual(self.events, before)
        self.assertEqual(grid(self.events * 3), row)

    def test_same_words_or_requirement_cannot_bind_another_id(self):
        self.later["id"] = "different"
        self.assertEqual(finding(self.events, "different")["category"], "single")
        self.assertEqual(finding(self.events)["category"], "resolved")
        self.assertEqual(grid(self.events)["counts"]["reopened"], 0)

    def test_reused_id_with_different_requirement_cannot_inherit_fix(self):
        self.later["requirement"] = "header"
        row = grid(self.events)
        self.assertEqual(row["counts"]["uncertain"], 2)
        self.assertEqual(row["counts"]["reopened"], 0)
        self.assertTrue(row["missing_data"])
        self.assertEqual(verify_refs(finding(self.events)), [("r5", "v4", "empty")])

    def test_no_implicit_repair_from_claim_check_or_clean_review(self):
        del self.events[6]["fixed"]
        self.events[6]["verdict"] = "clean"
        self.events.insert(6, dict(id="check", kind="passed", issue="grid", revision="v3", minute=5))
        row = finding(self.events)
        self.assertEqual(row["category"], "uncertain")
        self.assertEqual(row["uncertain_events"], ["repair"])

    def test_unsupported_closures_remain_uncertain(self):
        for change in (dict(reviewer=" WRITER "), dict(verdict=None), dict(revision="v2")):
            with self.subTest(change=change):
                events = self.events[:6] + [dict(self.events[6], **change)] + self.events[7:]
                self.assertEqual(finding(events)["category"], "uncertain")
        for change in (dict(retest_of="r2"), dict(passed=None), dict(evidence=None),
                       dict(requirement="cols"), dict(requirement=None)):
            with self.subTest(change=change):
                events = copy.deepcopy(self.events)
                events[6]["fixed"][0].update(change)
                self.assertEqual(finding(events)["category"], "uncertain")
                self.assertEqual(grid(events)["counts"]["reopened"], 0)

    def test_quote_negative_and_missing_reproduction_are_distinct(self):
        self.later["reproducible"] = False
        row = finding(self.events)
        self.assertIs(row["history"][-1]["reproducible"], False)
        self.assertEqual(row["reopenings"], [])
        del self.later["reproducible"]
        self.assertEqual(finding(self.events)["category"], "uncertain")
        del self.later["evidence"]
        self.assertEqual(finding(self.events)["category"], "resolved")
        self.assertIsNone(finding(self.events)["history"][-1]["reproducible"])
        self.assertFalse(grid(self.events)["missing_data"])

    def test_negative_retest_versus_missing_outcome(self):
        for outcome in (False, None):
            self.fix["passed"] = outcome
            ref = finding(self.events)["history"][-2]
            self.assertIs(ref["passed"], outcome)
            self.assertFalse(ref["ledger_closed"])
            self.assertEqual(grid(self.events)["missing_data"], outcome is None)
            self.assertEqual(finding(self.events)["category"],
                             "uncertain" if outcome is None else "never_resolved")
            self.assertEqual(grid(self.events)["counts"]["reopened"], 0)

    def test_reopening_requires_a_newer_revision_and_independent_confirmation(self):
        for change, category in ((dict(revision="v1"), "resolved"),
                                 (dict(revision="v3"), "uncertain"),
                                 (dict(reviewer="writer"), "uncertain")):
            with self.subTest(change=change):
                events = self.events[:-1] + [dict(self.events[-1], **change)]
                row = finding(events)
                self.assertEqual(row["reopenings"], [])
                self.assertEqual(row["category"], category)
        for event in self.events:
            event["revision"] = {"v1": "z", "v2": "y", "v3": "x", "v4": "a"}[event["revision"]]
        self.assertEqual(grid(self.events)["counts"]["reopened"], 1)

    def test_reproduced_nit_or_out_of_scope_report_does_not_reopen(self):
        for change in (dict(severity="nit"), dict(scope="out")):
            with self.subTest(change=change):
                later = dict(self.events[-1], findings=[dict(self.later, **change)])
                row = finding(self.events[:-1] + [later])
                self.assertEqual(row["category"], "resolved")
                self.assertEqual(row["reopenings"], [])
                self.assertFalse(row["history"][-1]["ledger_reopened"])

    def test_rating_increase_reopens_ledger_but_lacks_reproduction(self):
        for event in self.events[:5]:
            for report in event.get("findings", []):
                if report["requirement"] == "rows":
                    report["severity"] = "should-fix"
        del self.later["evidence"], self.later["reproducible"]
        row = finding(self.events)
        self.assertEqual(row["category"], "uncertain")
        self.assertTrue(row["history"][-1]["ledger_reopened"])
        self.assertEqual(row["reopenings"], [])
        self.assertEqual(row["uncertain_events"], ["r5"])

    def test_multiple_verified_cycles_count_once_and_rejected_rulings_never_close(self):
        patch = dict(self.events[7], id="patch2", minute=9, revision="v5")
        fix = dict(self.fix, decision="fixed", reason="Checked", retest_of="r5")
        ruling = dict(id="decision", kind="adjudication", issue="grid", minute=10,
                      revision="v5", adjudicator="judge", decisions=[fix])
        later = dict(self.events[-1], id="r6", minute=12, revision="v6", findings=[self.later])
        events = self.events + [patch, ruling, dict(patch, id="next2", minute=11, revision="v6"), later]
        self.assertEqual(grid(events)["counts"]["reopened"], 1)
        self.assertEqual(finding(events)["reopenings"], [dict(closure="r4", recurrence="r5"),
                                                        dict(closure="decision", recurrence="r6")])
        ruling["adjudicator"] = "reader"
        self.assertEqual(len(finding(events)["reopenings"]), 1)

    def test_dismissal_and_uphold_need_applied_evidence(self):
        item = dict(id="wide", requirement="width", reason="Checked", decision="dismiss",
                    evidence=dict(command="grid wide", observed="within limits"))
        dismiss = dict(id="dismiss", minute=9, revision="v4", issue="grid", kind="adjudication",
                       adjudicator="judge", decisions=[item])
        uphold = dict(dismiss, id="uphold", minute=11, revision="v5",
                      decisions=[dict(item, decision="uphold", evidence=dict(
                          command="grid wide", observed="clipped"))])
        events = self.events + [dismiss, dict(self.events[7], id="patch2", minute=10,
                                              revision="v5"), uphold]
        self.assertEqual(finding(events, "wide")["reopenings"],
                         [dict(closure="dismiss", recurrence="uphold")])
        del item["evidence"]
        self.assertEqual(finding(events, "wide")["category"], "uncertain")

    def test_missing_and_empty_coverage(self):
        start, review = self.events[:2]
        self.assertIsNone(grid([start])["counts"])
        del review["findings"]
        self.assertIsNone(grid([start, review])["counts"])
        review["findings"] = []
        row = grid([start, review])
        self.assertFalse(row["missing_data"])
        self.assertEqual(sum(row["counts"].values()), 0)
        legacy = recurrence.analyze(route.load(ledger.SAMPLE))["issues"]["table"]
        self.assertIsNone(legacy["counts"])
        self.assertTrue(legacy["unlinked"])
        self.assertTrue(legacy["missing_data"])

    def test_issues_are_separate_and_conflicts_are_rejected(self):
        other = [dict(e, id="other-" + e["id"], issue="other", minute=9) for e in self.events[:2]]
        self.assertEqual(grid(self.events + other), grid(self.events))
        for events in (self.events + [dict(self.events[0], minute=9)], [],
                       self.events[:-1] + [dict(self.events[-1], findings=[dict(self.later, id=None)])]):
            with self.assertRaises(ValueError):
                recurrence.analyze(events)

    def test_cli_only_exposes_references_and_refuses_untrusted_input(self):
        with tempfile.TemporaryDirectory() as home:
            def run(*args):
                # Deliberately isolate the CLI from inherited user configuration.
                return subprocess.run([sys.executable, "-B", "-m", "review.finding_history.recurrence",
                                       *args], env={"HOME": home, "PYTHONNOUSERSITE": "1"},
                                      cwd=Path(__file__).resolve().parents[2],
                                      capture_output=True, text=True)

            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), recurrence.analyze(self.events))
            for value in ("writer", "reader", "crash", "grid rows", "clipped", "Heading"):
                self.assertNotIn(value, result.stdout)
            path = Path(home) / "hidden-example"
            for extra in ('{"id":"a","id":"b"}', "{", "null", "[]", None):
                if extra:
                    path.write_text(extra, encoding="utf-8")
                elif path.exists():
                    path.unlink()
                self.assert_refused(run(path))
            for field in ("authorized", "authenticated"):
                for value in (None, False, 1):
                    self.later["evidence"] = dict(command="example", observed="result", **{field: value})
                    path.write_text("\n".join(map(json.dumps, self.events)), encoding="utf-8")
                    self.assert_refused(run(path))

    def assert_refused(self, result):
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertNotIn("hidden-example", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


def verify_refs(finding):
    return [(r["event"], r["revision"], r["reported_as"]) for r in finding["history"]]
