"""Replay the same synthetic checkpoint and evidence through both reports."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from integrations.github.failure_ownership import ownership
from metrics.check_pressure import cancelled
from metrics.verified import post_merge, revalidate


FIXTURES = Path(__file__).with_name("fixtures")


class CancellationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = tempfile.TemporaryDirectory()
        cls.addClassCleanup(home.cleanup)
        cls.env = dict(os.environ, HOME=home.name, PYTHONNOUSERSITE="1")
        cls.path = Path(home.name) / "state.json"
        subprocess.run([sys.executable, "integrations/github/run.py",
                        "--fixture", FIXTURES / "rapid_merges.json", "--state", cls.path],
                       capture_output=True, env=cls.env, check=True)

    def setUp(self):
        self.checkpoint = ownership.read(self.path)
        self.plan = ownership.read(FIXTURES / "landing_claims.json")
        self.workflow = ownership.read(FIXTURES / "cancelled_pushes.json")
        self.jobs = self.workflow["jobs"]
        self.cancellations = self.workflow["cancellations"]

    def result(self):
        return cancelled.build(self.checkpoint, self.plan, [self.workflow])

    def rows(self):
        return self.result()["issues"]

    def test_three_merges_reconcile_to_post_merge(self):
        baseline = post_merge.build(self.checkpoint, self.plan, [self.workflow])
        result = self.result()
        self.assertEqual(result["post_merge_counts"], baseline["counts"])
        self.assertEqual(baseline["counts"]["verified"], 3)
        for issue, reference in zip(result["issues"], baseline["issues"]):
            self.assertEqual(issue["post_merge_state"], reference["state"])
            self.assertEqual([c["name_digest"] for c in issue["missing"]],
                             [c["name_digest"] for c in reference["checks"] if c["state"] != "success"])
        first, stack, second, successor = result["issues"]
        self.assertEqual([row["revision"] for row in result["issues"]], [s*40 for s in "aabc"])
        self.assertEqual((stack["pull"], stack["via"]), (30, 31))
        self.assertEqual(stack["covered"], first["covered"])
        shared, = stack["covered"]
        self.assertEqual(shared["evidence"], "before_cancellation")
        self.assertEqual(shared["attempts"][0]["job_id"], 11)
        self.assertEqual(stack["missing"], [])
        missing, = first["missing"]
        self.assertEqual(missing["name_digest"], revalidate.name_digest("browser"))
        self.assertEqual(missing["evidence"], "cancelled_job")
        self.assertEqual(first["post_merge_state"], "awaiting_verification")
        rerun, = second["covered"]
        self.assertEqual(rerun["evidence"], "verified_rerun")
        self.assertEqual([(a["job_id"], a["outcome"]) for a in rerun["attempts"]],
                         [(13, "cancelled_job"), (15, "success")])
        self.assertEqual(successor["covered"][0]["evidence"], "passed")
        self.jobs.pop()  # Only the descendant is green now.
        self.assertEqual(self.rows()[2]["missing"][0]["evidence"], "cancelled_job")
        self.assertEqual(self.rows()[0], first)

    def test_run_and_job_absence_are_distinct_from_cancellation(self):
        self.jobs.clear()
        first, _, _, successor = self.rows()
        for check in first["missing"]:
            self.assertEqual(check["evidence"], "job_unobserved")
            self.assertTrue(check["attempts"][0]["run_cancelled"])
        self.assertEqual(successor["missing"][0]["evidence"], "run_unobserved")
        self.cancellations.clear()
        self.assertEqual(self.rows()[0]["missing"][0]["evidence"], "run_unobserved")

    def test_job_cancelled_in_queue_without_run_conclusion_or_checkout(self):
        self.cancellations.clear()
        del self.jobs[1]["tested_revision"], self.jobs[1]["completed_at"]
        first = self.rows()[0]
        self.assertEqual(first["covered"][0]["evidence"], "passed")
        item, = first["missing"][0]["attempts"]
        self.assertEqual(item["outcome"], "cancelled_job")
        self.assertNotIn("run_cancelled", item)

    def test_wrong_jobs_are_neither_credit_nor_exact_cancellations(self):
        original = self.jobs[1]
        for edit in [dict(branch="topic"), dict(event="pull_request"), dict(tested_revision="c"*40),
                     dict(kind="aggregate"), dict(completed_at="2026-01-03T00:00:01Z"),
                     dict(status="queued"), dict(conclusion="skipped")]:
            with self.subTest(edit=edit):
                self.jobs[1] = dict(original, **edit)
                self.assertEqual(self.rows()[0]["missing"][0]["evidence"], "unknown")

    def test_wrong_rerun_and_missing_attempt_cannot_verify(self):
        original = self.jobs[-1]
        for edit in [dict(name="Browser"), dict(run_id=110), dict(tested_revision=None),
                     dict(tested_revision="c"*40), dict(revision="c"*40), dict(branch="topic"),
                     dict(run_attempt=10**9), dict(status="queued"), dict(conclusion="neutral")]:
            with self.subTest(edit=edit):
                self.jobs[-1] = dict(original, **edit)
                self.assertEqual(self.rows()[2]["covered"], [])

    def test_later_attempt_without_required_job_preserves_earlier_observation(self):
        self.jobs.append(dict(self.jobs[1], run_attempt=2, job_id=16, conclusion="success",
                              completed_at="2026-01-03T00:03:00Z"))
        first = self.rows()[0]
        self.assertEqual(first["covered"][0]["evidence"], "verified_rerun")
        gate, = first["missing"]
        self.assertTrue(gate["attempts"][0]["before_cancellation"])
        self.assertEqual(gate["evidence"], "job_unobserved")
        self.assertIn("missing_current_job", gate["gaps"])

    def test_newer_cancelled_run_without_jobs_blocks_stale_success(self):
        self.cancellations.append(dict(self.cancellations[1], run_attempt=3, cancelled_at=None))
        row = self.rows()[2]
        self.assertEqual(row["post_merge_state"], "verified")
        self.assertEqual(row["covered"], [])
        check, = row["missing"]
        self.assertIn("cancellation_without_inventory_attempt", check["gaps"])
        self.assertTrue(check["attempts"][-1]["run_cancelled"])

    def test_cancellation_must_match_the_default_push_and_time(self):
        original = self.cancellations[0]
        for edit in [dict(branch="topic"), dict(event="pull_request"), dict(revision="b"*40),
                     dict(cancelled_at="2026-01-03T00:00:01Z")]:
            with self.subTest(edit=edit):
                self.cancellations[0] = dict(original, **edit)
                gate, = self.rows()[1]["missing"]
                self.assertIn("unmatched_cancellation", gate["gaps"])
                self.assertNotIn("run_cancelled", gate["attempts"][0])

    def test_unknown_or_contradictory_cancellation_time(self):
        for at in (None, self.jobs[0]["completed_at"]):
            self.cancellations[0]["cancelled_at"] = at
            self.assertEqual(self.rows()[1]["covered"][0]["evidence"], "passed")
        self.cancellations[0]["cancelled_at"] = "2026-01-03T00:00:41Z"
        self.jobs[-1]["completed_at"] = "2026-01-03T00:01:39Z"
        for row in self.rows()[1:3]:
            self.assertIn("inconsistent_cancellation_order", row["missing"][0]["gaps"])

    def test_failure_pending_and_unknown_inventory_are_different(self):
        self.jobs[2]["conclusion"] = "failure"
        self.jobs[-1].update(status="queued", conclusion=None, completed_at=None)
        row = self.rows()[2]
        self.assertEqual(row["missing"][0]["evidence"], "failed")
        self.assertEqual(row["missing"][0]["attempts"][-1]["outcome"], "pending")
        self.jobs[2]["conclusion"] = "cancelled"
        self.assertEqual(self.rows()[2]["missing"][0]["evidence"], "pending")
        self.workflow["complete"] = False
        successor = self.rows()[3]
        self.assertEqual(successor["missing"][0]["evidence"], "unknown")
        self.assertIn("incomplete_or_missing_inventory", successor["missing"][0]["gaps"])

    def test_missing_validation_is_not_a_missing_check_and_unknown_plan_is_null(self):
        self.plan["validations"] = []
        self.plan["claims"][0]["complete"] = False
        self.checkpoint["snapshot"]["pulls"]["items"]["30"]["closes"] = []
        first, stack, second, _ = self.rows()
        self.assertIsNone(first["missing"])
        self.assertIsNone(stack["missing"])
        self.assertEqual(second["missing"], [])
        self.assertEqual(second["post_merge_reason"], "missing_validation")

    def test_duplicates_and_foreign_repository(self):
        expected = self.result()
        self.jobs[:] = self.jobs[::-1] * 2
        self.cancellations[:] = self.cancellations[::-1] * 2
        self.assertEqual(self.result(), expected)
        self.workflow["repository"] = "example/other"
        self.assertEqual(self.rows()[0]["missing"][0]["evidence"], "run_unobserved")

    def test_invalid_cancellation_metadata(self):
        original = self.cancellations[0]
        for change in [dict(workflow_id=8), dict(run_attempt=True), dict(cancelled_at="invalid"),
                       dict(revision="invalid")]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.cancellations[0] = dict(original, **change)
                self.result()

    def test_conflicting_revisions_for_one_run_attempt_are_rejected(self):
        original = self.cancellations[0]
        self.assertEqual(original["revision"], "a"*40)
        self.cancellations.append(dict(original, revision="c"*40))
        with self.assertRaises(ValueError):
            self.result()

    def test_cli_omits_raw_metadata_and_fails_privately(self):
        path = self.path.with_name("workflow.json")
        command = [sys.executable, "-m", "metrics.check_pressure.cancelled", self.path,
                   FIXTURES / "landing_claims.json", path]
        self.jobs[0]["log"] = self.cancellations[0]["detail"] = "omitted"
        path.write_text(json.dumps(self.workflow), encoding="utf-8")
        result = subprocess.run(command, capture_output=True, text=True, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.result())
        self.assertNotIn("omitted", result.stdout)
        self.assertNotIn("validation/1", result.stdout)
        path.write_text('{"omitted":1,"omitted":2}', encoding="utf-8")
        result = subprocess.run(command, capture_output=True, text=True, env=self.env)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("omitted", result.stderr)
        self.assertNotIn(str(path), result.stderr)


if __name__ == "__main__":
    unittest.main()
