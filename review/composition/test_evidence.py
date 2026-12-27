"""Offline handoff from the test receipt producer and review history."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review.composition.evidence import compare
from review.test_receipts.receipt import receipt


FIXTURES = Path(__file__).resolve().with_name("fixtures")


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.events = [json.loads(line) for line in
                       (FIXTURES / "history.jsonl").read_text().splitlines()]
        self.final = self.events[-1]
        self.refs = self.final["test_refs"]
        self.inventory = json.loads((FIXTURES / "inventory.json").read_text())
        self.report = json.loads((FIXTURES / "report.json").read_text())
        self.receipts = [self.generate(self.report)]

    def save(self, name, data):
        path = self.home / name
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return path

    def generate(self, *reports):
        return receipt(self.save("inventory", self.inventory),
                       [self.save(f"report-{i}", r) for i, r in enumerate(reports)])

    def check(self, status="attention"):
        result = compare(self.events, self.inventory, self.receipts, issue="grid", head="grid-b")
        self.assertEqual(result["status"], status, result)
        return result

    def invoke(self, code):
        history = self.save("events", "\n".join(map(json.dumps, self.events)))
        paths = [self.save(f"receipt-{i}", r) for i, r in enumerate(self.receipts)]
        process = subprocess.run(
            [sys.executable, "-m", "review.composition.evidence", history,
             self.save("inventory", self.inventory), *paths, "--issue", "grid", "--head", "grid-b"],
            cwd=FIXTURES.parents[2], env={"HOME": str(self.home), "PATH": os.defpath,
                                        "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(process.returncode, code, process)
        if code == 2:
            self.assertEqual(process.stdout, "")
            self.assertNotIn(str(self.home), process.stderr)
            self.assertNotIn("grid", process.stderr)
            return process.stderr
        self.assertEqual(process.stderr, "")
        return json.loads(process.stdout)

    def test_clean_review_and_real_receipt(self):
        self.assertEqual(self.invoke(0), self.check("matched"))
        self.assertEqual(self.check("matched")["cases"][1], dict(
            suite="grid:layout", case="wide", cited=["passed"], observed=["passed"], problems=[]))

    def test_passing_receipt_omits_mandatory_case(self):
        cases = self.inventory["suites"]["grid:layout"]
        cases.remove("wide")
        self.receipts = [self.generate(dict(self.report, results={"empty": "passed"}))]
        self.assertEqual(self.receipts[0]["verdict"], "passed")
        cases.append("wide")
        result = self.invoke(1)
        self.assertIn("receipt 1: inventory_mismatch", result["problems"])
        self.assertEqual(result["cases"][1]["problems"], ["missing_case"])

    def test_passing_run_with_omitted_citation(self):
        self.refs.pop()
        self.final["required"] = ["empty"]
        self.assertEqual(self.check()["cases"][1]["problems"], ["uncited"])

    def test_missing_references_differ_from_explicit_empty(self):
        del self.final["test_refs"]
        self.assertIn("missing_references", self.check()["problems"])
        self.final["test_refs"] = []
        self.assertEqual(self.check()["problems"], [])
        self.assertTrue(all(c["problems"] == ["uncited"] for c in self.check()["cases"]))

    def test_non_execution_cannot_support_a_pass(self):
        for outcome in ("skipped", "ignored", "cancelled", "filtered", "absent"):
            with self.subTest(outcome=outcome):
                selected = ["empty"] if outcome == "filtered" else "all"
                results = {"empty": "passed"}
                if outcome not in ("filtered", "absent"):
                    results["wide"] = outcome
                self.receipts = [self.generate(dict(self.report, selection=selected, results=results))]
                case = self.check()["cases"][1]
                self.assertEqual(case["observed"], [outcome])
                self.assertEqual(case["problems"], ["conflicting_outcomes", outcome])

    def test_failed_differs_from_no_evidence_and_no_suite(self):
        self.receipts = []
        missing = self.check()
        self.assertIn("missing_current_receipt", missing["problems"])
        self.assertEqual(missing["cases"][0]["observed"], [])
        self.receipts = [self.generate()]
        self.assertEqual(self.check()["cases"][0]["observed"], ["absent"])
        self.report["results"]["empty"] = self.refs[0]["outcome"] = "failed"
        self.receipts = [self.generate(self.report)]
        self.assertEqual(self.check()["cases"][0]["problems"], ["failed"])

    def test_suite_failure_even_when_all_cases_passed(self):
        self.receipts = [self.generate(dict(self.report, state="failed"))]
        self.assertIn("receipt 1: grid:layout failed", self.check()["problems"])

    def test_other_head_run_or_platform_cannot_supply_results(self):
        for field in ("revision", "run_id", "platform"):
            with self.subTest(field=field):
                self.receipts = [dict(self.generate(self.report), **{field: "other"})]
                result = self.check()
                self.assertIn("receipt 1: stale_receipt", result["problems"])
                self.assertEqual(result["cases"][0]["observed"], [])
                self.receipts.append(self.generate(self.report))
                self.assertEqual(self.check()["problems"], ["receipt 1: stale_receipt"])

    def test_stale_review_or_inventory(self):
        self.events.append(dict(self.events[0], kind="revised", id="next", revision="grid-c", minute=2))
        result = compare(self.events, self.inventory, self.receipts, issue="grid", head="grid-c")
        self.assertIn("stale_verdict", result["problems"])
        self.assertIn("stale_inventory", result["problems"])
        self.assertIn("receipt 1: stale_receipt", result["problems"])

    def test_stale_and_unknown_refs_cannot_fill_a_gap(self):
        original = self.refs[0]
        for field in ("run_id", "platform", "revision", "suite", "case"):
            with self.subTest(field=field):
                self.refs[0] = dict(original, **{field: "other"})
                result = self.check()
                reason = "unknown_case" if field in ("suite", "case") else "stale_reference"
                self.assertIn(f"reference 1: {reason}", result["problems"])
                self.assertEqual(result["cases"][0]["cited"], [])

    def test_duplicate_case_ids_need_explicit_suite(self):
        self.inventory["suites"]["other"] = ["wide"]
        second = dict(self.report, suite="other", results={"wide": "passed"})
        self.receipts = [self.generate(self.report, second)]
        self.refs.append(dict(self.refs[1], suite="other"))
        self.check("matched")
        del self.refs[-1]["suite"]
        result = self.check()
        self.assertIn("reference 3: unqualified_case", result["problems"])
        self.assertEqual(result["cases"][2]["problems"], ["uncited"])

    def test_conflicting_receipts_and_claims_without_last_write_wins(self):
        self.receipts.append(deepcopy(self.receipts[0]))
        self.check("matched")
        self.report["results"]["wide"] = "failed"
        self.receipts[1] = self.generate(self.report)
        for _ in range(2):
            result = self.check()
            self.assertIn("receipt 2: conflicting_receipts", result["problems"])
            self.assertEqual(result["cases"][1]["observed"], ["failed", "passed"])
            self.receipts.reverse()
        self.receipts.pop()
        self.refs.append(dict(self.refs[1], outcome="failed"))
        self.assertIn("conflicting_outcomes", self.check()["cases"][1]["problems"])

    def test_disagreement_with_selection_and_summary(self):
        self.receipts[0]["suites"]["grid:layout"]["selection"] = ["empty"]
        self.receipts[0]["totals"]["passed"] = 1
        problems = self.check()["problems"]
        self.assertIn("receipt 1: grid:layout selection_conflict", problems)
        self.assertIn("receipt 1: summary_conflict", problems)

    def test_reviewer_opinion_is_separate_and_inputs_unchanged(self):
        self.final.update(verdict="changes-requested", findings=[
            dict(id="style", severity="nit", scope="in", claim="Adjust spacing")])
        before = deepcopy((self.events, self.inventory, self.receipts))
        result = self.check("matched")
        self.assertEqual(before, (self.events, self.inventory, self.receipts))
        self.assertFalse({"verdict", "approval", "recommendation"} & result.keys())

    def test_no_fallback_to_earlier_independent_review(self):
        for change in (dict(reviewer=" WRITER "), dict(authenticated=False), dict(verdict=None)):
            self.events[2:] = [dict(self.final, id="last", **change)]
            self.assertIn("ineligible_or_incomplete_verdict", self.check()["problems"])
        del self.events[-1]["verdict"]
        self.assertIn("missing_verdict", self.check()["problems"])

    def test_access_refuses_whole_input_including_stale_and_nested_records(self):
        self.receipts.append(dict(self.receipts[0], revision="old"))
        for record in (self.receipts[-1], self.inventory, self.refs[1]):
            record["authorized"] = None
            self.assertIn("Access unavailable", self.invoke(2))
            del record["authorized"]

    def test_duplicate_keys_and_invalid_data_produce_no_partial_output(self):
        for invalid in ('{"grid":1,"grid":2}', {"suites": {}}, "grid"):
            self.receipts = [invalid]
            self.assertIn("Invalid", self.invoke(2))
