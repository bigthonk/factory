"""Replay synthetic evidence in fresh homes, including CLI failure paths."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"


def fixture(name):
    return json.loads((FIXTURES / (name + ".json")).read_text(encoding="utf-8"))


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.inventory = fixture("inventory")
        self.reports = [fixture(name) for name in ("cargo", "discovery", "shard", "rerun")]

    def invoke(self):
        paths = []
        for index, data in enumerate([self.inventory, *self.reports]):
            path = self.home / f"input-{index}.json"
            paths.append(path)
            if data is not None:
                text = data if isinstance(data, str) else json.dumps(data)
                path.write_text(text, encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-I", HERE / "receipt.py", *paths],
            cwd=self.home, env={"HOME": str(self.home), "PATH": os.defpath},
            capture_output=True, text=True, timeout=10,
        )

    def result(self, verdict):
        process = self.invoke()
        self.assertEqual(process.returncode, 0 if verdict == "passed" else 1, process.stderr)
        self.assertEqual(process.stderr, "")
        data = json.loads(process.stdout)
        self.assertEqual(data["verdict"], verdict)
        return data

    def invalid(self):
        process = self.invoke()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, "")
        self.assertIn("Invalid evidence", process.stderr)
        self.assertNotIn("private-marker", process.stderr)
        self.assertNotIn(str(self.home), process.stderr)

    def make_complete(self):
        for report in self.reports:
            cases = self.inventory["suites"][report["suite"]]
            report.update(state="finished", selection="all", results=dict.fromkeys(cases, "passed"),
                          ended_at="2025-01-01T00:05:00Z")

    def test_handoff(self):
        data = self.result("incomplete")
        self.assertEqual(data["totals"], dict(passed=3, failed=0, skipped=1,
                                             cancelled=1, filtered=1, absent=2))
        for key in ("run_id", "revision", "platform"):
            self.assertEqual(data[key], self.inventory[key])
        suites = data["suites"]
        self.assertEqual(suites["cargo:parser"]["checks"],
                         {"parse::small": "passed", "parse::large": "ignored"})
        self.assertEqual(suites["python:discovery"]["checks"],
                         {"test_sort.Order.test_empty": "absent"})
        self.assertEqual(suites["browser:checkout"]["checks"],
                         {"cart": "passed", "pay": "absent", "confirm": "filtered"})
        self.assertEqual(suites["python:rerun"]["checks"],
                         {"test_save": "passed", "test_restore": "cancelled"})
        for report in self.reports:
            for key in ("started_at", "ended_at", "selection", "state"):
                self.assertEqual(suites[report["suite"]][key], report[key])
        self.reports.reverse()
        self.assertEqual(data, self.result("incomplete"))

    def test_each_incomplete_suite_alone_blocks_success(self):
        originals = self.reports
        for report in originals:
            with self.subTest(suite=report["suite"]):
                suite = report["suite"]
                self.inventory = fixture("inventory")
                self.inventory["suites"] = {suite: self.inventory["suites"][suite]}
                self.reports = [report]
                self.result("incomplete")

    def test_no_reports_means_unknown_results(self):
        self.reports = []
        data = self.result("incomplete")
        self.assertEqual(data["totals"]["absent"], 8)
        self.assertEqual(data["totals"]["failed"], 0)
        self.assertTrue(all(s["state"] == "absent" for s in data["suites"].values()))

    def test_only_full_passes_can_succeed(self):
        self.make_complete()
        self.assertEqual(self.result("passed")["totals"]["passed"], 8)
        self.reports[-1]["state"] = "cancelled"
        self.result("incomplete")
        self.reports[-1]["state"] = "failed"
        self.result("failed")

    def test_observed_failure_survives_other_gaps(self):
        self.reports[0]["results"]["parse::small"] = "failed"
        totals = self.result("failed")["totals"]
        self.assertEqual(totals["failed"], 1)
        self.assertEqual(totals["absent"], 2)

    def test_skip_ignored_and_cancelled_do_not_pass(self):
        self.make_complete()
        for status in ("skipped", "ignored", "cancelled"):
            with self.subTest(status=status):
                self.reports[0]["results"]["parse::small"] = status
                data = self.result("incomplete")
                self.assertEqual(data["suites"]["cargo:parser"]["checks"]["parse::small"], status)

    def test_prior_run_or_mixed_inputs_cannot_fill_gaps(self):
        self.make_complete()
        original = self.reports[-1]
        for key in ("run_id", "revision", "platform", "suite"):
            with self.subTest(key=key):
                self.reports[-1] = {**original, key: "other"}
                self.invalid()
        self.reports[-1] = original
        self.reports.append(fixture("rerun"))
        self.invalid()

    def test_ambiguous_or_contradictory_report(self):
        self.make_complete()
        original = self.reports[0]
        for patch in (
            {"selection": ["parse::small", "parse::small"]},
            {"selection": ["parse::large"]},
            {"results": {"parse::small": "unknown"}},
            {"results": {"other": "passed"}},
            {"started_at": "2025-02-30T00:00:00Z"},
            {"ended_at": "2025-01-01T00:00:00Z"},
            {"ended_at": None},
            {"state": "unknown"},
            {"revision": None},
            {"suite": ["cargo:parser"]},
            {"failed": 1},
        ):
            with self.subTest(patch=patch):
                self.reports[0] = {**original, **patch}
                self.invalid()

    def test_reject_empty_or_ambiguous_inventory(self):
        for suites in ({}, {"cargo": []}, {"cargo": ["x", "x"]}, {"": ["x"]}):
            with self.subTest(suites=suites):
                self.inventory["suites"] = suites
                self.reports = []
                self.invalid()

    def test_logs_paths_and_parse_errors_do_not_escape(self):
        self.make_complete()
        self.reports[0].update(stdout="private-marker", stderr="private-marker",
                               logs={"detail": "private-marker"})
        self.assertNotIn("private-marker", json.dumps(self.result("passed")))
        duplicate = json.dumps(self.reports[0]).replace(
            '"parse::small":', '"parse::small": "failed", "parse::small":')
        self.reports[0] = duplicate
        self.invalid()
        self.reports[0] = "private-marker"
        self.invalid()
        self.reports.append(None)
        self.reports[0] = fixture("cargo")
        self.invalid()


if __name__ == "__main__":
    unittest.main()
