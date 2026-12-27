"""Synthetic offline checks for the failure origin report."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SAMPLE = Path(__file__).resolve().with_name("sample.json")
ROOT = SAMPLE.parents[3]
if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(ROOT))

from integrations.github.failure_origin.origin import analyze


class OriginTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, HOME=home.name, PYTHONNOUSERSITE="1")
        environment.start()
        self.addCleanup(environment.stop)
        self.data = json.loads(SAMPLE.read_text(encoding="utf-8"))
        self.jobs = self.data["jobs"]
        self.base, self.pr, self.old, self.pr_retry, self.base_retry = self.jobs
        self.start = self.data["start"]
        self.merge = self.data["merge"]

    def check_gap(self, reason):
        report = analyze(self.data)
        self.assertEqual(report["coverage"], "partial")
        self.assertIn(reason, [g["reason"] for g in report["gaps"]])
        for item in report["observations"]:
            self.assertNotEqual(item["observation"], "branch_only")
        return report["observations"]

    def test_first_match_follows_ancestry_and_same_name_stays_separate(self):
        report = analyze(self.data)
        self.assertEqual(report["coverage"], "complete")
        self.assertEqual(report["gaps"], [])
        shared, isolated = report["observations"]
        self.assertEqual(shared["observation"], "pre_existing")
        self.assertEqual(shared["pr_failure_job_ids"], [12])
        self.assertEqual(shared["first_observed_main_failure"], self.start)
        self.assertTrue(shared["observed_on_base"])
        self.assertEqual([m["job_ids"] for m in shared["main_matches"]], [[13], [11]])
        self.assertEqual(shared["main_matches"][0]["link"],
                         "https://github.com/example/cart/commit/" + self.start)
        self.assertEqual(shared["signature"]["test"], isolated["signature"]["test"])
        self.assertEqual(isolated["signature"]["line"], 41)
        self.assertEqual(isolated["observation"], "branch_only")
        self.assertIs(isolated["observed_on_base"], False)
        self.assertIsNone(isolated["first_observed_main_failure"])
        self.jobs.reverse()
        self.jobs.append(self.pr)
        self.assertEqual(analyze(self.data), report)

    def test_reruns_do_not_erase_failures_or_waive_checks(self):
        self.jobs.append(dict(self.pr, job_id=16, run_attempt=3))
        report = analyze(self.data)
        rows = report["attempts"]
        self.assertEqual([r["job_id"] for r in rows], [11, 12, 13, 14, 15, 16])
        for i, j in ((0, 4), (1, 3)):
            self.assertEqual(rows[i]["tested_revision"], rows[j]["tested_revision"])
            self.assertEqual(rows[i]["run_id"], rows[j]["run_id"])
            self.assertEqual(rows[i]["conclusion"], "failure")
            self.assertEqual(rows[j]["conclusion"], "success")
            self.assertEqual(rows[j]["run_attempt"], 2)
        self.assertEqual(rows[1]["tested_revision"], self.merge)
        self.assertEqual(rows[1]["link"], "https://github.com/example/cart/actions/runs/102/job/12")
        self.assertEqual(report["observations"][0]["pr_failure_job_ids"], [12, 16])
        self.assertFalse(report["required_checks_waived"])
        self.assertEqual(report["cause"], "unknown")
        self.assertEqual(report["flakiness"], "unknown")

    def test_changed_source_cannot_confirm_even_an_identical_signature(self):
        self.data["sources"][self.merge] = "2" * 40
        shared, _ = self.check_gap("changed_test_source")
        self.assertEqual(shared["observation"], "inconclusive")
        self.assertIsNone(shared["observed_on_base"])
        self.assertEqual(shared["main_matches"], [])
        del self.data["sources"][self.merge]
        self.assertEqual(self.check_gap("missing_test_source")[0]["main_matches"], [])

    def test_same_name_and_frame_with_different_locator_is_not_a_match(self):
        for job in (self.base, self.old):
            job["log"] = job["log"].replace("Empty", "Updated")
        shared, _ = analyze(self.data)["observations"]
        self.assertEqual(shared["observation"], "branch_only")
        self.assertEqual(shared["main_matches"], [])

    def test_missing_base_preserves_historical_match_with_limits(self):
        self.data["jobs"] = [self.old, self.pr]
        shared, isolated = self.check_gap("missing_main_attempt")
        self.assertEqual(shared["first_observed_main_failure"], self.start)
        self.assertIsNone(shared["observed_on_base"])
        self.assertEqual(isolated["observation"], "inconclusive")
        self.data["jobs"] = [self.pr]
        self.assertEqual(self.check_gap("missing_main_attempt")[0]["observation"], "inconclusive")

    def test_passing_main_requires_positive_coverage_evidence(self):
        self.data["jobs"] = [self.base_retry, self.pr]
        self.data["start"] = self.data["base"]
        self.check_gap("missing_run_attempt")
        self.base_retry["run_attempt"] = 1
        self.base_retry.pop("suite_complete")
        self.check_gap("unconfirmed_test_coverage")
        self.base_retry["suite_complete"] = True
        self.assertEqual(analyze(self.data)["observations"][0]["observation"], "branch_only")
        self.data.pop("complete")
        self.check_gap("incomplete_inventory")

    def test_side_parent_and_unrelated_main_tip_are_excluded(self):
        base = self.data["base"]
        self.data["parents"][base] = ["a" * 40, self.start]
        self.data["start"] = "a" * 40
        self.data["sources"]["a" * 40] = "1" * 40
        self.jobs.append(dict(self.base_retry, revision="a" * 40, tested_revision="a" * 40,
                              job_id=18, run_id=108, run_attempt=1))
        self.jobs.append(dict(self.old, revision="e" * 40, tested_revision="e" * 40,
                              job_id=19, run_id=109))
        report = analyze(self.data)
        self.assertEqual(report["coverage"], "complete")
        self.assertEqual(report["observations"][0]["first_observed_main_failure"], base)
        self.assertEqual([r["job_id"] for r in report["attempts"] if "excluded" in r], [13, 19])

    def test_broken_chain_does_not_bridge_to_older_match(self):
        self.data["parents"].pop(self.data["base"])
        report = analyze(self.data)
        self.assertEqual(report["start"], self.start)
        self.assertEqual(report["repository"], self.data["repository"])
        shared, _ = self.check_gap("incomplete_ancestry")
        self.assertEqual(shared["first_observed_main_failure"], self.data["base"])
        self.data["parents"][self.merge].reverse()
        shared, _ = self.check_gap("unverified_merge_parents")
        self.assertEqual(shared["observation"], "inconclusive")
        self.assertEqual(shared["main_matches"], [])

    def test_outside_main_attempt_gaps_do_not_change_window_coverage(self):
        original = analyze(self.data)
        outside = dict(self.old, job_id=19, run_id=109, revision="e" * 40,
                       tested_revision="e" * 40)
        for extra in (dict(outside, run_attempt=2), dict(outside, log_complete=False)):
            with self.subTest(attempt=extra["run_attempt"]):
                report = analyze(dict(self.data, jobs=self.jobs + [extra]))
                self.assertEqual(report["attempts"][-1]["excluded"], "outside_verified_ancestry")
                self.assertEqual(report["gaps"], [])
                self.assertEqual(report["coverage"], "complete")
                self.assertEqual(report["observations"], original["observations"])

    def test_head_or_stale_merge_cannot_stand_in_for_tested_merge(self):
        self.data["jobs"] = [self.base, self.pr, self.old]
        for checkout in (self.data["head"], "a" * 40, None):
            with self.subTest(checkout=checkout):
                self.pr["tested_revision"] = checkout
                self.assertEqual(self.check_gap("unverified_checkout"), [])
        self.pr["tested_revision"] = self.merge
        self.base["tested_revision"] = self.start
        self.assertIsNone(self.check_gap("unverified_checkout")[0]["observed_on_base"])

    def test_truncated_or_unsupported_attempt_cannot_supply_negative(self):
        self.base["log_complete"] = False
        self.check_gap("unconfirmed_or_truncated_log")
        self.base["conclusion"] = "cancelled"
        self.check_gap("unsupported_conclusion")
        self.assertEqual(analyze(self.data)["attempts"][0]["conclusion"], "cancelled")
        self.base["kind"] = "aggregate"
        self.check_gap("missing_run_attempt")

    def test_conflicts_and_cycles_are_rejected(self):
        for extra in (dict(self.pr, log="conflict"), dict(self.pr, job_id=20),
                      dict(self.pr, job_id=20, run_attempt=3, tested_revision="e" * 40),
                      dict(self.pr, job_id=20, run_id=200, name="another shard")):
            with self.assertRaises(ValueError):
                analyze(dict(self.data, jobs=self.jobs + [extra]))
        self.data["parents"][self.data["base"]] = [self.data["base"]]
        with self.assertRaises(ValueError):
            analyze(self.data)

    def test_cli_redacts_logs_and_rejects_ambiguous_input(self):
        def run(path):
            return subprocess.run(
                [sys.executable, "-m", "integrations.github.failure_origin.origin", str(path)],
                cwd=ROOT, capture_output=True, text=True)

        result = run(SAMPLE)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), analyze(self.data))
        for detail in ("Remove item", "getByText", "cart.spec.ts", "chromium"):
            self.assertNotIn(detail, result.stdout)
        path = Path(os.environ["HOME"]) / "hidden.json"
        for content in ('{"jobs":[],"jobs":[]}', json.dumps(dict(self.data, repository="../hidden")),
                        "hidden"):
            path.write_text(content, encoding="utf-8")
            result = run(path)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("hidden", result.stderr)


if __name__ == "__main__":
    unittest.main()
