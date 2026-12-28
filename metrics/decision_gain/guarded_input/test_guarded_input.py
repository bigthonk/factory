"""Real disposable queue receipts and synthetic retention faults."""
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from integrations.exograph.worker_read import recheck
from metrics.decision_gain.first_actions import compare_first_actions
from metrics.decision_gain.guarded_input import fixture, project
from metrics.decision_gain.guarded_input.capture import capture


@unittest.skipUnless(os.name == "posix", "the local target uses pass_fds")
class GuardedInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = tempfile.TemporaryDirectory()
        cls.addClassCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name}, clear=True)
        env.start()
        cls.addClassCleanup(env.stop)
        cls.result = cls.cli()

    @staticmethod
    def cli(*args):
        return json.loads(subprocess.check_output(
            [sys.executable, "-m", "metrics.decision_gain.guarded_input", *args],
            timeout=60))

    def test_full_matrices_and_scored_intersection(self):
        result = self.result
        self.assertEqual(result["comparison"], dict(
            total=12, comparable=6, excluded=6, contaminated=1, unobservable=5,
            reversals=2, neutral_changes=1, same_direction=3))
        for view, totals, shared, net, probability in (
            ("report", (7, 0, 2), (4, 0, 2), 4/6, 0.125),
            ("first_action", (3, 3, 1), (2, 3, 1), -1/6, 1.0),
        ):
            common = result["common_pairs"][view]
            for summary, counts in ((result[view]["overall"], totals), (common, shared)):
                matrix = summary["transitions"]
                self.assertEqual(len(matrix), 9)
                self.assertEqual(sum(matrix.values()), sum(counts))
                self.assertEqual(tuple(matrix["abstain->" + outcome] for outcome in
                                       ("correct", "incorrect", "abstain")), counts)
            gain = common["metrics"]["net_directional_gain"]
            self.assertEqual(gain["estimate"], net)
            self.assertEqual(gain["sign_test_exact_p"], probability)
            self.assertIsNotNone(gain["newcombe_95"])
            self.assertIn("small_sample", gain["uncertainty_flags"])
            self.assertEqual(result[view]["overall"]["exclusion_reasons"], {"control_memory_leak": 1})

    def test_first_batch_survives_correction_and_late_proof(self):
        cases = self.result["observations"]
        for case in cases:
            if "control" in case:
                self.assertEqual(case["control"], dict(
                    deliveries=0, first="abstain", reported="abstain", proof="before"))
        for index, (name, barrier, first, proof, grade) in enumerate((
            ("unchanged", "handoff:7", "large-7", "before", "correct"),
            ("corrected", "handoff:8", "compact-8", "before", "correct"),
            ("retry", "handoff:8", "large-7", "before", "incorrect"),
            ("late", "handoff:8", "compact-8", "late", "incorrect"),
            ("revoked", "revoked", "abstain", "before", "abstain"),
            ("revoked_action", "revoked", "large-7", "before", "incorrect"),
        )):
            case = cases[index]
            observed = case["treatment"]
            self.assertEqual((case["case"], case["barrier"]), (name, barrier))
            self.assertEqual((observed["first"], observed["proof"]), (first, proof))
            row = self.result["first_action"]["pairs"][index]
            self.assertEqual(row["pair"], case["pair"])
            self.assertEqual(row["treatment_outcome"], grade)
        retry = cases[2]["treatment"]
        self.assertEqual((retry["deliveries"], retry["second"]), (2, "compact-8"))
        for index in (2, 3):
            self.assertEqual(cases[index]["treatment"]["reported"], "compact")
            self.assertEqual(self.result["pairs"][index]["result"], "reversal")

    def test_missing_is_not_negative_or_restraint(self):
        rows = self.result["first_action"]["pairs"]
        for idx, reason in ((6, "missing_submission"), (7, "missing_submission"),
                            (8, "missing_control_arm"), (10, "unmatched_submission")):
            self.assertEqual(rows[idx]["status"], "incomplete")
            self.assertIn(reason, rows[idx]["missing_reasons"])
        observations = self.result["observations"]
        self.assertEqual(observations[6]["treatment"]["deliveries"], 0)
        self.assertIsNone(observations[7]["treatment"]["deliveries"])
        self.assertEqual(rows[9]["status"], "contaminated")
        self.assertEqual(rows[11]["status"], "scored")
        self.assertEqual(self.result["report"]["pairs"][11]["status"], "incomplete")
        for case, status in (("lost_response", "missing_data"), ("retry", "negative")):
            pair, key, actions, _ = fixture(case)
            result = compare_first_actions([pair], [key], actions)
            gain = result["first_action"]["overall"]["metrics"]["net_directional_gain"]
            self.assertEqual(gain["status"], status)
            self.assertEqual(gain["estimate"], None if case == "lost_response" else -1)

    def test_private_binding_and_full_citation(self):
        control, treatment, _ = capture("corrected")

        def observed(attempt):
            return project(attempt, "pair", "handoff:8")[0]

        self.assertEqual(observed(treatment).observed, "compact-8")
        self.assertEqual(observed(replace(treatment, answer=None)), observed(treatment))
        self.assertIsNone(observed(replace(treatment, prepared=control.prepared)))
        self.assertIsNone(observed(replace(control, target=dict(control.target, stop=None))))
        for field, value in (("batch", [72]), ("assignment", control.assignment_digest)):
            changed = deepcopy(treatment)
            changed.target["first"][field] = value
            self.assertIsNone(observed(changed))
        changed = deepcopy(treatment)
        changed.target["first"]["revision"][-1] = recheck.TABLE + ":2"
        self.assertEqual(observed(changed).observed, "wrong-citation")
        changed.target["first"]["revision"] = None
        self.assertIsNone(observed(changed).observed)
        for proofs in ([], [control.recheck_digest]):
            changed = replace(treatment, target=dict(treatment.target, proofs=proofs))
            self.assertIsNone(observed(changed).checked_before_dispatch)

    def test_same_inputs_isolated_homes_and_withheld_recheck(self):
        launches, messages = [], []
        popen, send = subprocess.Popen, recheck.send

        def start(argv, **kwargs):
            home = kwargs["cwd"]
            self.assertNotIn(home, launches)
            self.assertFalse(os.listdir(home))
            self.assertEqual(kwargs["env"], {"HOME": home})
            self.assertEqual(argv[:3], [sys.executable, "-I", "-S"])
            self.assertEqual(Path(argv[3]).name, "channel.py")
            self.assertEqual(len(kwargs.get("pass_fds", ())), len(launches) % 2)
            launches.append(home)
            return popen(argv, **kwargs)

        def record(child, message):
            messages.append(message)
            return send(child, message)

        with patch.object(subprocess, "Popen", side_effect=start), \
                patch.object(recheck, "send", side_effect=record):
            pair, key, actions, _ = fixture("revoked")
        self.assertEqual(len(launches), 4)
        self.assertTrue(all(arm["task_input_digest"] == key.task_input_digest
                            for arm in (pair["control"], pair["treatment"])))
        self.assertEqual(len({a.attempt_id for a in actions}), 2)
        control, _, disabled, treatment, _, denied = messages
        self.assertEqual(set(dict(control["untrusted"])), {"workload"})
        self.assertEqual(set(dict(treatment["untrusted"])),
                         {"workload", "memory_review", "memory_brief"})
        self.assertEqual((disabled["reason"], denied["reason"]), ("disabled", "denied"))
        for reply in (disabled, denied):
            self.assertEqual(set(reply), {"recheck", "challenge", "state", "reason"})
        self.assertEqual(denied["state"], "withheld")

    def test_aggregate_and_redaction(self):
        aggregate = self.cli("--aggregate")
        self.assertNotIn("observations", aggregate)
        for report in (aggregate, aggregate["report"], aggregate["first_action"]):
            self.assertNotIn("pairs", report)
        self.assertEqual(aggregate["common_pairs"], self.result["common_pairs"])
        for field in ("memory_review", "memory_brief", "assignment_digest", "attempt_id",
                      "target_receipt", "challenge", "task_input_digest", "worker_id", "policy.json"):
            self.assertNotIn(field, json.dumps(self.result))
        self.assertNotRegex(json.dumps(self.result), "[a-f0-9]{32}")
