import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from integrations.github.check_waits.collect import ExportError, collect
from metrics.check_pressure.pressure import report


HERE = Path(__file__).parent


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.actions = json.loads((HERE / "jobs.json").read_text(encoding="utf-8"))
        self.snapshot = json.loads((HERE / "snapshot.json").read_text(encoding="utf-8"))
        self.head = self.snapshot["heads"][0]
        self.run = self.actions["attempts"][-1]
        self.page = self.run["pages"][0]
        self.job = self.page["jobs"][-1]

    def rows(self):
        return collect(self.actions, self.snapshot)["diagnoses"]

    def check(self, name="test (b)", ref="merge"):
        row, = [r for r in self.rows() if r["ref"] == ref and r.get("name") == name]
        return row

    def test_exact_matrix_and_replaced_ref(self):
        self.assertEqual(self.check("test (a)")["job_id"], 4)
        self.assertEqual(self.check(ref="head")["job_id"], 2)
        row = self.check()
        self.assertEqual((row["sha"], row["run_id"], row["job_id"], row["suite_ids"]),
                         ("merge-new", 12, 5, [102]))
        self.assertEqual(row["state"], "unavailable_runner")
        self.assertEqual(row["labels"], ["native"])
        stale, = [r for r in self.rows() if r["state"] == "superseded"]
        self.assertEqual((stale["sha"], stale["replacement"]), ("merge-old", "merge-new"))
        self.assertTrue(all(r["next_check"] for r in self.rows()))
        self.assertFalse(any(r.get("job_id") == 3 for r in self.rows()))

    def test_old_success_cannot_fill_current_gap(self):
        self.page.update(total_count=1, jobs=self.page["jobs"][:1])
        self.run["status"] = "completed"
        self.assertEqual(self.check()["state"], "absent")
        config = collect(self.actions, self.snapshot, "merge")
        gate = report(self.actions, config)["heads"][0]["gates"][0]
        self.assertEqual((gate["name"], gate["result"], gate["id"]), ("test (b)", "missing", None))

    def test_suite_waits_and_verified_filter(self):
        for ref in ("head", "merge"):
            row = self.check("links", ref)
            self.assertEqual((row["run_ids"], row["suite_ids"]), ([], []))
        self.assertEqual(self.check("links")["reason"], "excluded by path filter")
        self.assertEqual(self.check("links", "head")["reason"], "no workflow run or suite in the window")
        self.assertEqual(self.check("render")["state"], "awaiting_approval")
        self.assertEqual(self.check("build")["state"], "concurrency_queue")
        self.head["suites"][-1]["concurrency_blocked"] = False
        self.assertEqual(self.check("build")["state"], "unknown")
        self.head["path_filtered"][0]["workflow"] = "preview"
        self.assertEqual(self.check("render")["state"], "unknown")

    def test_hold_flags_require_booleans(self):
        for item in (self.job, self.run, self.head["suites"][2]):
            for field in ("approval_required", "concurrency_blocked"):
                item[field] = "false"
                with self.assertRaises(ExportError):
                    self.rows()
                del item[field]

    def test_no_inference_from_delay_or_pending_alone(self):
        del self.job["eligible_idle_runners"]
        self.assertEqual(self.check()["state"], "unknown")
        self.job.update(eligible_idle_runners=1)
        self.assertEqual(self.check()["state"], "unknown")
        self.job.update(eligible_idle_runners=0, approval_required=True)
        self.assertEqual(self.check()["state"], "unknown")
        self.job.update(approval_required=False, status="in_progress", started_at="2025-01-01T00:15:00Z")
        self.assertEqual(self.check()["state"], "started")
        self.job.update(conclusion="cancelled")
        self.assertEqual(self.check()["state"], "unknown")
        self.job.update(status="completed")
        self.assertEqual(self.check()["conclusion"], "cancelled")

    def test_zero_jobs_is_distinct_from_missing_pages(self):
        self.run.update(status="waiting", approval_required=True, pages=[dict(total_count=0, jobs=[])])
        self.assertEqual(self.check()["state"], "awaiting_approval")
        for pages in ([], [dict(jobs=[])], [dict(total_count=1, jobs=[])],
                      [dict(total_count=3, jobs=[self.job])]):
            with self.subTest(pages=pages):
                self.run["pages"] = pages
                self.assertEqual(self.check()["state"], "unknown")

    def test_linked_suite_and_run(self):
        self.run.update(status="pending", pages=[dict(total_count=0, jobs=[])])
        suite = self.head["suites"][2]
        suite.update(status="pending", concurrency_blocked=True)
        self.assertEqual(self.check()["state"], "concurrency_queue")
        self.run["concurrency_blocked"] = False
        self.assertEqual(self.check()["state"], "unknown")
        self.run["status"] = "completed"
        self.assertEqual(self.check()["state"], "unknown")

    def test_completed_suite_conflicts_with_unfinished_job_without_run_status(self):
        del self.run["status"]
        self.head["suites"][2]["status"] = "completed"
        for status in ("queued", "in_progress"):
            with self.subTest(status=status):
                self.job["status"] = status
                row = self.check()
                self.assertEqual(row["state"], "unknown")
                self.assertEqual(row["reason"], "conflicting job lifecycle evidence")
                self.assertTrue(row["next_check"])
        self.assertEqual(self.check("test (a)")["state"], "completed")

    def test_completed_run_with_a_hold_is_inconsistent(self):
        self.run.update(status="completed", pages=[dict(total_count=0, jobs=[])])
        self.assertEqual(self.check()["state"], "absent")
        suite = self.head["suites"].pop(2)
        self.assertEqual(self.check()["state"], "unknown")
        self.head["suites"].insert(2, suite)
        self.run["approval_required"] = True
        self.assertEqual(self.check()["state"], "unknown")
        del self.run["approval_required"]
        self.head["suites"][2]["concurrency_blocked"] = True
        self.assertEqual(self.check()["state"], "unknown")

    def test_permissions_and_absent_policy(self):
        del self.actions["complete"]
        self.assertEqual(self.check("links")["state"], "unknown")
        self.actions["complete"] = True
        self.head["suites_complete"] = False
        self.assertEqual(self.check("links")["state"], "unknown")
        self.assertEqual(self.check()["state"], "unavailable_runner")
        self.assertFalse(self.check()["suites_complete"])
        self.head["suites_complete"] = True
        del self.head["suites"]
        self.assertEqual(self.check("links")["state"], "unknown")
        del self.head["required"]
        self.assertEqual(self.rows()[0]["state"], "unknown")
        self.assertIsNone(collect(self.actions, self.snapshot, "head")["heads"][0]["required"])
        self.head["required"] = []
        self.assertEqual(self.rows()[0]["state"], "none_required")
        self.assertTrue(all(r["reason"] and r["next_check"] for r in self.rows()))

    def test_missing_linked_suite_affects_every_workflow_on_only_that_revision(self):
        self.head["suites"].pop(2)
        for filters in (self.head["path_filtered"], []):
            with self.subTest(filters=filters):
                self.head["path_filtered"] = filters
                self.assertEqual(self.check("links")["state"], "unknown")
                self.assertEqual(self.check("links")["reason"], "incomplete check suite coverage")
        self.assertEqual(self.check()["state"], "unavailable_runner")
        for row in self.rows():
            if row["ref"] in ("head", "merge"):
                self.assertEqual(row["suites_complete"], row["ref"] == "head")

    def test_missing_optional_suite_also_invalidates_required_checks(self):
        other = dict(self.run, run_id=20, workflow="optional", check_suite_id=200,
                     pages=[dict(total_count=0, jobs=[])])
        self.actions["attempts"].append(other)
        self.assertEqual(self.check("links")["state"], "unknown")
        self.assertFalse(self.check()["suites_complete"])
        self.head["suites"].append(dict(id=200, workflow="optional", head_sha="merge-new"))
        self.assertEqual(self.check("links")["state"], "absent")
        self.assertTrue(self.check()["suites_complete"])

    def test_no_merge_sha_never_falls_back(self):
        del self.head["merge_sha"]
        for previous in ("merge-old", None):
            with self.subTest(previous=previous):
                self.head["previous_merge_sha"] = previous
                row, = [r for r in self.rows() if r["ref"] != "head"]
                self.assertEqual(row["state"], "unknown")
                self.assertEqual(row["reason"], "missing merge SHA")
                with self.assertRaises(ExportError):
                    collect(self.actions, self.snapshot, "merge")

    def test_second_pending_producer_can_still_publish_the_job(self):
        other = dict(self.run, run_id=20, check_suite_id=200, status="waiting",
                     pages=[dict(total_count=0, jobs=[])])
        self.actions["attempts"].append(other)
        self.assertEqual(self.check("test (a)")["state"], "unknown")
        other["status"] = "completed"
        self.assertEqual(self.check("test (a)")["job_id"], 4)
        self.head["suites"].append(dict(id=109, workflow="ci", head_sha="merge-new",
                                        status="pending"))
        self.assertEqual(self.check("test (a)")["state"], "unknown")

    def test_completed_suite_with_unobserved_jobs_is_ambiguous(self):
        self.run["status"] = "completed"
        self.assertEqual(self.check()["state"], "unknown")
        self.job.update(status="completed", conclusion="success")
        self.assertEqual(self.check()["state"], "completed")
        suite = dict(id=109, workflow="ci", head_sha="merge-new", status="completed")
        self.head["suites"].append(suite)
        self.assertEqual(self.check()["state"], "unknown")
        suite["run_id"] = 99
        self.assertEqual(self.check()["state"], "unknown")

    def test_out_of_window_and_missing_run(self):
        self.actions["end"] = self.run["requested_at"]
        self.assertEqual(self.check()["reason"], "suite references a missing run")
        self.assertNotIn("job_id", self.check())

    def test_repeated_pages_and_partial_retry(self):
        self.run["pages"].append(deepcopy(self.page))
        self.assertEqual(self.check()["job_id"], 5)
        self.run["status"] = "completed"
        self.page["jobs"][-1] = dict(id=5, name="test (b)", conclusion="failure")
        self.run["pages"] = [self.page]
        retry = dict(self.run, run_attempt=2, status="waiting", approval_required=True,
                     pages=[dict(total_count=0, jobs=[])])
        self.actions["attempts"].append(retry)
        self.assertEqual(self.check()["state"], "unknown")
        retry.update(status="in_progress", approval_required=False, pages=[dict(
            total_count=1, jobs=[dict(id=6, name="test (b)", conclusion="success")])])
        self.assertEqual(self.check()["job_id"], 6)
        self.assertEqual(self.check("test (a)")["state"], "unknown")
        retry["status"] = "completed"
        self.assertEqual(self.check("test (a)")["job_id"], 4)
        retry["run_attempt"] = 3
        self.assertEqual(self.check()["reason"], "missing earlier attempt")

    def test_ambiguous_runs_and_unmapped_work(self):
        other = dict(self.run, run_id=20, check_suite_id=200,
                     pages=[dict(total_count=1, jobs=[dict(self.job, id=6)])])
        self.actions["attempts"].append(other)
        self.assertEqual(self.check()["reason"], "ambiguous job")
        other["pr"] = None
        self.assertEqual(self.check()["state"], "unknown")
        self.assertEqual(self.check()["unmapped_run_ids"], [20])
        self.assertIn("PR association", self.check()["next_check"])
        other["pr"] = 2
        self.assertEqual(self.check()["job_id"], 5)
        other.update(pr=1, repository="sample/other")
        self.assertEqual(self.check()["job_id"], 5)
        other.update(repository="sample/widget", workflow="other")
        self.assertEqual(self.check()["job_id"], 5)

    def test_conflicting_evidence_rejected(self):
        suite = self.head["suites"][2]
        del suite["run_id"]
        self.assertEqual(self.check()["suite_ids"], [102])
        for item, key, value in ((suite, "head_sha", "merge-old"), (suite, "run_id", 11),
                                 (self.job, "head_sha", "topic"), (self.job, "run_id", 11),
                                 (self.head, "previous_merge_sha", "topic")):
            with self.subTest(key=key):
                saved = item.copy()
                item[key] = value
                with self.assertRaises(ExportError):
                    self.rows()
                item.clear()
                item.update(saved)

    def test_cli_to_pressure_in_empty_home(self):
        with tempfile.TemporaryDirectory() as home:
            def run(module, *args):
                return subprocess.run([sys.executable, "-m", module, *args], capture_output=True,
                                      text=True, env={"HOME": home, "PYTHONNOUSERSITE": "1"})

            jobs = HERE / "jobs.json"
            mapping = Path(home) / "checks.json"
            for ref, expected in (("head", 2), ("merge", 5)):
                result = run("integrations.github.check_waits.collect", jobs,
                             HERE / "snapshot.json", "--checks", ref)
                self.assertEqual(result.returncode, 0, result.stderr)
                mapping.write_text(result.stdout, encoding="utf-8")
                result = run("metrics.check_pressure.pressure", jobs, mapping)
                self.assertEqual(result.returncode, 0, result.stderr)
                pressure = json.loads(result.stdout)
                self.assertEqual(pressure["warnings"], [])
                head, = pressure["heads"]
                self.assertEqual(head["status"], "unresolved")
                self.assertEqual(head["checks"][1]["id"], expected)
                self.assertEqual(len(head["gates"]), 3 if ref == "head" else 4)
                self.assertEqual(pressure["jobs"][2]["role"], "obsolete")
                if ref == "head":
                    self.assertEqual(pressure["jobs"][1]["queue_s"], 300)
            mapping.write_text("sensitive malformed data", encoding="utf-8")
            result = run("integrations.github.check_waits.collect", jobs, mapping)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("sensitive", result.stderr)
            self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
