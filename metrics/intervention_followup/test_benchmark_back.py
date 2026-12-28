"""Synthetic benchmark Back exports, kept separate from real measurements."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from integrations.github.rerun_comparison.compare import read
from metrics.intervention_followup.report import analyze


HERE = Path(__file__).resolve().parent
CONTROL = HERE / "benchmark_back.json"


class BenchmarkBackTests(unittest.TestCase):
    def setUp(self):
        self.data = read(CONTROL)
        self.rows = self.data["attempts"]
        self.failure = self.rows[3]

    def test_one_recurrence_on_a_merge_checkout(self):
        report = analyze(self.data)
        self.assertEqual(report["benchmark_back"], "synthetic")
        self.assertEqual(report["recurrence"], "observed")
        self.assertEqual(report["causal_effect"], "unknown")
        for key in ("viewport", "motion", "assertion", "source"):
            self.assertEqual(report["target"][key], self.data["target"][key])
        for window in ("before", "after"):
            period = report[window]
            self.assertEqual((period["failures"], period["successes"], period["executions"]),
                             (1, 1, 2))
        after = report["after"]
        self.assertEqual(after["affected_tasks"], [4])
        self.assertEqual(after["gaps"], dict(different_assertion=1, timed_out_job=1,
                                             skipped_job=1, cancelled_job=1, incomplete_profile=1))
        checkout = after["observations"][1]["checkout"]
        self.assertNotEqual(checkout, self.failure["job"]["revision"])
        self.assertEqual(self.data["parents"][checkout][1], report["repair"])
        self.assertEqual(after["observations"][-1]["missing_fields"], ["motion"])

    def test_renamed_assertion_and_unrelated_timeout_are_not_recurrences(self):
        del self.rows[3]
        report = analyze(self.data)
        self.assertEqual(report["after"]["failures"], 0)
        self.assertEqual(report["after"]["successes"], 1)
        self.assertEqual(report["recurrence"], "unknown")
        del self.rows[3:]
        self.assertEqual(analyze(self.data)["recurrence"], "no_observed_recurrence")

    def test_zero_descendants_even_with_green_repair_and_later_old_branch(self):
        del self.rows[4:]
        for row, checkout in zip(self.rows[2:], (self.data["repair"], self.failure["job"]["revision"])):
            row["checkout"] = row["job"]["tested_revision"] = checkout
        report = analyze(self.data)
        self.assertEqual(report["excluded"], {"ineligible_revision": 2})
        self.assertEqual(report["after"]["executions"], 0)
        self.assertEqual(report["recurrence"], "unknown")

    def test_profile_must_match_on_both_sides(self):
        for key, value in (("viewport", "720x1280"), ("motion", "reduce")):
            for index in range(4):
                data = read(CONTROL)
                data["attempts"][index]["job"]["receipt"][key] = value
                report = analyze(data)
                window = report["before" if index < 2 else "after"]
                self.assertEqual(window["executions"], 1)
                self.assertEqual(window["gaps"]["different_" + key], 1)
                if index in (0, 3):
                    self.assertEqual(report["recurrence"], "unknown")

    def test_identify_all_missing_evidence_without_counting_a_pass(self):
        del self.rows[3:]
        row = self.rows[2]
        del self.data["parents"][row["checkout"]], self.data["sources"][row["checkout"]]
        del row["job"]["tested_revision"]
        proof = row["job"]["receipt"]
        del proof["assertion"], proof["case_result"], proof["assertion_result"]
        proof.update(viewport="unknown", motion=None)
        report = analyze(self.data)
        self.assertEqual(report["after"]["observations"][0]["missing_fields"],
                         ["parents", "tested_revision", "sources", "assertion", "case_result",
                          "assertion_result", "viewport", "motion"])
        self.assertEqual(report["recurrence"], "unknown")
        del row["checkout"]
        self.assertIn("checkout", analyze(self.data)["after"]["observations"][0]["missing_fields"])

    def test_missing_or_invalid_profile_alone_prevents_a_negative(self):
        del self.rows[3:]
        for change in (dict(viewport="0x720"), dict(motion="missing"), dict(viewport=None)):
            job = self.rows[2]["job"]
            original = job["receipt"]
            job["receipt"] = dict(original, **change)
            report = analyze(self.data)
            self.assertEqual(report["after"]["gaps"], {"incomplete_profile": 1})
            self.assertEqual(report["recurrence"], "unknown")
            job["receipt"] = original

    def test_incomplete_retry_keeps_job_conclusion_without_borrowing_checkout(self):
        retry = self.rows[7]
        retry["issue"] = self.failure["issue"]
        retry["job"].update(run_id=self.failure["job"]["run_id"], run_attempt=2)
        del retry["checkout"]
        self.rows.reverse()
        after = analyze(self.data)["after"]
        row = next(r for r in after["observations"] if r["job_id"] == 8)
        self.assertEqual(row["conclusion"], "cancelled")
        self.assertEqual(row["missing_fields"], ["checkout"])
        self.assertEqual(row["result"], "unconfirmed_checkout")
        self.assertEqual(after["failures"], 1)

    def test_no_downgrade_or_cross_scope_join(self):
        for change in (dict(viewport="unknown"), dict(motion=False)):
            with self.assertRaises(ValueError):
                analyze(dict(self.data, target=dict(self.data["target"], **change)))
        for change in (dict(authorized=False), dict(repository="other/charts"),
                       dict(workflow_id=9), dict(workflow_id=8.0)):
            data = read(CONTROL)
            data["attempts"][-1]["job"]["receipt"].update(change)
            with self.assertRaises(ValueError):
                analyze(data)
        del self.data["benchmark_back"]
        with self.assertRaises(ValueError):
            analyze(self.data)

    def test_cli_requires_labeled_profile_and_respects_access(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "export.json"

            def run(data):
                path.write_text(json.dumps(data), encoding="utf-8")
                return subprocess.run(
                    [sys.executable, "-m", "metrics.intervention_followup", "--benchmark-back", path],
                    cwd=HERE.parents[1], capture_output=True, text=True,
                    env={"HOME": home, "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"})

            # Exercise the local import label using only fictional input.
            self.data["benchmark_back"] = "sanitized"
            result = run(self.data)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout), analyze(self.data))
            for invalid in (read(HERE / "sample.json"), dict(self.data, authorized=False)):
                result = run(invalid)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertNotIn(home, result.stderr)
                self.assertNotIn("example/", result.stderr)
