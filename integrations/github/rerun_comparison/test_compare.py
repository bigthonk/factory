"""Offline checks against synthetic attempt snapshots."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from integrations.github.rerun_comparison.compare import analyze, read


class RerunTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, HOME=home.name, PYTHONNOUSERSITE="1")
        environment.start()
        self.addCleanup(environment.stop)
        self.first = read(HERE / "initial.json")
        self.second = read(HERE / "rerun.json")
        self.failed = self.first["jobs"][0]
        self.green = self.second["jobs"][0]

    def pair(self):
        return analyze(self.first, self.second)["comparisons"][0]

    def test_replay_preserves_initial_failures_and_stable_links(self):
        report = analyze(self.first, self.second)
        self.assertEqual(report["coverage"], "partial")
        self.assertEqual(report["cause"], "unknown")
        self.assertEqual(report["flakiness"], "unknown")
        self.assertFalse(report["required_checks_waived"])
        rows = report["comparisons"]
        self.assertEqual([p["initial"]["job_id"] for p in rows], [12, 13, 14, 15, 16])
        self.assertTrue(all(p["initial"]["conclusion"] == "failure" for p in rows))
        self.assertEqual([p["passed_on_same_inputs"] for p in rows], [True, None, None, None, None])
        same, omitted, changed, missing, skipped = rows
        self.assertEqual(same["comparison"], "identical_observed_inputs")
        root = "https://github.com/example/cart/actions/runs/102/job/"
        self.assertEqual(same["initial"]["link"], root + "12")
        self.assertEqual(same["rerun"]["link"], root + "22")
        self.assertIsNone(omitted["rerun"])
        self.assertIn("missing_rerun_job", omitted["gaps"])
        self.assertEqual(changed["changes"], ["environment.browser"])
        self.assertIn("missing_or_unbound_receipt", missing["gaps"])
        self.assertEqual(skipped["rerun"]["case_result"], "skipped")
        self.assertEqual(skipped["comparison"], "incomplete")

    def test_permutation_repeated_delivery_and_aggregate(self):
        expected = analyze(self.first, self.second)
        self.first["jobs"].reverse()
        self.second["jobs"].append(deepcopy(self.green))
        self.first["jobs"].append(dict(self.failed, kind="aggregate", job_id=77))
        self.assertEqual(analyze(self.first, self.second), expected)

    def test_only_latest_available(self):
        self.first.update(jobs=[], complete=False)
        report = analyze(self.first, self.second)
        self.assertEqual(report["comparisons"], [])
        self.assertEqual(report["coverage"], "partial")
        self.assertIn("no_initial_failure_observed", report["gaps"])

    def test_other_shard_cannot_substitute_even_with_matching_receipt(self):
        self.green["name"] = "browser (other shard)"
        self.assertIsNone(self.pair()["rerun"])
        self.assertIsNone(self.pair()["passed_on_same_inputs"])

    def test_timeouts_and_unknown_conclusions_keep_the_initial_job_link(self):
        self.first["jobs"] = [self.failed]
        for conclusion in ("timed_out", "cancelled", "Failure", None):
            with self.subTest(conclusion=conclusion):
                self.failed["conclusion"] = conclusion
                report = analyze(self.first, self.second)
                self.assertEqual(report["coverage"], "partial")
                self.assertNotIn("no_initial_failure_observed", report["gaps"])
                pair, = report["comparisons"]
                self.assertTrue(pair["initial"]["link"].endswith("/job/12"))
                self.assertEqual(pair["initial"]["case_result"], "failed")
                self.assertIn("unfinished_or_unsupported_initial_job", pair["gaps"])
                self.assertIsNone(pair["passed_on_same_inputs"])
        del self.failed["receipt"]
        report = analyze(self.first, self.second)
        self.assertIn("no_initial_failure_observed", report["gaps"])
        self.assertEqual(report["comparisons"][0]["initial"]["job_id"], 12)

    def test_literal_job_name_and_failure_inside_successful_job(self):
        self.failed["name"] = self.green["name"] = "unknown"
        self.failed["conclusion"] = "success"
        self.assertIs(self.pair()["passed_on_same_inputs"], True)
        self.green["receipt"]["case_result"] = "failed"
        pair = self.pair()
        self.assertEqual(pair["rerun"]["assertion_result"], "passed")
        self.assertIs(pair["passed_on_same_inputs"], False)

    def test_changes_require_full_field_equality(self):
        for field in ("tested_revision", "revision", "tested_tree"):
            with self.subTest(field=field), patch.dict(self.green, {field: "e" * 40}):
                self.assertEqual(self.pair()["changes"], [field])
                self.assertIsNone(self.pair()["passed_on_same_inputs"])
        for field in ("suite", "case", "assertion"):
            with self.subTest(field=field), patch.dict(self.green["receipt"], {field: "other"}):
                self.assertEqual(self.pair()["changes"], [field])
                self.assertIsNone(self.pair()["passed_on_same_inputs"])
        for field in ("browser", "runner", "selection", "toolchain"):
            with self.subTest(field=field), patch.dict(self.green["environment"], {field: "new"}):
                self.assertEqual(self.pair()["changes"], ["environment." + field])
                self.assertEqual(self.pair()["comparison"], "known_changes")

    def test_missing_or_unobserved_input_blocks_pass(self):
        for obj, field in ((self.green, "tested_tree"), (self.failed, "tested_revision"),
                           (self.failed, "environment"), (self.green["environment"], "browser"),
                           (self.green["receipt"], "assertion"), (self.failed, "receipt")):
            with self.subTest(field=field), patch.dict(obj):
                del obj[field]
                self.assertEqual(self.pair()["comparison"], "incomplete")
                self.assertIsNone(self.pair()["passed_on_same_inputs"])
        for job in (self.green, self.failed):
            job["environment"]["browser"] = "unknown"
            job["tested_tree"] = "0" * 40
        self.assertIn("environment.browser", self.pair()["gaps"])
        self.assertIn("tested_tree", self.pair()["gaps"])

    def test_compare_additional_environment_even_with_gaps(self):
        self.failed["environment"]["engine"] = "v1"
        self.assertIn("environment.other", self.pair()["gaps"])
        self.green["environment"]["engine"] = "v2"
        del self.green["receipt"]
        pair = self.pair()
        self.assertEqual(pair["changes"], ["environment.other"])
        self.assertIn("missing_or_unbound_receipt", pair["gaps"])
        self.assertIsNone(pair["passed_on_same_inputs"])

    def test_no_execution_or_stale_receipt(self):
        for field in ("case_result", "assertion_result"):
            for value in ("skipped", "filtered", "absent", "cancelled", "ignored", None, True):
                with self.subTest(field=field, value=value), patch.dict(
                        self.green["receipt"], {field: value}):
                    self.assertIsNone(self.pair()["passed_on_same_inputs"])
        self.green["receipt"]["job_id"] = self.failed["job_id"]
        self.assertIn("missing_or_unbound_receipt", self.pair()["gaps"])

    def test_requires_actual_failure_then_execution(self):
        with patch.dict(self.failed["receipt"], assertion_result="passed"):
            self.assertIn("unconfirmed_initial_failure", self.pair()["gaps"])
        with patch.dict(self.green, conclusion="skipped"):
            self.assertIsNone(self.pair()["passed_on_same_inputs"])
        self.green["receipt"]["assertion_result"] = "failed"
        self.assertIn("inconsistent_receipt", self.pair()["gaps"])

    def test_explicit_failure_is_negative_and_inventory_is_separate(self):
        self.first["jobs"] = [self.failed]
        self.second["jobs"] = [self.green]
        self.green.update(conclusion="failure")
        self.green["receipt"].update(case_result="failed", assertion_result="failed")
        self.assertIs(self.pair()["passed_on_same_inputs"], False)
        self.assertEqual(analyze(self.first, self.second)["coverage"], "complete")
        self.second["complete"] = False
        self.assertIs(self.pair()["passed_on_same_inputs"], False)
        self.assertEqual(analyze(self.first, self.second)["coverage"], "partial")

    def test_reject_cross_scope_reversal_and_ambiguous_metadata(self):
        self.second["jobs"] = [self.green]
        for obj, field, value in ((self.second, "repository", "example/other"),
                                  (self.green, "run_id", 103), (self.green, "run_attempt", 1),
                                  (self.green, "job_id", 12), (self.failed, "job_id", True),
                                  (self.failed, "run_attempt", 7)):
            with self.subTest(field=field), patch.dict(obj, {field: value}):
                with self.assertRaises(ValueError):
                    analyze(self.first, self.second)
        with self.assertRaises(ValueError):
            analyze(self.second, self.first)
        for duplicate in (dict(self.green, job_id=99), dict(self.green, conclusion="failure")):
            with self.assertRaises(ValueError):
                analyze(self.first, dict(self.second, jobs=[self.green, duplicate]))

    def run_cli(self, path):
        return subprocess.run(
            [sys.executable, "-m", "integrations.github.rerun_comparison.compare",
             path, HERE / "rerun.json"], cwd=ROOT, capture_output=True, text=True)

    def test_cli_never_echoes_untrusted_text_or_paths(self):
        path = Path(os.environ["HOME"]) / "do-not-print.json"
        self.failed.update(log="do-not-print", url="do-not-print")
        self.first["jobs"][1]["name"] = "do-not-print"
        self.failed["receipt"]["case"] = "do-not-print"
        self.failed["environment"]["do-not-print"] = "do-not-print"
        path.write_text(json.dumps(self.first), encoding="utf-8")
        proc = self.run_cli(path)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), analyze(self.first, self.second))
        self.assertNotIn("do-not-print", proc.stdout + proc.stderr)
        for invalid in ('{"jobs":[],"jobs":[]}', "do-not-print",
                        json.dumps(dict(self.first, repository="example/../do-not-print"))):
            path.write_text(invalid, encoding="utf-8")
            proc = self.run_cli(path)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(proc.stdout, "")
            self.assertEqual(proc.stderr, "Cannot read or validate the paired exports.\n")


if __name__ == "__main__":
    unittest.main()
