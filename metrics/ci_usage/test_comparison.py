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
FILES = (HERE / "before.json", HERE / "after.json")


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        self.before, self.after = [json.loads(path.read_text(encoding="utf-8")) for path in FILES]
        self.editorial = self.after["attempts"][0]
        self.page = self.editorial["pages"][0]
        self.jobs = self.page["jobs"]

    def groups(self):
        return ci_usage.compare(self.before, self.after)["groups"]

    def test_editorial_matches_across_display_rename(self):
        old = self.before["attempts"][0]
        self.assertNotEqual(old["name"], self.editorial["name"])
        group = self.groups()[0]
        self.assertEqual(group["before"]["means"],
                         dict(runner_s=1860, classifier_s=0, required_s=1870))
        after = group["after"]
        self.assertEqual(after["means"], dict(runner_s=90, classifier_s=20, required_s=90))
        self.assertEqual((after["cancelled_jobs"], after["cancelled_s"]), (1, 10))
        self.assertEqual(group["modeled"], dict(
            gross_per_run_s=1790, classifier_delta_s=20, net_per_run_s=1770,
            net_total_s=1770, required_saved_per_run_s=1780))

    def test_parallel_inspector_full_regression_and_queued_only(self):
        _, inspector, full, queued = self.groups()
        self.assertEqual(inspector["route"], "Inspector")
        self.assertEqual(inspector["modeled"]["net_per_run_s"], 580)
        self.assertEqual(inspector["modeled"]["required_saved_per_run_s"], 280)
        self.assertEqual(full["modeled"]["gross_per_run_s"], 0)
        self.assertEqual(full["modeled"]["net_per_run_s"], -20)
        for side in ("before", "after"):
            self.assertEqual(queued[side]["pending"], 1)
            self.assertEqual(queued[side]["eligible"], 0)
            self.assertIsNone(queued[side]["means"]["runner_s"])
        self.assertIsNone(queued["modeled"])

    def test_matching_requires_every_dimension(self):
        for field in ci_usage.MATCH:
            with self.subTest(field=field):
                previous = self.editorial[field]
                self.editorial[field] = "different"
                groups = self.groups()
                self.assertIsNone(groups[0]["modeled"])
                self.assertIsNone(next(g for g in groups if g[field] == "different")["modeled"])
                self.editorial[field] = previous

    def test_no_estimate_from_missing_or_unfinished_evidence(self):
        for record, field, value in (
                (self.before, "complete", False), (self.after, "complete", None),
                (self.editorial, "status", "in_progress"), (self.editorial, "status", None),
                (self.editorial, "conclusion", "failure"), (self.editorial, "route", None),
                (self.editorial, "workflow_version", None), (self.editorial, "change_class", None),
                (self.editorial, "required_checks", []), (self.editorial, "required_checks", ["absent"]),
                (self.editorial, "classifier_jobs", None), (self.editorial, "classifier_jobs", ["absent"]),
                (self.editorial, "pages", []), (self.page, "total_count", 4),
                (self.page, "total_count", None), (self.page, "total_count", 2),
                (self.jobs[0], "completed_at", None), (self.jobs[1], "conclusion", "skipped"),
                (self.jobs[1], "started_at", self.before["start"]),
                (self.jobs[1], "completed_at", self.after["start"]),
                (self.jobs[2], "started_at", None), (self.jobs[2], "status", "queued"),
                (self.jobs[2], "conclusion", None)):
            with self.subTest(field=field, value=value), patch.dict(record, {field: value}):
                groups = self.groups()
                self.assertTrue(all(g["modeled"] is None for g in groups
                                    if g["change_class"] in ("docs", None)))

    def test_missing_match_data_on_both_sides_cannot_match(self):
        for data in (self.before, self.after):
            del data["attempts"][0]["route"]
        group = self.groups()[0]
        self.assertIsNone(group["modeled"])
        self.assertIn("missing match data", group["after"]["attempts"][0]["excluded"])

    def test_multiple_required_checks_include_queue_and_last_finish(self):
        self.editorial["required_checks"].append("review")
        self.page["total_count"] += 1
        job = dict(self.jobs[1], name="review", id=214, completed_at="2025-01-02T00:02:00Z")
        self.jobs.append(job)
        self.assertEqual(self.groups()[0]["after"]["means"]["required_s"], 120)
        job.update(name="gate", conclusion="cancelled")
        self.editorial["required_checks"].remove("review")
        self.assertIsNone(self.groups()[0]["modeled"])

    def test_zero_execution_needs_evidence(self):
        self.jobs[2].update(started_at=None, never_started=True)
        after = self.groups()[0]["after"]
        self.assertEqual((after["means"]["runner_s"], after["cancelled_s"]), (80, 0))
        del self.jobs[2]["never_started"]
        self.jobs[2].update(conclusion="skipped")
        self.assertEqual(self.groups()[0]["after"]["means"]["runner_s"], 80)

    def test_cancelled_run_and_retry_keep_cost_but_do_not_create_savings(self):
        for edit in (dict(conclusion="cancelled"), dict(run_attempt=2)):
            with self.subTest(edit=edit), patch.dict(self.editorial, edit):
                group = self.groups()[0]
                self.assertEqual(group["after"]["runner_s"], 90)
                self.assertEqual(group["after"]["eligible"], 0)
                self.assertIsNone(group["modeled"])

    def test_size_and_means_exclude_pending_and_replayed_attempts(self):
        second = copy.deepcopy(self.editorial)
        second["run_id"] = 25
        jobs = second["pages"][0]["jobs"]
        for job in jobs:
            job["id"] += 100
        jobs[1]["completed_at"] = "2025-01-02T00:02:30Z"
        queued = self.after["attempts"][-1]
        queued["change_class"] = "docs"
        self.after["attempts"] += [second, copy.deepcopy(second)]
        group = self.groups()[0]
        self.assertEqual(group["after"]["eligible"], 2)
        self.assertEqual(group["after"]["pending"], 1)
        self.assertEqual(group["after"]["means"]["runner_s"], 120)
        self.assertEqual(group["modeled"]["net_total_s"], (1860 - 120) * 2)

    def test_conflicting_annotations_or_cross_window_replays_rejected(self):
        self.after["attempts"].append(dict(self.editorial, route="full"))
        with self.assertRaisesRegex(ValueError, "conflicting comparison"):
            self.groups()
        self.after["attempts"].pop()
        self.editorial["run_id"] = 11
        with self.assertRaisesRegex(ValueError, "both windows"):
            self.groups()

    def test_replayed_job_lists_are_order_independent_but_must_agree(self):
        self.editorial["required_checks"].append("classify")
        self.editorial["classifier_jobs"].append("gate")
        expected = self.groups()
        duplicate = copy.deepcopy(self.editorial)
        duplicate["required_checks"].reverse()
        duplicate["classifier_jobs"].reverse()
        self.after["attempts"].append(duplicate)
        self.assertEqual(self.groups(), expected)
        duplicate["classifier_jobs"].clear()
        with self.assertRaisesRegex(ValueError, "conflicting comparison"):
            self.groups()

    def test_disjoint_half_open_windows(self):
        self.after["start"] = self.before["start"]
        with self.assertRaisesRegex(ValueError, "non-overlapping"):
            self.groups()
        self.after["start"] = self.before["end"]
        self.editorial["requested_at"] = self.after["end"]
        self.assertIsNone(self.groups()[0]["modeled"])

    def test_empty_windows_do_not_imply_zero_savings(self):
        self.before["attempts"].clear()
        self.assertTrue(all(group["modeled"] is None for group in self.groups()))
        self.after["attempts"].clear()
        self.assertEqual(self.groups(), [])

    def test_offline_cli(self):
        command = [sys.executable, str(HERE / "ci_usage.py"), "--compare", *map(str, FILES)]
        home = os.environ["HOME"]
        output = subprocess.check_output(command, cwd=home, text=True)
        self.assertIn("net -20.00", output)
        self.assertIn("Modeled net total (s): 1770.00", output)
        self.assertIn(self.before["start"], output)
        self.assertIn(self.after["end"], output)
        self.assertIn("Savings unavailable", output)
        output = subprocess.check_output(command + ["--json"], cwd=home, text=True)
        self.assertEqual(json.loads(output)["groups"], self.groups())
