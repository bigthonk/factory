import json
import os
from copy import deepcopy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from metrics.check_pressure.pressure import ExportError, report


HERE = Path(__file__).parent


class PressureTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((HERE / "jobs.json").read_text(encoding="utf-8"))
        self.config = json.loads((HERE / "checks.json").read_text(encoding="utf-8"))
        self.raw = {job["id"]: job for run in self.data["attempts"]
                    for page in run["pages"] for job in page["jobs"]}

    def analyze(self):
        result = report(self.data, self.config)
        self.jobs = {job["id"]: job for job in result["jobs"]}
        self.groups = {(g["labels"], g["role"]): g for g in result["groups"]}
        self.pools = {row["labels"]: row for row in result["scenarios"]}
        self.heads = {row["pr"]: row for row in result["heads"]}
        return result

    def test_saturated_native_and_parallel_work(self):
        self.assertEqual(self.analyze()["warnings"], [])
        group = self.groups[("native",), "required"]
        self.assertEqual(group["queue_s"], (4 + 7 + 10) * 60)
        self.assertEqual(group["runner_s"], (4 + 4 + 6) * 60)
        self.assertEqual(self.groups[("native",), "obsolete"]["runner_s"], 4 * 60)
        self.assertEqual(self.jobs[4]["duplicate_of"], 2)
        self.assertEqual(self.heads[1]["gates"][0]["id"], 2)
        self.assertEqual(self.heads[1]["critical_queue_s"], (8 - 6) * 60)
        self.assertEqual(self.jobs[2]["useful_overlap_s"], 4 * 60)
        self.assertEqual(self.jobs[5]["useful_overlap_s"], (9 - 2) * 60)
        self.assertEqual(self.heads[2]["critical_queue_s"], (18 - 9) * 60)
        # Optional docs finish later and cannot displace the native check.
        self.assertEqual(self.groups[("general",), "optional"]["queue_s"], 0)
        self.assertEqual([g["id"] for g in self.heads[2]["gates"]], [5])

    def test_marginal_savings_recompute_last_required_finish(self):
        self.analyze()
        native = self.pools["native",]
        self.assertEqual(native["deferred_runner_s"], 4 * 60)
        self.assertEqual([(s["pr"], s["free_slot_s"], s["defer_duplicates_s"])
                          for s in native["savings"]], [(1, 120, 0), (2, 480, 240)])
        self.assertEqual([s["free_slot_s"] for s in self.pools["general",]["savings"]],
                         [0, 0])

    def test_partial_matrix_and_cancelled_before_start(self):
        self.analyze()
        row = self.heads[3]
        self.assertEqual([c["result"] for c in row["checks"]],
                         ["cancelled", "cancelled", "skipped", "missing"])
        self.assertEqual([c["id"] for c in row["gates"]], [9, 10, None])
        self.assertEqual(self.jobs[9]["runner_s"], 120)
        self.assertEqual(self.jobs[10]["runner_s"], 0)
        self.assertEqual(self.jobs[10]["queue_s"], 360)
        self.assertIsNone(self.jobs[11]["runner_s"])
        self.assertIsNone(row["critical_queue_s"])
        del self.raw[10]["never_started"]
        self.analyze()
        self.assertIsNone(self.jobs[10]["runner_s"])
        self.assertIsNone(self.pools["general",]["savings"])

    def test_missing_start_is_not_idle(self):
        self.analyze()
        self.assertIsNone(self.jobs[12]["queue_s"])
        self.assertIsNone(self.groups[("special",), "required"]["runner_s"])
        self.assertEqual(self.heads[4]["gates"][0]["id"], 12)
        self.assertIsNone(self.heads[4]["critical_queue_s"])
        self.assertEqual(self.pools["special",]["reason"], "missing timing")

    def test_obsolete_success_cannot_fill_missing_head(self):
        self.config["heads"][0]["head_sha"] = "new"
        self.config["duplicates"] = []
        self.analyze()
        self.assertEqual(self.jobs[2]["role"], "obsolete")
        self.assertEqual([c["result"] for c in self.heads[1]["gates"]],
                         ["missing", "missing"])
        self.assertEqual(self.pools["native",]["deferred_runner_s"], 0)

    def test_repeated_names_are_not_duplicate_evidence(self):
        del self.config["duplicates"]
        self.analyze()
        self.assertIsNone(self.pools["native",]["deferred_runner_s"])
        self.assertIsNone(self.pools["native",]["savings"][0]["defer_duplicates_s"])
        self.config["duplicates"] = []
        self.analyze()
        self.assertEqual(self.heads[1]["gates"][0]["result"], "ambiguous")
        self.assertEqual(self.pools["native",]["deferred_runner_s"], 0)
        for wrong in (1, 3, 4, 5, 999):
            self.config["duplicates"] = [dict(repository="sample/widget", keep=wrong, defer=4)]
            with self.assertRaises(ExportError):
                self.analyze()

    def test_partial_retry_keeps_other_matrix_jobs(self):
        retry = deepcopy(self.data["attempts"][3])
        retry.update(run_attempt=2, requested_at="2025-01-01T00:20:00Z")
        retry["pages"] = [dict(total_count=1, jobs=[dict(
            self.raw[6], id=13, conclusion=None, status="queued",
            created_at=retry["requested_at"], started_at=None, completed_at=None)])]
        self.data["attempts"].insert(0, retry)
        self.analyze()
        self.assertEqual([c["id"] for c in self.heads[2]["checks"]], [13, 5, 7])
        self.assertEqual(self.heads[2]["gates"][0]["result"], "queued")
        self.assertIsNone(self.pools["general",]["savings"])

    def test_tied_last_checks_and_exact_workflow(self):
        self.raw[6]["completed_at"] = self.raw[5]["completed_at"]
        self.analyze()
        self.assertEqual([c["id"] for c in self.heads[2]["gates"]], [6, 5])
        self.assertEqual(self.heads[2]["critical_queue_s"], 0)
        self.assertEqual(self.pools["native",]["savings"][1]["free_slot_s"], 0)
        self.config["heads"][1]["required"][0]["workflow"] = "other"
        self.analyze()
        self.assertEqual(self.heads[2]["gates"][0]["result"], "missing")

    def test_unknown_policy_and_explicit_empty_policy(self):
        del self.config["heads"][1]["required"]
        self.config["heads"][2]["required"] = []
        self.analyze()
        self.assertEqual(self.jobs[5]["role"], "unknown")
        self.assertIsNone(self.heads[2]["gates"])
        self.assertEqual(self.heads[3]["gates"], [])
        self.assertEqual(self.heads[3]["status"], "none_required")
        self.assertEqual(self.jobs[10]["useful_overlap_s"], 0)

    def test_duplicate_evidence_is_independent_of_required_policy(self):
        self.config["heads"][0]["required"] = None
        self.analyze()
        self.assertIsNone(self.heads[1]["checks"])
        self.assertEqual(self.jobs[4]["duplicate_of"], 2)
        self.assertEqual(self.pools["native",]["savings"][0]["defer_duplicates_s"], 240)
        self.config["heads"].pop(0)
        with self.assertRaises(ExportError):
            self.analyze()

    def test_missing_start_on_retained_job_still_identifies_duplicate(self):
        self.raw[2]["started_at"] = None
        self.analyze()
        self.assertEqual(self.jobs[4]["duplicate_of"], 2)
        self.assertEqual(self.pools["native",]["reason"], "missing timing")
        self.assertIsNone(self.heads[1]["critical_queue_s"])

    def test_unknown_labels_cannot_confirm_matching_duplicate_pools(self):
        del self.raw[2]["labels"]
        del self.raw[4]["labels"]
        with self.assertRaises(ExportError):
            self.analyze()

    def test_unsettled_outcomes_make_other_wait_overlap_unknown(self):
        self.raw[6]["conclusion"] = None
        self.raw[3].update(conclusion=None, status="in_progress", completed_at=None)
        self.analyze()
        self.assertIsNone(self.jobs[5]["useful_overlap_s"])
        self.assertIsNone(self.jobs[2]["useful_overlap_s"])
        self.raw[6]["conclusion"] = "failure"
        self.analyze()
        self.assertEqual(self.jobs[5]["useful_overlap_s"], 240)

    def test_blank_conclusions_preserve_pending_status(self):
        for blank in (None, "", "   "):
            with self.subTest(blank=blank):
                self.raw[12].update(conclusion=blank, status="queued", completed_at=None)
                self.analyze()
                self.assertEqual(self.heads[4]["gates"][0]["result"], "queued")

    def test_pages_deduplicate_or_fail_closed(self):
        expected = self.analyze()
        pages = self.data["attempts"][3]["pages"]
        pages.append(deepcopy(pages[0]))
        self.assertEqual(self.analyze(), expected)
        pages[1]["jobs"][0]["name"] = "different"
        with self.assertRaises(ExportError):
            self.analyze()
        pages.pop()
        pages[0]["total_count"] += 1
        self.assertTrue(self.analyze()["warnings"])
        self.assertIsNone(self.heads[2]["gates"])
        self.assertIsNone(self.pools["native",]["savings"])

    def test_unexplained_wait_and_missing_capacity(self):
        self.config["pools"][0]["slots"] = 2
        del self.config["pools"][1]
        self.analyze()
        self.assertIn("FIFO", self.pools["native",]["reason"])
        self.assertEqual(self.pools["general",]["reason"], "unknown capacity")
        self.assertEqual(self.jobs[5]["queue_s"], 600)

    def test_reversed_timing_and_incomplete_inventory(self):
        self.raw[5]["completed_at"] = self.raw[5]["created_at"]
        self.analyze()
        self.assertIsNone(self.heads[2]["gates"])
        self.assertIsNone(self.jobs[5]["runner_s"])
        self.data["complete"] = False
        self.assertIn("incomplete inventory", self.analyze()["warnings"])
        self.assertIsNone(self.heads[1]["critical_queue_s"])
        self.assertIsNone(self.pools["general",]["savings"])

    def test_completion_must_follow_each_available_endpoint(self):
        early = "2025-01-01T00:05:00Z"
        late = "2025-01-01T00:15:00Z"
        for created, start in [(None, late), (late, None), (late, early)]:
            with self.subTest(created=created, start=start):
                self.raw[12].update(created_at=created, started_at=start)
                self.analyze()
                self.assertIsNone(self.heads[4]["gates"])
                self.assertIsNone(self.jobs[12]["runner_s"])

    def test_exact_label_set_and_unknown_pool(self):
        self.raw[6]["labels"] = ["b", "a"]
        self.raw[7]["labels"] = ["a", "b"]
        self.analyze()
        self.assertEqual(self.groups[("a", "b"), "required"]["jobs"], 2)
        del self.raw[6]["labels"]
        self.analyze()
        self.assertIsNone(self.pools["native",]["savings"])
        for invalid in ("", 0, {}):
            self.raw[6]["labels"] = invalid
            with self.assertRaises(ExportError):
                self.analyze()

    def test_cli_in_empty_home(self):
        with tempfile.TemporaryDirectory() as home:
            cmd = [sys.executable, "-m", "metrics.check_pressure.pressure",
                   HERE / "jobs.json", HERE / "checks.json"]
            proc = subprocess.run(cmd, env={"HOME": home, "PYTHONNOUSERSITE": "1"},
                                  text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(proc.stdout)["heads"][1]["critical_queue_s"], 540)
            self.assertEqual(list(Path(home).iterdir()), [])
