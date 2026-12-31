"""Offline tests on synthetic events. Git runs only in temporary directories."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review.repair_loops import patches
from review.repair_loops.detect import detect, normalize
from review.repair_loops.evaluate import FIXTURES, score
from review.route import load, route

ROOT = Path(__file__).parents[2]
BODY = [f"line {number}" for number in range(1, 10)]


def diff(*added, path="src/a.py", at=5):
    """Replace line `at` of a nine-line file."""
    count = len(added)
    return "\n".join([f"diff --git a/{path} b/{path}", "index 1111111..2222222 100644", f"--- a/{path}",
                      f"+++ b/{path}", f"@@ -{at},1 +{at},{count} @@", f"-line {at}",
                      *("+" + line for line in added)]) + "\n"


def failure(error="AssertionError: 1 != 2", test="t.test_one", check="unit", **extra):
    return dict(check=check, test=test, error=error, **extra)


class Stream:
    def __init__(self):
        self.events, self.count = [], 0

    def add(self, kind, **fields):
        number = len(self.events)
        self.events.append(dict(id=f"e{number}", minute=number, issue="A", kind=kind, **fields))
        return self

    def push(self, patch=diff("total = count + 1"), base="b1", **extra):
        self.count += 1
        return self.add("revised" if self.count > 1 else "started", author="builder",
                        revision=f"r{self.count}", base=base, patch=patch, **extra)

    def failed(self, *failures, complete=True, revision=None):
        return self.add("failed", revision=revision or f"r{self.count}", failures=list(failures),
                        complete=complete)

    def passed(self, revision=None, **extra):
        return self.add("passed", revision=revision or f"r{self.count}", **extra)

    def review(self, *ids, fixed=(), severity="blocker"):
        ran = {"command": "tool --check", "observed": f"exit {len(self.events)}"}
        return self.add("review", reviewer="reviewer", revision=f"r{self.count}",
                        findings=[dict(id=key, severity=severity, scope="in", claim="Breaks", evidence=ran)
                                  for key in ids],
                        fixed=[dict(id=key, evidence=ran) for key in fixed])

    def decide(self, decision, revision=None, adjudicator="judge"):
        ran = {"command": "tool --check", "observed": f"exit {len(self.events)}"}
        return self.add("adjudication", adjudicator=adjudicator, revision=revision or f"r{self.count}",
                        decisions=[{"id": "F", "decision": decision, "reason": "Checked", "evidence": ran}])

    def row(self, **options):
        return detect(self.events, **options)["issues"]["A"]

    def statuses(self, **options):
        return [attempt["status"] for attempt in self.row(**options)["attempts"]]


class SampleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = load(FIXTURES / "events.jsonl")
        cls.labels = json.loads((FIXTURES / "labels.json").read_text(encoding="utf-8"))
        cls.rows = detect(cls.events)["issues"]

    def near(self, issue):
        """The quiet cases must be quiet for the stated reason, not because the patches differ."""
        first, second = [patches.parse(e["patch"]) for e in self.events
                         if e["issue"] == issue and "patch" in e][:2]
        return patches.compare(first, second)[0]

    def test_transient_infrastructure_failure(self):
        # The first outage was rerun. The second was not, and may have hidden the later failure.
        for issue, expected in (("infra-blip", "continue"), ("infra-first", "cannot tell")):
            self.assertEqual(self.rows[issue]["recommendation"], expected)
            self.assertEqual(self.rows[issue]["warnings"], [])
            aside = self.rows[issue]["attempts"][0]["set_aside"]
            self.assertEqual([item["reason"] for item in aside], ["infrastructure"])
        self.assertTrue(self.near("infra-first"))

    def test_repeated_assertion_escalates_with_evidence(self):
        row = self.rows["assertion"]
        self.assertEqual([w["action"] for w in row["warnings"]],
                         ["targeted repro", "independent review", "independent review"])
        self.assertEqual(row["potentially_avoidable"], ["assertion-3", "assertion-4"])
        for warning in row["warnings"]:
            self.assertEqual(warning["repeated"]["test"], "test_table.Wide.test_long_cell")
            self.assertEqual((warning["base"], warning["paths"]), ("base-1", ["src/table.py"]))
            self.assertGreaterEqual(len(warning["attempts"]), 2)
            for attempt in warning["attempts"]:
                self.assertTrue(attempt["events"])
            for attempt in warning["attempts"][:-1]:
                self.assertGreaterEqual(attempt["similarity"], patches.MIN_SIMILARITY)
                self.assertEqual(attempt["differing_lines"], 1)

    def test_two_errors_from_one_suite_stay_separate(self):
        row = self.rows["two-errors"]
        self.assertTrue(self.near("two-errors"))
        self.assertEqual((row["recommendation"], row["warnings"]), ("continue", []))
        ids = {attempt["failures"][0]["id"] for attempt in row["attempts"]}
        self.assertEqual(len(ids), 2)

    def test_changed_base(self):
        row = self.rows["new-base"]
        self.assertEqual((row["recommendation"], row["warnings"]), ("continue", []))
        self.assertEqual(row["attempts"][1]["restart"], "the base changed")
        same_base = [dict(e, base="base-1") if "base" in e else e for e in self.events]
        self.assertEqual(detect(same_base)["issues"]["new-base"]["recommendation"], "targeted repro")

    def test_recovery_then_regression(self):
        row = self.rows["recovery"]
        self.assertTrue(self.near("recovery"))
        self.assertEqual(row["attempts"][1]["restart"], "the checks passed")
        self.assertEqual((row["recommendation"], row["warnings"]), ("continue", []))

    def test_return_to_an_earlier_patch(self):
        warning, = self.rows["bounce"]["warnings"]
        self.assertEqual([a["revision"] for a in warning["attempts"]], ["bounce-1", "bounce-3"])
        self.assertEqual(warning["attempts"][0]["similarity"], 1.0)

    def test_missing_observations_are_not_negative(self):
        for issue, gap in (("no-patch", "patch not recorded"), ("no-details", "failure details incomplete")):
            head = self.rows[issue]["attempts"][-1]
            self.assertEqual(self.rows[issue]["recommendation"], "cannot tell")
            self.assertTrue(any(gap in item for item in head["missing"]), head)

    def test_measured_result(self):
        two, three = (score(self.events, self.labels, threshold) for threshold in (2, 3))
        self.assertEqual(two["false_alarms"], ["hidden-outage-2", "small-idea-2"])
        self.assertEqual(two["missed"], ["random-value-2"])
        self.assertEqual(two["undecided"], ["no-patch-2", "no-details-2"])
        self.assertEqual(two["undecided_without_a_label"], ["infra-first-1", "infra-first-2"])
        for result in (two, three):
            found = sum(len(result[key]) for key in ("correct", "missed", "undecided"))
            self.assertEqual(found, result["labelled"])
        with self.assertRaises(ValueError):
            score(self.events, dict(self.labels, extra={"repeats": []}), 2)
        for labels in ([], {"A": []}, {"A": {}}, {"A": {"repeats": "r1"}}, {"A": {"repeats": [1]}}):
            with self.assertRaises(ValueError):
                score([], labels, 2)

    def test_same_file_works_in_the_router_and_is_unchanged(self):
        before = deepcopy(self.events)
        plain = [{k: v for k, v in e.items() if k not in ("base", "patch", "failures", "complete")}
                 for e in self.events]
        self.assertEqual(route(self.events), route(plain))
        detect(self.events)
        self.assertEqual(self.events, before)

    def test_router_sample_without_the_new_fields(self):
        rows = detect(load(ROOT / "review" / "events.jsonl"))["issues"]
        self.assertEqual(rows["changed-revision"]["recommendation"], "cannot tell")
        self.assertFalse(any(row["warnings"] for row in rows.values()))


class LoopTests(unittest.TestCase):
    def test_partial_fix_counts_only_with_a_complete_result(self):
        one, two = failure(), failure(test="t.test_two")
        for complete, expected in ((True, "no warning"), (False, "repeat"), (None, "repeat")):
            stream = Stream().push().failed(one, two).push().failed(two, complete=complete)
            self.assertEqual(stream.statuses()[1], expected)
        broken = Stream().push().failed(one, two).push()
        broken.failed(two, failure("runner lost", cause="infrastructure"))
        self.assertEqual(broken.statuses()[1], "repeat")

    def test_partial_and_unexplained_results_are_remembered(self):
        one, two = failure(), failure(test="t.test_two")
        stream = Stream().push().failed(one, two).push().failed(one, complete=False).push().failed(one)
        self.assertEqual(stream.statuses(), ["no warning", "repeat", "cannot tell"])
        self.assertIn("fixed", stream.row()["attempts"][2]["restart"])
        recovered = Stream().push().failed().push().passed().push().failed(one)
        self.assertEqual(recovered.row()["attempts"][1]["restart"], "the checks passed")
        self.assertEqual(recovered.statuses()[2], "no warning")
        relapsed = Stream().push().failed(one).push().passed().failed().push().failed(one)
        self.assertIsNone(relapsed.row()["attempts"][1]["restart"])
        self.assertEqual(relapsed.statuses()[1:], ["cannot tell", "repeat"])
        reverse = Stream().push().failed(one).push().failed().passed().push().failed(one)
        self.assertEqual(reverse.statuses(), relapsed.statuses())

    def test_new_failure_beside_an_old_one_is_not_progress(self):
        stream = Stream().push().failed(failure()).push().failed(failure(), failure("KeyError: 'x'"))
        warning, = stream.row()["warnings"]
        self.assertEqual(warning["repeated"]["error"], "AssertionError: 1 != 2")

    def test_incomplete_result_cannot_turn_a_swap_into_progress(self):
        a, b, c = failure("A"), failure("B"), failure("C")
        for complete in (False, None, True):
            with self.subTest(complete=complete):
                stream = Stream().push().failed(a, b).push().failed(b, c, complete=complete)
                row = stream.push().failed(a, c).row()
                self.assertEqual(row["recommendation"], "targeted repro")
                self.assertIsNone(row["attempts"][-1]["restart"])
                repeated = {w["repeated"]["error"]: [item["revision"] for item in w["attempts"]]
                            for w in row["warnings"] if w["revision"] == "r3"}
                self.assertEqual(repeated, {"A": ["r1", "r3"], "C": ["r2", "r3"]})

    def test_two_repeated_failures_give_two_warnings(self):
        both = failure(), failure("KeyError: 'x'")
        warnings = Stream().push().failed(*both).push().failed(*both).row()["warnings"]
        self.assertEqual(len({w["repeated"]["id"] for w in warnings}), 2)

    def test_same_error_in_two_places_is_two_failures(self):
        places = [failure(f"src/a.py:{line}: undefined name 'x'", None, "lint") for line in (3, 9)]
        stream = Stream().push().failed(*places).push().failed(places[1])
        self.assertIn("fixed without a new failure", stream.row()["attempts"][1]["restart"])
        self.assertEqual(stream.statuses()[1], "no warning")

    def test_rerun_is_not_an_attempt_and_an_unstable_failure_is_set_aside(self):
        rerun = Stream().push().failed(failure()).failed(failure())
        self.assertEqual(rerun.statuses(), ["no warning"])
        for first, second in (("failed", "passed"), ("passed", "failed")):
            stream = Stream()
            for _ in range(2):
                stream.push()
                for kind in (first, second):
                    stream.passed() if kind == "passed" else stream.failed(failure())
            row = stream.row()
            self.assertEqual(row["warnings"], [])
            self.assertIn("same revision", row["attempts"][1]["set_aside"][0]["reason"])

    def test_failure_is_never_credited_to_an_attempt_without_a_result(self):
        stream = Stream().push(base="b0").push().push().failed(failure(), complete=None)
        self.assertEqual(stream.statuses(), ["cannot tell"] * 3)
        self.assertEqual(stream.row()["attempts"][1]["failures"], [])

    def test_infrastructure_result_between_two_repeats(self):
        outage = failure("runner lost", cause="infrastructure")
        stream = Stream().push().failed(failure()).push().failed(outage)
        self.assertEqual(stream.row()["recommendation"], "cannot tell")
        self.assertIn("rerun the check", stream.row()["attempts"][1]["missing"][0])
        stream.push().failed(failure())
        self.assertEqual(stream.statuses(), ["no warning", "cannot tell", "repeat"])

    def test_missing_base_details_or_result(self):
        self.assertEqual(Stream().push(base=None).failed(failure()).push().failed(failure()).statuses()[1],
                         "cannot tell")
        for first in (Stream().push().failed(), Stream().push().failed(failure(error=None)), Stream().push()):
            self.assertEqual(first.push().failed(failure()).statuses()[1], "cannot tell")
        # A different patch settles the question whatever else is missing.
        self.assertEqual(Stream().push(diff("x", path="b.py")).push().failed(failure()).statuses()[1],
                         "no warning")

    def test_attempt_with_an_unknown_base_may_belong_to_the_new_base(self):
        stream = Stream().push(base="b1").failed(failure()).push(base=None).failed(failure())
        stream.push(base="b2").failed(failure())
        self.assertEqual(stream.statuses(), ["no warning", "cannot tell", "cannot tell"])
        self.assertEqual(stream.row()["attempts"][2]["undecided"][0]["compared_with"], ["r2"])
        # What failed on the old base is not outstanding on the new one.
        moved = Stream().push(base="b1").failed(failure(), failure("KeyError: 'x'"))
        moved.push(base="b2").failed(failure(), complete=None).push(base="b2").failed(failure())
        self.assertEqual(moved.statuses(), ["no warning", "no warning", "repeat"])
        passed = Stream().push(base="b1").push(base=None).failed(failure()).push(base="b2").passed()
        self.assertEqual(passed.push(base="b2").failed(failure()).statuses()[3], "no warning")

    def test_progress_after_a_gap(self):
        """The second attempt may have come before or after the fix that the third one shows."""
        one, two = failure(), failure("KeyError: 'x'")
        stream = Stream().push().failed(one, two).push().failed(one, complete=None).push().failed(one)
        row = stream.row()
        self.assertIn("fixed", row["attempts"][2]["restart"])
        self.assertEqual(row["attempts"][2]["undecided"][0]["compared_with"], ["r2"])
        self.assertEqual(stream.push().failed(one).row()["warnings"][-1]["attempts"][0]["revision"], "r3")
        stream = Stream().push().failed(one).review("F").push().failed(one).push().failed(one)
        self.assertEqual(stream.review(fixed=["F"]).statuses(), ["no warning", "repeat", "cannot tell"])
        self.assertEqual(stream.push().failed(one).row()["warnings"][-1]["warned_before"], [])
        for first in ([one], []):  # checks recover while a finding stays
            stream = Stream().push().failed(*first).review("F").push().review("F").push().passed().review("F")
            row = stream.row()["attempts"][2]
            self.assertEqual((row["restart"], row["status"]), ("the checks passed", "cannot tell"))
            self.assertEqual(row["undecided"][0]["compared_with"], ["r2"])

    def test_undoing_a_step_back_is_not_progress(self):
        one, two = failure(), failure("KeyError: 'x'")
        stream = Stream().push().failed(one).push().failed(one, two).push().failed(one)
        self.assertEqual(stream.statuses(), ["no warning", "repeat", "repeat"])
        self.assertEqual(stream.row()["warnings"][-1]["warned_before"], ["r2"])
        stream = Stream().push().passed().review("F").push().failed(one).push().passed().review("F")
        self.assertEqual(stream.row()["recommendation"], "independent review")
        self.assertEqual(stream.push().failed(one).review(fixed=["F"]).statuses()[3], "no warning")

    def test_only_failures_that_are_surely_gone_count_as_fixed(self):
        one, two, three = failure(), failure("KeyError: 'x'"), failure("ValueError: y")
        unnamed = failure(test=None)
        fixed_id = Stream().push().failed(three).row()["attempts"][0]["failures"][0]["id"]
        unstable = Stream().push().failed(one, two, three).push().failed(one).failed(one, two)
        nameless = Stream().push().failed(one, unnamed, three).push().failed(one).failed(unnamed)
        for stream in (unstable, nameless):
            self.assertEqual(stream.row()["attempts"][1]["restart"], f"fixed without a new failure: {fixed_id}")
        # The third attempt undoes the second. An unstable failure does not make it better than the first.
        stream = Stream().push().failed(one, two).push().failed(one, two, three)
        stream.push().failed(one).failed(one, two)
        self.assertIsNone(stream.row()["attempts"][2]["restart"])

    def test_attempt_without_a_result_may_have_been_as_good(self):
        one, two = failure(), failure("KeyError: 'x'")
        stream = Stream().push().push().failed(one, two).push().failed(one)
        self.assertEqual(stream.statuses()[2], "cannot tell")
        self.assertEqual(stream.row()["attempts"][2]["undecided"][0]["compared_with"], ["r1", "r2"])

    def test_partial_fix_after_a_regression_is_progress(self):
        one, two = failure(), failure("KeyError: 'x'")
        stream = Stream().push().passed().push().failed(one, two).push().failed(one)
        self.assertEqual(stream.statuses(), ["no warning"] * 3)
        self.assertIn("fixed", stream.row()["attempts"][2]["restart"])

    def test_every_kind_of_progress_sets_its_own_boundary(self):
        one, two = failure(), failure("KeyError: 'x'")
        stream = Stream().push().failed(one, two).push().failed(one, complete=False).review("F")
        row = stream.push().failed(one).review(fixed=["F"]).row()["attempts"][2]
        self.assertEqual(row["status"], "no warning")
        self.assertRegex(row["restart"], "^fixed without a new failure: .*; finding fixed: F$")
        # A full pass still separates the check failures before and after it.
        stream = Stream().push().passed().review("F").push().push().passed()
        stream.push().failed(one).review(fixed=["F"])
        self.assertEqual(stream.statuses()[3], "no warning")

    def test_partial_pass_cannot_advance_the_router(self):
        for complete in (False, None):
            stream = Stream().push().failed(failure()).passed(complete=complete).review()
            with self.assertRaisesRegex(ValueError, "partial pass"):
                stream.row()
        # Recorded as the guide says, a partial rerun leaves the failed check in place.
        stream = Stream().push().failed(failure()).failed(failure(), complete=False).review()
        self.assertEqual(route(stream.events)["issues"]["A"]["recommendation"], "fix")
        stream = Stream().push().review()
        self.assertEqual(route(stream.events)["issues"]["A"]["recommendation"], "check")

    def test_incomplete_result_may_hide_the_other_failure(self):
        one, two = failure(), failure("KeyError: 'x'")
        for first, second in ((True, None), (None, True), (False, False)):
            stream = Stream().push().failed(one, complete=first).push().failed(two, complete=second)
            self.assertEqual(stream.statuses(), ["no warning", "cannot tell"])
        self.assertIn("may be hidden", stream.row()["attempts"][1]["missing"][0])
        self.assertEqual(Stream().push().failed(one).push().failed(two).statuses()[1], "no warning")
        far = Stream().push(diff("x", path="b.py")).failed(one).push().failed(two, complete=None)
        self.assertEqual(far.statuses()[1], "no warning")

    def test_missing_test_name(self):
        named, unnamed = failure(), failure(test=None)
        for first, second in ((named, unnamed), (unnamed, named)):
            stream = Stream().push().failed(first).push().failed(second)
            self.assertEqual(stream.statuses()[1], "cannot tell")
            self.assertEqual(stream.push().failed(first).statuses()[2], "repeat")
        self.assertEqual(Stream().push().failed(unnamed).push().failed(unnamed).statuses()[1], "repeat")
        other = Stream().push().failed(unnamed).push().failed(failure("KeyError: 'x'"))
        self.assertEqual(other.statuses()[1], "no warning")
        # One of two failures is gone, whichever it was.
        fixed = Stream().push().failed(named, unnamed).push().failed(unnamed)
        self.assertIn("fixed", fixed.row()["attempts"][1]["restart"])
        stream = Stream().push().failed(unnamed).push().failed(named, complete=None).push().failed(named)
        self.assertEqual(stream.statuses(), ["no warning", "cannot tell", "repeat"])
        both = Stream().push().failed(named, unnamed).push().failed(named).failed(unnamed)
        self.assertEqual(both.statuses()[1], "repeat")
        # It does not stand in for another failure that was fixed either.
        other = Stream().push().failed(named, failure(test="t.test_two")).push().failed(named).failed(unnamed)
        self.assertIn("fixed", other.row()["attempts"][1]["restart"])
        # With two candidates, neither of them stable, nothing is confirmed.
        unclear = Stream().push().failed(named).failed(failure(test="t.test_two")).failed(unnamed)
        self.assertEqual(unclear.push().failed(unnamed).statuses()[1], "cannot tell")
        # A rerun that loses the name does not make the failure unstable.
        rerun = Stream().push().failed(named).push().failed(named).failed(unnamed)
        self.assertEqual(rerun.statuses()[1], "repeat")
        for first, second in ((named, unnamed), (unnamed, named)):
            rerun = Stream().push().failed(first).failed(second).push().failed(named)
            self.assertEqual(rerun.statuses()[1], "repeat")
            aside, = rerun.row()["attempts"][0]["set_aside"]
            self.assertEqual((aside["test"], aside["reason"]), (None, "a rerun without the test name"))

    def test_unstable_failure_is_never_progress(self):
        one, two = failure(), failure("KeyError: 'x'")
        for first, second in (([one], [one, two]), ([one, two], [one])):
            stream = Stream().push().failed(*first).failed(*second).push().failed(one)
            self.assertEqual(stream.statuses()[1], "repeat")
        for kinds in (("failed", "passed"), ("passed", "failed")):
            stream = Stream().push().failed(one).push()
            for kind in kinds:
                stream.passed() if kind == "passed" else stream.failed(one)
            self.assertIsNone(stream.row()["attempts"][1]["restart"])
            self.assertEqual(stream.push().failed(one).statuses(), ["no warning", "no warning", "repeat"])
        stream = Stream().push().failed(one).push().failed(one).passed().push().passed()
        self.assertEqual(stream.row()["attempts"][2]["restart"], "the checks passed")
        # Neither does it make the attempt better than one that had it for certain.
        stream = Stream().push().failed(one).push().failed(one, two).push().failed(two).failed(one, two)
        self.assertIsNone(stream.row()["attempts"][2]["restart"])
        self.assertEqual(stream.statuses()[2], "repeat")
        # Only a complete result can show that a failure is unstable.
        partial = Stream().push().failed(one).failed(two, complete=False).push().failed(one)
        self.assertEqual(partial.statuses()[1], "repeat")
        # An unstable result does not settle what an unexplained failure was.
        unexplained = Stream().push().failed().push().failed(two).passed().push().passed()
        restarts = [attempt["restart"] for attempt in unexplained.row()["attempts"]]
        self.assertEqual(restarts, [None, None, "the checks passed"])

    def test_full_pass_ends_check_history_but_not_finding_history(self):
        stream = Stream().push().failed(failure("runner lost", cause="infrastructure")).review("F")
        stream.push().passed().review("F")
        self.assertEqual(stream.row()["recommendation"], "independent review")
        stream.push().failed(failure()).review("G")
        self.assertEqual([item["kind"] for item in stream.row()["attempts"][2]["undecided"]], ["finding"])

    def test_full_pass_ends_check_warning_escalation(self):
        stream = Stream()
        for _ in range(2):
            stream.push().passed().push().failed(failure()).push().failed(failure())
        row = stream.row()
        self.assertEqual(row["recommendation"], "targeted repro")
        self.assertEqual([w["revision"] for w in row["warnings"]], ["r3", "r6"])
        self.assertEqual(row["warnings"][-1]["warned_before"], [])
        self.assertEqual(row["potentially_avoidable"], [])
        again = stream.push().failed(failure()).row()
        self.assertEqual(again["warnings"][-1]["warned_before"], ["r6"])
        self.assertEqual(again["potentially_avoidable"], ["r7"])

    def test_findings(self):
        stream = Stream().push().passed().review("F").push().passed().review("F")
        warning, = stream.row()["warnings"]
        self.assertEqual((warning["action"], warning["repeated"]), ("independent review",
                                                                    {"kind": "finding", "id": "F"}))
        self.assertEqual(warning["unresolved_findings"], ["F"])
        nits = Stream().push().passed().review("N", severity="nit").push().passed()
        self.assertEqual(nits.review("N", severity="nit").row()["warnings"], [])
        silent = Stream().push().passed().review("F").push().passed().review("G")
        self.assertEqual(silent.row()["warnings"], [])
        self.assertEqual(silent.statuses()[1], "cannot tell")
        self.assertEqual(silent.row()["attempts"][1]["undecided"],
                         [{"kind": "finding", "id": "F", "compared_with": ["r1"]}])
        self.assertEqual(silent.row()["attempts"][1]["findings_not_rechecked"], ["F"])

    def test_fixed_finding_is_progress(self):
        stream = Stream().push().failed(failure()).review("F").push().failed(failure())
        self.assertEqual(stream.statuses()[1], "repeat")
        stream.review(fixed=["F"])
        self.assertEqual(stream.row()["attempts"][1]["restart"], "finding fixed: F")
        self.assertEqual(stream.statuses()[1], "no warning")

    def test_only_an_unresolved_finding_can_become_fixed(self):
        stream = Stream().push().failed(failure()).review("F")
        for _ in range(2):
            stream.push().failed(failure()).decide("fixed")
        row = stream.row(limit=1)
        self.assertEqual([a["restart"] for a in row["attempts"]], [None, "finding fixed: F", None])
        self.assertEqual([w["revision"] for w in row["warnings"]], ["r3"])
        nit = Stream().push().failed(failure()).review("F", severity="nit").push().failed(failure())
        self.assertEqual(nit.review(fixed=["F"]).statuses()[1], "repeat")
        reopened = Stream().push().failed(failure()).review("F").push().failed(failure()).review(fixed=["F"])
        self.assertEqual(reopened.review("F").row()["attempts"][1]["restart"], None)

    def test_upheld_finding_is_seen_again(self):
        stream = Stream().push().passed().review("F").push().passed().decide("uphold")
        warning, = stream.row(limit=1)["warnings"]
        self.assertEqual((warning["action"], warning["repeated"]["id"]), ("independent review", "F"))
        self.assertEqual(warning["attempts"][1]["events"], [stream.events[-1]["id"]])
        changed = Stream().push().passed().review("F").push().passed().decide("dismiss").decide("uphold")
        warning, = changed.row(limit=1)["warnings"]
        self.assertEqual(warning["attempts"][1]["events"], [changed.events[-1]["id"]])
        rejected = Stream().push().passed().review("F").push().passed().decide("uphold", adjudicator="builder")
        self.assertEqual(rejected.row(limit=1)["warnings"], [])
        self.assertEqual(rejected.statuses(limit=1)[1], "cannot tell")

    def test_rejected_decision_or_late_review_keeps_old_warnings(self):
        def looped():
            stream = Stream().push().passed().review("F").push().passed().review("F")
            return stream.push().passed().review(fixed=["F"])
        before = looped().row(limit=3)["warnings"]
        self.assertEqual([w["revision"] for w in before], ["r2"])
        self.assertEqual(looped().decide("uphold", revision="r1").row(limit=3)["warnings"], before)
        late = looped()
        late.review()
        late.events[-1]["revision"] = "r1"
        self.assertEqual(late.row()["warnings"], before)

    def test_finding_does_not_stand_in_for_a_check_result(self):
        self.assertEqual(Stream().push().push().review("F").row()["recommendation"], "cannot tell")

    def test_dismissed_finding_is_no_repeat(self):
        stream = Stream().push().passed().review("F").push().passed().review("F")
        stream.add("adjudication", adjudicator="judge", revision="r2",
                   decisions=[{"id": "F", "decision": "dismiss", "reason": "Not in the criteria"}])
        self.assertEqual(len(stream.row()["warnings"]), 1)  # the router's limit is not reached
        self.assertEqual(stream.row(limit=2)["warnings"], [])

    def test_late_results_warn_but_claim_no_avoidable_attempt(self):
        stream = Stream().push().push().push()
        for revision in ("r1", "r2", "r3"):
            stream.failed(failure(), revision=revision)
        row = stream.row()
        self.assertEqual(row["recommendation"], "targeted repro")
        self.assertEqual((len(row["warnings"]), row["potentially_avoidable"]), (2, []))
        # Neither the first nor the second result may arrive after the third attempt began.
        for late in ("r1", "r2"):
            stream = Stream().push().push()
            stream.failed(failure(), revision="r2" if late == "r1" else "r1").push()
            stream.failed(failure(), revision=late).failed(failure())
            self.assertEqual(stream.row()["potentially_avoidable"], [])

    def test_late_result_does_not_invent_an_earlier_warning(self):
        one, two = failure(), failure("KeyError: 'x'")
        stream = Stream().push().failed(one, two).push().failed(one)
        self.assertEqual(stream.row()["warnings"], [])  # what the builder saw before the third attempt
        stream.push().failed(one, revision="r1").failed(one)
        row = stream.row()
        self.assertEqual([w["revision"] for w in row["warnings"]], ["r2", "r3"])
        self.assertEqual([w["action"] for w in row["warnings"]], ["targeted repro"] * 2)
        self.assertEqual(row["potentially_avoidable"], [])

    def test_withdrawn_warning_does_not_count_as_an_earlier_one(self):
        stream = Stream().push().failed(failure()).push().failed(failure()).push()
        stream.passed(revision="r1").failed(failure())
        warning, = stream.row()["warnings"]
        self.assertEqual((warning["revision"], warning["action"]), ("r3", "targeted repro"))
        self.assertEqual(warning["warned_before"], [])

    def test_avoidable_attempt_needs_a_correct_earlier_warning(self):
        stream = Stream()
        for _ in range(3):
            stream.push().failed(failure())
        for labelled, expected in ((["r3"], []), (["r2", "r3"], ["r3"]), (["r2"], [])):
            result = score(stream.events, {"A": {"repeats": labelled}}, 2)
            self.assertEqual(result["potentially_avoidable"], expected)

    def test_threshold_landing_and_redelivery(self):
        stream = Stream().push().failed(failure()).push().failed(failure())
        self.assertEqual(stream.statuses(threshold=3), ["no warning"] * 2)
        self.assertIn("often enough", stream.row(threshold=3)["reason"])
        stream.events.append(stream.events[-1])
        self.assertEqual(stream.statuses(), ["no warning", "repeat"])
        stream.add("landed")
        self.assertEqual(stream.row()["recommendation"], "none")
        self.assertEqual(len(stream.row()["warnings"]), 1)
        for threshold in (1, True, 2.0):
            with self.assertRaises(ValueError):
                stream.row(threshold=threshold)

    def test_malformed_extensions(self):
        bad = [Stream().push(patch=3), Stream().push(patch="hello"), Stream().push(base=""),
               Stream().push().failed(failure(cause="unlucky")), Stream().push().failed("text"),
               Stream().push().failed({"error": "no check"}), Stream().push().failed(complete=1),
               Stream().push().passed(failures=[failure()])]
        for stream in bad:
            with self.assertRaises(ValueError):
                stream.row()

    def test_report_leaves_out_private_parts_of_the_input(self):
        stream = Stream().push(diff("secret_line = 1")).failed(failure()).review("F")
        stream.push(diff("secret_line = 2")).failed(failure()).review("F")
        shown = json.dumps(stream.row())
        for word in ("secret_line", "builder", "reviewer", "Breaks", "tool --check"):
            self.assertNotIn(word, shown)


class SignatureTests(unittest.TestCase):
    def test_volatile_parts(self):
        pairs = [
            ("<A at 0x7f00aa11> broke", "<A at 0x7f00bb22> broke"),
            ("2026-01-01T10:00:00Z boom", "2026-01-02T11:30:09.120Z boom"),
            ("no /tmp/tmpab12cd34/x.json", "no /tmp/tmpzz98yy76/x.json"),
            ("'/var/folders/a1/b2/T/tmpab12cd34'", "'/var/folders/a1/b2/T/tmpzz98yy76'"),
            ("no /tmp/tmp.aB3dE5gH7j", "no /tmp/tmp.Zz9yX8wV7u"),
            ("src/a.py:10:5: bad", "src/a.py:12:5: bad"),
            ("\x1b[31mbad\x1b[0m in 0.12s\r\n", "bad in 3.40s"),
            ("job 0b9f8a52-1111-4222-8333-444455556666", "job 1c9f8a52-1111-4222-8333-444455556666"),
        ]
        for one, two in pairs:
            self.assertEqual(normalize(one), normalize(two))

    def test_meaningful_parts(self):
        pairs = [
            ("1 != 2", "1 != 3"), ("'a  b' != 'ab'", "'a b' != 'ab'"), ("- ab \n+ ab", "- ab\n+ ab"),
            ("expected 0x10", "expected 0x20"), ("error on line 3", "error on line 4"),
            ("no /tmp/in/x.json", "no /tmp/out/x.json"), ("port 5432 refused", "port 5433 refused"),
            ("got 2026-01-01T10:00:00Z", "got 2026-01-02T10:00:00Z"),
            ("timed out after 5s", "timed out after 9s"),
            ("/tmp/tmpab12cd34/x.json", "/tmp/tmpab12cd34/y.json"),
            ("data/tmp.sqlite", "data/tmp.pickle"), ("/tmp/tmp.properties", "/tmp/tmp.dictionary"),
            ("/srv/tmp_storage", "/srv/tmp_working"),
            ("no src/tmp/tmpcustomer/data.json", "no src/tmp/tmpcontract/data.json"),
            ("no ./tmp/tmpcustomer", "no ./tmp/tmpcontract"),
        ]
        for one, two in pairs:
            self.assertNotEqual(normalize(one), normalize(two))


class PatchTests(unittest.TestCase):
    def near(self, one, two):
        return patches.compare(patches.parse(one), patches.parse(two))[0]

    def test_distance(self):
        self.assertTrue(self.near(diff("total = count + 1"), diff("total = count + 2")))
        self.assertFalse(self.near(diff("total = count + 1"), diff("return sum(len(row) for row in rows)")))
        self.assertFalse(self.near(diff("return None"), diff("return None", at=8)))
        self.assertFalse(self.near(diff("x"), diff("x") + diff("y", path="b.py")))
        insertion = diff("return None").replace("-line 5\n", "").replace("-5,1 +5,1", "-5,0 +6,1")
        self.assertFalse(self.near(insertion, insertion.replace("-5,0 +6,1", "-8,0 +9,1")))
        large = diff(*(f"value_{n}" for n in range(99)))
        self.assertFalse(self.near(large, large + diff("x", path="b.py").replace("-line 5", "-x")))
        self.assertTrue(self.near("", ""))
        one, two = (patches.parse(diff(f"# order {letters}")) for letters in ("t i d e", "d i e t"))
        self.assertEqual(patches.compare(one, two), patches.compare(two, one))
        self.assertFalse(self.near("", diff("x")))

    def test_large_patch_needs_few_differing_lines(self):
        lines = [f"value_{n} = {n}" for n in range(400)]
        edited = lines[:]
        for changed in range(1, 5):
            edited[changed * 90] = "something else"
            self.assertEqual(self.near(diff(*lines), diff(*edited)), changed <= patches.MAX_LINES)
        swapped = [lines[1], lines[0], *lines[2:]]
        near, distance = patches.compare(patches.parse(diff(*lines)), patches.parse(diff(*swapped)))
        self.assertTrue(near)
        self.assertEqual(distance["differing_lines"], 1)

    def test_too_large_to_align_is_unknown(self):
        lines = [f"value_{n}" for n in range(patches.MAX_ALIGNED + 5)]
        self.assertIsNone(self.near(diff(*lines), diff(*lines[::-1])))
        self.assertIsNone(self.near(diff("[" + ",".join(lines) + "]"), diff("(" + ",".join(lines) + ")")))

    def test_binary_and_malformed(self):
        binary = "diff --git a/i.png b/i.png\nindex 1..2 100644\nBinary files a/i.png and b/i.png differ\n"
        self.assertIsNone(self.near(binary, binary))
        short = "diff --git a/x b/x\n@@ -1,2 +1,2 @@\n-a\n+b\n"
        patches.parse(short + "\n")  # git can print an empty context line without its space
        for text in (short, short[:-1], "@@ -1 +1 @@\n", diff("x")[:-1], diff("total = 1")[:-4],
                     diff("x").replace("-line 5", "*line 5"),
                     diff("x") + "surprise\n", "diff --cc src/a.py\n"):
            with self.assertRaises(ValueError):
                patches.parse(text)

    def test_file_needs_a_path_and_a_change(self):
        hunk = "@@ -1 +1 @@\n-old\n+new\n"
        patches.parse("diff --git a/x b/x\n" + hunk)
        for text in ("diff --git \n" + hunk, "diff --git a/ b/\n" + hunk, "diff --git x x\n" + hunk,
                     "diff --git a/x b/x\n@@ -1 +1 @@\n same\n", "diff --git a/x b/x\n@@ -1,0 +1,0 @@\n"):
            with self.assertRaises(ValueError):
                patches.parse(text)

    def test_patch_cut_off_before_its_changes(self):
        head = "diff --git a/x b/x\n"
        cut = ["", "index 1111111..2222222 100644\n", "index 1111111..2222222 100644\n--- a/x\n+++ b/x\n",
               "new file mode 100644\n", "new file mode 100644\nindex 0000000..2222222\n", "old mode 100644\n",
               "similarity index 100%\n", "similarity index 100%\nrename from x\n"]
        for rest in cut:
            for after in ("", diff("x")):
                with self.assertRaises(ValueError):
                    patches.parse(head + rest + after)
        for rest in ("new file mode 100644\nindex 0000000..e69de29\n",
                     "new file mode 100644\nindex 0000..e69d\n", "old mode 100644\nnew mode 100755\n",
                     "deleted file mode 100644\nindex e69de29..0000000\n",
                     "similarity index 100%\nrename from x\nrename to y\n"):
            self.assertEqual(len(patches.parse(head + rest + diff("x")).paths), 2)

    def test_real_git_output(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(PATH=os.environ["PATH"], HOME=home, GIT_CONFIG_NOSYSTEM="1", LC_ALL="C")
            repo = Path(home, "repo")
            repo.mkdir()

            def git(*args):
                return subprocess.run(["git", *args], cwd=repo, env=env, check=True,
                                      capture_output=True).stdout.decode("utf-8")

            git("init", "-q")
            for name in ("a b.py", "gone.py", "caf\u00e9.py"):
                (repo / name).write_text("\n".join(BODY) + "\n", encoding="utf-8")
            git("add", ".")
            (repo / "gone.py").unlink()
            (repo / "new.py").write_text("-- a/x\n++ b/x\n\f\nlast", encoding="utf-8")
            (repo / "a b.py").write_text("\n".join(["zero", *BODY[:-1], "-- nine"]) + "\n", encoding="utf-8")
            (repo / "caf\u00e9.py").chmod(0o755)
            (repo / "empty.py").touch()
            git("add", "-N", "new.py", "empty.py")
            options = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames",
                       "--src-prefix=a/", "--dst-prefix=b/")
            patch, tight = patches.parse(git(*options)), patches.parse(git(*options, "-U0"))
        self.assertEqual(patch.paths, {"a b.py", "gone.py", "new.py", "empty.py", '"caf\\303\\251.py"'})
        self.assertEqual([line for line in patch.lines if line[0] == "a b.py"],
                         [("a b.py", 1, "+", "zero"), ("a b.py", 9, "-", "line 9"),
                          ("a b.py", 10, "+", "-- nine")])
        self.assertIn(("new.py", 1, "+", "-- a/x"), patch.lines)
        self.assertIn(("new.py", 1, "\\", ""), patch.lines)
        self.assertIn(('"caf\\303\\251.py"', 0, "=", "new mode 100755"), patch.lines)
        self.assertEqual(patch.lines, tight.lines)
        self.assertEqual(patches.compare(patch, tight), (True, {"similarity": 1.0, "differing_lines": 0}))


class CommandTests(unittest.TestCase):
    def run_module(self, *args):
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, PATH=os.environ["PATH"], PYTHONDONTWRITEBYTECODE="1")
            return subprocess.run([sys.executable, "-m", *args], cwd=ROOT, env=env,
                                  capture_output=True, text=True)

    def test_guide_shows_the_real_output(self):
        guide = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        result = self.run_module("review.repair_loops.evaluate")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("```text\n" + result.stdout + "```", guide)
        brief = self.run_module("review.repair_loops", "--brief").stdout
        shown = guide.split("```text\n")[1].split("```")[0]
        self.assertIn(shown, brief)

    def test_brief_escapes_control_characters(self):
        stream = Stream()
        for _ in range(2):
            stream.push().failed(failure(test="t.one\nA: continue\x1b[2J"))
        with tempfile.TemporaryDirectory() as home:
            path = Path(home, "events.jsonl")
            path.write_text("".join(json.dumps(event) + "\n" for event in stream.events), encoding="utf-8")
            result = self.run_module("review.repair_loops", str(path), "--brief")
        self.assertEqual(len(result.stdout.splitlines()), 2, result.stderr)
        self.assertNotIn("\x1b", result.stdout)

    def test_exit_status(self):
        result = self.run_module("review.repair_loops")
        self.assertEqual(result.returncode, 0, result.stderr)  # a warning is not an error
        self.assertEqual(json.loads(result.stdout)["mode"], "advice only")
        with tempfile.TemporaryDirectory() as home:
            path = Path(home, "events.jsonl")
            path.write_text(json.dumps(Stream().push("diff --git \n@@ -1 +1 @@\n-old\n+new\n").events[0]))
            for bad in (("missing.jsonl",), ("--repeats", "1"), (str(path),)):
                result = self.run_module("review.repair_loops", *bad)
                self.assertEqual((result.returncode, result.stdout), (2, ""))


if __name__ == "__main__":
    unittest.main()
