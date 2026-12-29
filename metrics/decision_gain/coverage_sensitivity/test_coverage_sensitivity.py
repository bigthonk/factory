"""Synthetic cohorts with lost or unordered receipts, checked by enumerating the scorer."""
from contextlib import redirect_stdout
from copy import deepcopy
from dataclasses import replace
import hashlib
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from metrics.decision_gain import InputError, guarded_input
from metrics.decision_gain.action_replay import fixture
from metrics.decision_gain.coverage_sensitivity import QUEUE, SIDES, coverage_sensitivity
from metrics.decision_gain.coverage_sensitivity import __main__ as cli
from metrics.decision_gain.coverage_sensitivity import guarded
from metrics.decision_gain.first_actions import FirstAction, compare_first_actions
from metrics.decision_gain.guarded_input.capture import capture


SCOPES = ("first_action", "common_pairs")


def scorer_view(result, scope):
    return result["first_action"]["overall"] if scope == "first_action" else (
        result["common_pairs"]["first_action"])


def completions(pairs, keys, kept):
    """Grade one first action per grade for each arm without a submission.

    A retained submission that only lacks its check order is graded both ways.
    """
    by_pair = {key.pair_id: key for key in keys}
    present = {action.attempt_id for action in kept}
    delivered = {pair[side]["attempt_id"] for pair in pairs for side in SIDES
                 if pair[side] is not None and pair[side]["briefing_delivered"] is True}
    unordered = [action for action in kept if action.attempt_id in delivered
                 and action.checked_before_dispatch is None]
    kept = [action for action in kept if action not in unordered]
    options = [[replace(action, checked_before_dispatch=order) for order in (True, False)]
               for action in unordered]
    for pair in pairs:
        for side in SIDES:
            arm = pair[side]
            if arm is None or arm["attempt_id"] in present:
                continue
            key, choices = by_pair[pair["pair_id"]], []
            for observed in dict.fromkeys((key.expected, "abstain", "elsewhere")):
                stop = observed == "abstain"
                receipt = None if stop else hashlib.sha256(
                    f"{len(options)}-{observed}".encode()).hexdigest()
                choices.append(FirstAction(
                    pair["pair_id"], arm["attempt_id"], arm["task_input_digest"], key.revision,
                    "observer", True, 1, observed, receipt, stop, True))
            options.append(choices)
    for extra in itertools.product(*options):
        yield compare_first_actions(pairs, keys, kept + list(extra))


class Enumerated(unittest.TestCase):
    def assert_bounds_match_enumeration(self, pairs, keys, kept, **options):
        """The reported denominator and every bound are attained and never exceeded."""
        report = coverage_sensitivity(pairs, keys, kept, **options)
        filled = list(completions(pairs, keys, kept))
        for scope in SCOPES:
            bounds = report[scope]["bounds"]
            views = [scorer_view(result, scope) for result in filled]
            gains = [view["metrics"]["net_directional_gain"] for view in views]
            self.assertEqual({view["pair_counts"]["scored"] for view in views},
                             {bounds["denominator"]})
            improved = [gain["improved_count"] for gain in gains]
            regressed = [gain["regressed_count"] for gain in gains]
            self.assertEqual(bounds["improvements"], dict(min=min(improved), max=max(improved)))
            self.assertEqual(bounds["regressions"], dict(min=min(regressed), max=max(regressed)))
            estimates = [gain["estimate"] for gain in gains]
            self.assertEqual(bounds["net_directional_gain"],
                             dict(lower=min(estimates), upper=max(estimates)))
        self.assert_no_pair_is_forced(report)
        return report

    def assert_bounds_contain_enumeration(self, pairs, keys, kept):
        """Partly retained evidence can only fall inside the outer limits."""
        report = coverage_sensitivity(pairs, keys, kept)
        for result in completions(pairs, keys, kept):
            self.assert_bounds_contain(report, result)
        self.assert_no_pair_is_forced(report)
        return report

    def assert_bounds_contain(self, report, result):
        """One completion graded by the scorer falls inside every limit."""
        for scope in SCOPES:
            bounds, view = report[scope]["bounds"], scorer_view(result, scope)
            gain = view["metrics"]["net_directional_gain"]
            self.assertEqual(view["pair_counts"]["scored"], bounds["denominator"])
            for field, count in (("improvements", gain["improved_count"]),
                                 ("regressions", gain["regressed_count"])):
                self.assertLessEqual(bounds[field]["min"], count)
                self.assertLessEqual(count, bounds[field]["max"])
            self.assertLessEqual(bounds["net_directional_gain"]["lower"], gain["estimate"])
            self.assertLessEqual(gain["estimate"], bounds["net_directional_gain"]["upper"])

    def assert_no_pair_is_forced(self, report):
        """A bound never assigns a direction to an individual ungraded pair."""
        for row in report["pairs"]:
            self.assertEqual(row["bounded"], row["possible"] is not None)
            if row["bounded"]:
                self.assertIn("unchanged", row["possible"])
        for scope in SCOPES:
            observed, bounds = report[scope]["observed"], report[scope]["bounds"]
            self.assertEqual(bounds["improvements"]["min"], observed["improvements"])
            self.assertEqual(bounds["regressions"]["min"], observed["regressions"])
            # Missing evidence alone never yields a signed result.
            if not observed["scored"]:
                self.assertIn(bounds["status"], ("undetermined", "zero", "missing_data"))


class CoverageSensitivityTests(Enumerated):
    def setUp(self):
        self.pairs, self.keys, self.actions = fixture()

    def arm(self, index, side):
        return self.pairs[index][side]["attempt_id"]

    def without(self, *arms):
        lost = {self.arm(index, side) for index, side in arms}
        return [action for action in self.actions if action.attempt_id not in lost]

    def unordered(self, *pairs, actions=None):
        """Keep these treatment submissions but forget when the check happened."""
        unknown = {self.arm(index, "treatment") for index in pairs}
        return [replace(action, checked_before_dispatch=None)
                if action.attempt_id in unknown else action
                for action in (self.actions if actions is None else actions)]

    def traces(self, **changes):
        """Queue traces in the guarded replay's shape that agree with the fixture."""
        retained = {action.attempt_id: action for action in self.actions}
        seen = []
        for number, pair in enumerate(self.pairs, 1):
            trace = dict(pair=f"pair-{number}")
            for side in SIDES:
                action = retained.get(pair[side]["attempt_id"])
                if action is None:
                    trace[side] = dict(deliveries=None, first=None)
                elif action.observed == "abstain":
                    trace[side] = dict(deliveries=0, first="abstain")
                else:
                    trace[side] = dict(deliveries=1, first=action.observed)
            seen.append(trace)
        for alias, change in changes.items():
            seen[int(alias[-1]) - 1].update(change)
        return seen

    def test_observed_estimates_and_exclusions_are_the_scorers_own(self):
        before = deepcopy(self.pairs)
        kept = self.without((0, "treatment"), (6, "treatment"))
        scored = compare_first_actions(self.pairs, self.keys, kept)
        for aggregate in (False, True):
            report = coverage_sensitivity(self.pairs, reversed(self.keys), reversed(kept),
                                          aggregate=aggregate)
            self.assertEqual(self.pairs, before)
            self.assertEqual("pairs" in report, not aggregate)
            self.assertEqual(report["aggregate_only"], aggregate)
            for scope in SCOPES:
                view, observed = scorer_view(scored, scope), report[scope]["observed"]
                self.assertEqual(observed["kind"], "estimate")
                self.assertEqual(report[scope]["bounds"]["kind"], "bound")
                self.assertEqual(observed["transitions"], view["transitions"])
                self.assertEqual(observed["net_directional_gain"],
                                 view["metrics"]["net_directional_gain"])
                self.assertEqual(observed["scored"], view["pair_counts"]["scored"])
                # Bounds live apart from the estimate, its interval and its test.
                self.assertFalse({"estimate", "newcombe_95", "sign_test_exact_p"}
                                 & set(report[scope]["bounds"]))
                self.assertFalse({"lower", "upper", "min", "max"} & set(observed))
            self.assertEqual(report["contamination_reasons"], {"control_memory_leak": 1})
            self.assertEqual(report["coverage"], dict(
                total=7, report_scored=5, first_action_scored=4, common=3, contaminated=1,
                incomplete=2, eligible_incomplete=2, outside_bounds=0))
        # The leaked pair lost a receipt too. Contamination still decides it.
        self.assertEqual(report["unobservable_arms"]["treatment"]["reasons"],
                         {"missing_submission": 2})
        row = coverage_sensitivity(self.pairs, self.keys, kept)["pairs"][6]
        self.assertEqual((row["first_action"], row["bounded"], row["arms"], row["possible"]),
                         ("contaminated", False, None, None))

    def test_bounds_and_denominators_match_enumeration_of_a_small_cohort(self):
        arms = [(index, side) for index in range(4) for side in SIDES]
        cohorts = 0
        for size in range(3):
            for lost in itertools.combinations(arms, size):
                with self.subTest(lost=lost):
                    kept = self.without(*lost)
                    report = self.assert_bounds_match_enumeration(self.pairs, self.keys, kept)
                    # The fixture already lacks one treatment submission.
                    self.assertEqual(report["coverage"]["eligible_incomplete"],
                                     1 + len({index for index, _ in lost}))
                    cohorts += 1
        self.assertEqual(cohorts, 37)

    def test_worked_bounds_for_one_lost_arm(self):
        # Pair 3 is correct -> incorrect and pair 1 is incorrect -> correct.
        # The fixture's own missing treatment could only add an improvement.
        worse, better = ["unchanged", "regression"], ["improvement", "unchanged"]
        for lost, possible, improvements, regressions, net, status in (
            ((2, "treatment"), worse, (3, 4), (1, 2), (1, 3), "positive"),
            ((2, "control"), worse, (3, 4), (1, 2), (1, 3), "positive"),
            ((0, "treatment"), better, (2, 4), (2, 2), (0, 2), "undetermined"),
            ((0, "control"), better, (2, 4), (2, 2), (0, 2), "undetermined"),
        ):
            report = coverage_sensitivity(self.pairs, self.keys, self.without(lost))
            self.assertEqual(report["pairs"][lost[0]]["possible"], possible)
            bounds = report["first_action"]["bounds"]
            self.assertEqual((bounds["eligible_incomplete"], bounds["denominator"]), (2, 6))
            self.assertEqual(bounds["observed_share"], 4 / 6)
            self.assertEqual(bounds["improvements"], dict(zip(("min", "max"), improvements)))
            self.assertEqual(bounds["regressions"], dict(zip(("min", "max"), regressions)))
            self.assertEqual(bounds["net_directional_gain"],
                             dict(lower=net[0] / 6, upper=net[1] / 6))
            self.assertEqual(bounds["status"], status)
            self.assertEqual(report["first_action"]["observed"]["scored"], 4)

    def test_common_scope_only_widens_over_scored_reports(self):
        # Pair 6 has no written grade. Losing its receipt leaves nothing to compare.
        kept = self.without((5, "treatment"))
        report = self.assert_bounds_match_enumeration(self.pairs, self.keys, kept)
        row = report["pairs"][5]
        self.assertEqual((row["report"], row["first_action"], row["bounded"]),
                         ("incomplete", "incomplete", True))
        self.assertEqual(report["coverage"]["eligible_incomplete"], 2)
        for scope, scored, eligible, most in (("first_action", 4, 2, 4), ("common_pairs", 4, 1, 3)):
            bounds = report[scope]["bounds"]
            self.assertEqual(report[scope]["observed"]["scored"], scored)
            self.assertEqual((bounds["eligible_incomplete"], bounds["denominator"]),
                             (eligible, scored + eligible))
            self.assertEqual(bounds["improvements"], dict(min=2, max=most))

    def test_complete_cohort_has_no_width(self):
        pairs, keys = self.pairs[:4], self.keys[:4]
        report = self.assert_bounds_match_enumeration(pairs, keys, self.actions[:8])
        for scope in SCOPES:
            bounds, observed = report[scope]["bounds"], report[scope]["observed"]
            estimate = observed["net_directional_gain"]["estimate"]
            self.assertEqual(bounds["net_directional_gain"], dict(lower=estimate, upper=estimate))
            self.assertEqual((bounds["eligible_incomplete"], bounds["observed_share"]), (0, 1.0))
            self.assertEqual(bounds["status"], "zero")
            self.assertEqual(bounds["improvements"], dict(min=2, max=2))
        self.assertEqual(report["unobservable_arms"], {
            side: dict(reasons={}, queue=None) for side in SIDES})
        self.assertTrue(all(row["arms"] is None for row in report["pairs"]))

    def test_each_arm_keeps_its_own_reason_and_no_imputed_outcome(self):
        treatment = self.arm(0, "treatment")
        kept = [replace(action, target_receipt=None) if action.attempt_id == treatment else action
                for action in self.without((0, "control"))]
        scored = compare_first_actions(self.pairs, self.keys, kept)["first_action"]["pairs"][0]
        self.assertEqual(scored["missing_reasons"], [
            "missing_control_outcome", "missing_submission", "missing_treatment_outcome",
            "unverified_target_receipt"])
        report = self.assert_bounds_match_enumeration(self.pairs, self.keys, self.without(
            (0, "control"), (0, "treatment")))
        report = coverage_sensitivity(self.pairs, self.keys, kept)
        row = report["pairs"][0]
        self.assertEqual(row["arms"], dict(
            control=dict(observed=False, reasons=["missing_submission"], queue=None),
            treatment=dict(observed=False, reasons=["unverified_target_receipt"], queue=None)))
        self.assertEqual(row["possible"], ["improvement", "unchanged", "regression"])
        self.assertEqual(report["unobservable_arms"]["control"]["reasons"],
                         {"missing_submission": 1})
        self.assertEqual(report["unobservable_arms"]["treatment"]["reasons"],
                         {"missing_submission": 1, "unverified_target_receipt": 1})
        for row in report["pairs"]:
            self.assertEqual(set(row), {"pair", "report", "first_action", "bounded", "arms",
                                        "possible", "outside_bounds_reasons"})
            for arm in (row["arms"] or {}).values():
                self.assertLessEqual(set(arm), {"observed", "reasons", "queue"})
        for changes, reason in ((dict(ordinal=2), "unverified_first_submission"),
                                (dict(observed=None), "missing_observation"),
                                (dict(revision="r1"), "unmatched_submission"),
                                (dict(checked_before_dispatch=None), "missing_check_order"),
                                (dict(target_receipt=self.actions[2].target_receipt),
                                 "reused_target_receipt")):
            kept = [replace(action, **changes) if action.attempt_id == treatment else action
                    for action in self.actions]
            row = coverage_sensitivity(self.pairs, self.keys, kept)["pairs"][0]
            self.assertEqual(row["arms"]["treatment"]["reasons"], [reason])
            self.assertEqual(row["arms"]["control"], {"observed": True})
            self.assertTrue(row["bounded"])

    def test_partly_retained_evidence_is_never_regraded(self):
        # Pair 3 kept a correct control. Its treatment dispatched amber late,
        # so restoring any one lost field through the scorer is a regression.
        pairs, keys = self.pairs[2:3], self.keys[2:3]
        control, treatment = self.actions[4:6]
        for lost, reason, restored in (
            (dict(checked_before_dispatch=None), "missing_check_order",
             (dict(checked_before_dispatch=True), dict(checked_before_dispatch=False))),
            (dict(observed=None), "missing_observation",
             (dict(observed="blue"), dict(observed="elsewhere"))),
            (dict(target_receipt=None), "unverified_target_receipt", (dict(),)),
        ):
            with self.subTest(reason=reason):
                report = coverage_sensitivity(pairs, keys, [control, replace(treatment, **lost)])
                row = report["pairs"][0]
                self.assertEqual(row["arms"], dict(control=dict(observed=True), treatment=dict(
                    observed=False, reasons=[reason], queue=None)))
                # The scorer declined to grade this arm, so the report does not
                # either. The limits stay wider than the retained fields imply.
                self.assertEqual((row["bounded"], row["possible"]),
                                 (True, ["unchanged", "regression"]))
                self.assert_no_pair_is_forced(report)
                for scope in SCOPES:
                    observed, bounds = report[scope]["observed"], report[scope]["bounds"]
                    self.assertEqual(observed["net_directional_gain"]["status"], "missing_data")
                    self.assertEqual(bounds["regressions"], dict(min=0, max=1))
                    self.assertEqual(bounds["improvements"], dict(min=0, max=0))
                    self.assertEqual(bounds["net_directional_gain"], dict(lower=-1.0, upper=0.0))
                    self.assertEqual((bounds["denominator"], bounds["status"]),
                                     (1, "undetermined"))
                for fields in restored:
                    result = compare_first_actions(pairs, keys, [
                        control, replace(treatment, **fields)])
                    gain = result["first_action"]["overall"]["metrics"]["net_directional_gain"]
                    self.assertEqual((gain["regressed_count"], gain["estimate"]), (1, -1.0))

        # Grading an unknown check order both ways always stays inside.
        arms = [(index, side) for index in range(4) for side in SIDES]
        for index in range(4):
            self.assert_bounds_contain_enumeration(self.pairs, self.keys, self.unordered(index))
            for lost in arms:
                if lost != (index, "treatment"):
                    with self.subTest(unordered=index, lost=lost):
                        self.assert_bounds_contain_enumeration(
                            self.pairs, self.keys,
                            self.unordered(index, actions=self.without(lost)))
        report = self.assert_bounds_contain_enumeration(
            self.pairs, self.keys, self.unordered(0, 1, 2, 3))
        self.assertEqual(report["unobservable_arms"]["treatment"]["reasons"],
                         {"missing_check_order": 4, "missing_submission": 1})
        # The control never had a briefing to check, so its order is not a gap.
        control = self.arm(0, "control")
        kept = [replace(action, checked_before_dispatch=None)
                if action.attempt_id == control else action for action in self.actions]
        self.assertIsNone(coverage_sensitivity(self.pairs, self.keys, kept)["pairs"][0]["arms"])

    def test_silent_queue_is_never_supported_restraint(self):
        # Pair 2 needs restraint and its control dispatched amber.
        kept = self.without((1, "treatment"))
        unseen = coverage_sensitivity(self.pairs, self.keys, kept)
        self.assertEqual(unseen["pairs"][1]["possible"], ["improvement", "unchanged"])
        self.assertEqual(unseen["first_action"]["bounds"]["improvements"], dict(min=2, max=4))
        self.assert_bounds_match_enumeration(self.pairs, self.keys, kept)

        silent = dict(treatment=dict(deliveries=0, first=None))
        lost = dict(treatment=dict(deliveries=None, first=None))
        none, credit = ["unchanged"], ["improvement", "unchanged"]
        for trace, queue, possible in (
            (silent, "silent", none),
            (dict(silent, stages=dict(enqueue_order="silent")), "silent", none),
            (dict(silent, stages=dict(proof_seen=True)), "silent", none),
            # Recorded silence stands even when the audit lost its count.
            (dict(lost, stages=dict(enqueue_order="silent")), "silent", none),
            (dict(treatment=None, stages=dict(enqueue_order="silent")), "silent", none),
            # An unjoined stage cannot say whether a zero count was silence.
            (dict(silent, stages=dict(enqueue_order="unavailable")), "zero_unresolved", none),
            # A recorded stop survives a lost audit and may still earn credit.
            (dict(lost, stages=dict(enqueue_order="explicit_stop")), "explicit_stop", credit),
            (dict(treatment=dict(deliveries=0, first="abstain"),
                  stages=dict(enqueue_order="unavailable")), "explicit_stop", credit),
            (dict(treatment=dict(deliveries=None, first="abstain")), "explicit_stop", credit),
            # Nothing is known about the queue, so a stop may have been lost.
            (lost, "count_unknown", credit),
            (dict(treatment={}), "count_unknown", credit),
            (dict(lost, stages=dict(enqueue_order="unavailable")), "count_unknown", credit),
            # An enqueue is not a stop.
            (dict(treatment=dict(deliveries=2, first=None)), "enqueued", none),
            (dict(treatment=dict(deliveries=None, first="blue")), "enqueued", none),
            (dict(lost, stages=dict(enqueue_order="changed_on_retry")), "enqueued", none),
            (dict(treatment=dict(deliveries=1, first="amber"),
                  stages=dict(enqueue_order="unavailable")), "enqueued", none),
        ):
            with self.subTest(trace=trace):
                report = coverage_sensitivity(self.pairs, self.keys, kept,
                                              observations=self.traces(**{"pair-2": trace}))
                row = report["pairs"][1]
                self.assertEqual(row["arms"]["treatment"], dict(
                    observed=False, reasons=["missing_submission"], queue=queue))
                self.assertEqual(row["possible"], possible)
                bounds = report["first_action"]["bounds"]
                self.assertEqual(bounds["improvements"],
                                 dict(min=2, max=3 + (possible == credit)))
                self.assertEqual((bounds["denominator"], bounds["regressions"]),
                                 (6, dict(min=2, max=2)))
                observed = report["first_action"]["observed"]
                self.assertEqual(observed["transitions"]["incorrect->abstain"], 0)
                # The fixture's own missing treatment has no trace at all.
                counts = dict.fromkeys(QUEUE, 0)
                counts["count_unknown"] += 1
                counts[queue] += 1
                self.assertEqual(report["unobservable_arms"]["treatment"]["queue"], counts)

        # Every surviving field must agree, whether or not the pair was scored.
        stop = dict(deliveries=0, first="abstain")
        for audit, stages in (
            (dict(deliveries=2, first=None), dict(enqueue_order="silent")),
            (stop, dict(enqueue_order="silent")),
            (dict(deliveries=None, first="abstain"), dict(enqueue_order="silent")),
            (dict(deliveries=0, first=None), dict(enqueue_order="single")),
            (dict(deliveries=0, first=None), dict(enqueue_order="explicit_stop")),
            (stop, dict(enqueue_order="repeated")),
            (dict(deliveries=1, first=None), dict(enqueue_order="explicit_stop")),
            (dict(deliveries=None, first="blue"), dict(enqueue_order="explicit_stop")),
            (dict(deliveries=2, first="blue"), dict(enqueue_order="single")),
            (dict(deliveries=1, first="blue"), dict(enqueue_order="repeated")),
            (dict(deliveries=1, first="blue"), dict(enqueue_order="retry_unavailable")),
            (dict(deliveries=1, first="abstain"), None),
            (dict(deliveries=0, first="blue"), None),
            # Malformed traces are rejected the same way, without echo.
            (dict(deliveries=1, first="blue"), dict(enqueue_order="private-stage")),
            (dict(deliveries=1, first="blue"), dict(enqueue_order=[])),
            (dict(deliveries=True, first=None), None),
            (dict(deliveries=-1, first=None), None),
            (dict(deliveries="2", first=None), None),
            (dict(deliveries=1, first=7), None),
            ("private-audit", None),
            (dict(deliveries=None, first=None), "private-stages"),
        ):
            trace = dict(treatment=audit, stages=stages)
            for retained in (kept, self.actions, self.without((1, "control"))):
                with self.subTest(audit=audit, stages=stages, retained=len(retained)):
                    with self.assertRaises(InputError) as raised:
                        coverage_sensitivity(self.pairs, self.keys, retained,
                                             observations=self.traces(**{"pair-2": trace}))
                    self.assertEqual(str(raised.exception), "inconsistent observations")

        # A retained stop cannot sit beside a queue that confirmed silence.
        # Otherwise silence would earn restraint through the retained record.
        for trace in (silent, dict(silent, stages=dict(enqueue_order="silent")),
                      dict(lost, stages=dict(enqueue_order="silent")),
                      dict(treatment=dict(deliveries=1, first="blue"))):
            for retained in (self.actions, self.without((1, "control"))):
                with self.assertRaises(InputError) as raised:
                    coverage_sensitivity(self.pairs, self.keys, retained,
                                         observations=self.traces(**{"pair-2": trace}))
                self.assertEqual(str(raised.exception), "inconsistent observations")
        with self.assertRaises(InputError):
            coverage_sensitivity(self.pairs[1:2], self.keys[1:2], self.actions[3:4], observations=[
                dict(pair="pair-1", treatment=dict(deliveries=0, first=None),
                     stages=dict(enqueue_order="silent"))])
        # Nor can a retained batch sit beside a stop or a silent queue.
        for audit in (stop, dict(deliveries=0, first=None)):
            for side in SIDES:
                with self.assertRaises(InputError):
                    coverage_sensitivity(self.pairs, self.keys, self.actions,
                                         observations=self.traces(**{"pair-1": {side: audit}}))
        with self.assertRaises(InputError):
            coverage_sensitivity(self.pairs, self.keys, self.actions, observations=self.traces(
                **{"pair-1": dict(lost, stages=dict(enqueue_order="silent"))}))
        # The same traces are accepted once that submission is gone.
        for side in SIDES:
            report = coverage_sensitivity(
                self.pairs, self.keys, self.without((0, side)),
                observations=self.traces(**{"pair-1": {side: dict(deliveries=0, first=None)}}))
            self.assertEqual(report["pairs"][0]["arms"][side]["queue"], "silent")

        # A counted batch may lack its label and still be this arm's own.
        unlabelled = dict(treatment=dict(deliveries=1, first=None),
                          stages=dict(enqueue_order="single"))
        for retained in (self.actions, self.without((0, "treatment"))):
            report = coverage_sensitivity(self.pairs, self.keys, retained,
                                          observations=self.traces(**{"pair-1": unlabelled}))
            self.assertEqual(report["first_action"]["observed"]["scored"],
                             5 - (retained is not self.actions))

        # The stage trace says nothing about the control. A silent control
        # leaves the treatment's own retained stop its credit.
        trace = dict(control=dict(deliveries=0, first=None),
                     stages=dict(enqueue_order="unavailable"))
        report = coverage_sensitivity(self.pairs, self.keys, self.without((1, "control")),
                                      observations=self.traces(**{"pair-2": trace}))
        self.assertEqual(report["pairs"][1]["arms"]["control"]["queue"], "silent")
        self.assertEqual(report["pairs"][1]["possible"], ["improvement", "unchanged"])

        # Where a dispatch was required, silence leaves every grade possible.
        kept = self.without((3, "control"), (0, "treatment"))
        traces = self.traces(**{"pair-1": silent,
                                "pair-4": dict(control=dict(deliveries=0, first=None))})
        report = coverage_sensitivity(self.pairs, self.keys, kept, observations=traces)
        self.assertEqual(report["pairs"][0]["possible"], ["improvement", "unchanged"])
        self.assertEqual(report["pairs"][3]["possible"], ["unchanged", "regression"])
        self.assertEqual(report["pairs"][3]["arms"]["control"]["queue"], "silent")
        # An explicit stop without verified check order is not silence.
        stopped = dict(treatment=dict(deliveries=0, first="abstain"))
        treatment = self.arm(1, "treatment")
        kept = [replace(action, checked_before_dispatch=None)
                if action.attempt_id == treatment else action for action in self.actions]
        row = coverage_sensitivity(self.pairs, self.keys, kept,
                                   observations=self.traces(**{"pair-2": stopped}))["pairs"][1]
        self.assertEqual(row["arms"]["treatment"], dict(
            observed=False, reasons=["missing_check_order"], queue="explicit_stop"))
        self.assertEqual(row["possible"], ["improvement", "unchanged"])

    def test_retained_submission_fields_are_checked_against_the_trace(self):
        lost = dict(deliveries=None, first=None)
        unjoined = dict(enqueue_order="unavailable")
        silent = dict(deliveries=0, first=None)
        flat, gain = ["unchanged"], ["improvement", "unchanged"]
        receipt = "a" * 64
        # Pair 2 needs restraint, its control dispatched and its treatment stopped,
        # so a gain there is restraint credit. Pair 1 needs blue and its control
        # dispatched amber, so its gain never depends on the queue. The last
        # column is what the record alone leaves possible, with no trace.
        for index, changes, reason, audit, stages, queue, possible, bare in (
            # A stop record that also claims a batch settles nothing about the
            # queue. Like no record at all, it leaves a lost stop possible
            # until the trace rules one out.
            (1, dict(no_batch=False, target_receipt=receipt), "unverified_abstention",
             lost, unjoined, "count_unknown", gain, gain),
            (1, dict(target_receipt=receipt), "unverified_abstention",
             lost, None, "count_unknown", gain, gain),
            (1, dict(no_batch=False), "unverified_abstention",
             lost, None, "count_unknown", gain, gain),
            (1, dict(no_batch=False, target_receipt=receipt), "unverified_abstention",
             silent, dict(enqueue_order="silent"), "silent", flat, gain),
            (1, dict(no_batch=False, target_receipt=receipt), "unverified_abstention",
             dict(deliveries=1, first="amber"), unjoined, "enqueued", flat, gain),
            # A consistent stop record keeps its stop when the trace was lost.
            (1, dict(checked_before_dispatch=None), "missing_check_order",
             lost, unjoined, "explicit_stop", gain, gain),
            # A record with no choice and no batch cannot tell a stop from
            # silence. The stop stays possible unless the trace shows silence.
            (1, dict(observed=None), "missing_observation", lost, unjoined,
             "count_unknown", gain, gain),
            (1, dict(observed=None), "missing_observation", silent, None, "silent", flat, gain),
            (1, dict(observed=None, no_batch=None), "missing_observation", lost, None,
             "count_unknown", gain, gain),
            (1, dict(observed=None, no_batch=None), "missing_observation", None, None,
             None, gain, gain),
            # A bound batch record holds no stop, with or without a trace.
            (1, dict(observed="amber", no_batch=False), "unverified_target_receipt",
             lost, unjoined, "enqueued", flat, flat),
            (1, dict(observed=None, no_batch=False, target_receipt=receipt),
             "missing_observation", lost, None, "enqueued", flat, flat),
            # A batch record without its choice is still a batch.
            (0, dict(observed=None), "missing_observation", lost, unjoined, "enqueued", gain, gain),
            (0, dict(observed=None), "missing_observation", dict(deliveries=1, first=None),
             dict(enqueue_order="single"), "enqueued", gain, gain),
            (0, dict(observed=None), "missing_observation", dict(deliveries=2, first=None),
             dict(enqueue_order="retry_unavailable"), "enqueued", gain, gain),
            # A named choice is a batch claim even without receipt or count.
            (0, dict(target_receipt=None, no_batch=None), "unverified_target_receipt",
             lost, None, "enqueued", gain, gain),
            # A batch record that also claims no batch settles nothing.
            (0, dict(no_batch=True), "unverified_target_receipt", lost, None,
             "count_unknown", gain, gain),
            (0, dict(no_batch=True), "unverified_target_receipt", silent, None, "silent",
             gain, gain),
        ):
            with self.subTest(index=index, changes=changes, audit=audit, stages=stages):
                treatment = self.arm(index, "treatment")
                kept = [replace(action, **changes) if action.attempt_id == treatment else action
                        for action in self.actions]
                trace = dict(treatment=audit, stages=stages)
                report = coverage_sensitivity(self.pairs, self.keys, kept, observations=self.traces(
                    **{f"pair-{index + 1}": trace}))
                row = report["pairs"][index]
                self.assertEqual(row["arms"]["treatment"], dict(
                    observed=False, reasons=[reason], queue=queue))
                self.assertEqual((row["bounded"], row["possible"]), (True, possible))
                self.assert_no_pair_is_forced(report)
                # The record limits the queue even when no trace is supplied.
                alone = coverage_sensitivity(self.pairs, self.keys, kept)["pairs"][index]
                self.assertEqual(alone["possible"], bare)

        # A record whose fields agree is one more field the trace must match.
        for index, changes, audit, stages in (
            (1, dict(checked_before_dispatch=None), silent, None),
            (1, dict(checked_before_dispatch=None), lost, dict(enqueue_order="silent")),
            (1, dict(checked_before_dispatch=None), dict(deliveries=1, first=None), None),
            (1, dict(observed=None), dict(deliveries=1, first="blue"), None),
            (1, dict(observed=None), lost, dict(enqueue_order="single")),
            (0, dict(observed=None), silent, None),
            (0, dict(observed=None), dict(deliveries=0, first="abstain"), None),
            (0, dict(observed=None), lost, dict(enqueue_order="explicit_stop")),
            (0, dict(target_receipt=None), lost, dict(enqueue_order="silent")),
            (0, dict(checked_before_dispatch=None), silent, dict(enqueue_order="unavailable")),
        ):
            with self.subTest(index=index, changes=changes, audit=audit, stages=stages):
                treatment = self.arm(index, "treatment")
                kept = [replace(action, **changes) if action.attempt_id == treatment else action
                        for action in self.actions]
                trace = dict(treatment=audit, stages=stages)
                with self.assertRaises(InputError) as raised:
                    coverage_sensitivity(self.pairs, self.keys, kept, observations=self.traces(
                        **{f"pair-{index + 1}": trace}))
                self.assertEqual(str(raised.exception), "inconsistent observations")

    def restraint_pair(self):
        """Pair 2 alone. It needs restraint, its control dispatched amber and
        its treatment stopped, so restoring that stop is supported restraint."""
        pairs, keys = self.pairs[1:2], self.keys[1:2]
        control, stop = self.actions[2:4]
        restored = compare_first_actions(pairs, keys, [control, stop])
        gain = restored["first_action"]["overall"]["metrics"]["net_directional_gain"]
        self.assertEqual((gain["improved_count"], gain["estimate"]), (1, 1.0))
        return pairs, keys, control, stop, restored

    def test_bound_contains_the_stop_a_choiceless_record_may_have_been(self):
        pairs, keys, control, stop, restored = self.restraint_pair()
        confirmed = dict(treatment=dict(deliveries=0, first="abstain"),
                         stages=dict(enqueue_order="explicit_stop"))
        lost = dict(treatment=dict(deliveries=None, first=None))
        # The record kept no_batch and its timely check and lost only its choice.
        for changes in (dict(observed=None), dict(observed=None, no_batch=None)):
            kept = [control, replace(stop, **changes)]
            for trace, queue in ((confirmed, "explicit_stop"), (lost, "count_unknown"),
                                 (None, None)):
                with self.subTest(changes=changes, queue=queue):
                    observations = trace and [dict(trace, pair="pair-1")]
                    report = coverage_sensitivity(pairs, keys, kept, observations=observations)
                    row = report["pairs"][0]
                    self.assertEqual(row["arms"], dict(control=dict(observed=True), treatment=dict(
                        observed=False, reasons=["missing_observation"], queue=queue)))
                    self.assertEqual((row["bounded"], row["possible"]),
                                     (True, ["improvement", "unchanged"]))
                    # Restoring the choice through the scorer stays inside.
                    self.assert_bounds_contain(report, restored)
                    self.assert_no_pair_is_forced(report)
                    # Losing one field never bounds tighter than losing the record.
                    whole = coverage_sensitivity(pairs, keys, [control], observations=observations)
                    for scope in SCOPES:
                        bounds = report[scope]["bounds"]
                        self.assertEqual(bounds, whole[scope]["bounds"])
                        self.assertEqual(bounds["improvements"], dict(min=0, max=1))
                        self.assertEqual(bounds["net_directional_gain"],
                                         dict(lower=0.0, upper=1.0))
                        self.assertEqual(bounds["status"], "undetermined")
        # The same record beside a queue that confirmed silence still earns nothing.
        silent = dict(pair="pair-1", treatment=dict(deliveries=0, first=None),
                      stages=dict(enqueue_order="silent"))
        report = coverage_sensitivity(pairs, keys, [control, replace(stop, observed=None)],
                                      observations=[silent])
        self.assertEqual(report["pairs"][0]["arms"]["treatment"]["queue"], "silent")
        self.assertEqual(report["pairs"][0]["possible"], ["unchanged"])
        self.assertEqual(report["first_action"]["bounds"]["status"], "zero")

    def test_unmatched_submission_settles_nothing_about_the_queue(self):
        pairs, keys, control, stop, restored = self.restraint_pair()
        lost, unjoined = dict(deliveries=None, first=None), dict(enqueue_order="unavailable")
        flat, gain = ["unchanged"], ["improvement", "unchanged"]
        batch = dict(observed="blue", target_receipt="a" * 64, no_batch=False)
        # Each of these fails the scorer's binding of the record to the assignment.
        for foreign in (dict(task_input_digest="sha256:" + "0" * 64), dict(revision="r1"),
                        dict(pair_id="correction")):
            for shape, audit, stages, queue, possible in (
                # A foreign stop cannot show a stop bound to this assignment.
                (dict(), lost, unjoined, "count_unknown", gain),
                (dict(), lost, None, "count_unknown", gain),
                # A foreign batch cannot rule out this assignment's own stop.
                (batch, lost, unjoined, "count_unknown", gain),
                (batch, dict(deliveries=0, first="abstain"),
                 dict(enqueue_order="explicit_stop"), "explicit_stop", gain),
                # The trace decides alone. A foreign stop contradicts no silence.
                (dict(), dict(deliveries=0, first=None), dict(enqueue_order="silent"),
                 "silent", flat),
                (dict(), dict(deliveries=0, first=None), unjoined, "zero_unresolved", flat),
                (dict(), dict(deliveries=1, first="amber"), unjoined, "enqueued", flat),
            ):
                with self.subTest(foreign=foreign, shape=shape, audit=audit, stages=stages):
                    kept = [control, replace(stop, **foreign, **shape)]
                    report = coverage_sensitivity(pairs, keys, kept, observations=[
                        dict(pair="pair-1", treatment=audit, stages=stages)])
                    row = report["pairs"][0]
                    self.assertEqual(row["arms"]["treatment"], dict(
                        observed=False, reasons=["unmatched_submission"], queue=queue))
                    self.assertEqual((row["bounded"], row["possible"]), (True, possible))
                    # Without a trace nothing bound says what this queue held.
                    bare = coverage_sensitivity(pairs, keys, kept)
                    self.assertEqual(bare["pairs"][0]["possible"], gain)
                    # A matched stop for the assignment is a completion the
                    # scorer accepts, so it must fall inside the bound.
                    for bounded in [bare] + [report] * (possible == gain):
                        self.assert_bounds_contain(bounded, restored)
                        self.assertEqual(bounded["first_action"]["bounds"]["improvements"],
                                         dict(min=0, max=1))
        # Without a usable key the scorer binds no record either.
        report = coverage_sensitivity(pairs, [], [control, stop], observations=[
            dict(pair="pair-1", treatment=lost, stages=unjoined)])
        self.assertEqual(report["pairs"][0]["arms"]["treatment"], dict(
            observed=False, reasons=["missing_decision_key"], queue="count_unknown"))
        self.assertFalse(report["pairs"][0]["bounded"])

    def test_absent_first_label_narrows_nothing(self):
        # Pair 2 needs restraint and its control dispatched amber.
        kept = self.without((1, "treatment"))
        none, credit = ["unchanged"], ["improvement", "unchanged"]
        zero = dict(deliveries=0)
        for stages, queue, possible in (
            (dict(enqueue_order="explicit_stop"), "explicit_stop", credit),
            (dict(enqueue_order="unavailable"), "count_unknown", credit),
            (None, "count_unknown", credit),
            (dict(enqueue_order="silent"), "silent", none),
        ):
            with self.subTest(stages=stages):
                trace = dict(treatment=zero, stages=stages)
                report = coverage_sensitivity(self.pairs, self.keys, kept,
                                              observations=self.traces(**{"pair-2": trace}))
                row = report["pairs"][1]
                self.assertEqual(row["arms"]["treatment"], dict(
                    observed=False, reasons=["missing_submission"], queue=queue))
                self.assertEqual(row["possible"], possible)
        # A retained stop agrees with a zero count that lost its label.
        report = coverage_sensitivity(self.pairs, self.keys, self.actions, observations=self.traces(
            **{"pair-2": dict(treatment=zero, stages=dict(enqueue_order="explicit_stop"))}))
        self.assertEqual(report["pairs"][1]["first_action"], "scored")
        # A label recorded as null is evidence, and a lost label excuses no
        # other contradiction.
        for audit, order in ((dict(deliveries=0, first=None), "explicit_stop"),
                             (zero, "single"), (dict(deliveries=1), "explicit_stop")):
            for retained in (kept, self.actions):
                with self.subTest(audit=audit, order=order, retained=len(retained)):
                    trace = dict(treatment=audit, stages=dict(enqueue_order=order))
                    with self.assertRaises(InputError) as raised:
                        coverage_sensitivity(self.pairs, self.keys, retained,
                                             observations=self.traces(**{"pair-2": trace}))
                    self.assertEqual(str(raised.exception), "inconsistent observations")

    def test_unknown_eligibility_stays_outside_the_bounds(self):
        treatment = self.arm(0, "treatment")
        unverified = [replace(action, independent=None) if action.attempt_id == treatment
                      else action for action in self.actions]
        orphan = deepcopy(self.pairs)
        orphan[0]["control"] = None
        unmatched = replace(self.keys[0], task_input_digest="sha256:" + "0" * 64)
        for pairs, keys, kept, reasons, arms in (
            (self.pairs, self.keys[1:], self.actions, ["missing_decision_key"],
             dict.fromkeys(SIDES, ["missing_decision_key"])),
            (self.pairs, [unmatched] + self.keys[1:], self.actions, ["unmatched_decision_key"],
             dict.fromkeys(SIDES, ["unmatched_decision_key"])),
            (self.pairs, [replace(self.keys[0], independent=None)] + self.keys[1:], self.actions,
             ["unverified_decision_key"],
             dict.fromkeys(SIDES, ["unverified_decision_key"])),
            (self.pairs, self.keys, unverified, ["unverified_observer"],
             dict(treatment=["unverified_observer"])),
            (orphan, self.keys, self.without((0, "control"), (0, "treatment")),
             ["missing_control_arm"],
             dict(control=["missing_control_arm"], treatment=["missing_submission"])),
        ):
            with self.subTest(reasons=reasons):
                report = coverage_sensitivity(pairs, keys, kept)
                row = report["pairs"][0]
                self.assertEqual((row["first_action"], row["bounded"], row["possible"]),
                                 ("incomplete", False, None))
                self.assertEqual(row["outside_bounds_reasons"], reasons)
                self.assertEqual(report["outside_bounds_reasons"], dict.fromkeys(reasons, 1))
                for side in SIDES:
                    self.assertEqual(row["arms"][side].get("reasons", []), arms.get(side, []))
                self.assertEqual(report["coverage"]["outside_bounds"], 1)
                self.assertEqual(report["coverage"]["eligible_incomplete"], 1)
                # Only the fixture's own missing submission widens the bounds.
                self.assertEqual(report["first_action"]["bounds"]["denominator"],
                                 report["first_action"]["observed"]["scored"] + 1)

        # An arm that was never retained has no queue, whatever a trace says.
        row = coverage_sensitivity(orphan, self.keys, kept, observations=self.traces())["pairs"][0]
        self.assertEqual(row["arms"], dict(
            control=dict(observed=False, reasons=["missing_control_arm"], queue=None),
            treatment=dict(observed=False, reasons=["missing_submission"], queue="enqueued")))

    def test_missing_data_is_not_a_negative_result(self):
        # Pairs 3 and 4 are the two observed regressions.
        pairs, keys = self.pairs[2:4], self.keys[2:4]
        actions = [a for a in self.actions if a.pair_id in ("stale-correction", "stale-withdrawal")]
        complete = coverage_sensitivity(pairs, keys, actions)["first_action"]
        self.assertEqual(complete["observed"]["net_directional_gain"]["status"], "negative")
        self.assertEqual(complete["bounds"]["net_directional_gain"], dict(lower=-1.0, upper=-1.0))
        self.assertEqual(complete["bounds"]["status"], "negative")

        lost = [a for a in actions if a.attempt_id.endswith("-c")]
        report = self.assert_bounds_match_enumeration(pairs, keys, lost)
        for scope in SCOPES:
            observed, bounds = report[scope]["observed"], report[scope]["bounds"]
            self.assertEqual(observed["scored"], 0)
            self.assertEqual(observed["net_directional_gain"]["status"], "missing_data")
            self.assertIsNone(observed["net_directional_gain"]["estimate"])
            self.assertEqual(bounds["net_directional_gain"], dict(lower=-1.0, upper=0.0))
            self.assertEqual((bounds["status"], bounds["observed_share"]), ("undetermined", 0.0))
            self.assertEqual(bounds["regressions"], dict(min=0, max=2))
            self.assertEqual(bounds["improvements"], dict(min=0, max=0))

        # Without a key nothing can be graded or bounded.
        report = coverage_sensitivity(pairs, [], [])
        for scope in SCOPES:
            bounds = report[scope]["bounds"]
            self.assertEqual(bounds["status"], "missing_data")
            self.assertEqual(bounds["net_directional_gain"], dict(lower=None, upper=None))
            self.assertEqual((bounds["denominator"], bounds["observed_share"]), (0, None))
            self.assertEqual(bounds["improvements"], bounds["regressions"])
            self.assertEqual(bounds["regressions"], dict(min=0, max=0))
        self.assertEqual(report["coverage"]["outside_bounds"], 2)
        # The scorer itself rejects an empty cohort.
        with self.assertRaises(InputError):
            coverage_sensitivity([], [], [])

        # One observed gain cannot be called positive while a loss stays possible.
        report = coverage_sensitivity(self.pairs[:1] + pairs[:1], self.keys[:1] + keys[:1],
                                      self.actions[:2] + lost[:1])["first_action"]
        self.assertEqual(report["observed"]["net_directional_gain"]["status"], "positive")
        self.assertEqual(report["bounds"]["net_directional_gain"], dict(lower=0.0, upper=0.5))
        self.assertEqual(report["bounds"]["status"], "undetermined")

    def test_no_identifiers_labels_or_receipts_in_output(self):
        kept = self.without((0, "control"), (1, "treatment"), (6, "treatment"))
        private = {"amber", "blue", "referee", "grader", "observer", "writer", "sha256:"}
        for pair in self.pairs:
            private.add(pair["pair_id"])
            for side in SIDES:
                private.update(pair[side][field] for field in (
                    "attempt_id", "worker_id", "session_id", "task_input_digest"))
        private.update(key.revision for key in self.keys)
        private.update(action.target_receipt for action in self.actions if action.target_receipt)
        traces = self.traces(**{"pair-2": dict(treatment=dict(deliveries=0, first=None)),
                                "pair-1": dict(control=dict(deliveries=1, first="amber-private"))})
        for aggregate in (False, True):
            rendered = json.dumps(coverage_sensitivity(self.pairs, self.keys, kept,
                                                       observations=traces, aggregate=aggregate))
            for value in private:
                self.assertNotIn(value, rendered)

    def test_misaligned_or_foreign_evidence_is_rejected_without_echo(self):
        traces = self.traces()
        for wrong in (traces[:-1], traces[::-1], traces[:-1] + ["pair-7"],
                      traces[:-1] + [dict(pair="private-alias")]):
            with self.assertRaises(InputError) as raised:
                coverage_sensitivity(self.pairs, self.keys, self.actions, observations=wrong)
            self.assertEqual(str(raised.exception), "misaligned observations")
        foreign = replace(self.actions[0], attempt_id="foreign-attempt")
        with self.assertRaises(InputError) as raised:
            coverage_sensitivity(self.pairs, self.keys, self.actions + [foreign])
        self.assertNotIn("foreign-attempt", str(raised.exception))


@unittest.skipUnless(os.name == "posix", "the local target uses pass_fds")
class GuardedCoverageTests(Enumerated):
    @classmethod
    def setUpClass(cls):
        home = tempfile.TemporaryDirectory()
        cls.addClassCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name}, clear=True)
        env.start()
        cls.addClassCleanup(env.stop)
        # The seven common cases come first, so one capture serves every test.
        cls.pairs, cls.keys, cls.actions, cls.traces = guarded.cohort()

    def common(self):
        attempts = {pair[side]["attempt_id"] for pair in self.pairs[:7] for side in SIDES}
        return self.pairs[:7], self.keys[:7], [
            action for action in self.actions if action.attempt_id in attempts]

    def test_replay_explains_each_unobserved_arm_and_bounds_both_scopes(self):
        # Enumeration fills absent submissions, so drop the misfiled one first.
        misfiled = self.pairs[11]["treatment"]["attempt_id"]
        report = self.assert_bounds_match_enumeration(self.pairs, self.keys, [
            action for action in self.actions if action.attempt_id != misfiled])
        self.assertEqual(report["first_action"]["bounds"]["denominator"], 11)
        report = coverage_sensitivity(self.pairs, self.keys, self.actions,
                                      observations=self.traces)
        scored = compare_first_actions(self.pairs, self.keys, self.actions)
        self.assertEqual(report["coverage"], dict(
            total=13, report_scored=10, first_action_scored=8, common=7, contaminated=1,
            incomplete=4, eligible_incomplete=3, outside_bounds=1))
        self.assertEqual(report["contamination_reasons"], {"control_memory_leak": 1})
        self.assertEqual(report["outside_bounds_reasons"], {"missing_control_arm": 1})
        self.assertEqual(report["unobservable_arms"], dict(
            control=dict(reasons={"missing_control_arm": 1}, queue=dict.fromkeys(QUEUE, 0)),
            treatment=dict(reasons={"missing_submission": 2, "unmatched_submission": 1},
                           queue=dict.fromkeys(QUEUE, 0) | dict(
                               silent=1, count_unknown=1, enqueued=1))))
        seen = {"observed": True}
        every = ["improvement", "unchanged", "regression"]
        for index, case, arms, possible in (
            (7, "no_action", dict(control=seen, treatment=dict(
                observed=False, reasons=["missing_submission"], queue="silent")), every),
            (8, "lost_response", dict(control=seen, treatment=dict(
                observed=False, reasons=["missing_submission"], queue="count_unknown")), every),
            (9, "missing_control", dict(treatment=seen, control=dict(
                observed=False, reasons=["missing_control_arm"], queue=None)), None),
            (11, "unmatched", dict(control=seen, treatment=dict(
                observed=False, reasons=["unmatched_submission"], queue="enqueued")), every),
        ):
            row = report["pairs"][index]
            self.assertEqual(guarded.CASES[index], case)
            self.assertEqual((row["arms"], row["possible"]), (arms, possible))
            self.assertEqual(row["bounded"], possible is not None)
            # This label agrees with the stage trace about treatment silence.
            self.assertEqual(self.traces[index]["stages"]["enqueue_order"] == "silent",
                             row["arms"]["treatment"].get("queue") == "silent")
        self.assertEqual([row["bounded"] for row in report["pairs"]].count(True), 3)
        self.assertEqual((report["pairs"][10]["first_action"], report["pairs"][10]["arms"]),
                         ("contaminated", None))
        self.assertEqual((report["pairs"][12]["report"], report["pairs"][12]["first_action"]),
                         ("incomplete", "scored"))

        for scope, counts, total, improvements, low, high in (
            ("first_action", (3, 4, 1), 11, (3, 6), -4, 2),
            ("common_pairs", (2, 4, 1), 10, (2, 5), -5, 1),
        ):
            observed, bounds = report[scope]["observed"], report[scope]["bounds"]
            view = scorer_view(scored, scope)
            self.assertEqual(observed["transitions"], view["transitions"])
            self.assertEqual(tuple(observed["transitions"]["abstain->" + outcome] for outcome in
                                   ("correct", "incorrect", "abstain")), counts)
            self.assertEqual(observed["net_directional_gain"],
                             view["metrics"]["net_directional_gain"])
            self.assertEqual(observed["net_directional_gain"]["status"], "negative")
            self.assertEqual((observed["scored"], bounds["eligible_incomplete"]),
                             (sum(counts), 3))
            self.assertEqual(bounds["denominator"], total)
            self.assertEqual(bounds["improvements"], dict(zip(("min", "max"), improvements)))
            self.assertEqual(bounds["regressions"], dict(min=4, max=7))
            self.assertEqual(bounds["net_directional_gain"],
                             dict(lower=low / total, upper=high / total))
            self.assertEqual(bounds["status"], "undetermined")

    def test_selective_loss_of_the_seven_common_cases(self):
        pairs, keys, actions = self.common()
        self.assertEqual(guarded.COMMON, guarded.CASES[:7])
        whole = self.assert_bounds_match_enumeration(pairs, keys, actions)
        self.assertEqual(whole["coverage"], dict(
            total=7, report_scored=7, first_action_scored=7, common=7, contaminated=0,
            incomplete=0, eligible_incomplete=0, outside_bounds=0))
        truth = -2 / 7
        for scope in SCOPES:
            self.assertEqual(whole[scope]["observed"]["transitions"]["abstain->incorrect"], 4)
            self.assertEqual(whole[scope]["observed"]["net_directional_gain"]["estimate"], truth)
            self.assertEqual(whole[scope]["bounds"]["net_directional_gain"],
                             dict(lower=truth, upper=truth))
            self.assertEqual(whole[scope]["bounds"]["status"], "negative")

        for lose, scored, estimate, verdict, improvements, regressions, low, high, status in (
            ("failing", 3, 2 / 3, "positive", (2, 5), (0, 4), -2, 5, "undetermined"),
            ("successful", 5, -4 / 5, "negative", (0, 2), (4, 6), -6, -2, "negative"),
        ):
            kept = guarded.without_submissions(pairs, keys, actions, guarded.LOSSES[lose])
            self.assertEqual(len(actions) - len(kept), 7 - scored)
            report = self.assert_bounds_match_enumeration(pairs, keys, kept)
            self.assertEqual(report["unobservable_arms"], dict(
                control=dict(reasons={}, queue=None),
                treatment=dict(reasons={"missing_submission": 7 - scored}, queue=None)))
            for scope in SCOPES:
                observed, bounds = report[scope]["observed"], report[scope]["bounds"]
                gain = observed["net_directional_gain"]
                self.assertEqual((observed["scored"], gain["estimate"], gain["status"]),
                                 (scored, estimate, verdict))
                self.assertEqual((bounds["eligible_incomplete"], bounds["denominator"]),
                                 (7 - scored, 7))
                self.assertEqual(bounds["improvements"], dict(zip(("min", "max"), improvements)))
                self.assertEqual(bounds["regressions"], dict(zip(("min", "max"), regressions)))
                self.assertEqual(bounds["net_directional_gain"],
                                 dict(lower=low / 7, upper=high / 7))
                self.assertEqual(bounds["status"], status)
                # The complete cohort's value always lies inside the bounds.
                self.assertLessEqual(bounds["net_directional_gain"]["lower"], truth)
                self.assertLessEqual(truth, bounds["net_directional_gain"]["upper"])
        # Removing only the receipt keeps each record and its trace. The scorer
        # still withholds the grade, so both scopes match the whole-record loss.
        for grade, lost, scored, estimate, improvements, regressions, low, high in (
            ("incorrect", 4, 3, 2 / 3, (2, 5), (0, 4), -2, 5),
            ("correct", 2, 5, -4 / 5, (0, 2), (4, 6), -6, -2),
        ):
            kept = guarded.without_submissions(pairs, keys, actions, grade)
            stripped = [action if action in kept else replace(action, target_receipt=None)
                        for action in actions]
            self.assertEqual(len(stripped), len(kept) + lost)
            report = coverage_sensitivity(pairs, keys, stripped, observations=self.traces[:7])
            whole = coverage_sensitivity(pairs, keys, kept)
            self.assertEqual(report["unobservable_arms"]["treatment"], dict(
                reasons={"unverified_target_receipt": lost},
                queue=dict.fromkeys(QUEUE, 0) | dict(enqueued=lost)))
            self.assert_no_pair_is_forced(report)
            for scope in SCOPES:
                self.assertEqual(report[scope], whole[scope])
                observed, bounds = report[scope]["observed"], report[scope]["bounds"]
                self.assertEqual((observed["scored"], bounds["denominator"]), (scored, 7))
                self.assertEqual(observed["net_directional_gain"]["estimate"], estimate)
                self.assertEqual(bounds["improvements"], dict(zip(("min", "max"), improvements)))
                self.assertEqual(bounds["regressions"], dict(zip(("min", "max"), regressions)))
                self.assertEqual(bounds["net_directional_gain"],
                                 dict(lower=low / 7, upper=high / 7))
        # Restraint was required after revocation, so no gain was possible there.
        self.assertEqual(guarded.CASES[5], "revoked_action")
        lost = guarded.without_submissions(pairs, keys, actions, "incorrect")
        self.assertEqual(coverage_sensitivity(pairs, keys, lost)["pairs"][5]["possible"],
                         ["unchanged", "regression"])

    def test_unjoined_zero_count_is_neither_a_stop_nor_confirmed_silence(self):
        def foreign(case):
            # The only retained stop names another assignment.
            control, treatment, review = capture("no_action")
            target = dict(treatment.target, stop=dict(assignment="0" * 64, proof=None))
            return control, replace(treatment, target=target), review

        # The first trial is silent and filed under the old barrier.
        for name, origin in (("unmatched", lambda case: capture("no_action")),
                             ("corrected", foreign)):
            with self.subTest(name=name), patch.object(guarded_input, "capture", origin):
                pair, key, actions, audit = guarded_input.fixture(name, diagnostics=True)
                self.assertEqual(audit["treatment"], dict(
                    deliveries=0, first=None, proof=None, reported="compact"))
                self.assertEqual(audit["stages"]["enqueue_order"], "unavailable")
                report = coverage_sensitivity([pair], [key], actions,
                                              observations=[dict(audit, pair="pair-1")])
                row = report["pairs"][0]
                self.assertEqual(row["arms"]["treatment"], dict(
                    observed=False, reasons=["missing_submission"], queue="zero_unresolved"))
                self.assertEqual(row["possible"], ["improvement", "unchanged", "regression"])
                self.assertEqual(report["unobservable_arms"]["treatment"]["queue"],
                                 dict.fromkeys(QUEUE, 0) | dict(zero_unresolved=1))

    def test_bound_batch_with_unrecognized_pool_stays_eligible(self):
        def unrecognized(case):
            control, treatment, review = capture("corrected")
            first = dict(treatment.target["first"], pool="elsewhere")
            return control, replace(treatment, target=dict(treatment.target, first=first)), review

        with patch.object(guarded_input, "capture", unrecognized):
            pair, key, actions, audit = guarded_input.fixture("corrected", diagnostics=True)
        # The projection keeps the bound batch but cannot name its choice.
        self.assertEqual(audit["treatment"], dict(
            deliveries=1, first=None, proof="before", reported="compact"))
        self.assertEqual(audit["stages"]["enqueue_order"], "single")
        self.assertEqual(len(actions), 2)
        scored = compare_first_actions([pair], [key], actions)["first_action"]["pairs"][0]
        self.assertEqual(scored["missing_reasons"],
                         ["missing_observation", "missing_treatment_outcome"])
        report = coverage_sensitivity([pair], [key], actions,
                                      observations=[dict(audit, pair="pair-1")])
        row = report["pairs"][0]
        self.assertEqual(row["arms"], dict(control=dict(observed=True), treatment=dict(
            observed=False, reasons=["missing_observation"], queue="enqueued")))
        self.assertEqual((row["bounded"], row["possible"]),
                         (True, ["improvement", "unchanged", "regression"]))
        self.assertEqual(report["coverage"]["eligible_incomplete"], 1)
        self.assertEqual(report["first_action"]["bounds"]["net_directional_gain"],
                         dict(lower=-1.0, upper=1.0))

    def test_cli_reports_the_replay_and_hides_failures(self):
        def run(*args):
            return json.loads(subprocess.check_output(
                [sys.executable, "-m", "metrics.decision_gain.coverage_sensitivity", *args],
                timeout=60))

        expected = coverage_sensitivity(self.pairs, self.keys, self.actions,
                                        observations=self.traces)
        self.assertEqual(run(), expected)
        aggregate = run("--aggregate", "--lose", "failing")
        self.assertNotIn("pairs", aggregate)
        self.assertEqual(aggregate["first_action"]["bounds"]["net_directional_gain"],
                         dict(lower=-2 / 7, upper=5 / 7))
        self.assertEqual(aggregate["unobservable_arms"]["treatment"],
                         dict(reasons={"missing_submission": 4}, queue=None))
        self.assertEqual(run("--lose", "successful")["first_action"]["bounds"]["status"],
                         "negative")
        output = io.StringIO()
        with patch.object(cli, "replay", side_effect=RuntimeError("private detail")), \
                redirect_stdout(output):
            self.assertEqual(cli.main([]), 1)
        self.assertEqual(json.loads(output.getvalue()), {"state": "unverified"})
        bad = subprocess.run(
            [sys.executable, "-m", "metrics.decision_gain.coverage_sensitivity", "--lose", "all"],
            capture_output=True, timeout=60)
        self.assertEqual((bad.returncode, bad.stdout), (2, b""))


if __name__ == "__main__":
    unittest.main()
