import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from metrics.check_pressure.superseded import ExportError, report


HERE = Path(__file__).parent


def minute(n):
    return f"2025-01-01T00:{n:02d}:00Z"


class SupersededTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((HERE / "pushes.json").read_text(encoding="utf-8"))
        self.config = json.loads((HERE / "push_checks.json").read_text(encoding="utf-8"))
        self.old, self.cancelled, self.pr, self.new, self.other = self.data["attempts"]
        self.jobs = {job["id"]: job for run in self.data["attempts"]
                     for job in run["pages"][0]["jobs"]}

    def analyze(self):
        return report(self.data, self.config)

    def test_observed_overlap_and_dependency_bound(self):
        result = self.analyze()
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["unmodelled"], [])
        # Seven minutes of actual cancelled execution stay in both totals.
        self.assertEqual(result["observed_known_runner_minutes"], 10 + 7 + 4 + 4 + 4 + 5)
        self.assertEqual(result["replay_runner_minutes"], 28)
        self.assertEqual(result["potentially_freed_runner_minutes"], 6)
        self.assertEqual([(r["id"], r["freed_s"]) for r in result["reductions"]], [(1, 360)])
        first, independent = result["heads"]
        # The queued replacement runs 4–8 before the PR gets a slot at 8.
        self.assertEqual([(move["id"], move["replay_start"][11:16], move["replay_end"][11:16])
                          for move in result["advances"]],
                         [(5, "00:04", "00:08"), (4, "00:08", "00:12")])
        self.assertEqual(first["wait_saved_s"], 120)
        build, lint = first["checks"]
        self.assertEqual((build["observed_queue_s"], build["replay_queue_s"]), (480, 360))
        self.assertEqual(lint["replay_queue_s"], 0)
        self.assertEqual(independent["checks"][0]["replay_queue_s"], 60)
        self.assertEqual(independent["wait_saved_s"], 0)

    def test_replacement_not_ready_until_its_observed_start(self):
        self.jobs[5]["created_at"] = minute(8)
        # Lint blocks the PR until 6 even though a slot opens at 4.
        self.assertEqual(self.analyze()["heads"][0]["wait_saved_s"], 240)

    def test_advanced_parent_changes_competitor_readiness(self):
        page = self.new["pages"][0]
        page["total_count"] += 1
        page["jobs"].append(dict(self.jobs[5], id=7, name="prepare", completed_at=minute(9)))
        self.jobs[5].update(needs=[7], started_at=minute(10), completed_at=minute(14))
        result = self.analyze()
        # Preparation moves to 4–5. The replacement now wins the slot at 5.
        # At 8 the topic job ends and preparation's old slot is also free.
        self.assertEqual([(move["id"], move["replay_start"][11:16], move["replay_end"][11:16])
                          for move in result["advances"]],
                         [(7, "00:04", "00:05"), (5, "00:05", "00:09"), (4, "00:08", "00:12")])
        self.assertEqual(result["heads"][0]["wait_saved_s"], 120)

    def test_missing_competitor_dependencies_suppress_affected_wait_only(self):
        del self.jobs[5]["needs"]
        result = self.analyze()
        self.assertEqual(result["unmodelled"][0]["id"], 5)
        self.assertIn("incomplete dependencies in replay pools", result["warnings"])
        self.assertEqual(result["potentially_freed_runner_minutes"], 6)
        self.assertIsNone(result["heads"][0]["wait_saved_s"])
        self.assertEqual(result["heads"][1]["wait_saved_s"], 0)

    def test_dependency_across_two_pools_with_released_time(self):
        page = self.old["pages"][0]
        page["total_count"] += 1
        page["jobs"].append(dict(self.jobs[1], id=7, name="docs", labels=["general"],
                                 completed_at=minute(8)))
        self.config["pools"][1]["slots"] = 2
        self.jobs[3].update(started_at=minute(5), completed_at=minute(9))
        self.jobs[6].update(started_at=minute(8), completed_at=minute(13))
        # Lint shifts to 4–8 on general. Build can then use native at 8.
        self.assertEqual(self.analyze()["heads"][0]["wait_saved_s"], 120)
        del self.jobs[3]["needs"]
        result = self.analyze()
        self.assertIsNone(result["heads"][0]["wait_saved_s"])
        self.assertIsNone(result["heads"][1]["wait_saved_s"])
        self.assertEqual(result["advances"], [])

    def test_same_pool_queue_improvement_can_leave_last_gate_unchanged(self):
        self.jobs[4]["needs"] = []
        self.jobs[3]["completed_at"] = minute(15)
        self.config["pools"][1]["slots"] = 2
        result = self.analyze()
        first = result["heads"][0]
        self.assertEqual(result["potentially_freed_runner_minutes"], 6)
        self.assertEqual(first["checks"][0]["replay_queue_s"], 120)
        self.assertEqual(first["wait_saved_s"], 0)

    def test_two_pr_jobs_cannot_spend_the_same_slot(self):
        self.jobs[5]["created_at"] = minute(8)
        self.jobs[6].update(labels=["native"], created_at=minute(7),
                            started_at=minute(12), completed_at=minute(16))
        first, second = self.analyze()["heads"]
        self.assertEqual(first["wait_saved_s"], 240)
        # The PR ready at 6 has the slot until 10.
        self.assertEqual(second["wait_saved_s"], 120)

    def test_queued_main_job_only_frees_actual_execution(self):
        self.jobs[5]["created_at"] = minute(8)
        self.jobs[1]["started_at"] = minute(7)
        result = self.analyze()
        self.assertEqual(result["potentially_freed_runner_minutes"], 3)
        self.assertEqual(result["heads"][0]["wait_saved_s"], 180)
        self.jobs[1]["completed_at"] = minute(8)
        # Cannot bridge the missing two minutes before the PR reservation.
        self.assertEqual(self.analyze()["heads"][0]["wait_saved_s"], 0)

    def test_no_eligible_supersession(self):
        for changes in (dict(event="schedule"), dict(ref="refs/heads/release"),
                        dict(workflow="docs"), dict(repository="sample/other"),
                        dict(head_sha="old"), dict(requested_at=minute(0)),
                        dict(pr=1), dict(requested_at=minute(20))):
            with self.subTest(changes=changes):
                data = deepcopy(self.data)
                data["attempts"][3].update(changes)
                result = report(data, self.config)
                self.assertEqual(result["potentially_freed_runner_minutes"], 0)
                self.assertEqual(result["heads"][0]["wait_saved_s"], 0)

    def test_protected_cancelled_and_retried_attempts_are_fixed(self):
        for changes in (dict(cancellable=False), dict(conclusion="cancelled"),
                        dict(ref="refs/heads/other"), dict(pr=2)):
            with self.subTest(changes=changes):
                data = deepcopy(self.data)
                data["attempts"][0].update(changes)
                self.assertEqual(report(data, self.config)["potentially_freed_runner_minutes"], 0)
        self.jobs[1]["conclusion"] = "cancelled"
        self.assertEqual(self.analyze()["potentially_freed_runner_minutes"], 0)
        self.jobs[1]["conclusion"] = "success"
        retry = deepcopy(self.old)
        retry.update(run_attempt=2, requested_at=minute(15))
        retry["pages"][0]["jobs"][0].update(id=7, created_at=minute(15),
                                             started_at=minute(15), completed_at=minute(16))
        self.data["attempts"].append(retry)
        self.assertEqual(self.analyze()["potentially_freed_runner_minutes"], 0)

    def test_missing_evidence_is_not_zero(self):
        for item, field in [(self.old, "event"), (self.new, "ref"), (self.old, "cancellable"),
                            (self.old, "conclusion"), (self.jobs[2], "started_at"),
                            (self.jobs[5], "labels")]:
            with self.subTest(field=field):
                value = item.pop(field)
                result = self.analyze()
                self.assertTrue(result["unmodelled"])
                self.assertIsNone(result["replay_runner_minutes"])
                self.assertIsNone(result["potentially_freed_runner_minutes"])
                self.assertIsNone(result["heads"][0]["wait_saved_s"])
                item[field] = value
        self.jobs[2].update(never_started=True, started_at=None)
        self.assertEqual(self.analyze()["observed_known_runner_minutes"], 27)

    def test_head_specific_unknowns_preserve_runner_estimate(self):
        for needs in (None, [99], [5], [4]):
            with self.subTest(needs=needs):
                self.jobs[4]["needs"] = needs
                result = self.analyze()
                self.assertEqual(result["unmodelled"][0]["id"], 4)
                self.assertIsNone(result["heads"][0]["wait_saved_s"])
                self.assertEqual(result["heads"][1]["wait_saved_s"], 0)
                self.assertEqual(result["potentially_freed_runner_minutes"], 6)
        self.config["heads"][0]["required"] = None
        self.assertIsNone(self.analyze()["heads"][0]["wait_saved_s"])
        self.config["heads"][0]["required"] = [dict(workflow="ci", name="missing")]
        self.assertIsNone(self.analyze()["heads"][0]["wait_saved_s"])

    def test_incomplete_inventory_and_impossible_capacity(self):
        self.data["complete"] = False
        self.assertIsNone(self.analyze()["potentially_freed_runner_minutes"])
        self.data["complete"] = True
        self.config["pools"][0]["slots"] = 1
        self.assertIsNone(self.analyze()["heads"][0]["wait_saved_s"])
        self.config["pools"][0]["slots"] = 2
        self.old["pages"][0]["total_count"] += 1
        self.assertIsNone(self.analyze()["replay_runner_minutes"])

    def test_duplicate_pages_and_conflicting_policy(self):
        expected = self.analyze()
        copy = deepcopy(self.old)
        self.data["attempts"].append(copy)
        self.data["attempts"].reverse()
        self.assertEqual(self.analyze(), expected)
        copy["cancellable"] = False
        with self.assertRaises(ExportError):
            self.analyze()

    def test_offline_cli_in_empty_home(self):
        with tempfile.TemporaryDirectory() as home:
            cmd = [sys.executable, "-m", "metrics.check_pressure.superseded",
                   HERE / "pushes.json", HERE / "push_checks.json"]
            proc = subprocess.run(cmd, env={"HOME": home, "PYTHONNOUSERSITE": "1"},
                                  text=True, capture_output=True, check=True)
            self.assertEqual(json.loads(proc.stdout), self.analyze())
            self.assertEqual(list(Path(home).iterdir()), [])
