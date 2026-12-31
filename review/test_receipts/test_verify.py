"""Verify bounded repair comparisons, fixtures, route.py handoff, and CLI isolation."""

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
REVIEW_DIR = HERE.parent
REPAIR_FIXTURES = HERE / "fixtures" / "repair"


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_route_module():
    spec = importlib.util.spec_from_file_location("_review_route", REVIEW_DIR / "route.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_receipt(run_id, revision, platform, suites):
    """Build a valid receipt matching receipt.py's exact schema and totals."""
    from collections import Counter

    counts = Counter()
    states = set()
    for row in suites.values():
        states.add(row["state"])
        for status in row["checks"].values():
            counts[status] += 1
    if counts["failed"] or "failed" in states:
        verdict = "failed"
    elif states == {"finished"} and set(counts) == {"passed"}:
        verdict = "passed"
    else:
        verdict = "incomplete"
    return {
        "run_id": run_id,
        "revision": revision,
        "platform": platform,
        "suites": suites,
        "totals": {
            "passed": counts["passed"],
            "failed": counts["failed"],
            "skipped": counts["skipped"] + counts["ignored"],
            "filtered": counts["filtered"],
            "absent": counts["absent"],
            "cancelled": counts["cancelled"],
        },
        "verdict": verdict,
    }


def suite_entry(checks, *, state="finished", selection="all",
                started_at="2025-01-01T00:08:00Z", ended_at="2025-01-01T00:08:30Z"):
    if state == "absent":
        return {
            "state": "absent",
            "selection": None,
            "started_at": None,
            "ended_at": None,
            "checks": dict.fromkeys(checks, "absent"),
        }
    return {
        "state": state,
        "selection": selection,
        "started_at": started_at,
        "ended_at": ended_at,
        "checks": dict(checks),
    }


class VerifyRepairTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.repair = load_json(REPAIR_FIXTURES / "repair.json")
        self.before = load_json(REPAIR_FIXTURES / "before_receipt.json")
        self.after = load_json(REPAIR_FIXTURES / "verified_receipt.json")

    def run_cli(self, repair=None, before=None, after=..., *, raw_paths=None):
        if raw_paths is not None:
            args = list(raw_paths)
        else:
            repair_data = self.repair if repair is None else repair
            before_data = self.before if before is None else before
            after_data = self.after if after is ... else after
            args = []
            items = [("repair.json", repair_data), ("before.json", before_data)]
            if after_data is not None:
                items.append(("after.json", after_data))
            for name, payload in items:
                path = self.home / name
                text = payload if isinstance(payload, str) else json.dumps(payload, sort_keys=True)
                path.write_text(text, encoding="utf-8")
                args.append(path)
        return subprocess.run(
            [sys.executable, "-I", HERE / "verify.py", *args],
            cwd=self.home,
            env={"HOME": str(self.home), "PATH": os.defpath},
            capture_output=True,
            text=True,
            timeout=10,
        )

    def assert_verdict(self, expected_verdict, **kwargs):
        proc = self.run_cli(**kwargs)
        expected_rc = 0 if expected_verdict == "verified" else 1
        self.assertEqual(proc.returncode, expected_rc, proc.stderr or proc.stdout)
        self.assertEqual(proc.stderr, "")
        data = json.loads(proc.stdout)
        self.assertEqual(data["verdict"], expected_verdict)
        return data

    def assert_invalid(self, **kwargs):
        proc = self.run_cli(**kwargs)
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertEqual(proc.stdout, "")
        self.assertIn("Invalid evidence", proc.stderr)
        self.assertNotIn("private-marker", proc.stderr)
        self.assertNotIn(str(self.home), proc.stderr)

    def test_published_repair_fixtures_match_receipt_cli_and_verify(self):
        cases = (
            ("before", 1, "before_receipt.json"),
            ("filtered", 1, "filtered_receipt.json"),
            ("verified", 0, "verified_receipt.json"),
        )
        for prefix, expected_rc, receipt_name in cases:
            with self.subTest(prefix=prefix):
                proc = subprocess.run(
                    [
                        sys.executable, "-I", HERE / "receipt.py",
                        REPAIR_FIXTURES / f"{prefix}_inventory.json",
                        REPAIR_FIXTURES / f"{prefix}_cargo.json",
                        REPAIR_FIXTURES / f"{prefix}_browser.json",
                    ],
                    cwd=self.home,
                    env={"HOME": str(self.home), "PATH": os.defpath},
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, expected_rc, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), load_json(REPAIR_FIXTURES / receipt_name))

        repair_path = REPAIR_FIXTURES / "repair.json"
        before_path = REPAIR_FIXTURES / "before_receipt.json"
        filtered_path = REPAIR_FIXTURES / "filtered_receipt.json"
        verified_path = REPAIR_FIXTURES / "verified_receipt.json"
        digests_before = {p: sha256_file(p) for p in (repair_path, before_path, filtered_path, verified_path)}

        filtered_data = self.assert_verdict(
            "unverified", raw_paths=[repair_path, before_path, filtered_path]
        )
        self.assertTrue(filtered_data["missing_data"])
        self.assertFalse(filtered_data["negative_result"])
        self.assertEqual(filtered_data["reasons"], ["case_filtered"])
        self.assertFalse(filtered_data["route_evidence"]["ready_for_fixed"])
        self.assertEqual(filtered_data["route_evidence"]["review_fixed"], [])
        self.assertIsNone(filtered_data["route_evidence"]["held_verification_results"])
        self.assertIsNone(filtered_data["route_evidence"]["check_kind"])

        verified_data = self.assert_verdict(
            "verified", raw_paths=[repair_path, before_path, verified_path]
        )
        self.assertFalse(verified_data["missing_data"])
        self.assertFalse(verified_data["negative_result"])
        self.assertTrue(verified_data["pinned_inventory_passed"])
        self.assertFalse(verified_data["head_inventory_verified"])
        self.assertEqual(verified_data["reasons"], [])
        self.assertTrue(verified_data["route_evidence"]["ready_for_fixed"])
        self.assertIsNone(verified_data["route_evidence"]["check_kind"])
        self.assertEqual(verified_data["failing_receipt"]["sha256"], digests_before[before_path])
        self.assertEqual(verified_data["subsequent_receipt"]["sha256"], digests_before[verified_path])

        for path, expected_hash in digests_before.items():
            self.assertEqual(sha256_file(path), expected_hash)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_local_regression_fixture_before_and_after_repair(self):
        """Run a real local synthetic test before repair, filtered after repair, and verified after repair."""
        project = self.home / "synthetic_pkg"
        project.mkdir()
        target = project / "normalize.py"
        tests = project / "test_normalize.py"

        # Before repair (rev-a): truncates inputs longer than 4 chars.
        target.write_text(
            "def clean(text):\n"
            "    return text.strip()[:4]\n",
            encoding="utf-8",
        )
        tests.write_text(
            "import unittest\n"
            "from normalize import clean\n\n"
            "class NormalizeTests(unittest.TestCase):\n"
            "    def test_small(self):\n"
            "        self.assertEqual(clean(' ok '), 'ok')\n\n"
            "    def test_large(self):\n"
            "        self.assertEqual(clean(' alpha '), 'alpha')\n",
            encoding="utf-8",
        )

        def run_suite(run_id, revision, selected_cases, started, ended, *, inventory_cases=None):
            suite_code = (
                "import json, sys, unittest\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "selected = json.loads(sys.argv[2])\n"
                "loader = unittest.TestLoader()\n"
                "suite = unittest.TestSuite(\n"
                "    loader.loadTestsFromName(f'test_normalize.NormalizeTests.{c}') for c in selected\n"
                ")\n"
                "class TrackingResult(unittest.TestResult):\n"
                "    def __init__(self):\n"
                "        super().__init__()\n"
                "        self.outcomes = {}\n"
                "    def addSuccess(self, test):\n"
                "        super().addSuccess(test)\n"
                "        self.outcomes[test._testMethodName] = 'passed'\n"
                "    def addFailure(self, test, err):\n"
                "        super().addFailure(test, err)\n"
                "        self.outcomes[test._testMethodName] = 'failed'\n"
                "    def addError(self, test, err):\n"
                "        super().addError(test, err)\n"
                "        self.outcomes[test._testMethodName] = 'failed'\n"
                "    def addSkip(self, test, reason):\n"
                "        super().addSkip(test, reason)\n"
                "        self.outcomes[test._testMethodName] = 'skipped'\n"
                "    def addExpectedFailure(self, test, err):\n"
                "        super().addExpectedFailure(test, err)\n"
                "        self.outcomes[test._testMethodName] = 'skipped'\n"
                "    def addUnexpectedSuccess(self, test):\n"
                "        super().addUnexpectedSuccess(test)\n"
                "        self.outcomes[test._testMethodName] = 'failed'\n"
                "res = TrackingResult()\n"
                "suite.run(res)\n"
                "print(json.dumps(res.outcomes, sort_keys=True))\n"
                "sys.exit(0 if res.wasSuccessful() else 1)\n"
            )
            proc = subprocess.run(
                [sys.executable, "-I", "-c", suite_code, str(project), json.dumps(selected_cases)],
                cwd=self.home,
                env={"HOME": str(self.home), "PATH": os.defpath},
                capture_output=True,
                text=True,
                timeout=10,
            )
            results = json.loads(proc.stdout)
            inv_cases = ["test_small", "test_large"] if inventory_cases is None else inventory_cases
            inv_path = self.home / f"{run_id}_inv.json"
            rep_path = self.home / f"{run_id}_rep.json"
            rec_path = self.home / f"{run_id}_receipt.json"
            inv_path.write_text(json.dumps({
                "run_id": run_id,
                "revision": revision,
                "platform": "linux-x64",
                "suites": {"python:normalize": inv_cases},
            }), encoding="utf-8")
            selection = "all" if set(selected_cases) == set(inv_cases) else list(selected_cases)
            rep_path.write_text(json.dumps({
                "run_id": run_id,
                "revision": revision,
                "platform": "linux-x64",
                "suite": "python:normalize",
                "selection": selection,
                "started_at": started,
                "ended_at": ended,
                "state": "finished",
                "results": results,
            }), encoding="utf-8")
            rec_proc = subprocess.run(
                [sys.executable, "-I", HERE / "receipt.py", inv_path, rep_path],
                cwd=self.home,
                env={"HOME": str(self.home), "PATH": os.defpath},
                capture_output=True,
                text=True,
                timeout=10,
            )
            rec_path.write_text(rec_proc.stdout, encoding="utf-8")
            return proc.returncode, rec_proc.returncode, rec_path

        # 1. Before repair: test_large fails.
        runner_rc, receipt_rc, before_rec = run_suite(
            "run-before", "rev-a", ["test_small", "test_large"],
            "2025-01-01T00:01:00Z", "2025-01-01T00:01:10Z",
        )
        self.assertEqual(runner_rc, 1)
        self.assertEqual(receipt_rc, 1)

        repair_path = self.home / "local_repair.json"
        repair_path.write_text(json.dumps({
            "repair_id": "edit-1",
            "issue": "truncate-bug",
            "base_revision": "rev-a",
            "reviewed_revision": "rev-b",
            "environment": "linux-x64",
            "failing_run_id": "run-before",
            "findings": [{
                "id": "truncation",
                "command": "python3 -m unittest test_normalize",
                "cases": [{"suite": "python:normalize", "case": "test_large"}],
            }],
        }), encoding="utf-8")

        # 2. Apply repair (rev-b).
        target.write_text(
            "def clean(text):\n"
            "    return text.strip()\n",
            encoding="utf-8",
        )

        # 3. Superficially green run with the failing case filtered out: unittest exits 0!
        runner_rc, receipt_rc, filtered_rec = run_suite(
            "run-filtered", "rev-b", ["test_small"],
            "2025-01-01T00:02:00Z", "2025-01-01T00:02:10Z",
        )
        self.assertEqual(runner_rc, 0)
        self.assertEqual(receipt_rc, 1)
        filtered = self.assert_verdict("unverified", raw_paths=[repair_path, before_rec, filtered_rec])
        self.assertEqual(filtered["reasons"], ["case_filtered"])
        self.assertTrue(filtered["missing_data"])
        self.assertFalse(filtered["negative_result"])

        # 3b. Superficially green run with a cropped inventory (even receipt.py exits 0!).
        runner_rc, receipt_rc, cropped_rec = run_suite(
            "run-cropped", "rev-b", ["test_small"],
            "2025-01-01T00:03:00Z", "2025-01-01T00:03:10Z",
            inventory_cases=["test_small"],
        )
        self.assertEqual(runner_rc, 0)
        self.assertEqual(receipt_rc, 0)
        cropped = self.assert_verdict("unverified", raw_paths=[repair_path, before_rec, cropped_rec])
        self.assertIn("inconsistent_suite_count", cropped["reasons"])
        self.assertIn("case_missing", cropped["reasons"])

        # 3c. Superficially green run with the failing case skipped via @unittest.skip!
        original_tests = tests.read_text(encoding="utf-8")
        tests.write_text(
            "import unittest\n"
            "from normalize import clean\n\n"
            "class NormalizeTests(unittest.TestCase):\n"
            "    def test_small(self):\n"
            "        self.assertEqual(clean(' ok '), 'ok')\n\n"
            "    @unittest.skip('synthetic skip')\n"
            "    def test_large(self):\n"
            "        self.assertEqual(clean(' alpha '), 'alpha')\n",
            encoding="utf-8",
        )
        runner_rc, receipt_rc, skipped_rec = run_suite(
            "run-skipped", "rev-b", ["test_small", "test_large"],
            "2025-01-01T00:03:30Z", "2025-01-01T00:03:40Z",
        )
        self.assertEqual(runner_rc, 0)
        self.assertEqual(receipt_rc, 1)
        skipped = self.assert_verdict("unverified", raw_paths=[repair_path, before_rec, skipped_rec])
        self.assertEqual(skipped["reasons"], ["case_skipped"])
        self.assertTrue(skipped["missing_data"])
        self.assertFalse(skipped["negative_result"])
        tests.write_text(original_tests, encoding="utf-8")

        # 4. Matching verified rerun: both cases execute and pass.
        runner_rc, receipt_rc, verified_rec = run_suite(
            "run-verified", "rev-b", ["test_small", "test_large"],
            "2025-01-01T00:04:00Z", "2025-01-01T00:04:10Z",
        )
        self.assertEqual(runner_rc, 0)
        self.assertEqual(receipt_rc, 0)
        verified = self.assert_verdict("verified", raw_paths=[repair_path, before_rec, verified_rec])
        self.assertTrue(verified["pinned_inventory_passed"])
        self.assertFalse(verified["head_inventory_verified"])
        self.assertTrue(verified["route_evidence"]["ready_for_fixed"])
        self.assertIsNone(verified["route_evidence"]["check_kind"])

    def test_route_py_integration_ordinary_and_held_without_editing_route(self):
        route_mod = load_route_module()
        verified = self.assert_verdict("verified")
        filtered = self.assert_verdict(
            "unverified",
            after=load_json(REPAIR_FIXTURES / "filtered_receipt.json"),
        )
        failed_after = copy.deepcopy(self.after)
        failed_after["suites"]["cargo:parser"]["checks"]["parse::large"] = "failed"
        failed_after = make_receipt("run-13", "rev-b", "linux-x64", failed_after["suites"])
        failed = self.assert_verdict("failed", after=failed_after)

        # Ordinary replay mode: verified evidence closes the finding, while check_kind stays None
        # so the router stops at "check" until an independently confirmed head inventory passes.
        base_events = [
            {"id": "e0", "issue": "parser-repair", "minute": 0, "kind": "started",
             "author": "worker", "revision": "rev-a"},
            {"id": "e1", "issue": "parser-repair", "minute": 1, "kind": "review",
             "reviewer": "reviewer-1", "revision": "rev-a",
             "findings": [{"id": "large-input", "severity": "blocker", "scope": "in",
                           "claim": "Large input fails",
                           "evidence": {"command": "cargo test --package parser",
                                        "observed": "parse::large failed"}}]},
            {"id": "e2", "issue": "parser-repair", "minute": 2, "kind": "revised",
             "author": "worker", "revision": "rev-b"},
        ]
        self.assertTrue(verified["pinned_inventory_passed"])
        self.assertFalse(verified["head_inventory_verified"])
        self.assertIsNone(verified["route_evidence"]["check_kind"])
        verified_without_head_check = base_events + [
            {"id": "e3", "issue": "parser-repair", "minute": 3, "kind": "review",
             "reviewer": "reviewer-2", "revision": "rev-b",
             "findings": [], "fixed": verified["route_evidence"]["review_fixed"]},
        ]
        row = route_mod.route(verified_without_head_check)["issues"]["parser-repair"]
        self.assertEqual(row["recommendation"], "check")
        self.assertEqual(row["unresolved"], [])

        # Once the separate head check passes after confirming head-inventory completeness,
        # the router reaches operator decision.
        verified_stream = verified_without_head_check + [
            {"id": "e4", "issue": "parser-repair", "minute": 4, "kind": "passed", "revision": "rev-b"},
        ]
        row = route_mod.route(verified_stream)["issues"]["parser-repair"]
        self.assertEqual(row["recommendation"], "operator decision")
        self.assertEqual(row["unresolved"], [])

        # Ordinary replay with filtered (missing data) evidence keeps the blocker open.
        filtered_stream = base_events + [
            {"id": "e3", "issue": "parser-repair", "minute": 3, "kind": "review",
             "reviewer": "reviewer-2", "revision": "rev-b",
             "findings": [], "fixed": filtered["route_evidence"]["review_fixed"]},
        ]
        row = route_mod.route(filtered_stream)["issues"]["parser-repair"]
        self.assertEqual(row["recommendation"], "fix")
        self.assertEqual([f["id"] for f in row["unresolved"]], ["large-input"])

        # Ordinary replay with failed (negative) evidence records failed check and keeps blocker open.
        failed_stream = base_events + [
            {"id": "e3", "issue": "parser-repair", "minute": 3,
             "kind": failed["route_evidence"]["check_kind"], "revision": "rev-b"},
        ]
        row = route_mod.route(failed_stream)["issues"]["parser-repair"]
        self.assertEqual(row["recommendation"], "fix")
        self.assertEqual(row["checks"], "failed")

        # Held-change mode (--held rev-b).
        held_prefix = [
            {"id": "s", "issue": "parser-repair", "minute": 0, "kind": "started",
             "author": "worker", "revision": "rev-a"},
            {"id": "r1", "issue": "parser-repair", "minute": 1, "kind": "review",
             "reviewer": "rev-1", "revision": "rev-a", "findings": []},
            {"id": "r2", "issue": "parser-repair", "minute": 2, "kind": "review",
             "reviewer": "rev-2", "revision": "rev-a", "findings": []},
            {"id": "r3", "issue": "parser-repair", "minute": 3, "kind": "review",
             "reviewer": "rev-3", "revision": "rev-a", "findings": []},
            {"id": "r4", "issue": "parser-repair", "minute": 4, "kind": "review",
             "reviewer": "rev-4", "revision": "rev-a", "findings": []},
            {"id": "r5", "issue": "parser-repair", "minute": 5, "kind": "review",
             "reviewer": "rev-5", "revision": "rev-a", "verdict": "complete",
             "findings": [{"id": "large-input", "severity": "blocker", "scope": "in",
                           "claim": "Large input fails",
                           "evidence": {"command": "cargo test --package parser",
                                        "observed": "parse::large failed"}}]},
            {"id": "d", "issue": "parser-repair", "minute": 6, "kind": "adjudication",
             "review": "r5", "revision": "rev-a", "adjudicator": "arbiter",
             "disposition": "repair",
             "decisions": [{"id": "large-input", "decision": "uphold",
                            "reason": "Must parse large inputs",
                            "evidence": {"command": "cargo test --package parser",
                                         "observed": "parse::large failed"},
                            "paths": ["parser.rs"],
                            "command": "cargo test --package parser"}]},
            {"id": "edit", "issue": "parser-repair", "minute": 7, "kind": "revised",
             "base": "rev-a", "decision": "d", "revision": "rev-b", "author": "worker",
             "changes": [{"id": "large-input", "paths": ["parser.rs"]}]},
        ]

        # Verified held change satisfies targeted verification and stops at "check" until
        # an independently confirmed head inventory check passes.
        held_verified_only = held_prefix + [
            {"id": "v", "issue": "parser-repair", "minute": 8, "kind": "verification",
             "repair": "edit", "revision": "rev-b", "verifier": "checker",
             "scope_only": True, "findings": [],
             "results": verified["route_evidence"]["held_verification_results"]},
        ]
        row = route_mod.route(held_verified_only, held_head="rev-b")["issues"]["parser-repair"]
        self.assertEqual(row["recommendation"], "check")

        held_verified = held_verified_only + [
            {"id": "c", "issue": "parser-repair", "minute": 9, "kind": "passed", "revision": "rev-b"},
        ]
        row = route_mod.route(held_verified, held_head="rev-b")["issues"]["parser-repair"]
        self.assertEqual(row["recommendation"], "operator decision")
        self.assertEqual(row["unresolved"], [])

        # Targeted rerun (failing case passed, non-failing case filtered): held verification passes,
        # pinned_inventory_passed is False, and check_kind stays None.
        targeted_after = make_receipt("run-14", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry(
                {"parse::small": "filtered", "parse::large": "passed"},
                selection=["parse::large"],
            ),
            "browser:checkout": suite_entry({"cart": "absent", "pay": "absent"}, state="absent"),
        })
        targeted = self.assert_verdict("verified", after=targeted_after)
        self.assertFalse(targeted["pinned_inventory_passed"])
        self.assertFalse(targeted["head_inventory_verified"])
        self.assertIsNone(targeted["route_evidence"]["check_kind"])
        held_targeted = held_prefix + [
            {"id": "v", "issue": "parser-repair", "minute": 8, "kind": "verification",
             "repair": "edit", "revision": "rev-b", "verifier": "checker",
             "scope_only": True, "findings": [],
             "results": targeted["route_evidence"]["held_verification_results"]},
        ]
        row = route_mod.route(held_targeted, held_head="rev-b")["issues"]["parser-repair"]
        self.assertEqual(row["recommendation"], "check")

        # Negative result in held mode triggers escalation naming the failed finding.
        held_failed = held_prefix + [
            {"id": "v", "issue": "parser-repair", "minute": 8, "kind": "verification",
             "repair": "edit", "revision": "rev-b", "verifier": "checker",
             "scope_only": True, "findings": [],
             "results": failed["route_evidence"]["held_verification_results"]},
        ]
        row = route_mod.route(held_failed, held_head="rev-b")["issues"]["parser-repair"]
        self.assertEqual(row["recommendation"], "escalate")
        self.assertIn("verification failed for large-input", row["reason"])

        # Missing data in held mode withholds verification event -> router stays at "verify".
        self.assertIsNone(filtered["route_evidence"]["held_verification_results"])
        row = route_mod.route(held_prefix, held_head="rev-b")["issues"]["parser-repair"]
        self.assertEqual(row["recommendation"], "verify")

    def test_renamed_case_requires_explicit_mapping(self):
        renamed_after = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large_input": "passed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        # Without explicit mapping -> withheld as unmapped_rename.
        unmapped = self.assert_verdict("unverified", after=renamed_after)
        self.assertEqual(unmapped["reasons"], ["unmapped_rename"])
        self.assertTrue(unmapped["missing_data"])
        self.assertFalse(unmapped["negative_result"])

        # With explicit mapping -> verified.
        mapped_repair = copy.deepcopy(self.repair)
        mapped_repair["case_mappings"] = [{
            "suite": "cargo:parser",
            "from_case": "parse::large",
            "to_case": "parse::large_input",
            "reason": "Renamed test for clarity in bounded repair",
        }]
        verified = self.assert_verdict("verified", repair=mapped_repair, after=renamed_after)
        case_row = verified["findings"][0]["cases"][0]
        self.assertTrue(case_row["mapped"])
        self.assertEqual(case_row["mapping_reason"], "Renamed test for clarity in bounded repair")
        self.assertEqual(case_row["subsequent_case"], "parse::large_input")
        self.assertIn("parse::large->parse::large_input",
                      verified["route_evidence"]["review_fixed"][0]["evidence"]["observed"])

        # Explicit mapping whose target case is missing in subsequent receipt -> withheld.
        wrong_target_after = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::other": "passed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        missing_target = self.assert_verdict("unverified", repair=mapped_repair, after=wrong_target_after)
        self.assertIn("case_missing", missing_target["reasons"])

        # Hijacking an already-existing passing case as rename target -> withheld.
        hijack_repair = copy.deepcopy(self.repair)
        hijack_repair["case_mappings"] = [{
            "suite": "cargo:parser",
            "from_case": "parse::large",
            "to_case": "parse::small",
            "reason": "Attempt to point at existing passing test",
        }]
        hijack = self.assert_verdict("unverified", repair=hijack_repair)
        self.assertIn("invalid_case_mapping", hijack["reasons"])
        self.assertEqual(hijack["mapping_issues"][0]["issue"], "target_exists_in_failing_receipt")

        # Original case still present and failing in after while mapped to a new passing test.
        conflict_after = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({
                "parse::small": "passed",
                "parse::large": "failed",
                "parse::large_input": "passed",
            }),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        conflict = self.assert_verdict("failed", repair=mapped_repair, after=conflict_after)
        self.assertTrue(conflict["negative_result"])
        self.assertTrue(conflict["missing_data"])
        self.assertIn("case_failed", conflict["reasons"])
        self.assertIn("invalid_case_mapping", conflict["reasons"])

        # Unmapped rename of a non-failing case in the same suite -> withheld.
        non_bound_rename = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::tiny": "passed", "parse::large": "passed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        data = self.assert_verdict("unverified", after=non_bound_rename)
        self.assertEqual(data["reasons"], ["unmapped_case_change"])

        # Explicit rename mapping for a non-failing case verifies and preserves its audit justification.
        non_bound_mapped = copy.deepcopy(self.repair)
        non_bound_mapped["case_mappings"] = [{
            "suite": "cargo:parser",
            "from_case": "parse::small",
            "to_case": "parse::tiny",
            "reason": "Renamed small-input test",
        }]
        data = self.assert_verdict("verified", repair=non_bound_mapped, after=non_bound_rename)
        self.assertEqual(data["applied_mappings"], [{
            "suite": "cargo:parser",
            "from_case": "parse::small",
            "to_case": "parse::tiny",
            "reason": "Renamed small-input test",
        }])

    def test_wrong_shard_withholds_verification(self):
        # Failing suite replaced by a different shard suite with the same case name passing.
        wrong_shard_after = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser:shard-2": suite_entry({"parse::small": "passed", "parse::large": "passed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        data = self.assert_verdict("unverified", after=wrong_shard_after)
        self.assertEqual(data["reasons"], ["wrong_shard"])
        self.assertTrue(data["missing_data"])
        self.assertFalse(data["negative_result"])

        # Target shard suite absent while sibling shard ran and passed.
        absent_shard_after = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "absent", "parse::large": "absent"}, state="absent"),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        data = self.assert_verdict("unverified", after=absent_shard_after)
        self.assertIn("wrong_shard", data["reasons"])
        self.assertIn("suite_absent", data["reasons"])
        self.assertIn("case_absent", data["reasons"])

    def test_failed_unexpected_shard_is_not_a_regression(self):
        for replacement in (True, False):
            with self.subTest(replacement=replacement):
                suites = dict(self.after["suites"])
                if replacement:
                    del suites["cargo:parser"]
                suites["cargo:parser:shard-2"] = suite_entry(
                    {"parse::small": "passed", "parse::large": "failed"},
                    state="finished" if replacement else "failed",
                )
                after = make_receipt("run-12", "rev-b", "linux-x64", suites)
                data = self.assert_verdict("unverified", after=after)
                expected = ["wrong_shard"] if replacement else ["inconsistent_suite_count", "wrong_shard"]
                self.assertEqual(data["reasons"], expected)
                self.assertTrue(data["missing_data"])
                self.assertFalse(data["negative_result"])
                self.assertEqual(data["regressions"], {"cases": [], "suites": []})
                self.assertIsNone(data["route_evidence"]["check_kind"])
                self.assertIsNone(data["route_evidence"]["held_verification_results"])
                self.assertEqual(data["route_evidence"]["review_fixed"], [])

    def test_different_revision_environment_and_run_bindings(self):
        # Wrong revision in subsequent receipt (even if failing!) -> missing data, NOT negative result.
        wrong_rev = make_receipt("run-12", "rev-other", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "failed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        data = self.assert_verdict("unverified", after=wrong_rev)
        self.assertEqual(data["reasons"], ["different_revision"])
        self.assertTrue(data["missing_data"])
        self.assertFalse(data["negative_result"])
        self.assertIsNone(data["route_evidence"]["check_kind"])

        # Same revision as before -> withheld.
        same_rev = make_receipt("run-12", "rev-a", "linux-x64", self.after["suites"])
        data = self.assert_verdict("unverified", after=same_rev)
        self.assertEqual(data["reasons"], ["different_revision"])

        # Wrong environment in subsequent receipt (even if failing!) -> missing data, NOT negative.
        wrong_env = make_receipt("run-12", "rev-b", "macos-arm64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "failed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        data = self.assert_verdict("unverified", after=wrong_env)
        self.assertEqual(data["reasons"], ["environment_mismatch"])
        self.assertTrue(data["missing_data"])
        self.assertFalse(data["negative_result"])

        # Reused run_id -> withheld.
        reused_run = make_receipt("run-10", "rev-b", "linux-x64", self.after["suites"])
        data = self.assert_verdict("unverified", after=reused_run)
        self.assertEqual(data["reasons"], ["reused_run_id"])

        # Pinned subsequent_run_id mismatch vs match.
        pinned = {**self.repair, "subsequent_run_id": "run-99"}
        data = self.assert_verdict("unverified", repair=pinned)
        self.assertEqual(data["reasons"], ["subsequent_run_mismatch"])
        pinned_ok = {**self.repair, "subsequent_run_id": "run-12"}
        self.assert_verdict("verified", repair=pinned_ok)

        # Failing receipt binding mismatches propagate into finding and nested case statuses.
        bad_before_run = {**self.before, "run_id": "run-other"}
        bad_run_data = self.assert_verdict("unverified", before=bad_before_run)
        self.assertIn("failing_run_mismatch", bad_run_data["reasons"])
        self.assertEqual(bad_run_data["findings"][0]["status"], "unverified")
        self.assertEqual(bad_run_data["findings"][0]["cases"][0]["status"], "unverified")
        self.assertIn("failing_run_mismatch", bad_run_data["findings"][0]["cases"][0]["reasons"])

        bad_before_rev = {**self.before, "revision": "rev-old"}
        bad_rev_data = self.assert_verdict("unverified", before=bad_before_rev)
        self.assertIn("failing_revision_mismatch", bad_rev_data["reasons"])
        self.assertEqual(bad_rev_data["findings"][0]["cases"][0]["status"], "unverified")
        self.assertIn("failing_revision_mismatch", bad_rev_data["findings"][0]["cases"][0]["reasons"])

        bad_before_env = {**self.before, "platform": "windows-x64"}
        bad_env_data = self.assert_verdict("unverified", before=bad_before_env)
        self.assertIn("failing_environment_mismatch", bad_env_data["reasons"])
        self.assertIn("environment_mismatch", bad_env_data["reasons"])
        self.assertEqual(bad_env_data["findings"][0]["cases"][0]["status"], "unverified")

        # Combined mismatch: baseline has wrong run_id ("run-other") while subsequent receipt
        # reuses the declared repair.failing_run_id ("run-10") with a failure -> must withhold,
        # never emit actionable negative evidence.
        after_reusing_declared_fail_id = make_receipt("run-10", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "failed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        combined = self.assert_verdict(
            "unverified", before=bad_before_run, after=after_reusing_declared_fail_id
        )
        self.assertEqual(combined["reasons"], ["failing_run_mismatch", "reused_run_id"])
        self.assertFalse(combined["negative_result"])
        self.assertTrue(combined["missing_data"])
        self.assertIsNone(combined["route_evidence"]["check_kind"])
        self.assertEqual(combined["findings"][0]["status"], "unverified")
        self.assertEqual(combined["findings"][0]["cases"][0]["status"], "unverified")

        # Cancelled failing suite with ended_at: null cannot establish post-repair ordering.
        cancelled_before_suites = copy.deepcopy(self.before["suites"])
        cancelled_before_suites["cargo:parser"].update(state="cancelled", ended_at=None)
        cancelled_before = make_receipt("run-10", "rev-a", "linux-x64", cancelled_before_suites)
        data = self.assert_verdict("unverified", before=cancelled_before)
        self.assertEqual(data["reasons"], ["missing_failing_end_time"])
        self.assertTrue(data["missing_data"])
        self.assertFalse(data["negative_result"])
        self.assertFalse(data["pinned_inventory_passed"])
        self.assertIsNone(data["route_evidence"]["check_kind"])
        self.assertEqual(data["findings"][0]["status"], "unverified")
        self.assertEqual(data["findings"][0]["cases"][0]["status"], "unverified")

        # Cancelled failing suite with ended_at: null also prevents negative attribution on after failure.
        failed_after = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "failed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        data = self.assert_verdict("unverified", before=cancelled_before, after=failed_after)
        self.assertEqual(data["reasons"], ["missing_failing_end_time"])
        self.assertFalse(data["negative_result"])
        self.assertIsNone(data["route_evidence"]["check_kind"])

        # All-absent baseline (from before_inventory.json with no suite reports) cannot produce
        # actionable negative evidence even when the subsequent receipt fails.
        absent_proc = subprocess.run(
            [sys.executable, "-I", HERE / "receipt.py", REPAIR_FIXTURES / "before_inventory.json"],
            cwd=self.home,
            env={"HOME": str(self.home), "PATH": os.defpath},
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(absent_proc.returncode, 1, absent_proc.stderr)
        absent_before = json.loads(absent_proc.stdout)
        data = self.assert_verdict("unverified", before=absent_before, after=failed_after)
        self.assertEqual(data["reasons"], ["case_not_failed_in_failing_receipt", "missing_failing_end_time"])
        self.assertTrue(data["missing_data"])
        self.assertFalse(data["negative_result"])
        self.assertIsNone(data["route_evidence"]["check_kind"])
        self.assertEqual(data["findings"][0]["status"], "unverified")
        self.assertEqual(data["findings"][0]["cases"][0]["status"], "unverified")

        # Green (non-failing) baseline also cannot produce actionable negative evidence.
        green_before = make_receipt("run-10", "rev-a", "linux-x64", {
            "cargo:parser": suite_entry(
                {"parse::small": "passed", "parse::large": "passed"},
                started_at="2025-01-01T00:01:00Z", ended_at="2025-01-01T00:01:30Z",
            ),
            "browser:checkout": suite_entry(
                {"cart": "passed", "pay": "passed"},
                started_at="2025-01-01T00:01:35Z", ended_at="2025-01-01T00:02:00Z",
            ),
        })
        data = self.assert_verdict("unverified", before=green_before, after=failed_after)
        self.assertEqual(data["reasons"], ["case_not_failed_in_failing_receipt"])
        self.assertTrue(data["missing_data"])
        self.assertFalse(data["negative_result"])
        self.assertIsNone(data["route_evidence"]["check_kind"])

        # Identical timestamps across before and after cannot prove post-repair ordering.
        same_ts = "2025-01-01T00:01:00Z"
        same_ts_before = make_receipt("run-10", "rev-a", "linux-x64", {
            "cargo:parser": suite_entry(
                {"parse::small": "passed", "parse::large": "failed"},
                started_at=same_ts, ended_at=same_ts,
            ),
            "browser:checkout": suite_entry(
                {"cart": "passed", "pay": "passed"},
                started_at=same_ts, ended_at=same_ts,
            ),
        })
        same_ts_after = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry(
                {"parse::small": "passed", "parse::large": "passed"},
                started_at=same_ts, ended_at=same_ts,
            ),
            "browser:checkout": suite_entry(
                {"cart": "passed", "pay": "passed"},
                started_at=same_ts, ended_at=same_ts,
            ),
        })
        data = self.assert_verdict("unverified", before=same_ts_before, after=same_ts_after)
        self.assertEqual(data["reasons"], ["stale_subsequent_run"])
        self.assertTrue(data["missing_data"])
        self.assertFalse(data["negative_result"])
        self.assertFalse(data["route_evidence"]["ready_for_fixed"])
        self.assertEqual(data["route_evidence"]["review_fixed"], [])
        self.assertEqual(data["findings"][0]["status"], "unverified")
        self.assertEqual(data["findings"][0]["cases"][0]["status"], "unverified")

        # Stale subsequent suite timestamp (started before failing suite ended).
        stale_suites = copy.deepcopy(self.after["suites"])
        stale_suites["cargo:parser"].update(
            started_at="2025-01-01T00:00:10Z",
            ended_at="2025-01-01T00:00:20Z",
        )
        stale_after = make_receipt("run-12", "rev-b", "linux-x64", stale_suites)
        data = self.assert_verdict("unverified", after=stale_after)
        self.assertEqual(data["reasons"], ["stale_subsequent_run"])
        self.assertFalse(data["negative_result"])
        self.assertEqual(data["findings"][0]["cases"][0]["status"], "unverified")

        # Stale target suite where bound case passed and sibling case failed -> still missing data, not negative.
        stale_sibling_fail = copy.deepcopy(stale_suites)
        stale_sibling_fail["cargo:parser"]["checks"]["parse::small"] = "failed"
        data = self.assert_verdict(
            "unverified",
            after=make_receipt("run-12", "rev-b", "linux-x64", stale_sibling_fail),
        )
        self.assertEqual(data["reasons"], ["stale_subsequent_run"])
        self.assertTrue(data["missing_data"])
        self.assertFalse(data["negative_result"])
        self.assertIsNone(data["route_evidence"]["check_kind"])
        self.assertEqual(data["regressions"], {"cases": [], "suites": []})

        # Stale subsequent receipt with bound case failing -> still missing fresh data, not negative.
        stale_fail_suites = copy.deepcopy(stale_suites)
        stale_fail_suites["cargo:parser"]["checks"]["parse::large"] = "failed"
        stale_fail_after = make_receipt("run-12", "rev-b", "linux-x64", stale_fail_suites)
        data = self.assert_verdict("unverified", after=stale_fail_after)
        self.assertEqual(data["reasons"], ["stale_subsequent_run"])
        self.assertTrue(data["missing_data"])
        self.assertFalse(data["negative_result"])

        # Stale non-target suite (passing) cannot yield a passing head check or verified verdict.
        stale_other = copy.deepcopy(self.after["suites"])
        stale_other["browser:checkout"].update(
            started_at="2025-01-01T00:00:10Z",
            ended_at="2025-01-01T00:00:20Z",
        )
        data = self.assert_verdict(
            "unverified",
            after=make_receipt("run-12", "rev-b", "linux-x64", stale_other),
        )
        self.assertEqual(data["reasons"], ["stale_subsequent_run"])
        self.assertFalse(data["pinned_inventory_passed"])
        self.assertFalse(data["negative_result"])
        self.assertIsNone(data["route_evidence"]["check_kind"])
        self.assertEqual(data["findings"][0]["status"], "unverified")
        self.assertEqual(data["findings"][0]["cases"][0]["status"], "unverified")

        # Cross-suite freshness boundary: a non-target suite that ran after its own before-run
        # but BEFORE the failing run finished must still be withheld as stale.
        cross_before = make_receipt("run-10", "rev-a", "linux-x64", {
            "browser:checkout": suite_entry(
                {"cart": "passed", "pay": "passed"},
                started_at="2025-01-01T00:00:00Z", ended_at="2025-01-01T00:00:10Z",
            ),
            "cargo:parser": suite_entry(
                {"parse::small": "passed", "parse::large": "failed"},
                started_at="2025-01-01T00:01:00Z", ended_at="2025-01-01T00:01:30Z",
            ),
        })
        cross_after = make_receipt("run-12", "rev-b", "linux-x64", {
            "browser:checkout": suite_entry(
                {"cart": "passed", "pay": "passed"},
                started_at="2025-01-01T00:00:20Z", ended_at="2025-01-01T00:00:30Z",
            ),
            "cargo:parser": suite_entry(
                {"parse::small": "passed", "parse::large": "passed"},
                started_at="2025-01-01T00:08:00Z", ended_at="2025-01-01T00:08:30Z",
            ),
        })
        data = self.assert_verdict("unverified", before=cross_before, after=cross_after)
        self.assertEqual(data["reasons"], ["stale_subsequent_run"])
        self.assertFalse(data["pinned_inventory_passed"])
        self.assertIsNone(data["route_evidence"]["check_kind"])
        self.assertEqual(data["findings"][0]["status"], "unverified")
        self.assertEqual(data["findings"][0]["cases"][0]["status"], "unverified")

        # Stale non-target suite (failing) does not emit a negative regression result.
        stale_other_fail = copy.deepcopy(stale_other)
        stale_other_fail["browser:checkout"]["checks"]["pay"] = "failed"
        data = self.assert_verdict(
            "unverified",
            after=make_receipt("run-12", "rev-b", "linux-x64", stale_other_fail),
        )
        self.assertEqual(data["reasons"], ["stale_subsequent_run"])
        self.assertFalse(data["negative_result"])
        self.assertIsNone(data["route_evidence"]["check_kind"])
        self.assertEqual(data["regressions"], {"cases": [], "suites": []})

    def test_ignored_skipped_cancelled_absent_and_missing_vs_negative(self):
        # Missing subsequent receipt (omitted on CLI).
        missing = self.assert_verdict("unverified", after=None)
        self.assertTrue(missing["missing_data"])
        self.assertFalse(missing["negative_result"])
        self.assertIsNone(missing["subsequent_receipt"])
        self.assertEqual(missing["reasons"], ["missing_subsequent_receipt"])

        # Non-passing, non-failing case statuses are withheld as missing data, never negative.
        for status in ("ignored", "skipped", "filtered", "cancelled", "absent"):
            with self.subTest(status=status):
                selection = ["parse::small"] if status == "filtered" else "all"
                after = make_receipt("run-12", "rev-b", "linux-x64", {
                    "cargo:parser": suite_entry(
                        {"parse::small": "passed", "parse::large": status},
                        selection=selection,
                    ),
                    "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
                })
                data = self.assert_verdict("unverified", after=after)
                self.assertTrue(data["missing_data"])
                self.assertFalse(data["negative_result"])
                self.assertEqual(data["reasons"], [f"case_{status}"])
                self.assertEqual(data["findings"][0]["cases"][0]["after_status"], status)
                self.assertIsNone(data["route_evidence"]["check_kind"])

        # Suite cancelled -> missing data.
        cancelled_suite = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry(
                {"parse::small": "passed", "parse::large": "passed"},
                state="cancelled",
                ended_at=None,
            ),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        data = self.assert_verdict("unverified", after=cancelled_suite)
        self.assertEqual(data["reasons"], ["suite_cancelled"])
        self.assertFalse(data["negative_result"])

        # Suite failed (runner crash even after case passed) -> negative result.
        failed_suite = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry(
                {"parse::small": "passed", "parse::large": "passed"},
                state="failed",
            ),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        data = self.assert_verdict("failed", after=failed_suite)
        self.assertTrue(data["negative_result"])
        self.assertFalse(data["missing_data"])
        self.assertEqual(data["reasons"], ["suite_failed"])
        self.assertEqual(data["route_evidence"]["check_kind"], "failed")
        self.assertIn("suite failed",
                      data["route_evidence"]["held_verification_results"][0]["evidence"]["observed"])

        # Regression in another case -> negative result, no ready_for_fixed, no held_verification_results.
        regressed_case = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "passed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "failed"}),
        })
        data = self.assert_verdict("failed", after=regressed_case)
        self.assertTrue(data["negative_result"])
        self.assertEqual(data["reasons"], ["regression_failed"])
        self.assertEqual(data["regressions"]["cases"], [{"suite": "browser:checkout", "case": "pay"}])
        self.assertFalse(data["route_evidence"]["ready_for_fixed"])
        self.assertIsNone(data["route_evidence"]["held_verification_results"])

        # Regression in another suite runner -> negative result.
        regressed_suite = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "passed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}, state="failed"),
        })
        data = self.assert_verdict("failed", after=regressed_suite)
        self.assertEqual(data["regressions"]["suites"], ["browser:checkout"])
        self.assertIsNone(data["route_evidence"]["held_verification_results"])

    def test_multi_finding_partial_failure_and_gaps(self):
        before = make_receipt("run-10", "rev-a", "linux-x64", {
            "cargo:parser": suite_entry(
                {"parse::small": "passed", "parse::large": "failed"},
                started_at="2025-01-01T00:01:00Z", ended_at="2025-01-01T00:01:30Z",
            ),
            "browser:checkout": suite_entry(
                {"cart": "passed", "pay": "failed"},
                started_at="2025-01-01T00:01:35Z", ended_at="2025-01-01T00:02:00Z",
            ),
        })
        repair = {
            **self.repair,
            "findings": [
                {"id": "large-input", "command": "cargo test --package parser",
                 "cases": [{"suite": "cargo:parser", "case": "parse::large"}]},
                {"id": "checkout-pay", "command": "browser test checkout",
                 "cases": [{"suite": "browser:checkout", "case": "pay"}]},
            ],
        }
        # One passes, one fails -> negative result with complete held_verification_results.
        after_one_fail = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "passed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "failed"}),
        })
        data = self.assert_verdict("failed", repair=repair, before=before, after=after_one_fail)
        self.assertTrue(data["negative_result"])
        self.assertFalse(data["missing_data"])
        held = data["route_evidence"]["held_verification_results"]
        self.assertEqual([(item["id"], item["result"]) for item in held],
                         [("large-input", "passed"), ("checkout-pay", "failed")])

        # One passes, one filtered (consistent context) -> overall unverified with route_evidence withheld,
        # while per-finding/per-case visibility distinguishes the passing finding from the filtered one.
        after_pass_filtered = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "passed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "filtered"}, selection=["cart"]),
        })
        data = self.assert_verdict("unverified", repair=repair, before=before, after=after_pass_filtered)
        self.assertFalse(data["negative_result"])
        self.assertTrue(data["missing_data"])
        self.assertEqual(data["reasons"], ["case_filtered"])
        self.assertFalse(data["route_evidence"]["ready_for_fixed"])
        self.assertIsNone(data["route_evidence"]["held_verification_results"])
        self.assertEqual([f["status"] for f in data["findings"]], ["verified", "unverified"])
        self.assertEqual(data["findings"][1]["cases"][0]["reasons"], ["case_filtered"])

        # One fails, one filtered -> negative result + missing data both visible; held_verification_results None.
        after_mixed = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "filtered"},
                                        selection=["parse::small"]),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "failed"}),
        })
        data = self.assert_verdict("failed", repair=repair, before=before, after=after_mixed)
        self.assertTrue(data["negative_result"])
        self.assertTrue(data["missing_data"])
        self.assertEqual(data["reasons"], ["case_failed", "case_filtered"])
        self.assertIsNone(data["route_evidence"]["held_verification_results"])

    def test_invalid_binding_preserves_other_failing_case_evidence(self):
        # Only parse::large failed before the repair. The pay binding is invalid.
        self.repair["findings"].append({
            "id": "checkout-pay", "command": "browser test checkout",
            "cases": [{"suite": "browser:checkout", "case": "pay"}],
        })
        for status, verdict in (("filtered", "unverified"), ("failed", "failed")):
            with self.subTest(status=status):
                after = make_receipt("run-12", "rev-b", "linux-x64", {
                    "cargo:parser": suite_entry(
                        {"parse::small": "passed", "parse::large": status},
                        selection=["parse::small"] if status == "filtered" else "all",
                    ),
                    "browser:checkout": self.after["suites"]["browser:checkout"],
                })
                data = self.assert_verdict(verdict, after=after)
                invalid = "case_not_failed_in_failing_receipt"
                self.assertEqual(data["reasons"], [f"case_{status}", invalid])
                valid_row, invalid_row = data["findings"]
                self.assertEqual(valid_row["cases"][0]["reasons"], [f"case_{status}"])
                self.assertEqual(valid_row["status"], verdict)
                self.assertEqual(invalid_row["cases"][0]["reasons"], [invalid])
                self.assertEqual(invalid_row["status"], "unverified")
                self.assertTrue(data["missing_data"])
                self.assertEqual(data["negative_result"], status == "failed")
                self.assertIsNone(data["route_evidence"]["held_verification_results"])
                self.assertEqual(data["route_evidence"]["review_fixed"], [])

    def test_inconsistent_suite_count_and_binding_completeness(self):
        # Dropped non-target suite (2 suites -> 1 suite).
        dropped_suite = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "passed"}),
        })
        data = self.assert_verdict("unverified", after=dropped_suite)
        self.assertEqual(data["reasons"], ["inconsistent_suite_count"])
        self.assertEqual(data["findings"][0]["status"], "unverified")
        self.assertEqual(data["findings"][0]["cases"][0]["status"], "unverified")
        self.assertIn("inconsistent_suite_count", data["findings"][0]["cases"][0]["reasons"])

        # Added suite (2 suites -> 3 suites).
        added_suite = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::small": "passed", "parse::large": "passed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
            "extra:suite": suite_entry({"x": "passed"}),
        })
        data = self.assert_verdict("unverified", after=added_suite)
        self.assertIn("inconsistent_suite_count", data["reasons"])
        self.assertIn("wrong_shard", data["reasons"])

        # Dropped case in target suite (2 cases -> 1 case).
        dropped_case = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({"parse::large": "passed"}),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        data = self.assert_verdict("unverified", after=dropped_case)
        self.assertEqual(data["reasons"], ["inconsistent_suite_count"])

        # Added case in target suite (2 cases -> 3 cases).
        added_case = make_receipt("run-12", "rev-b", "linux-x64", {
            "cargo:parser": suite_entry({
                "parse::small": "passed", "parse::large": "passed", "parse::extra": "passed"
            }),
            "browser:checkout": suite_entry({"cart": "passed", "pay": "passed"}),
        })
        data = self.assert_verdict("unverified", after=added_case)
        self.assertEqual(data["reasons"], ["inconsistent_suite_count"])

        # Unbound failing case in before receipt cannot be silently ignored.
        two_failures_before = make_receipt("run-10", "rev-a", "linux-x64", {
            "cargo:parser": suite_entry(
                {"parse::small": "passed", "parse::large": "failed"},
                started_at="2025-01-01T00:01:00Z", ended_at="2025-01-01T00:01:30Z",
            ),
            "browser:checkout": suite_entry(
                {"cart": "passed", "pay": "failed"},
                started_at="2025-01-01T00:01:35Z", ended_at="2025-01-01T00:02:00Z",
            ),
        })
        data = self.assert_verdict("unverified", before=two_failures_before)
        self.assertEqual(data["reasons"], ["unbound_failing_cases"])
        self.assertEqual(data["unbound_failing_cases"], [{"suite": "browser:checkout", "case": "pay"}])

        # Bound case did not actually fail in before receipt.
        green_before = make_receipt("run-10", "rev-a", "linux-x64", {
            "cargo:parser": suite_entry(
                {"parse::small": "passed", "parse::large": "passed"},
                started_at="2025-01-01T00:01:00Z", ended_at="2025-01-01T00:01:30Z",
            ),
            "browser:checkout": suite_entry(
                {"cart": "passed", "pay": "passed"},
                started_at="2025-01-01T00:01:35Z", ended_at="2025-01-01T00:02:00Z",
            ),
        })
        data = self.assert_verdict("unverified", before=green_before)
        self.assertEqual(data["reasons"], ["case_not_failed_in_failing_receipt"])

    def test_invalid_inputs_tampered_receipts_and_no_leakage(self):
        # Tampered receipt totals or verdict rejected with exit 2.
        tampered_totals = copy.deepcopy(self.after)
        tampered_totals["totals"]["passed"] = 99
        self.assert_invalid(after=tampered_totals)

        tampered_verdict = copy.deepcopy(self.after)
        tampered_verdict["verdict"] = "incomplete"
        self.assert_invalid(after=tampered_verdict)

        tampered_selection = copy.deepcopy(self.after)
        tampered_selection["suites"]["cargo:parser"]["selection"] = ["parse::small"]
        self.assert_invalid(after=tampered_selection)

        extra_field_receipt = {**self.after, "extra": "private-marker"}
        self.assert_invalid(after=extra_field_receipt)

        # Unhashable JSON values (lists/objects) never crash with uncaught TypeError or leak paths.
        for bad_value in ([], {}, 123, True, None):
            with self.subTest(bad_state=bad_value):
                bad_state_receipt = copy.deepcopy(self.after)
                bad_state_receipt["suites"]["cargo:parser"]["state"] = bad_value
                self.assert_invalid(after=bad_state_receipt)
            with self.subTest(bad_check=bad_value):
                bad_check_receipt = copy.deepcopy(self.after)
                bad_check_receipt["suites"]["cargo:parser"]["checks"]["parse::large"] = bad_value
                self.assert_invalid(after=bad_check_receipt)
            with self.subTest(bad_selection=bad_value):
                bad_sel_receipt = copy.deepcopy(self.after)
                bad_sel_receipt["suites"]["cargo:parser"]["selection"] = [bad_value]
                self.assert_invalid(after=bad_sel_receipt)

        # Duplicate JSON key rejected.
        dup_json = json.dumps(self.after).replace(
            '"parse::large":', '"parse::large": "failed", "parse::large":'
        )
        self.assert_invalid(after=dup_json)

        # Unparseable input, missing file path, and option-like filenames never leak content or paths.
        self.assert_invalid(after="private-marker")
        self.assert_invalid(raw_paths=[
            REPAIR_FIXTURES / "repair.json",
            REPAIR_FIXTURES / "before_receipt.json",
            self.home / "private-marker-missing.json",
        ])
        self.assert_invalid(raw_paths=[
            REPAIR_FIXTURES / "repair.json",
            REPAIR_FIXTURES / "before_receipt.json",
            "--private-marker.json",
        ])
        self.assert_invalid(raw_paths=[])

        # Malformed repair specs rejected with exit 2.
        bad_repairs = [
            {**self.repair, "reviewed_revision": "rev-a"},
            {**self.repair, "subsequent_run_id": "run-10"},
            {**self.repair, "findings": []},
            {**self.repair, "findings": [{"id": "f", "command": "cmd\nwhoami", "cases": [{"suite": "cargo:parser", "case": "parse::large"}]}]},
            {**self.repair, "findings": [{"id": "f", "command": "   ", "cases": [{"suite": "cargo:parser", "case": "parse::large"}]}]},
            {**self.repair, "findings": [{"id": "f", "command": "cmd", "cases": []}]},
            {**self.repair, "findings": [self.repair["findings"][0], self.repair["findings"][0]]},
            {**self.repair, "case_mappings": [{"suite": "cargo:parser", "from_case": "parse::large", "to_case": "parse::large", "reason": "same"}]},
            {**self.repair, "case_mappings": [
                {"suite": "cargo:parser", "from_case": "parse::large", "to_case": "parse::a", "reason": "one"},
                {"suite": "cargo:parser", "from_case": "parse::small", "to_case": "parse::a", "reason": "two"},
            ]},
            {**self.repair, "unknown_key": "private-marker"},
        ]
        for bad in bad_repairs:
            with self.subTest(bad=bad):
                self.assert_invalid(repair=bad)


if __name__ == "__main__":
    unittest.main()
