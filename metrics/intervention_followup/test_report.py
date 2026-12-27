"""Offline checks of the follow-up report and its existing input formats."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from integrations.github.rerun_comparison.compare import read
from metrics.intervention_followup.report import analyze

HERE = Path(__file__).resolve().parent


class FollowUpTests(unittest.TestCase):
    def setUp(self):
        self.data = read(HERE / "sample.json")
        self.attempts = self.data["attempts"]
        self.job = self.attempts[3]["job"]

    def clean_window(self):
        del self.attempts[4:]
        return analyze(self.data)

    def test_shared_failure_repair_and_regression(self):
        result = analyze(self.data)
        before, after = result["before"], result["after"]
        self.assertEqual(before["affected_tasks"], [1, 3])
        self.assertEqual(before["downstream"]["accepted"], 0)
        self.assertEqual(before["downstream"]["no_acceptance_observed"], 2)
        self.assertEqual((before["executions"], before["failures"], before["reruns"]), (3, 3, 1))
        self.assertEqual(after["affected_tasks"], [2])
        self.assertEqual((after["expected"], after["executions"], after["failures"]), (7, 3, 1))
        self.assertEqual(after["reruns"], 1)
        self.assertEqual(after["gaps"], dict(skipped_job=1, skipped_assertion=1,
                                             changed_definition=1, missing_run=1))
        self.assertEqual(result["recurrence"], "observed")
        self.assertEqual(result["causal_effect"], "unknown")
        self.assertEqual(result["previously_blocked"]["rechecked"], [1])
        self.assertEqual(result["previously_blocked"]["accepted"], 2)
        self.assertEqual(after["downstream"]["accepted"], 1)
        self.assertEqual(after["downstream"]["no_acceptance_observed"], 1)

    def test_exercise_synthetic_back_button_repair(self):
        # Replay the one-parent fixture's changes to navigation behavior.
        def replace(history, redirected):
            history[-1] = "detail"

        def push(history, redirected):
            history.append("detail")

        def regression(history, redirected):
            (replace if redirected else push)(history, redirected)

        changes = {"a" * 40: replace, self.data["repair"]: push, "1" * 40: regression}
        for row in self.attempts[:7]:
            job = row["job"]
            if job["job_id"] == 15:  # No assertion executed.
                continue
            revision = job["tested_revision"]
            while revision not in changes:
                revision, = self.data["parents"][revision]
            history = ["home", "list"]
            changes[revision](history, job["job_id"] == 16)
            history.pop()  # Back
            result = "passed" if history[-1] == "list" else "failed"
            self.assertEqual(job["receipt"]["assertion_result"], result)
            job["receipt"].update(case_result=result, assertion_result=result)
        self.assertEqual(analyze(self.data)["recurrence"], "observed")
        report = self.clean_window()
        self.assertEqual(report["before"]["failures"], 3)
        self.assertEqual(report["after"]["executions"], 1)
        self.assertEqual(report["recurrence"], "no_observed_recurrence")

    def test_no_executions_or_no_baseline(self):
        for rows in ([], self.attempts[:3], self.attempts[3:4], self.attempts[3:],
                     self.attempts[:3] + self.attempts[7:]):
            self.data["attempts"] = rows
            self.assertEqual(analyze(self.data)["recurrence"], "unknown")

    def test_partial_coverage_preserves_positive_only(self):
        self.data["complete"] = False
        self.assertEqual(analyze(self.data)["recurrence"], "observed")
        self.assertEqual(self.clean_window()["recurrence"], "unknown")
        self.data["complete"] = True
        self.job["run_attempt"] = 2
        result = analyze(self.data)
        self.assertIn("missing_attempt", result["inventory_gaps"])
        self.assertEqual(result["recurrence"], "unknown")
        self.assertEqual(result["after"]["reruns"], 0)

    def test_one_pass_cannot_hide_gaps(self):
        for gap in (4, 7, 8, 9):
            self.data["attempts"] = self.attempts[:4] + [self.attempts[gap]]
            self.assertEqual(analyze(self.data)["recurrence"], "unknown")

    def test_job_success_needs_execution_proof(self):
        for change, gap in [
            (dict(receipt=None), "missing_receipt"),
            (dict(tested_revision="a" * 40), "unconfirmed_checkout"),
            (dict(kind="aggregate"), "different_job"),
            (dict(name="browser (shard 2)"), "different_job"),
            (dict(conclusion="cancelled"), "unfinished_or_unsupported"),
            (dict(status="in_progress"), "unfinished_or_unsupported"),
        ]:
            self.attempts[3]["job"] = dict(self.job, **change)
            self.assertEqual(self.clean_window()["after"]["gaps"], {gap: 1})

    def test_receipt_binding_and_identity(self):
        original = self.job["receipt"]
        for change, gap in [
            (dict(job_id=11), "missing_receipt"),
            (dict(assertion=None), "missing_receipt"),
            (dict(case="another"), "different_assertion"),
            (dict(suite="other"), "different_assertion"),
            (dict(assertion="another"), "different_assertion"),
            (dict(assertion_result="failed"), "inconclusive_receipt"),
            (dict(assertion_result="filtered"), "inconclusive_receipt"),
        ]:
            self.job["receipt"] = dict(original, **change)
            self.assertEqual(self.clean_window()["after"]["gaps"], {gap: 1})
        self.job["receipt"] = dict(original, case_result="failed")
        self.assertEqual(self.clean_window()["recurrence"], "no_observed_recurrence")

    def test_real_failure_even_in_green_job(self):
        self.job["receipt"].update(assertion_result="failed", case_result="failed")
        self.assertEqual(self.clean_window()["recurrence"], "observed")

    def test_checkout_not_head_and_merge_second_parent(self):
        self.job["revision"] = "a" * 40
        self.data["parents"]["d" * 40] = ["4" * 40, self.data["repair"]]
        self.assertEqual(self.clean_window()["after"]["executions"], 1)

    def test_old_branch_and_repair_itself_are_excluded(self):
        for checkout in ("a" * 40, "c" * 40, self.data["repair"]):
            self.job["tested_revision"] = self.attempts[3]["checkout"] = checkout
            result = self.clean_window()
            self.assertEqual(result["excluded"], {"ineligible_revision": 1})
            self.assertEqual(result["recurrence"], "unknown")

    def test_missing_parents_or_source_cannot_prove_pass(self):
        for field, gap in (("parents", "unknown_ancestry"), ("sources", "unknown_definition")):
            mapping = self.data[field]
            revision = self.job["tested_revision"]
            value = mapping.pop(revision)
            self.assertEqual(self.clean_window()["after"]["gaps"], {gap: 1})
            mapping[revision] = value

    def test_ancestry_cycle(self):
        self.data["parents"]["a" * 40] = ["d" * 40]
        with self.assertRaises(ValueError):
            analyze(self.data)

    def test_walk_can_stop_at_baseline(self):
        expected = analyze(self.data)
        del self.data["parents"]["a" * 40]
        self.assertEqual(analyze(self.data), expected)

    def test_half_open_windows(self):
        self.attempts[0]["at"] = self.data["start"]
        self.attempts[3]["at"] = self.data["landed_at"]
        self.attempts[4]["at"] = self.data["end"]
        result = analyze(self.data)
        self.assertEqual(result["before"]["executions"], 3)
        self.assertEqual(result["after"]["executions"], 3)
        self.assertEqual(result["excluded"], {"outside_window": 1})

    def test_redelivery_is_idempotent_and_order_independent(self):
        expected = analyze(self.data)
        self.attempts.append(deepcopy(self.attempts[-1]))
        self.attempts.append(deepcopy(self.attempts[3]))
        self.attempts.reverse()
        self.assertEqual(analyze(self.data), expected)
        self.attempts[0]["issue"] = 8
        with self.assertRaises(ValueError):
            analyze(self.data)

    def test_run_cannot_move_or_double_count_attempt(self):
        for change in (dict(revision="4" * 40), dict(run_attempt=1)):
            duplicate = deepcopy(self.attempts[3])
            duplicate["job"].update(job_id=80, run_attempt=2)
            duplicate["job"].update(change)
            self.data["attempts"] = self.attempts + [duplicate]
            with self.assertRaises(ValueError):
                analyze(self.data)

    def test_existing_verified_report_projection(self):
        verified = read(HERE.parent / "verified" / "fixtures" / "report.json")
        repo = self.data["repository"]
        expected = analyze(self.data)
        self.data["verified"] = dict(
            as_of=verified["as_of"], repositories={repo: verified["repositories"][repo]},
            issues=[v for v in verified["issues"] if v["repository"] == repo])
        self.assertEqual(analyze(self.data), expected)

    def test_outcome_gaps_are_not_negative_results(self):
        self.data["outcomes_complete"] = False
        downstream = analyze(self.data)["after"]["downstream"]
        self.assertEqual((downstream["accepted"], downstream["unknown"]), (1, 1))
        self.data["outcomes_complete"] = True
        summary = self.data["verified"]["repositories"][self.data["repository"]]
        summary["observed_through"] = self.data["landed_at"]
        self.assertEqual(analyze(self.data)["after"]["downstream"]["unknown"], 1)
        self.data["verified"]["issues"].clear()
        self.assertEqual(analyze(self.data)["after"]["downstream"]["unknown"], 2)

    def test_independence_required(self):
        self.data["independent"] = False
        self.assertEqual(analyze(self.data)["previously_blocked"]["unknown"], 2)
        self.data.update(independent=True, verified=None)
        self.assertEqual(analyze(self.data)["after"]["downstream"]["unknown"], 2)

    def test_outcomes_must_follow_execution_and_precede_end(self):
        row = self.data["verified"]["issues"][0]
        row["accepted_at"] = self.attempts[3]["at"]
        self.assertEqual(analyze(self.data)["after"]["downstream"]["already_accepted"], 1)
        row["accepted_at"] = self.data["end"]
        self.assertEqual(analyze(self.data)["after"]["downstream"]["accepted"], 0)

    def test_invalid_or_duplicate_acceptances(self):
        rows = self.data["verified"]["issues"]
        rows.append(deepcopy(rows[0]))
        with self.assertRaises(ValueError):
            analyze(self.data)
        rows.pop()
        rows[0]["evidence"] = None
        with self.assertRaises(ValueError):
            analyze(self.data)

    def test_scope_and_access(self):
        for row, key, value in [(self.data, "authorized", None), (self.job, "workflow_id", 2),
                                (self.job["receipt"], "authorized", False),
                                (self.data["verified"]["issues"][0], "repository", "other/site")]:
            old = row.get(key)
            row[key] = value
            with self.assertRaises(ValueError):
                analyze(self.data)
            if old is None:
                del row[key]
            else:
                row[key] = old

    def test_mismatch_cannot_hide_a_potentially_eligible_job(self):
        self.attempts[3]["checkout"] = "a" * 40
        result = self.clean_window()
        self.assertEqual(result["after"]["gaps"], {"unconfirmed_checkout": 1})

    def test_cli_from_isolated_home(self):
        with tempfile.TemporaryDirectory() as home:
            def run(*args):
                return subprocess.run([sys.executable, "-m", "metrics.intervention_followup", *args],
                                      cwd=HERE.parents[1],
                                      env={"HOME": home, "PYTHONNOUSERSITE": "1",
                                           "PYTHONDONTWRITEBYTECODE": "1"},
                                      capture_output=True, text=True)
            self.assertEqual(json.loads(run().stdout), analyze(self.data))
            path = Path(home) / "input.json"
            for payload in ('{"authorized":true,"authorized":false}', '{"authorized":true}',
                            '{"authorized":false,"message":"do not echo"}'):
                path.write_text(payload, encoding="utf-8")
                result = run(path)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertNotIn("do not echo", result.stderr)
                self.assertNotIn(home, result.stderr)
