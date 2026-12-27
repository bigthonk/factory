"""Exercise the pre-acceptance adapter with a real synthetic reader checkpoint."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from integrations.github import outcomes
from integrations.github.failure_ownership import ownership
from metrics.verified import post_merge, report


class PostMergeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.env = dict(os.environ, HOME=directory.name, PYTHONNOUSERSITE="1")
        cls.path = Path(directory.name) / "state.json"
        subprocess.run([sys.executable, "integrations/github/run.py",
                        "--fixture", report.FIXTURES / "landing.json", "--state", cls.path],
                       env=cls.env, capture_output=True, check=True)

    def setUp(self):
        self.checkpoint = ownership.read(self.path)
        self.snapshot = self.checkpoint["snapshot"]
        self.pull = self.snapshot["pulls"]["items"]["31"]
        self.plan = ownership.read(report.FIXTURES / "claims.json")
        self.claim = self.plan["claims"][0]
        self.validation = self.plan["validations"][0]
        self.workflow = ownership.read(report.FIXTURES / "post_merge.json")
        self.jobs = self.workflow["jobs"]

    def result(self, *extra):
        return post_merge.build(self.checkpoint, self.plan, [self.workflow, *extra])

    def row(self, *extra):
        row, = self.result(*extra)["issues"]
        return row

    def test_replay_shared_failure_wrong_commit_and_exact_rerun(self):
        self.assertEqual(outcomes.reconstruct(self.snapshot)["pulls"][31]["checks"]["verdict"], "passed")
        validations = self.plan.pop("validations")
        required = self.claim.pop("required")
        self.assertEqual(self.row()["state"], "landed")
        self.claim["required"] = required
        self.workflow["jobs"] = [dict(self.jobs[0], status="queued", conclusion=None, completed_at=None)]
        pending = self.row()
        self.assertEqual(pending["state"], "awaiting_verification")
        self.assertEqual(pending["checks"][0]["state"], "pending")

        # Match the two failed job references to the existing shared assertion example.
        root = Path(ownership.__file__).parent
        routing = ownership.analyze(ownership.read(root / "jobs.json"), ownership.read(root / "owners.json"))
        shared = {job["job_id"]: job for job in routing["candidates"][0]["failed_jobs"]}
        self.workflow["jobs"] = self.jobs[:2]
        for job in self.workflow["jobs"]:
            match = shared[job["job_id"]]
            for key in ("run_id", "run_attempt", "revision"):
                self.assertEqual(match[key], job[key])
            job["owner"] = match["owner"]
            self.assertEqual(job["owner"], "example/site#1072")
        failed = self.row()
        self.assertEqual(failed["state"], "failed")
        self.assertIsNone(failed["confirmation_seconds"])
        self.plan["validations"] = validations
        self.workflow["jobs"].append(self.jobs[2])  # Green descendant.
        self.assertEqual(self.row(), dict(failed, validation_recorded_at=self.validation["recorded_at"]))
        self.workflow["jobs"].append(self.jobs[3])
        verified = self.result()
        self.assertEqual(verified["counts"]["verified"], 1)
        row, = verified["issues"]
        self.assertEqual(row["verified_at"], "2026-01-03T00:12:15Z")
        self.assertEqual(row["confirmation_seconds"], 735)
        history = row["checks"][0]["attempts"]
        self.assertEqual(history[0], failed["checks"][0]["attempts"][0])
        self.assertEqual([(j["job_id"], j["outcome"]) for j in history], [(11, "failure"), (20, "success")])
        self.workflow["jobs"] = self.jobs[::-1] * 2
        self.plan["validations"] *= 2
        self.assertEqual(self.result(), verified)

    def test_validation_must_match_and_follow_landing(self):
        self.plan["validations"] = []
        self.assertEqual(self.row()["reason"], "missing_validation")
        for edit in [dict(issue=2), dict(pulls=[32]), dict(pulls=[31, 32]),
                     dict(repository="example/other"), dict(revision="e"*40),
                     dict(revision="b"*40), dict(revision=None), dict(at=self.pull["merged_at"])]:
            with self.subTest(edit=edit):
                self.plan["validations"] = [dict(self.validation, **edit)]
                row = self.row()
                self.assertEqual(row["state"], "awaiting_verification")
                self.assertIsNone(row["verified_at"])
        self.plan["validations"] = [self.validation]
        del self.validation["evidence"]
        self.assertEqual(self.row()["reason"], "missing_validation")

    def test_late_validation_sets_confirmation_and_repeat_success_preserves_it(self):
        self.validation["recorded_at"] = "2026-01-04T00:01:00Z"
        self.plan["validations"].insert(0, dict(self.validation, id="later", recorded_at="2026-01-05T00:00:00Z"))
        self.assertEqual(self.row()["confirmation_seconds"], 86460)
        self.jobs.append(dict(self.jobs[-1], run_attempt=3, job_id=23, completed_at="2026-01-05T00:00:01Z"))
        self.assertEqual(self.row()["confirmation_seconds"], 86460)
        self.jobs[-1]["conclusion"] = "failure"
        self.assertEqual(self.row()["state"], "failed")

    def test_wrong_or_unsupported_retry_never_clears_failure(self):
        original = self.jobs[-1]
        for edit in [dict(branch="feature"), dict(event="pull_request"), dict(branch=None),
                     dict(tested_revision=None), dict(tested_revision="b"*40), dict(kind="aggregate"),
                     dict(conclusion="skipped"), dict(conclusion="neutral"), dict(status="queued"),
                     dict(conclusion=None, status="in_progress", completed_at=None),
                     dict(completed_at=None), dict(completed_at="2026-01-02T23:59:00Z"),
                     dict(name="Browser"), dict(run_id=111)]:
            with self.subTest(edit=edit):
                self.jobs[-1] = dict(original, **edit)
                row = self.row()
                self.assertEqual(row["state"], "failed")
                self.assertEqual(row["checks"][0]["attempts"][0]["job_id"], 11)
                self.assertIsNone(row["verified_at"])

    def test_unrelated_pass_or_skipped_job_alone_is_inconclusive(self):
        for edit in [dict(revision="e"*40), dict(revision="b"*40, tested_revision="b"*40),
                     dict(name="browser (small)"), dict(conclusion="skipped"), dict(branch="topic")]:
            with self.subTest(edit=edit):
                self.workflow["jobs"] = [dict(self.jobs[0], conclusion="success") | edit]
                row = self.row()
                self.assertEqual(row["state"], "awaiting_verification")
                self.assertEqual(row["checks"][0]["state"], "unknown")

    def test_partial_ambiguous_and_missing_data_do_not_verify(self):
        for edit in [dict(complete=False), dict(repository="example/other"), dict(workflow_id=9),
                     dict(jobs=[]), dict(jobs=self.jobs[1:]),
                     dict(jobs=self.jobs + [dict(self.jobs[-1], conclusion="failure")]),
                     dict(jobs=self.jobs + [dict(self.jobs[-1], job_id=99)])]:
            with self.subTest(edit=edit):
                result = post_merge.build(self.checkpoint, self.plan, [dict(self.workflow, **edit)])
                self.assertEqual(result["counts"]["verified"], 0)
        self.assertEqual(post_merge.build(self.checkpoint, self.plan, [])["counts"]["awaiting_verification"], 1)
        self.claim["complete"] = False
        self.assertEqual(self.row()["state"], "landed")

    def test_missing_attempt_and_repeated_clock_reversals_report_each_gap_once(self):
        self.jobs[-1]["run_attempt"] = 10**10
        self.jobs[-1]["completed_at"] = "2026-01-03T00:03:00Z"
        self.jobs.append(dict(self.jobs[-1], run_attempt=10**10 + 1, job_id=23,
                              completed_at="2026-01-03T00:02:00Z"))
        row = self.row()
        self.assertEqual(row["state"], "awaiting_verification")
        self.assertEqual(row["checks"][0]["gaps"], ["missing_attempt", "inconsistent_completion_order"])

    def test_multiple_required_jobs_and_an_optional_failure(self):
        gate = dict(self.jobs[0], name="gate", kind="aggregate", job_id=30, run_id=111)
        del gate["tested_revision"]
        other = dict(self.workflow, workflow_id=8, jobs=[gate])
        self.assertEqual(self.row(other)["state"], "verified")
        self.claim["required"].append(dict(workflow_id=8, run_id=111, name="gate", kind="aggregate"))
        self.assertEqual(self.row()["state"], "awaiting_verification")
        self.assertEqual(self.row(other)["state"], "failed")
        gate.update(conclusion="success", completed_at="2026-01-03T00:14:00Z")
        self.assertEqual(self.row(other)["confirmation_seconds"], 840)

    def test_stack_uses_default_carrier_commit_and_time(self):
        carrier = dict(self.pull, number=32, closes=[])
        self.snapshot["pulls"]["items"]["32"] = carrier
        self.pull.update(base="stack", merge_commit="d"*40, merged_at="2026-01-02T22:00:00Z")
        self.snapshot["pulls/32/commits"] = dict(complete=True, items={"d"*40: {"sha": "d"*40}})
        row = self.row()
        self.assertEqual(row["via"], 32)
        self.assertEqual(row["revision"], "a"*40)
        self.assertEqual(row["confirmation_seconds"], 735)

    def test_uncertain_association_absent_merge_or_reopen_is_not_a_landing(self):
        self.pull.update(closes=[], mentions=[1])
        self.assertEqual(self.row()["state"], "unknown")
        self.pull.update(closes=[1], mentions=[])
        self.snapshot["issues/events"]["items"]["2"] = dict(
            event="reopened", issue=1, at="2026-01-03T00:02:00Z", commit=None)
        self.assertEqual(self.row()["state"], "unknown")
        self.snapshot["issues/events"]["items"].clear()
        del self.snapshot["commits"]["items"]["a"*40]
        self.assertEqual(self.row()["state"], "unknown")

    def test_later_landing_after_reopen_cannot_revive_an_old_claim(self):
        self.snapshot["issues/events"]["items"]["2"] = dict(
            event="reopened", issue=1, at="2026-01-03T00:02:00Z", commit=None)
        self.snapshot["pulls"]["items"]["32"] = dict(
            self.pull, number=32, merge_commit="b"*40, merged_at="2026-01-03T00:10:00Z")
        self.snapshot["pulls/32/commits"] = dict(complete=True, items={})
        self.assertEqual(outcomes.reconstruct(self.snapshot)["issues"][1]["status"], "landed")
        row = self.row()
        self.assertEqual(row["state"], "unknown")
        self.assertEqual(row["reason"], "reopened_since_landing")

    def test_conflicts_are_rejected(self):
        with self.assertRaises(ValueError):
            self.result(self.workflow)
        for field in ("claims", "validations"):
            plan = deepcopy(self.plan)
            plan[field] *= 2
            if field == "validations":
                plan[field][1] = dict(self.validation, revision="d"*40)
            with self.assertRaises(ValueError):
                post_merge.build(self.checkpoint, plan, [])
        self.claim["required"] *= 2
        with self.assertRaises(ValueError):
            self.result()

    def test_cli_limits_output_and_rejects_duplicate_keys(self):
        def run(path):
            return subprocess.run([sys.executable, "-m", "metrics.verified.post_merge",
                                   self.path, report.FIXTURES / "claims.json", path],
                                  env=self.env, capture_output=True, text=True)

        path = self.path.with_name("workflow.json")
        self.jobs[0].update(log="hidden", owner="hidden", url="hidden")
        path.write_text(json.dumps(self.workflow))
        result = run(path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.result())
        self.assertNotIn("hidden", result.stdout)
        self.assertNotIn("validation/back", result.stdout)
        path.write_text('{"hidden":1,"hidden":2}')
        bad = run(path)
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(bad.stdout, "")
        self.assertNotIn("hidden", bad.stderr)
        self.assertNotIn(str(path), bad.stderr)


if __name__ == "__main__":
    unittest.main()
