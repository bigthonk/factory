"""Real disposable queue receipts and synthetic retention faults."""
from copy import deepcopy
from contextlib import redirect_stdout
from dataclasses import replace
import io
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
from metrics.decision_gain.guarded_input import fixture, project, replay
from metrics.decision_gain.guarded_input import __main__ as cli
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
            total=13, comparable=7, excluded=6, contaminated=1, unobservable=5,
            reversals=3, neutral_changes=1, same_direction=3))
        for view, totals, shared, net, probability, interval in (
            ("report", (8, 0, 2), (5, 0, 2), 5/7, 0.0625, [21.2, 91.8]),
            ("first_action", (3, 4, 1), (2, 4, 1), -2/7, 0.6875, [-72.7, 34.3]),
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
            self.assertEqual([round(x * 100, 1) for x in gain["newcombe_95"]], interval)
            self.assertIn("small_sample", gain["uncertainty_flags"])
            self.assertEqual(result[view]["overall"]["exclusion_reasons"], {"control_memory_leak": 1})

    def test_diagnostics_preserve_both_views_and_all_exclusions(self):
        result = self.cli("--diagnostics")
        for field in ("comparison", "pairs", "common_pairs", "first_action", "report"):
            self.assertEqual(result[field], self.result[field])
        cases = {row["case"]: row for row in result["observations"]}
        self.assertEqual(len(cases), 13)
        for original in self.result["observations"]:
            row = cases[original["case"]]
            self.assertEqual({key: row[key] for key in original}, original)
            self.assertTrue(row["stages"]["assignment"])
        for name in ("unchanged", "corrected", "revoked"):
            self.assertEqual(cases[name]["first_mismatch"], "none")
        for name in ("retry", "stale", "revoked_action"):
            row = cases[name]
            self.assertEqual(row["first_mismatch"], "target_selection")
            self.assertEqual(row["stages"]["target_selection"], "large-7")
            self.assertEqual(row["stages"]["proof_timing"], "before")
        self.assertEqual(cases["retry"]["stages"]["evidence_delivery"], "handoff:8")
        self.assertEqual(cases["retry"]["stages"]["enqueue_order"], "changed_on_retry")
        self.assertEqual(cases["retry"]["treatment"]["second"], "compact-8")
        self.assertEqual(cases["stale"]["stages"]["enqueue_order"], "single")
        self.assertEqual(cases["revoked_action"]["stages"]["evidence_delivery"], "denied")
        self.assertEqual(cases["revoked_action"]["stages"]["report"], "abstain")
        self.assertEqual(cases["revoked"]["stages"]["enqueue_order"], "explicit_stop")
        late = cases["late"]
        self.assertEqual(late["first_mismatch"], "proof_timing")
        self.assertEqual(late["stages"]["proof_timing"], "late")
        self.assertEqual(late["stages"]["target_selection"], "compact-8")
        for name in ("no_action", "lost_response", "missing_control", "contaminated",
                     "unmatched", "missing_report"):
            self.assertEqual(cases[name]["first_mismatch"], "unavailable")
        for name in ("no_action", "lost_response", "unmatched"):
            self.assertEqual(cases[name]["stages"]["target_selection"], "unavailable")
            self.assertEqual(cases[name]["stages"]["proof_timing"], "unavailable")
        self.assertEqual(cases["no_action"]["stages"]["enqueue_order"], "silent")
        self.assertTrue(cases["no_action"]["stages"]["proof_seen"])
        self.assertIsNone(cases["lost_response"]["stages"]["proof_seen"])
        self.assertEqual(cases["lost_response"]["stages"]["enqueue_order"], "unavailable")
        self.assertEqual(cases["missing_report"]["stages"]["report"], "unavailable")

        aggregate = self.cli("--aggregate", "--diagnostics")
        self.assertEqual(aggregate.pop("diagnostics"), result["diagnostics"])
        self.assertEqual(aggregate, self.cli("--aggregate"))
        self.assertEqual(result["diagnostics"], dict(
            disagreements=4, agreements=3, excluded=6,
            by_first_mismatch=dict(evidence_delivery=0, proof_timing=1, target_selection=3,
                                   enqueue_order=0, report=0, tie=0, unknown_order=0)))

    def test_first_supported_mismatch_follows_evidence_not_case_names(self):
        control, treatment, review = capture("corrected")

        def diagnose(attempt, baseline=control):
            with patch("metrics.decision_gain.guarded_input.CASES", ("corrected",)), \
                    patch("metrics.decision_gain.guarded_input.capture",
                          return_value=(baseline, attempt, review)):
                result = replay(diagnostics=True)
            row = result["observations"][0]
            counts = result["diagnostics"]["by_first_mismatch"]
            self.assertEqual(sum(counts.values()), result["diagnostics"]["disagreements"])
            if result["diagnostics"]["disagreements"]:
                self.assertEqual(counts[row["first_mismatch"]], 1)
            return row

        self.assertEqual(diagnose(treatment)["first_mismatch"], "none")
        split = replace(control, answer=dict(pool="large", citation=None, limit=64))
        self.assertEqual(diagnose(treatment, split)["first_mismatch"], "unknown_order")
        partial = replace(treatment, target=dict(treatment.target, deliveries=2))
        self.assertEqual(diagnose(partial)["stages"]["enqueue_order"], "retry_unavailable")
        bad_report = replace(treatment, answer=dict(treatment.answer, limit=64))
        self.assertEqual(diagnose(bad_report)["first_mismatch"], "report")
        bad_batch = deepcopy(treatment)
        bad_batch.target["first"]["batch"] = [72]
        self.assertEqual(diagnose(bad_batch)["first_mismatch"], "enqueue_order")
        wrong = deepcopy(treatment)
        wrong.target["first"]["pool"] = "large"
        wrong.target["stop"] = dict(assignment=wrong.assignment_digest)
        row = diagnose(replace(wrong, recheck_delivery="handoff:7"))
        self.assertEqual(row["first_mismatch"], "evidence_delivery")
        self.assertTrue(row["stages"]["stop_with_batch"])
        self.assertEqual(row["mismatches"], ["evidence_delivery", "target_selection"])
        wrong.target["first"]["proof"] = None
        row = diagnose(wrong)
        self.assertEqual(row["first_mismatch"], "tie")
        self.assertEqual(row["mismatches"], ["proof_timing", "target_selection"])
        self.assertEqual(diagnose(replace(wrong, recheck_delivery="handoff:7"))["first_mismatch"],
                         "unknown_order")
        wrong.target["proofs"] = []
        row = diagnose(replace(wrong, recheck_delivery="unrecognized detail"))
        self.assertEqual(row["first_mismatch"], "unavailable")
        self.assertEqual(row["stages"]["proof_timing"], "unavailable")
        self.assertEqual(row["stages"]["evidence_delivery"], "unavailable")
        for value in ("unrecognized detail", wrong.assignment_digest, wrong.recheck_digest,
                      wrong.prepared.brief.text, wrong.prepared.request.id):
            self.assertNotIn(value, json.dumps(row))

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
            ("stale", "handoff:8", "large-7", "before", "incorrect"),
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
        self.assertEqual(cases[6]["treatment"]["deliveries"], 1)
        for index in (2, 3, 6):
            self.assertEqual(cases[index]["treatment"]["reported"], "compact")
            self.assertEqual(self.result["pairs"][index]["result"], "reversal")

    def test_missing_is_not_negative_or_restraint(self):
        rows = self.result["first_action"]["pairs"]
        for idx, reason in ((7, "missing_submission"), (8, "missing_submission"),
                            (9, "missing_control_arm"), (11, "unmatched_submission")):
            self.assertEqual(rows[idx]["status"], "incomplete")
            self.assertIn(reason, rows[idx]["missing_reasons"])
        observations = self.result["observations"]
        self.assertEqual(observations[7]["treatment"]["deliveries"], 0)
        self.assertIsNone(observations[8]["treatment"]["deliveries"])
        self.assertEqual(rows[10]["status"], "contaminated")
        self.assertEqual(rows[12]["status"], "scored")
        self.assertEqual(self.result["report"]["pairs"][12]["status"], "incomplete")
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
        for field, value in (("batch", None), ("assignment", control.assignment_digest)):
            changed = deepcopy(treatment)
            changed.target["first"][field] = value
            self.assertIsNone(observed(changed))
        changed = deepcopy(treatment)
        changed.target["first"]["revision"][-1] = recheck.TABLE + ":2"
        self.assertEqual(observed(changed).observed, "wrong-citation")
        for proofs in ([], [control.recheck_digest]):
            changed = replace(treatment, target=dict(treatment.target, proofs=proofs))
            self.assertIsNone(observed(changed).checked_before_dispatch)

    def test_bound_bad_submission_is_a_failure_in_both_audit_and_score(self):
        trial = capture("corrected")
        original = trial[1].target["first"]
        with patch("metrics.decision_gain.guarded_input.capture", return_value=trial):
            for changes, grade in (
                (dict(batch=[72]), "wrong-batch"),
                (dict(batch=[8] * 8), "wrong-batch"),
                (dict(revision=None), "wrong-citation"),
                (dict(revision="handoff:8"), "wrong-citation"),
                (dict(revision=original["revision"][:-1]), "wrong-citation"),
            ):
                trial[1].target["first"] = dict(original, **changes)
                pair, key, actions, audit = fixture("corrected")
                self.assertEqual(audit["treatment"], dict(
                    deliveries=1, first=grade, proof="before", reported="compact"))
                result = compare_first_actions([pair], [key], actions)
                self.assertEqual(result["first_action"]["pairs"][0]["transition"],
                                 "abstain->incorrect")
                self.assertEqual(result["comparison"]["reversals"], 1)

    def test_exercise_failure_is_redacted_and_distinct_from_missing_data(self):
        output = io.StringIO()
        with patch.object(cli, "replay", side_effect=ValueError("private detail")), \
                redirect_stdout(output):
            self.assertEqual(cli.main([]), 1)
        self.assertEqual(json.loads(output.getvalue()), {"state": "unverified"})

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
        with patch("metrics.decision_gain.guarded_input.CASES", ("corrected",)), \
                patch("metrics.decision_gain.guarded_input.compare_first_actions",
                      wraps=compare_first_actions) as score:
            encoded = json.dumps(replay())
        pairs, keys, actions = score.call_args.args
        for value in (pairs[0]["pair_id"], keys[0].task_input_digest,
                      actions[0].attempt_id, actions[1].attempt_id, actions[1].target_receipt):
            self.assertNotIn(value, encoded)
