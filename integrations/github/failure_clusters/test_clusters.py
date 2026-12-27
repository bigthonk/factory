"""Offline checks with invented jobs and a disposable CLI environment."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from clusters import analyze


HERE = Path(__file__).resolve().parent


class ClusterTests(unittest.TestCase):
    def setUp(self):
        self.export = json.loads((HERE / "sample.json").read_text(encoding="utf-8"))
        self.jobs = self.export["jobs"]
        self.first = self.jobs[0]

    def report(self, *jobs):
        return analyze({"complete": True, "jobs": list(jobs)}, show_signatures=True)

    def test_replay(self):
        result = self.report(*self.jobs)
        candidate, = result["candidates"]
        self.assertEqual(candidate["revisions"], [c * 40 for c in "abc"])
        self.assertEqual(candidate["signature"], {
            "project": "chromium", "suite": ("Homepage",), "test": "Back returns to search",
            "file": "tests/home.spec.ts", "line": 24, "column": 9,
            "assertion": "expect(locator).toBeVisible()", "expected": "Expected: visible",
            "locator": "getByRole('button', { name: 'Back' })",
        })
        a, b, c = candidate["failed_jobs"]
        self.assertEqual([(r["run_id"], r["job_id"]) for r in (a, b, c)],
                         [(101, 11), (102, 12), (103, 13)])
        self.assertEqual(a["later_successes"], [])
        self.assertEqual(c["later_successes"], [])
        self.assertEqual(b["later_successes"], [
            dict(run_id=102, job_id=17, run_attempt=2, revision="b" * 40)])
        self.assertEqual(result["cause"], "unknown")
        self.assertEqual(result["flakiness"], "unknown")
        separate, = result["single_revision"]
        self.assertEqual(separate["signature"]["line"], 41)
        self.assertEqual(separate["failed_jobs"][0]["job_id"], 14)
        self.assertEqual([row["job_id"] for row in result["aggregate_failures"]], [16])
        self.assertEqual([row["job_id"] for row in result["gaps"]], [15])
        self.assertEqual(result["coverage"], "partial")

    def test_identity_fields_stay_distinct(self):
        for old, new in [("chromium", "webkit"), ("Homepage", "Cart"),
                         ("returns to search", "opens favorites"), ("Back'", "Next'"),
                         ("toBeVisible", "not.toBeVisible"), ("visible", "hidden"),
                         ("tests/", "more/tests/"), ("24:9", "24:12")]:
            with self.subTest(changed=old):
                other = dict(self.jobs[1], log=self.first["log"].replace(old, new))
                result = self.report(self.first, other)
                self.assertEqual(result["candidates"], [])
                self.assertEqual(len(result["single_revision"]), 2)
                self.assertEqual(result["coverage"], "complete")

    def test_duplicate_job_and_multiple_retries_do_not_create_a_shared_failure(self):
        log = self.first["log"]
        self.first["log"] += "Retry #1 ──\n" + log.split("\n", 1)[1]
        again = dict(self.first, job_id=21, run_attempt=2)
        result = self.report(self.first, self.first, again)
        self.assertEqual(result["candidates"], [])
        group, = result["single_revision"]
        self.assertEqual(len(group["failed_jobs"]), 2)
        self.assertEqual(result["gaps"], [])

    def test_only_a_later_success_for_the_same_job_counts(self):
        failure = dict(self.jobs[1], run_attempt=3)
        success = dict(self.jobs[-1], run_attempt=4)
        for change in (dict(run_id=500), dict(revision="f" * 40), dict(name="other"),
                       dict(kind="aggregate"), dict(run_attempt=3), dict(run_attempt=2)):
            with self.subTest(change=change):
                result = self.report(dict(success, **change), failure)
                group, = result["single_revision"]
                self.assertEqual(group["failed_jobs"][0]["later_successes"], [])

    def test_order_does_not_matter(self):
        self.assertEqual(self.report(*self.jobs), self.report(*reversed(self.jobs)))

    def test_missing_evidence_differs_from_a_negative_result(self):
        self.assertEqual(self.report(self.first)["coverage"], "complete")
        self.assertEqual(analyze({"jobs": []})["coverage"], "partial")
        for change in (dict(revision=None), dict(run_attempt=True), dict(kind=None),
                       dict(conclusion="cancelled"), dict(log=None), dict(log_complete=False),
                       dict(log_complete=1), dict(log="build failed"),
                       dict(log=self.jobs[4]["log"]), dict(log=self.first["log"].replace(
                           "build-1/tests/home", "build-1/tests/other"))):
            with self.subTest(change=change):
                result = self.report(dict(self.first, **change))
                self.assertEqual(result["coverage"], "partial")
                self.assertEqual(result["gaps"][0]["job_id"], 11)
                self.assertEqual(result["single_revision"], [])
                self.assertEqual(result["candidates"], [])

    def test_partial_block_cannot_borrow_a_frame(self):
        self.first["log"] = self.jobs[4]["log"] + self.jobs[3]["log"]
        result = self.report(self.first)
        self.assertEqual(result["coverage"], "partial")
        group, = result["single_revision"]
        self.assertEqual(group["signature"]["line"], 41)

    def test_locator_diagnostics_belong_to_the_assertion(self):
        for detail in ("Error: element(s) not found",
                       "Error: strict mode violation: locator resolved to 2 elements:\n"
                       "        1) <button>Back</button> aka locator.first()\n"
                       "        2) <button>Back</button> aka locator.nth(1)"):
            with self.subTest(detail=detail):
                log = self.first["log"].replace("    at ", f"    {detail}\n    at ")
                result = self.report(dict(self.first, log=log), self.jobs[1])
                self.assertEqual(result["coverage"], "complete")
                self.assertEqual(len(result["candidates"]), 1)

    def test_numbered_setup_output_does_not_start_a_failure(self):
        log = "1) Starting dev server\n" + self.first["log"]
        result = self.report(dict(self.first, log=log))
        self.assertEqual(result["coverage"], "complete")

    def test_unsupported_projectless_failure_still_starts_a_block(self):
        log = self.first["log"] + self.jobs[3]["log"].replace("1) [chromium] ", "2) ")
        result = self.report(dict(self.first, log=log))
        self.assertEqual(result["coverage"], "partial")
        group, = result["single_revision"]
        self.assertEqual(group["signature"]["line"], 24)

    def test_other_errors_cannot_supply_the_missing_frame(self):
        log = self.jobs[4]["log"] + "Error: page closed\nat tests/home.spec.ts:24:9"
        result = self.report(dict(self.first, log=log))
        self.assertEqual(result["coverage"], "partial")
        self.assertEqual(result["single_revision"], [])

    def test_unrelated_output_cannot_change_the_expected_value(self):
        log = self.first["log"].replace("Timeout:", "Expected button to render\nTimeout:")
        result = self.report(dict(self.first, log=log), self.jobs[1])
        self.assertEqual(len(result["candidates"]), 1)
        log = log.replace("Expected: visible", "Expected: visible\nExpected: hidden")
        self.assertEqual(self.report(dict(self.first, log=log))["coverage"], "partial")

    def test_unsupported_conclusion_keeps_the_job_reference(self):
        result = self.report(dict(self.first, conclusion="cancelled"))
        self.assertEqual(result["gaps"], [
            dict(run_id=101, run_attempt=1, job_id=11, revision="a" * 40,
                 reason="unsupported_conclusion")])

    def test_multiple_assertions_in_one_job(self):
        self.first["log"] += self.jobs[3]["log"].split("\n", 1)[1]
        result = self.report(*self.jobs[:4])
        self.assertEqual([g["signature"]["line"] for g in result["candidates"]], [24, 41])
        self.assertEqual(result["gaps"], [])

    def cli(self, data, *options):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "private_input"
            path.write_bytes(data)
            proc = subprocess.run([sys.executable, "-I", str(HERE / "clusters.py"), str(path),
                                   *options], cwd=folder, env={"HOME": folder},
                                  capture_output=True, text=True)
            self.assertEqual(list(Path(folder).iterdir()), [path])
            self.assertEqual(path.read_bytes(), data)
            return proc

    def test_cli_redacts_even_parsed_fields(self):
        self.first["log"] += "unrelated_private_output\n"
        data = json.dumps(self.export).encode()
        result = self.cli(data)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        for field in ["Homepage", "Back", "chromium", "home.spec", "toBeVisible",
                      "visible", "build-1", "unrelated_private_output"]:
            self.assertNotIn(field, result.stdout)
        self.assertEqual(len(json.loads(result.stdout)["candidates"]), 1)
        details = self.cli(data, "--show-signatures")
        self.assertIn("Homepage", details.stdout)
        self.assertNotIn("unrelated_private_output", details.stdout)
        self.assertNotIn("build-1", details.stdout)

    def test_invalid_exports_fail_without_echoing_input(self):
        conflict = dict(self.first, log_complete=1)
        for data in (b"private_text", b"\xff", b'{"jobs": [], "jobs": []}', b'{"jobs":[{}]}',
                     json.dumps({"jobs": [self.first, conflict]}).encode()):
            result = self.cli(data)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "Cannot read or validate the job export.\n")


if __name__ == "__main__":
    unittest.main()
