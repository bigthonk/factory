import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ci_usage


HERE = Path(__file__).resolve().parent


class UsageTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        self.data = json.loads((HERE / "sample.json").read_text(encoding="utf-8"))
        self.attempts = self.data["attempts"]
        self.pulls = self.data["pull_requests"]

    def report(self):
        return ci_usage.report(self.data)

    def test_manual_cross_check(self):
        result = self.report()
        total = result["total"]
        self.assertEqual(total["jobs"], 9)
        self.assertEqual(total["runner_s"], (10 + 8 + 4 + 15 + 5 + 3 + 1) * 60)
        self.assertEqual(total["active_s"], 38 * 60)
        self.assertEqual(total["overlap_s"], 8 * 60)
        self.assertEqual(total["queue_s"], 10 * 60)
        self.assertEqual(total["retry_s"], 4 * 60)
        self.assertEqual(total["superseded_s"], 15 * 60)
        self.assertEqual(total["repeated_s"], 19 * 60)
        self.assertEqual(total["cancelled_unknown_s"], 3 * 60)
        self.assertEqual(total["cancelled_unknown_jobs"], 2)
        self.assertEqual(result["landed_prs"], 2)
        self.assertEqual(result["runner_minutes_per_landed_pr"], 23)
        self.assertEqual(result["attributed_minutes_per_landed_pr"], 21)
        self.assertEqual(result["workflows"][0]["workflow"], "build")
        self.assertEqual(result["job_names"][0]["name"], "package")

    def test_matrix_and_partial_retry_on_one_commit(self):
        result = self.report()
        matrix, retry = result["attempts"][:2]
        self.assertEqual((matrix["runner_s"], matrix["active_s"]), (1080, 600))
        self.assertEqual(matrix["overlap_s"], 480)
        self.assertEqual(matrix["retry_s"], 0)
        self.assertEqual((retry["jobs"], retry["retry_s"]), (1, 240))
        sha = next(row for row in result["commits"] if row["head_sha"] == "aaa111")
        self.assertEqual((sha["jobs"], sha["runner_s"], sha["retry_s"]), (3, 1320, 240))

    def test_changed_sha_is_insufficient_without_confirmation(self):
        old = self.attempts[2]["pages"][0]["jobs"][0]
        del old["superseded_by"]
        result = self.report()
        self.assertEqual(result["total"]["superseded_s"], 0)
        self.assertEqual(result["total"]["cancelled_unknown_s"], 1080)
        self.assertEqual(result["pull_requests"][2]["runner_minutes"], 20)

    def test_replacement_must_match_pr_workflow_revision_and_time(self):
        for field, value in (("pr", 1), ("workflow", "tests"), ("head_sha", "bbb222"),
                             ("requested_at", "2025-01-01T00:37:00Z")):
            with self.subTest(field=field):
                original = self.attempts[3].copy()
                self.attempts[3][field] = value
                result = self.report()
                self.assertEqual(result["total"]["superseded_s"], 0)
                self.assertTrue(any("unverified" in w for w in result["warnings"]))
                self.attempts[3] = original

    def test_cancelled_retry_counted_once_in_ranking(self):
        self.attempts[2]["run_attempt"] = 2
        result = self.report()
        total = result["total"]
        self.assertEqual(total["retry_s"], 1140)
        self.assertEqual(total["superseded_s"], 900)
        self.assertEqual(total["repeated_s"], 1140)
        self.assertTrue(any("previous attempt" in w for w in result["warnings"]))

    def test_known_prestart_vs_missing_start(self):
        row = self.report()["attempts"][4]
        self.assertEqual(row["never_started"], 1)
        self.assertEqual((row["unknown_execution"], row["runner_s"]), (1, 0))
        self.assertEqual(row["queue_s"], 180)
        del self.attempts[4]["pages"][0]["jobs"][0]["never_started"]
        row = self.report()["attempts"][4]
        self.assertEqual((row["unknown_execution"], row["unknown_queue"]), (2, 1))
        self.assertEqual(row["queue_s"], 60)

    def test_missing_timestamps_are_independent_and_negative_intervals_excluded(self):
        self.attempts[-1]["pages"][0]["jobs"][0]["completed_at"] = "invalid"
        self.attempts[1]["pages"][0]["jobs"][0]["completed_at"] = self.data["start"]
        result = self.report()
        self.assertEqual(result["total"]["unknown_execution"], 3)
        self.assertEqual(result["total"]["unknown_queue"], 1)
        self.assertEqual(result["total"]["runner_s"], 2460)
        self.assertEqual(result["total"]["queue_s"], 600)

    def test_open_unmatched_closed_and_missing_jobs_remain_visible(self):
        self.attempts[-1]["pr"] = 99
        self.pulls.append(dict(self.pulls[0], number=5))
        result = self.report()
        rows = {r["pr"]: r for r in result["pull_requests"]}
        self.assertEqual(rows[3]["state"], "open")
        self.assertEqual(rows[4]["state"], "closed")
        self.assertEqual(rows[4]["missing_jobs"], 1)
        self.assertEqual(rows[5]["jobs"], 0)
        self.assertEqual(rows[99]["state"], "unmatched")
        self.assertEqual(result["landed_prs"], 3)
        self.assertTrue(any("without observed jobs" in w for w in result["warnings"]))

    def test_half_open_attempt_and_landing_cohorts(self):
        self.data["start"] = "2025-01-01T01:11:00+01:00"
        self.data["end"] = self.pulls[0]["merged_at"]
        result = self.report()
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(result["total"]["runner_s"], 240)
        self.assertEqual(result["landed_prs"], 0)
        self.assertIsNone(result["runner_minutes_per_landed_pr"])
        self.assertIsNone(result["attributed_minutes_per_landed_pr"])
        self.assertEqual(result["pull_requests"][0]["state"], "merged_outside")

    def test_page_order_and_identical_replays_do_not_matter(self):
        expected = self.report()
        self.attempts[0]["pages"].reverse()
        self.attempts.append(copy.deepcopy(self.attempts[0]))
        self.attempts.reverse()
        self.pulls.append(self.pulls[0])
        self.assertEqual(self.report(), expected)

    def test_duplicate_merge_times_compare_by_instant(self):
        expected = self.report()
        self.pulls.append(dict(self.pulls[0], merged_at="2025-01-01T01:17:00+01:00"))
        self.assertEqual(self.report(), expected)
        self.pulls[-1]["merged_at"] = self.data["end"]
        with self.assertRaisesRegex(ValueError, "conflicting pull request"):
            self.report()

    def test_malformed_conclusion_warns_without_losing_runner_time(self):
        for value in ("  ", 123):
            with self.subTest(value=value):
                self.attempts[-1]["pages"][0]["jobs"][0]["conclusion"] = value
                result = self.report()
                self.assertTrue(any("job 9: unknown conclusion" in w for w in result["warnings"]))
                self.assertEqual(result["total"]["runner_s"], 2760)

    def test_incomplete_inventory_and_absent_pages(self):
        del self.data["complete"]
        del self.attempts[0]["pages"]
        self.attempts[1]["pages"][0]["total_count"] = 0
        result = self.report()
        self.assertEqual(result["attempts"][0]["jobs"], 0)
        for warning in ("inventory", "unknown job count", "no jobs", "inconsistent"):
            self.assertTrue(any(warning in w for w in result["warnings"]))

    def test_repository_scoping_and_three_way_overlap(self):
        for repo in ("sample/one", "sample/two"):
            self.attempts.append(dict(self.attempts[0], repository=repo))
            self.pulls.append(dict(self.pulls[0], repository=repo))
        result = self.report()
        self.assertEqual(len(result["repositories"]), 3)
        self.assertEqual(result["landed_prs"], 4)
        self.assertEqual(result["total"]["active_s"], 2280)
        self.assertEqual(result["total"]["overlap_s"], 480 + 2 * 1080)

    def test_conflicting_job_and_wrong_attempt_are_rejected(self):
        job = self.attempts[0]["pages"][0]["jobs"][0]
        job["name"] = "different"
        with self.assertRaisesRegex(ValueError, "conflicting job"):
            self.report()
        job["run_attempt"] = 2
        with self.assertRaisesRegex(ValueError, "does not belong"):
            self.report()

    def test_job_run_and_attempt_ids_require_integers(self):
        job = self.attempts[2]["pages"][0]["jobs"][0]
        for field, value in (("run_attempt", True), ("run_id", 20.0)):
            with self.subTest(field=field):
                job[field] = value
                with self.assertRaisesRegex(ValueError, "invalid count or identifier"):
                    self.report()
                del job[field]

    def test_merge_time_takes_precedence_with_warning(self):
        self.pulls[0]["state"] = "open"
        result = self.report()
        self.assertEqual(result["landed_prs"], 2)
        self.assertTrue(any("merge time without closed state" in w for w in result["warnings"]))

    def test_cli_explains_invalid_timestamp_without_echoing_input(self):
        path = Path(os.environ["HOME"]) / "bad.json"
        self.data["start"] = "invalid-example-value"
        path.write_text(json.dumps(self.data), encoding="utf-8")
        result = subprocess.run([sys.executable, str(HERE / "ci_usage.py"), str(path)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected ISO timestamp", result.stderr)
        self.assertNotIn(self.data["start"], result.stderr)
        self.assertNotIn(str(path), result.stderr)

    def test_offline_commands_from_empty_home(self):
        command = [sys.executable, str(HERE / "ci_usage.py")]
        for args in ([], ["--json"]):
            output = subprocess.check_output(command + args, cwd=os.environ["HOME"], text=True)
            if args:
                self.assertEqual(json.loads(output), self.report())
            else:
                self.assertIn("23.00 overall, 21.00 linked", output)
                self.assertIn("Warning:", output)
