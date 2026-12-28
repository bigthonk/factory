import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from operations.github_coverage.report import replay


SAMPLE = Path(__file__).with_name("sample.json").read_text(encoding="utf-8")


class CoverageTest(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(SAMPLE)
        self.snapshots = self.data["snapshots"]
        self.initial, self.outage, self.partial, self.recovery = [
            snapshot["reads"]["p1"] for snapshot in self.snapshots
        ]

    def test_outage_partial_second_page_and_recovery(self):
        reports = replay(self.data)
        self.assertEqual([r["gaps"] for r in reports], [0, 1, 1, 0])
        rows = [r["repositories"]["p1"] for r in reports]
        self.assertEqual([r["check_runs"]["verdict"] for r in rows],
                         ["pending", "passed", "passed", "passed"])
        self.assertEqual(rows[1]["check_runs"]["age_s"], 5)
        runs = [r["workflow_runs"] for r in rows]
        self.assertEqual([r["coverage"] for r in runs],
                         ["complete", "rate_limited", "incomplete", "complete"])
        self.assertEqual([r["queued_runs"] for r in runs], [1, None, None, 0])
        self.assertEqual([r["missing"] for r in runs], [0, None, 1, 0])
        self.assertEqual(runs[1]["observed_at"], 118)
        self.assertEqual(runs[1]["last_complete"]["age_s"], 20)
        self.assertEqual(runs[2]["last_complete"]["age_s"], 100)
        self.assertEqual(runs[2]["last_complete"]["failure_ids"], [8])
        self.assertEqual(runs[2]["failure_ids"], [9])
        self.assertEqual(runs[2]["failures_during_gap"], [
            dict(id=9, first_seen=200, first_age_s=0, last_seen=200, last_age_s=0)])
        self.assertEqual(runs[2]["queued_ids"], [10])
        self.assertEqual(runs[3]["failure_ids"], [8, 9])
        self.assertEqual(reports[1]["recovery"], dict(
            repository="p1", endpoint="workflow_runs", page=1, not_before=190))
        self.assertEqual(reports[2]["recovery"], dict(
            repository="p1", endpoint="workflow_runs", page=1, not_before=200))
        self.assertIsNone(reports[3]["recovery"])

    def test_repeated_failures_retain_first_sighting_without_recounting_baseline(self):
        failures = [dict(id=i, status="completed", conclusion="failure") for i in (8, 9)]
        page = dict(page=1, status=200, end=False, body=dict(total_count=3, workflow_runs=failures))
        self.snapshots.insert(3, dict(through=210, reads={"p1": {
            "workflow_runs": dict(at=210, pages=[page])}}))
        row = replay(self.data)[3]["repositories"]["p1"]["workflow_runs"]
        self.assertEqual(row["last_complete"]["failure_ids"], [8])
        self.assertEqual(row["failure_ids"], [8, 9])
        self.assertEqual(row["failures_during_gap"], [
            dict(id=9, first_seen=200, first_age_s=10, last_seen=210, last_age_s=0)])

    def test_history_is_scoped_and_missing_read_does_not_refresh_it(self):
        self.data["repositories"]["p2"] = self.data["repositories"]["p1"].copy()
        self.snapshots[-1]["reads"] = {"p2": self.recovery}
        report = replay(self.data)[-1]
        self.assertEqual((report["gaps"], report["endpoints"]), (2, 4))
        old = report["repositories"]["p1"]["workflow_runs"]
        self.assertEqual(old["coverage"], "unobserved")
        self.assertIsNone(old["observed_at"])
        self.assertEqual(old["last_complete"]["age_s"], 140)
        self.assertEqual(old["failures_during_gap"], [
            dict(id=9, first_seen=200, first_age_s=40, last_seen=200, last_age_s=40)])
        self.assertEqual(report["repositories"]["p2"]["workflow_runs"]["queued_runs"], 0)
        self.assertNotIn("last_complete", replay(self.data)[1]["repositories"]["p2"]["workflow_runs"])

    def test_forbidden_then_partial_then_confirmed_empty(self):
        self.outage["workflow_runs"]["pages"] = [dict(page=1, status=403)]
        self.recovery["workflow_runs"]["pages"] = [
            dict(page=1, status=200, end=True, body=dict(total_count=0, workflow_runs=[]))
        ]
        _, denied, partial, empty = replay(self.data)
        self.assertIsNone(denied["recovery"])
        self.assertEqual(partial["recovery"], dict(
            repository="p1", endpoint="workflow_runs", page=1, not_before=200))
        row = denied["repositories"]["p1"]["workflow_runs"]
        self.assertEqual(row["coverage"], "forbidden")
        self.assertIsNone(row["queued_runs"])
        self.assertEqual(row["last_complete"]["failure_ids"], [8])
        row = empty["repositories"]["p1"]["workflow_runs"]
        self.assertEqual(row["coverage"], "confirmed_empty")
        self.assertEqual(row["queued_runs"], 0)
        self.assertNotIn("last_complete", row)

    def test_transport_failure_after_denial_does_not_prove_access(self):
        self.outage["workflow_runs"]["pages"] = [dict(page=1, status=403)]
        self.partial["workflow_runs"]["pages"] = [dict(page=1, status=503)]
        self.assertIsNone(replay(self.data)[2]["recovery"])

    def test_literal_queue_status_and_retry_hint_on_success(self):
        page = self.initial["workflow_runs"]["pages"][0]
        page["body"]["workflow_runs"][1]["status"] = "waiting"
        page["headers"] = {"retry-after": "60"}
        self.initial["check_runs"]["pages"] = [dict(page=1, status=503)]
        first = replay(self.data)[0]
        self.assertEqual(first["repositories"]["p1"]["workflow_runs"]["queued_runs"], 0)
        self.assertEqual(first["recovery"]["not_before"], 160)

    def test_partial_green_cannot_clear_a_failed_head(self):
        check = self.initial["check_runs"]["pages"][0]["body"]["check_runs"][0]
        check.update(status="completed", conclusion="failure")
        self.outage["check_runs"]["pages"][0]["body"]["total_count"] = 2
        self.partial["check_runs"]["pages"][0]["body"].update(total_count=0, check_runs=[])
        first, second, third, _ = replay(self.data)
        self.assertEqual(first["repositories"]["p1"]["check_runs"]["verdict"], "failed")
        row = second["repositories"]["p1"]["check_runs"]
        self.assertEqual(row["verdict"], "unknown")
        self.assertEqual(row["last_complete"]["failure_ids"], [1])
        self.assertEqual(third["repositories"]["p1"]["check_runs"]["verdict"], "missing")

    def test_no_false_empty_or_complete(self):
        first, second = self.partial["workflow_runs"]["pages"]
        second["end"] = True
        for pages in (
            [dict(page=1, status=200, end=True, body=dict(total_count=0))],
            [dict(page=1, status=200, body=dict(total_count=0, workflow_runs=[]))],
            [dict(page=1, status=200, end=True, body=dict(workflow_runs=[]))],
            [dict(page=2, status=200, end=True, body=dict(total_count=0, workflow_runs=[]))],
            [first, second], [first, dict(page=2, status=503)],
            [first, dict(second, body=dict(total_count=2, workflow_runs=[]))],
            [first, dict(first, page=2, end=True)],
        ):
            with self.subTest(pages=pages):
                self.partial["workflow_runs"]["pages"] = pages
                row = replay(self.data)[2]["repositories"]["p1"]["workflow_runs"]
                self.assertEqual(row["coverage"], "incomplete")
                self.assertIsNone(row["queued_runs"])

    def test_one_plan_honors_shared_quota_across_snapshots(self):
        self.outage["check_runs"]["pages"] = [dict(page=1, status=429, headers={
            "retry-after": "Thu, 01 Jan 1970 00:05:00 GMT"})]
        _, limited, later, _ = replay(self.data)
        self.assertEqual(limited["recovery"], dict(
            repository="p1", endpoint="check_runs", page=1, not_before=300))
        self.assertEqual(later["recovery"]["not_before"], 300)
        self.outage["check_runs"]["pages"] = [dict(page=1, status=429)]
        self.outage["workflow_runs"]["pages"] = [dict(page=1, status=403)]
        self.assertEqual(replay(self.data)[1]["recovery"]["not_before"], 175)

    def test_throttled_second_page_preserves_first(self):
        self.partial["workflow_runs"]["pages"][1] = dict(
            page=2, status=403, body=dict(message="secondary rate limit"))
        report = replay(self.data)[2]
        row = report["repositories"]["p1"]["workflow_runs"]
        self.assertEqual((row["seen"], row["missing"]), (1, 2))
        self.assertEqual(row["queued_ids"], [10])
        self.assertEqual(report["recovery"]["not_before"], 260)

    def test_exhausted_success_delays_recovery_in_another_repository(self):
        self.data["repositories"]["p2"] = dict(pr=3, head="b" * 40)
        self.initial["check_runs"]["pages"][0]["headers"] = {
            "x-ratelimit-remaining": "0", "x-ratelimit-reset": "400"}
        self.snapshots[0]["reads"]["p2"] = {
            "workflow_runs": dict(at=95, pages=[dict(page=1, status=0)])}
        first = replay(self.data)[0]
        self.assertEqual(first["repositories"]["p1"]["check_runs"]["coverage"], "complete")
        self.assertEqual(first["recovery"], dict(
            repository="p2", endpoint="workflow_runs", page=1, not_before=400))

    def test_matched_total_without_a_whole_traversal_still_has_a_gap(self):
        first, last = self.recovery["workflow_runs"]["pages"]
        for page in [dict(last, page=3), dict(last, end=False), dict(last, end=None)]:
            self.recovery["workflow_runs"]["pages"] = [first, page]
            row = replay(self.data)[-1]["repositories"]["p1"]["workflow_runs"]
            self.assertEqual((row["seen"], row["expected"]), (3, 3))
            self.assertEqual(row["coverage"], "incomplete")
            self.assertIsNone(row["missing"])
            self.assertIsNone(row["queued_runs"])

    def test_invalid_scope_time_and_conflicting_ids(self):
        with self.assertRaises(ValueError):
            replay(dict(self.data, repositories={"p2": self.data["repositories"]["p1"]}))
        self.outage["check_runs"]["at"] = 121
        with self.assertRaises(ValueError):
            replay(self.data)
        self.outage["check_runs"]["at"] = 115
        self.partial["workflow_runs"]["pages"][1]["body"]["workflow_runs"][0]["id"] = 10
        with self.assertRaises(ValueError):
            replay(self.data)

    def test_cli_replays_samples_and_rejects_invalid_input_without_echo(self):
        with tempfile.TemporaryDirectory() as home:
            runtime = {key: os.environ[key] for key in ("PATH", "LD_LIBRARY_PATH", "SystemRoot")
                       if key in os.environ}
            rollup = Path(__file__).with_name("rollup.json").read_text(encoding="utf-8")
            for source in [SAMPLE, rollup, SAMPLE.replace("a" * 40, "b" * 40, 1),
                           SAMPLE.replace('"pr": 7', '"pr": 7, "pr": 8')]:
                proc = subprocess.run(
                    [sys.executable, "-m", "operations.github_coverage.report"],
                    env={**runtime, "HOME": home, "PYTHONNOUSERSITE": "1"},
                    input=source, text=True, capture_output=True)
                if source in (SAMPLE, rollup):
                    self.assertEqual(proc.returncode, 0)
                    self.assertEqual(json.loads(proc.stdout), replay(json.loads(source)))
                else:
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(proc.stdout, "")
                    self.assertEqual(proc.stderr.strip(), "invalid coverage export")
