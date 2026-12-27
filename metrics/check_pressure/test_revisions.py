import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from metrics.check_pressure.revisions import ExportError, report


HERE = Path(__file__).parent


def minute(value):
    return f"2025-01-01T00:{value:02d}:00Z"


class RevisionTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((HERE / "revision_jobs.json").read_text(encoding="utf-8"))
        self.config = json.loads((HERE / "revisions.json").read_text(encoding="utf-8"))
        self.first, self.last = self.config["revisions"]
        self.old, self.cancelled, self.new, self.retry, self.main = self.data["attempts"]
        self.jobs = {job["id"]: job for run in self.data["attempts"]
                     for job in run["pages"][0]["jobs"]}

    def analyze(self):
        result = report(self.data, self.config)
        self.rows = {job["id"]: job for run in result["attempts"] for job in run["jobs"]}
        return result

    def test_union_elapsed_and_summed_runner_seconds(self):
        result = self.analyze()
        first, last = result["revisions"]
        self.assertEqual(result["warnings"] + first["gaps"] + last["gaps"], [])
        # A waits 1–6. B waits 7–11 and 13–17. Overlap and the retry gap count once and zero.
        self.assertEqual([self.rows[i]["required_wait_s"] for i in (1, 2, 4, 5, 6)],
                         [180, 300, 240, 180, 240])
        self.assertEqual((first["required_wait_s"], last["required_wait_s"]), (300, 480))
        self.assertEqual(result["required_wait_s"], 13 * 60)
        self.assertEqual(first["runner_s"], (2 + 11 + 3) * 60)
        self.assertEqual(last["runner_s"], (4 + 2 + 3) * 60)
        self.assertEqual(result["runner_s"], (2 + 11 + 3 + 4 + 2 + 3 + 20) * 60)
        self.assertEqual(first["post_supersession_s"], (8 + 2) * 60)
        self.assertEqual(last["post_supersession_s"], 0)
        self.assertEqual(result["post_supersession_s"], 600)

    def test_delayed_failure_cancelled_attempt_and_exact_rerun_survive(self):
        old, cancelled, new, retry, main = self.analyze()["attempts"]
        self.assertEqual([a["match"] for a in (old, cancelled, new, retry, main)],
                         ["merge", "merge", "merge", "merge", "main"])
        self.assertEqual(old["jobs"][1]["result"], "failure")
        self.assertEqual(cancelled["conclusion"], "cancelled")
        self.assertEqual(self.rows[3]["result"], "cancelled")
        self.assertEqual(self.rows[3]["post_supersession_s"], 120)
        self.assertEqual(new["tested_revision"], retry["tested_revision"])
        self.assertEqual(new["run_id"], retry["run_id"])
        self.assertEqual((new["run_attempt"], retry["run_attempt"]), (1, 2))
        self.assertEqual((self.rows[5]["result"], self.rows[6]["result"]), ("failure", "success"))
        self.assertEqual(self.rows[7]["result"], "failure")
        for i in (3, 7):
            self.assertIsNone(self.rows[i]["required_wait_s"])

    def test_late_request_and_queued_execution_belong_to_old_head(self):
        self.jobs[2]["started_at"] = minute(9)
        self.cancelled["requested_at"] = minute(6)
        self.jobs[3].update(name="browser", created_at=minute(6), started_at=minute(6))
        result = self.analyze()
        self.assertEqual((self.rows[2]["required_wait_s"], self.rows[2]["post_supersession_s"]),
                         (300, 300))
        self.assertEqual((self.rows[3]["required_wait_s"], self.rows[3]["post_supersession_s"]),
                         (0, 120))
        self.assertEqual(result["required_wait_s"], 780)

    def test_direct_head_submission_and_exact_cutoff(self):
        self.first["submitted_at"] = minute(3)
        self.old["tested_revision"] = self.old["head_sha"]
        self.jobs[2]["completed_at"] = minute(6)
        result = self.analyze()
        self.assertEqual(result["attempts"][0]["match"], "head")
        self.assertEqual(result["revisions"][0]["required_wait_s"], 180)
        self.assertEqual(self.rows[2]["post_supersession_s"], 0)

    def test_unverified_merge_does_not_follow_either_parent_by_guess(self):
        for parents in (None, [], ["a" * 40, "e" * 40], ["e" * 40, "b" * 40],
                        ["e" * 40, "a" * 40, "b" * 40], ["a" * 40, "a" * 40]):
            with self.subTest(parents=parents):
                self.config["parents"][self.old["tested_revision"]] = parents
                result = self.analyze()
                self.assertEqual(result["attempts"][0]["match"], "unknown_parentage")
                self.assertEqual(self.rows[2]["result"], "failure")
                self.assertIsNone(self.rows[2]["required_wait_s"])
                self.assertIsNone(result["required_wait_s"])
                self.assertIsNone(result["post_supersession_s"])
                self.assertEqual(result["runner_s"], 2700)
                self.assertEqual(result["revisions"][1]["required_wait_s"], 480)

    def test_unknown_checkout_or_pr_and_main_with_coincident_sha(self):
        self.main.update(pr=1, head_sha=self.last["head_sha"], tested_revision=self.last["head_sha"])
        self.assertEqual(self.analyze()["required_wait_s"], 780)
        del self.old["tested_revision"]
        self.retry["pr"] = self.new["pr"] = None
        result = self.analyze()
        self.assertIn("unknown_checkout", result["revisions"][0]["gaps"])
        self.assertIn("unknown_target", result["revisions"][1]["gaps"])
        self.assertIsNone(result["required_wait_s"])

    def test_missing_start_never_started_and_empty_cancelled_attempt(self):
        self.jobs[3].pop("started_at")
        result = self.analyze()
        self.assertIsNone(result["runner_s"])
        self.assertIsNone(result["post_supersession_s"])
        self.assertEqual(result["required_wait_s"], 780)
        self.jobs[3]["never_started"] = True
        self.assertEqual(self.analyze()["runner_s"], 2520)
        self.assertEqual(self.rows[3]["post_supersession_s"], 0)
        self.cancelled["pages"] = []
        result = self.analyze()
        self.assertEqual(result["attempts"][1]["conclusion"], "cancelled")
        self.assertTrue(result["warnings"])
        self.assertIsNone(result["runner_s"])

    def test_no_policy_no_requirements_and_missing_check(self):
        del self.first["required"]
        self.last["required"] = []
        first, last = self.analyze()["revisions"]
        self.assertIsNone(first["required_wait_s"])
        self.assertEqual(first["post_supersession_s"], 600)
        self.assertEqual(last["required_wait_s"], 0)
        self.last["required"] = [dict(workflow="other", name="browser")]
        last = self.analyze()["revisions"][1]
        self.assertIn("missing required jobs", last["gaps"])
        self.assertIsNone(last["required_wait_s"])

    def test_missing_revision_timing_and_pending_job(self):
        del self.first["superseded_at"]
        del self.jobs[5]["completed_at"]
        self.jobs[5].update(status="in_progress", conclusion=None)
        result = self.analyze()
        first, last = result["revisions"]
        self.assertIsNone(first["post_supersession_s"])
        self.assertEqual(first["runner_s"], 960)
        self.assertIsNone(first["required_wait_s"])
        self.assertIsNone(last["required_wait_s"])
        self.assertEqual(self.rows[5]["result"], "in_progress")

    def test_incomplete_history_or_inventory(self):
        self.config["complete"] = False
        result = self.analyze()
        self.assertIsNone(result["required_wait_s"])
        self.assertIsNone(result["post_supersession_s"])
        self.assertEqual(result["runner_s"], 2700)
        self.config["complete"] = True
        self.new["pages"][0]["total_count"] += 1
        result = self.analyze()
        self.assertTrue(result["warnings"])
        self.assertIsNone(result["runner_s"])
        self.assertIsNone(result["required_wait_s"])
        self.assertEqual(self.rows[5]["runner_s"], 120)

    def test_repeat_delivery_and_conflicts(self):
        expected = self.analyze()
        copy = deepcopy(self.retry)
        self.data["attempts"].append(copy)
        self.data["attempts"].reverse()
        self.assertEqual(self.analyze(), expected)
        copy["tested_revision"] = self.first["head_sha"]
        with self.assertRaises(ExportError):
            self.analyze()

    def test_ambiguous_history_is_rejected(self):
        for change in (dict(submitted_at=minute(5)), dict(head_sha=self.first["head_sha"]),
                       dict(superseded_at=minute(1))):
            with self.subTest(change=change), self.assertRaises(ExportError):
                config = deepcopy(self.config)
                config["revisions"][1].update(change)
                report(self.data, config)

    def test_offline_cli_and_private_errors(self):
        with tempfile.TemporaryDirectory() as home:
            cmd = [sys.executable, "-m", "metrics.check_pressure.revisions",
                   HERE / "revision_jobs.json", HERE / "revisions.json"]
            env = {"HOME": home, "PYTHONNOUSERSITE": "1"}
            proc = subprocess.run(cmd, env=env, text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(proc.stdout), self.analyze())
            cmd[-1] = Path(home) / "absent.json"
            proc = subprocess.run(cmd, env=env, text=True, capture_output=True)
            self.assertEqual(proc.returncode, 2)
            self.assertNotIn(home, proc.stderr)
            self.assertEqual(list(Path(home).iterdir()), [])
