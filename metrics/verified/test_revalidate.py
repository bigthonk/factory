"""Synthetic replay of the acceptance report with a newer workflow inventory."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from integrations.github.failure_ownership import attempts
from metrics.verified import report, revalidate


class RevalidationTests(unittest.TestCase):
    def setUp(self):
        self.history = json.loads((report.FIXTURES / "report.json").read_text())
        self.proofs = json.loads((report.FIXTURES / "proofs.json").read_text())
        self.workflow = json.loads((report.FIXTURES / "workflow.json").read_text())
        self.jobs = self.workflow["jobs"]

    def result(self, *extra):
        return revalidate.build(self.history, self.proofs, [self.workflow, *extra])

    def first(self, *extra):
        return next(row for row in self.result(*extra)["issues"]
                    if row["repository"] == "example/widgets" and row["issue"] == 1)

    def test_before_and_after_same_historical_cohort(self):
        saved = deepcopy(self.history)
        baseline = dict(self.workflow, jobs=[j for j in self.jobs if j["run_attempt"] == 1])
        before = revalidate.build(self.history, self.proofs, [baseline])
        self.assertEqual(before["current"], dict(still_verified=4, reopened=0, pending=0,
                                                 insufficient_coverage=5))
        after = self.result()
        self.assertEqual(after["historical"], dict(as_of=self.history["as_of"], accepted_issues=9))
        self.assertEqual(after["historical"], before["historical"])
        self.assertEqual(after["current"], dict(still_verified=1, reopened=1, pending=1,
                                                insufficient_coverage=6))
        self.assertEqual(self.history, saved)
        rows = {(r["repository"], r["issue"]): r["state"] for r in after["issues"]}
        self.assertEqual(rows["example/widgets", 1], "reopened")
        self.assertEqual(rows["example/gadgets", 1], "insufficient_coverage")
        self.assertEqual(rows["example/widgets", 3], "pending")
        self.assertEqual(rows["example/widgets", 5], "still_verified")  # Optional shard failed.
        self.assertEqual(rows["example/widgets", 7], "insufficient_coverage")

    def test_repair_elsewhere_does_not_erase_failure(self):
        check, = self.first()["checks"]
        self.assertEqual(check["original"], dict(job_id=1001, run_attempt=1, outcome="success"))
        self.assertEqual(check["current"], dict(job_id=81, run_attempt=2, outcome="failure"))
        self.assertEqual(check["revision"], "a" * 40)
        self.assertEqual(self.jobs[2]["conclusion"], "success")
        self.assertNotEqual(self.jobs[2]["revision"], check["revision"])
        self.jobs.pop(2)
        self.assertEqual(self.first()["checks"], [check])

    def test_latest_attempt_wins_over_file_order_job_id_and_redelivery(self):
        self.jobs.insert(0, dict(self.jobs[0], job_id=2, run_attempt=3))
        expected = self.result()
        self.assertEqual(self.first()["state"], "still_verified")
        self.jobs[:] = self.jobs[::-1] * 2
        self.assertEqual(self.result(), expected)

    def test_proof_binds_the_exact_acceptance_and_complete_set(self):
        for edit in [dict(evidence="other"), dict(accepted_at="2026-01-01T00:00:00Z"),
                     dict(repository="example/gadgets"), dict(complete=1), dict(required=[])]:
            with self.subTest(edit=edit):
                original = self.proofs[0]
                self.proofs[0] = dict(original, **edit)
                self.assertEqual(self.first()["reason"], "missing_or_incomplete_proof")
                self.proofs[0] = original

    def test_unrelated_or_unconfirmed_attempt_is_never_a_result(self):
        for edit in [dict(workflow_id=8), dict(revision="f"*40), dict(tested_revision="b"*40),
                     dict(name="browser (Small)"), dict(run_id=999), dict(job_id=81),
                     dict(run_attempt=2)]:
            with self.subTest(edit=edit):
                required = self.proofs[0]["required"]
                original = required[0]
                required[0] = dict(original, **edit)
                self.assertEqual(self.first()["state"], "insufficient_coverage")
                required[0] = original
        self.workflow["repository"] = "example/gadgets"
        self.assertEqual(self.first()["checks"][0]["reason"], "missing_workflow")

    def test_coverage_gaps_do_not_fall_back_to_a_pass_or_reopen(self):
        original, rerun = self.jobs[:2]
        for changed in [
            [original, dict(rerun, run_attempt=10**10)],
            [original, dict(rerun, name="optional")],
            [original, dict(rerun, tested_revision=None)],
            [original, dict(rerun, tested_revision="d"*40)],
            [original, dict(rerun, revision="d"*40)],
            [original, dict(rerun, repository="example/gadgets")],
            [original, dict(rerun, run_attempt=True)],
            [original, rerun, dict(rerun, conclusion="success")],
            [original, rerun, dict(rerun, job_id=88)],
            [dict(original, conclusion="failure"), rerun],
        ]:
            with self.subTest(changed=changed):
                self.workflow["jobs"] = changed
                self.assertEqual(self.first()["state"], "insufficient_coverage")
        self.workflow.update(jobs=self.jobs, complete=False)
        self.assertEqual(self.first()["state"], "insufficient_coverage")

        self.workflow["complete"] = True
        self.jobs[1]["tested_revision"] = "d" * 40
        check, = self.first()["checks"]
        self.assertEqual(check["state"], "insufficient_coverage")
        self.assertIsNone(check["current"])
        self.assertEqual(check["unmatched_job"], dict(job_id=81, run_attempt=2))

    def test_multiple_required_jobs_show_each_result_and_count_issue_once(self):
        gate = dict(self.jobs[0], name="gate", kind="aggregate", job_id=21)
        del gate["tested_revision"]
        self.proofs[0]["required"].append(dict(gate, workflow_id=8))
        rerun = dict(gate, run_attempt=2, job_id=22, status="queued", conclusion=None)
        other = dict(self.workflow, workflow_id=8, jobs=[gate, rerun])
        row = self.first(other)
        self.assertEqual(row["state"], "reopened")
        self.assertEqual([c["state"] for c in row["checks"]], ["reopened", "pending"])
        self.jobs[1]["conclusion"] = "success"
        self.assertEqual(self.first()["state"], "insufficient_coverage")
        self.assertEqual(self.first(other)["state"], "pending")
        rerun.update(status="completed", conclusion="success")
        self.assertEqual(self.result(other)["current"]["still_verified"], 2)

    def test_active_requires_positive_evidence(self):
        for status, conclusion, state in [
            ("queued", None, "pending"), ("in_progress", None, "pending"),
            ("queued", "success", "insufficient_coverage"),
            ("completed", None, "insufficient_coverage"),
            ("completed", "skipped", "insufficient_coverage"),
            ("completed", "cancelled", "insufficient_coverage"),
        ]:
            with self.subTest(status=status, conclusion=conclusion):
                self.jobs[1].update(status=status, conclusion=conclusion)
                self.assertEqual(self.first()["state"], state)

    def test_same_name_digest_as_attempts_no_raw_job_fields(self):
        self.jobs[1].update(log="hidden", url="hidden", path="hidden")
        with tempfile.TemporaryDirectory() as directory:
            chronology = attempts.analyze(self.workflow, Path(directory))["chronology"]
        match = next(h for h in chronology["histories"] if h["run_id"] == 101)
        self.assertEqual(self.first()["checks"][0]["name_digest"], match["name_digest"])
        result = json.dumps(self.result())
        self.assertNotIn("hidden", result)
        self.assertNotIn("browser (small)", result)

    def test_reject_ambiguous_inputs(self):
        with self.assertRaises(ValueError):
            self.result(self.workflow)
        with self.assertRaises(ValueError):
            revalidate.build(self.history, self.proofs * 2, [])
        self.proofs[0]["required"][0]["conclusion"] = "failure"
        with self.assertRaises(ValueError):
            self.result()

    def test_cli_reads_report_and_explicit_inputs_only(self):
        def run(*files):
            return subprocess.run([sys.executable, "-m", "metrics.verified.revalidate",
                                   report.FIXTURES / "report.json", *files],
                                  capture_output=True, text=True)

        proofs = report.FIXTURES / "proofs.json"
        result = run(proofs, report.FIXTURES / "workflow.json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.result())
        self.assertEqual(json.loads(run(proofs).stdout)["current"]["insufficient_coverage"], 9)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "untrusted.json"
            path.write_text('{"hidden":1,"hidden":2}')
            bad = run(proofs, path)
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(bad.stdout, "")
        self.assertNotIn("hidden", bad.stderr)
        self.assertNotIn(directory, bad.stderr)


if __name__ == "__main__":
    unittest.main()
