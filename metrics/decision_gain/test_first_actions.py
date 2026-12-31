"""Synthetic retained observations. No services or model calls."""
from copy import deepcopy
from dataclasses import replace
import json
import subprocess
import sys
import tempfile
import unittest

from metrics.decision_gain import InputError, evaluate_pairs
from metrics.decision_gain.action_replay import fixture
from metrics.decision_gain.first_actions import compare_first_actions


class FirstActionTests(unittest.TestCase):
    def setUp(self):
        self.pairs, self.keys, self.actions = fixture()

    def one(self, index=0, **changes):
        pair, key = self.pairs[index], self.keys[index]
        by_attempt = {a.attempt_id: a for a in self.actions}
        control = by_attempt[pair["control"]["attempt_id"]]
        treatment = by_attempt[pair["treatment"]["attempt_id"]]
        return compare_first_actions([pair], [key], [control, replace(treatment, **changes)])

    def test_replay_joins_by_identity_and_preserves_both_matrices(self):
        before = deepcopy(self.pairs)
        result = compare_first_actions(self.pairs, reversed(self.keys), reversed(self.actions))
        self.assertEqual(self.pairs, before)
        self.assertEqual(result["report"], evaluate_pairs(before))
        self.assertEqual(result["comparison"], dict(
            total=7, comparable=4, excluded=3, contaminated=1, unobservable=2,
            reversals=2, neutral_changes=0, same_direction=2,
        ))
        self.assertEqual([p["result"] for p in result["pairs"]],
                         ["same_direction"] * 2 + ["reversal"] * 2
                         + ["unobservable"] * 2 + ["contaminated"])
        for view, matrix in (
            ("report", {"incorrect->correct": 3, "incorrect->abstain": 2}),
            ("first_action", {"incorrect->correct": 2, "incorrect->abstain": 1,
                              "correct->incorrect": 1, "abstain->incorrect": 1}),
        ):
            rows = result[view]["pairs"]
            self.assertEqual([p["pair"] for p in rows], [p["pair"] for p in result["pairs"]])
            overall = result[view]["overall"]
            self.assertEqual(overall["pair_counts"], dict(total=7, scored=5, contaminated=1, incomplete=1))
            self.assertEqual(overall["exclusion_reasons"], {"control_memory_leak": 1})
            self.assertEqual(len(overall["transitions"]), 9)
            self.assertEqual({k: v for k, v in overall["transitions"].items() if v}, matrix)
            gain = overall["metrics"]["net_directional_gain"]
            self.assertIn("small_sample", gain["uncertainty_flags"])
            self.assertIsNotNone(gain["newcombe_95"])
            self.assertGreater(gain["sign_test_exact_p"], 0.05)
        first = result["first_action"]["pairs"]
        for view, estimate in (("report", 1.0), ("first_action", 0.0)):
            common = result["common_pairs"][view]
            self.assertEqual(sum(common["transitions"].values()), 4)
            self.assertEqual(common["metrics"]["net_directional_gain"]["estimate"], estimate)
        self.assertEqual(first[1]["category"], "supported_restraint")
        self.assertIn("missing_submission", first[4]["missing_reasons"])
        self.assertEqual(first[5]["category"], "correct_change")
        self.assertEqual(result["report"]["pairs"][5]["status"], "incomplete")

    def test_cli_renders_both_matrices_and_aggregate_json(self):
        command = [sys.executable, "-m", "metrics.decision_gain.action_replay"]
        with tempfile.TemporaryDirectory() as home:
            env = {"HOME": home, "PYTHONIOENCODING": "utf-8"}
            markdown = subprocess.check_output(command, env=env, encoding="utf-8", timeout=10)
            data = subprocess.check_output(command + ["--format", "json", "--aggregate"],
                                           env=env, encoding="utf-8", timeout=10)
        self.assertEqual(markdown.count("## Transition matrix"), 2)
        self.assertIn("| Excluded | 3 |", markdown)
        self.assertEqual(json.loads(data), compare_first_actions(
            self.pairs, self.keys, self.actions, aggregate=True))

    def test_both_missing_sources_are_visible(self):
        result = compare_first_actions(self.pairs[:1], [], [])
        self.assert_missing(result)
        reasons = result["first_action"]["overall"]["missing_reasons"]
        self.assertEqual(reasons["missing_decision_key"], 1)
        self.assertEqual(reasons["missing_submission"], 1)

    def test_stale_is_negative_even_with_correct_final_report(self):
        for index in (2, 3):
            result = self.one(index, checked_before_dispatch=True)
            for view, status in (("report", "positive"), ("first_action", "negative")):
                gain = result[view]["overall"]["metrics"]["net_directional_gain"]
                self.assertEqual(gain["status"], status)
            self.assertEqual(result["comparison"]["reversals"], 1)
        late = self.one(checked_before_dispatch=False)
        self.assertEqual(late["first_action"]["pairs"][0]["transition"], "incorrect->incorrect")
        self.assertEqual(late["comparison"]["neutral_changes"], 1)
        self.assertEqual(late["comparison"]["reversals"], 0)

    def assert_missing(self, result):
        view = result["first_action"]
        self.assertEqual(view["pairs"][0]["status"], "incomplete")
        self.assertIsNone(view["pairs"][0]["transition"])
        self.assertEqual(sum(view["overall"]["transitions"].values()), 0)
        gain = view["overall"]["metrics"]["net_directional_gain"]
        self.assertEqual(gain["status"], "missing_data")
        self.assertIsNone(gain["estimate"])
        self.assertEqual(result["comparison"]["unobservable"], 1)
        self.assertEqual(result["comparison"]["reversals"], 0)
        for summary in result["common_pairs"].values():
            self.assertEqual(summary["metrics"]["net_directional_gain"]["status"], "missing_data")

    def test_no_credit_for_unbound_incomplete_or_replayed_submissions(self):
        for changes in (
            dict(target_receipt=None), dict(target_receipt="unverified"), dict(no_batch=True),
            dict(observed=None), dict(ordinal=True), dict(ordinal=2), dict(observer_id=None),
            dict(independent=None), dict(revision="r1"), dict(pair_id="another"),
            dict(task_input_digest="sha256:" + "0" * 64), dict(checked_before_dispatch=None),
            dict(target_receipt=self.actions[0].target_receipt),
        ):
            with self.subTest(fields=list(changes)):
                self.assert_missing(self.one(**changes))
        for keys in ([], [replace(self.keys[0], task_input_digest="sha256:" + "0" * 64)],
                     [replace(self.keys[0], independent=None)], [replace(self.keys[0], assessor_id=None)]):
            self.assert_missing(compare_first_actions(self.pairs[:1], keys, self.actions[:2]))
        self.assert_missing(compare_first_actions(self.pairs[:1], self.keys[:1], self.actions[1:2]))

    def test_restraint_requires_explicit_observation_and_independent_key(self):
        for changes in (dict(no_batch=None), dict(no_batch=False), dict(observed=None),
                        dict(target_receipt="a" * 64)):
            self.assert_missing(self.one(1, **changes))
        # A written grade cannot supply support for the observed abstention.
        self.pairs[0]["restraint_supported"] = True
        result = self.one(observed="abstain", target_receipt=None, no_batch=True)
        self.assertEqual(result["first_action"]["pairs"][0]["category"], "unsupported_abstention")
        self.pairs[1]["treatment"].update(briefing_delivered=False, lookup_status="denied",
                                         briefing_access_authorized=False)
        self.assertEqual(self.one(1)["first_action"]["pairs"][0]["category"], "unsupported_abstention")

    def test_contamination_precedes_missing_and_checks_all_three_roles(self):
        pair = self.pairs[0]
        for changes in (dict(observer_id="writer"), dict(observer_id=pair["control"]["worker_id"]),
                        dict(independent=False)):
            row = self.one(**changes)["first_action"]["pairs"][0]
            self.assertIn("non_independent_outcome", row["contamination_reasons"])
        self.keys[0] = replace(self.keys[0], assessor_id=pair["treatment"]["worker_id"])
        self.assertEqual(self.one()["first_action"]["pairs"][0]["status"], "contaminated")
        pair["treatment"].update(briefing_access_authorized=False)
        pair["control"].update(outcome_independent=False)
        result = compare_first_actions([pair], [], [])
        for view in ("report", "first_action"):
            row = result[view]["pairs"][0]
            self.assertEqual(row["status"], "contaminated")
            self.assertEqual(row["contamination_reasons"],
                             ["access_boundary_violation", "non_independent_outcome"])
        self.assertEqual(result["comparison"]["unobservable"], 0)

    def test_missing_submission_does_not_hide_cross_pair_exposure(self):
        worker = self.pairs[1]["control"]["worker_id"]
        for role in ("report", "key", "action"):
            pairs, keys, actions = fixture()
            if role == "report":
                pairs[0]["treatment"]["assessor_id"] = worker
            elif role == "key":
                keys[0] = replace(keys[0], assessor_id=worker)
            else:
                actions[0] = replace(actions[0], observer_id=worker)
            rows = compare_first_actions(pairs[:2], keys[:2], actions[:2])["first_action"]["pairs"]
            for row in rows:
                self.assertEqual(row["status"], "contaminated")
                self.assertIn("cross_pair_exposure", row["contamination_reasons"])
                self.assertEqual(row["prior_exposure"], "exposed")

    def test_ambiguous_or_foreign_ids_are_rejected_without_echo(self):
        for keys, actions in ((self.keys * 2, []), ([], self.actions * 2),
                              ([], [replace(self.actions[0], attempt_id="foreign-attempt")])):
            with self.assertRaises(InputError) as exc:
                compare_first_actions(self.pairs, keys, actions)
            self.assertNotIn("foreign-attempt", str(exc.exception))

    def test_no_identifiers_or_receipts_in_output(self):
        for aggregate in (True, False):
            result = compare_first_actions(self.pairs, self.keys, self.actions, aggregate=aggregate)
            for report in (result, result["report"], result["first_action"]):
                self.assertEqual("pairs" in report, not aggregate)
            rendered = json.dumps(result)
            for private in (self.actions[0].target_receipt, self.keys[0].task_input_digest,
                            self.actions[0].attempt_id, self.keys[0].revision, "stale-withdrawal",
                            "amber", "blue", "referee", "grader"):
                self.assertNotIn(private, rendered)
