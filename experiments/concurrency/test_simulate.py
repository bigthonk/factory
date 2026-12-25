import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import simulate as sim

README = Path(__file__).with_name("README.md")


def small(**changes):
    """One reviewer, no randomness except durations of exactly 10 minutes, unless changed."""
    values = dict(
        sim.ASSUMPTIONS, horizon_minutes=100, tasks=3, reviewers=1, conflict_prone_percent=0,
        check_failure_percent=0, changes_requested_percent=0,
        minutes={kind: [10, 10] for kind in sim.ASSUMPTIONS["minutes"]},
    )
    values.update(changes)
    return values


class SimulationTests(unittest.TestCase):
    def test_hand_computed_queue(self):
        # Three changes arrive at minute 10. One reviewer lands them at 20, 30 and 40.
        row = sim.simulate(3, 1, small())
        self.assertEqual(row["accepted_issues"], 3)
        self.assertEqual([row[f"queue_wait_p{p}_minutes"] for p in (50, 90, 95)], [10, 20, 20])
        self.assertEqual(row["review_backlog_mean"], 0.3)
        self.assertEqual((row["review_backlog_peak"], row["review_backlog_end"]), (2, 0))
        self.assertEqual(row["worker_utilization_percent"], 10)
        self.assertEqual(row["reviewer_utilization_percent"], 30)
        self.assertEqual(row["cost_units"], 30 * 1 + 30 * 3)
        self.assertEqual(row["cost_units_per_accepted_issue"], 40)

    def test_conflicts_cost_rebases_but_only_in_a_shared_area(self):
        # All three share an area. Each landing makes the waiting changes stale.
        row = sim.simulate(3, 1, small(conflict_prone_percent=100, areas=1))
        self.assertEqual(row["accepted_issues"], 3)
        # The first landing sends two back. Both return together, so one goes back again.
        self.assertEqual(row["rebase_minutes"], 30)
        self.assertEqual(sim.simulate(3, 1, small())["rebase_minutes"], 0)
        serial = sim.simulate(1, 1, small(conflict_prone_percent=100, areas=1, tasks=1))
        self.assertEqual(serial["rebase_minutes"], 0)

    def test_approval_of_a_stale_change_does_not_land_it(self):
        # Two reviewers approve overlapping changes in the same minute. Only one lands.
        row = sim.simulate(2, 1, small(conflict_prone_percent=100, areas=1, tasks=2, reviewers=2))
        self.assertEqual(row["approved_reviews_lost_to_conflicts"], 1)
        self.assertEqual((row["accepted_issues"], row["rebase_minutes"]), (2, 10))

    def test_revision_of_a_stale_change_pays_for_its_rebase(self):
        # Both are reviewed at once. Task 0 lands, and task 1 is stale and needs changes.
        def fixed(seed, task, purpose, occurrence, size):
            return 0 if (task, purpose, occurrence) == (1, "changes", 0) else size - 1

        assumptions = small(conflict_prone_percent=100, areas=1, tasks=2, reviewers=2,
                            changes_requested_percent=50)
        with mock.patch.object(sim, "draw", fixed):
            row = sim.simulate(2, 1, assumptions)
            clipped = sim.simulate(2, 1, dict(assumptions, horizon_minutes=25))
        self.assertEqual((row["accepted_issues"], row["revision_minutes"], row["rebase_minutes"]), (2, 10, 10))
        self.assertEqual(row["cost_units"], 40 * 1 + 30 * 3)
        self.assertEqual((clipped["revision_minutes"], clipped["rebase_minutes"]), (0, 5))

    def test_review_limit_requests_adjudication(self):
        row = sim.simulate(1, 1, small(tasks=1, changes_requested_percent=100, horizon_minutes=500))
        self.assertEqual((row["awaiting_adjudication"], row["accepted_issues"]), (1, 0))
        self.assertEqual(row["revision_minutes"], 40)
        self.assertIsNone(row["cost_units_per_accepted_issue"])

    def test_failed_checks_retry_then_stop(self):
        row = sim.simulate(1, 1, small(tasks=1, check_failure_percent=100))
        self.assertEqual((row["abandoned"], row["retry_minutes"]), (1, 20))
        self.assertIsNone(row["queue_wait_p50_minutes"])

    def test_horizon_clips_work_and_keeps_waiting_changes(self):
        # At minute 25 one change has landed, one is under review and one has waited 15.
        row = sim.simulate(3, 1, small(horizon_minutes=25))
        self.assertEqual((row["accepted_issues"], row["unfinished"]), (1, 2))
        self.assertEqual(row["queue_wait_p95_minutes"], 15)
        self.assertEqual(row["reviewer_utilization_percent"], 60)

    def test_work_ending_at_the_horizon_counts(self):
        self.assertEqual(sim.simulate(3, 1, small(horizon_minutes=20))["accepted_issues"], 1)
        row = sim.simulate(3, 1, small(horizon_minutes=10))
        self.assertEqual((row["review_backlog_peak"], row["review_backlog_end"]), (3, 3))

    def test_every_task_has_one_outcome(self):
        names = ("accepted_issues", "awaiting_adjudication", "abandoned", "unfinished", "not_started")
        for workers in (1, 4, 8, 16, 64):
            for seed in range(1, 6):
                row = sim.simulate(workers, seed)
                self.assertEqual(sum(row[name] for name in names), sim.ASSUMPTIONS["tasks"])
                self.assertTrue(all(row[name] >= 0 for name in names))
                self.assertLessEqual(row["worker_utilization_percent"], 100)
                self.assertLessEqual(row["reviewer_utilization_percent"], 100)

    def test_inputs_match_across_worker_counts(self):
        # Record every draw. Any key drawn by two worker counts must give the same value.
        original, drawn = sim.draw, {}

        def record(*key):
            value = original(*key)
            drawn[workers][key] = value
            return value

        with mock.patch.object(sim, "draw", record):
            for workers in (4, 8, 16):
                drawn[workers] = {}
                sim.simulate(workers, 7)
        self.assertEqual(sim.make_workload(7, sim.ASSUMPTIONS), sim.make_workload(7, sim.ASSUMPTIONS))
        self.assertNotEqual(sim.make_workload(7, sim.ASSUMPTIONS), sim.make_workload(8, sim.ASSUMPTIONS))
        for more in (8, 16):
            shared = drawn[4].keys() & drawn[more].keys()
            self.assertGreater(len([key for key in shared if key[2] == "first"]), 100)
            self.assertTrue(all(drawn[4][key] == drawn[more][key] for key in shared))

    def test_percentile_uses_nearest_rank(self):
        self.assertEqual([sim.percentile([3, 1, 2, 4], p) for p in (0, 50, 75, 90)], [1, 2, 3, 4])
        self.assertIsNone(sim.percentile([], 50))

    def test_invalid_capacity(self):
        for workers, assumptions in ((0, small()), (1, small(reviewers=0))):
            with self.assertRaises(ValueError):
                sim.simulate(workers, 1, assumptions)


class ResultTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = sim.experiment()

    def test_sample_and_checksum_reproduce(self):
        self.assertEqual(sim.check(self.result), [])

    def test_check_detects_changes(self):
        self.assertEqual(len(sim.check(dict(self.result, seeds=[1]))), 1)
        with tempfile.TemporaryDirectory() as folder:
            altered = Path(folder, sim.SAMPLE.name)
            altered.write_bytes(sim.SAMPLE.read_bytes() + b"\n")
            with mock.patch.object(sim, "SAMPLE", altered):
                self.assertEqual(len(sim.check(self.result)), 2)

    def test_check_cannot_overwrite_the_sample(self):
        with tempfile.TemporaryDirectory() as folder:
            altered = Path(folder, sim.SAMPLE.name)
            altered.write_bytes(b"altered")
            with mock.patch.object(sim, "SAMPLE", altered), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    sim.main(["--check", "--output", str(altered)])
            self.assertEqual(altered.read_bytes(), b"altered")

    def test_result_is_labelled_as_a_prediction(self):
        self.assertEqual(self.result["result_type"], "simulated prediction")
        self.assertIsNone(self.result["observed_performance"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(sim.main(["--seeds", "2", "--check"]), 1)
        self.assertTrue(output.getvalue().startswith("SIMULATED PREDICTION"))

    def test_result_keeps_its_own_assumptions(self):
        settings = small()
        result = sim.experiment([3], [1], settings)
        settings["reviewers"] = 3
        settings["minutes"]["first"][0] = 5
        self.assertEqual(result["assumptions"], small())

    def test_seeds_without_a_value_stay_visible(self):
        self.assertEqual(sim.spread([None, 4])["seeds"], 1)
        self.assertIsNone(sim.spread([None])["mean"])
        # Too little time to land anything, so cost per accepted issue is unknown.
        self.assertIn("unknown", sim.table(sim.experiment([1], [1, 2], small(horizon_minutes=5))))

    def test_readme_shows_the_sample(self):
        sample = json.loads(sim.SAMPLE.read_text(encoding="utf-8"))
        self.assertIn(sim.table(sample), README.read_text(encoding="utf-8"))

    def test_backlog_of_tasks_never_runs_out(self):
        # Otherwise a plateau could mean too little work instead of too little review.
        for row in self.result["by_workers"].values():
            self.assertGreater(row["not_started"]["min"], 0)

    def test_review_capacity_sets_the_plateau(self):
        # README claims about finer steps and other pool sizes.
        steps = sim.experiment([4, 5, 6, 7, 8])["steps"]
        self.assertEqual([step["seeds_improved"] for step in steps[:2]], [20, 20])
        self.assertEqual([round(step["accepted_issue_gain"]["mean"], 1) for step in steps[2:]], [2.2, 0.2])
        gains = [
            sim.experiment(assumptions=dict(sim.ASSUMPTIONS, reviewers=count))["steps"][1]
            ["accepted_issue_gain"]["mean"] for count in (1, 2, 3, 4)
        ]
        self.assertEqual([round(gain, 1) for gain in gains], [-0.2, 1.9, 21.6, 88.3])


if __name__ == "__main__":
    unittest.main()
