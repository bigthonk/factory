import json
import os
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from metrics.check_pressure.annotations import report, unique_fields


SAMPLE = Path(__file__).parent / "fixtures" / "annotations.json"


class AnnotationTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(SAMPLE.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
        self.rows = self.data["checks"]
        self.jobs = {row["job_id"]: row for row in self.rows}

    def test_three_bases_duplicate_retry_pass_supersession_timeout_and_exit_only(self):
        result = report(self.data)
        self.assertEqual(result["common_cause"], "unverified")
        shared, other = result["observed_matches"]
        self.assertEqual((shared["line"], shared["affected_heads"]), (24, 3))
        self.assertEqual(shared["current_prs"], [1, 2, 3])
        self.assertEqual(shared["current_bases"], [c * 40 for c in "abc"])
        self.assertEqual((other["line"], other["current_prs"]), (41, [1]))
        self.assertEqual({e["job_id"]: e["state"] for e in shared["evidence"]},
                         {11: "retried", 12: "current", 21: "current", 31: "current",
                          41: "retried", 51: "superseded"})
        self.assertEqual(len(shared["evidence"]), 6)
        passed = next(e for e in shared["evidence"] if e["job_id"] == 41)
        self.assertEqual(passed["latest"]["conclusion"], "SUCCESS")
        self.assertTrue(passed["latest"]["url"].endswith("/job/42"))
        first = shared["earliest_known"]
        self.assertEqual(first["completed_at"], "2025-01-01T00:01:00+00:00")
        self.assertEqual(first["job_id"], 51)
        self.assertTrue(first["url"].endswith("/actions/runs/107/job/51"))
        self.assertEqual(result["coverage"], dict(complete=False, mapped_heads=6,
                         heads_with_checks=6, unique_jobs=9, failed_jobs=7, with_assertions=6))
        self.assertEqual([(g["job_id"], g["reason"]) for g in result["gaps"]],
                         [(61, "missing assertion detail")])
        self.rows.reverse()
        self.assertEqual(report(self.data), result)

    def single_job(self):
        row = self.jobs[21]
        self.data.update(checks=[row], heads=[self.data["heads"][1]])
        return row["checkRun"]

    def test_same_head_counts_once_across_jobs_and_repeated_annotations(self):
        check = self.single_job()
        annotations = check["annotations"]
        node, = annotations["nodes"]
        annotations.update(totalCount=5, nodes=[
            node, node, dict(node, normalized_failure="expect(results).toHaveCount(2)"),
            dict(node, location={"start": {"line": 24, "column": 10}}),
            dict(node, path="tests/other.spec.ts")])
        self.data["checks"].append(dict(self.jobs[21], job_id=22, checkRun=dict(check, name="web B")))
        result = report(self.data)
        self.assertTrue(result["coverage"]["complete"])
        self.assertEqual(len(result["observed_matches"]), 4)
        for match in result["observed_matches"]:
            self.assertEqual(match["affected_heads"], 1)
            self.assertEqual(len(match["evidence"]), 2)

    def test_only_rerun_job_replaced_even_when_attempt_order_differs_from_time(self):
        check = self.single_job()
        row = self.jobs[21]
        self.data["checks"].extend([
            dict(row, job_id=22, checkRun=dict(check, name="web B")),
            dict(row, job_id=23, run_attempt=2,
                 checkRun=dict(check, conclusion="SUCCESS", completedAt=None))])
        match, = report(self.data)["observed_matches"]
        self.assertEqual([e["job_id"] for e in match["evidence"] if e["state"] == "current"], [22])
        self.data["checks"].pop(1)
        match, = report(self.data)["observed_matches"]
        self.assertEqual(match["affected_heads"], 0)
        self.jobs[21]["checkRun"]["completedAt"] = None
        self.assertIsNone(report(self.data)["observed_matches"][0]["earliest_known"])

    def test_new_failed_attempt_with_missing_detail_does_not_reuse_old_assertion(self):
        self.jobs[12]["checkRun"].pop("annotations")
        result = report(self.data)
        self.assertEqual(result["observed_matches"][0]["current_prs"], [2, 3])
        self.assertIn("missing annotations", [g["reason"] for g in result["gaps"]])

    def test_unobserved_attempt_and_pending_rerun_limit_coverage(self):
        check = self.single_job()
        self.data["checks"].append(dict(self.jobs[21], job_id=22, run_attempt=3,
                                        checkRun=dict(check, conclusion=None)))
        result = report(self.data)
        self.assertEqual([g["reason"] for g in result["gaps"]],
                         ["missing run attempt", "unresolved check"])
        self.assertEqual(result["observed_matches"][0]["affected_heads"], 0)

    def test_empty_evidence_differs_from_no_failure(self):
        check = self.single_job()
        check.update(conclusion="SUCCESS")
        result = report(self.data)
        self.assertEqual(result["observed_matches"], [])
        self.assertTrue(result["coverage"]["complete"])
        self.data["complete"] = False
        self.assertFalse(report(self.data)["coverage"]["complete"])
        self.data["complete"] = True
        self.data["checks"] = []
        self.assertEqual(report(self.data)["gaps"], [dict(pr=2, reason="no checks on current head")])

    def test_truncated_or_mixed_connection_keeps_supported_evidence(self):
        annotations = self.single_job()["annotations"]
        annotations.update(totalCount=2)
        result = report(self.data)
        self.assertEqual(result["gaps"][0]["reason"], "incomplete annotations")
        self.assertEqual(result["observed_matches"][0]["affected_heads"], 1)
        annotations["nodes"].append(None)
        self.assertEqual(report(self.data)["gaps"][0]["reason"], "missing assertion detail")
        annotations["nodes"][1] = {"annotationLevel": "WARNING"}
        self.assertTrue(report(self.data)["coverage"]["complete"])
        annotations["pageInfo"] = {"hasNextPage": True}
        self.assertFalse(report(self.data)["coverage"]["complete"])

    def test_no_group_for_missing_or_generic_detail(self):
        nodes = self.single_job()["annotations"]["nodes"]
        node, = nodes
        for override in [dict(path="../other"), dict(location=None),
                         dict(location={"start": {"line": True}}),
                         dict(normalized_failure="Process completed with exit code 1."),
                         dict(normalized_failure="exit code: 2"), dict(normalized_failure=None),
                         dict(annotationLevel="NOTICE")]:
            with self.subTest(override=override):
                nodes[0] = dict(node, **override)
                result = report(self.data)
                self.assertEqual(result["observed_matches"], [])
                self.assertFalse(result["coverage"]["complete"])

    def test_unknown_merge_checkout_and_unmapped_pr_never_count_as_current(self):
        self.data["parents"] = {}
        self.data["heads"].pop(1)
        result = report(self.data)
        self.assertEqual(result["observed_matches"][0]["current_prs"], [1])
        self.assertEqual([g["reason"] for g in result["gaps"]],
                         ["unmapped PR", "unverified checkout", "missing assertion detail"])

    def test_earliest_uses_absolute_time_and_ignores_unknown_times(self):
        self.jobs[51]["checkRun"]["completedAt"] = "unknown"
        self.jobs[21]["checkRun"]["completedAt"] = "2025-01-01T01:00:01+01:00"
        result = report(self.data)
        self.assertEqual(result["observed_matches"][0]["earliest_known"]["job_id"], 21)
        self.assertIn("missing completion time", [g["reason"] for g in result["gaps"]])

    def test_reject_conflicting_deliveries_run_identity_attempt_and_scope(self):
        expected = report(self.data)
        self.rows.append(dict(self.jobs[21], repository=self.data["repository"]))
        self.assertEqual(report(self.data), expected)
        for change in [dict(run_id=100), dict(job_id=22, run_attempt=2, pr=1),
                       dict(job_id=22), dict(repository="other/widget")]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                report(dict(self.data, checks=self.rows + [dict(self.jobs[21], **change)]))

    def test_cli_does_not_print_raw_details_or_input_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"

            def run():
                return subprocess.run([sys.executable, "-m", "metrics.check_pressure.annotations",
                                       str(path)], env=dict(os.environ, HOME=directory),
                                      capture_output=True, text=True)

            data = deepcopy(self.data)
            data["checks"][0]["checkRun"]["annotations"]["nodes"][0]["rawDetails"] = "omit-this"
            data["checks"].pop(1)
            path.write_text(json.dumps(data), encoding="utf-8")
            result = run()
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout), report(self.data))
            path.write_text('{"omit-this": 1, "omit-this": 2}', encoding="utf-8")
            result = run()
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("omit-this", result.stderr)
