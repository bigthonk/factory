"""Only synthetic matrices, disposable Git histories and isolated CLI homes."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from integrations.exograph.release_receipts import collect
from integrations.exograph.release_receipts.demo import CHECKOUT, FIXTURES, evidence
from metrics.release_coverage import report
from metrics.release_coverage.demo import example


class Receipts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = tempfile.TemporaryDirectory()
        cls.addClassCleanup(home.cleanup)
        cls.root = Path(home.name).resolve()
        cls.repo = cls.root / "repo"
        cls.base, cls.releases, cls.expected = example(cls.repo)

    def setUp(self):
        self.select("verify-citations")

    def select(self, probe):
        self.query = dict(self.base, probe=probe)
        filename = "codex.json" if probe == "codex-workflow" else "mixed.json"
        self.raw = (FIXTURES / filename).read_bytes()
        self.install, self.run = evidence(self.expected, self.raw, probe)

    def observe(self):
        return collect(self.query, self.install, self.run, CHECKOUT, self.raw)

    def replace(self, raw):
        self.raw = raw
        self.run["matrix_sha256"] = hashlib.sha256(raw).hexdigest()

    def test_complete_mixed_run_and_opt_in_through_coverage(self):
        for probe, passed, reason in (
            ("verify-citations", True, "probe_passed"),
            ("installed-handoff", False, "probe_failed"),
            ("recorded-history", None, "result_missing"),  # skipped unittest
            ("client-freshness", None, "result_missing"),  # timeout
            ("codex-workflow", False, "probe_failed"),
        ):
            with self.subTest(probe=probe):
                self.select(probe)
                receipt = self.observe()
                self.assertEqual(receipt, dict(self.expected, probe=probe, passed=passed))
                old, target, port = report(self.repo, self.query, self.releases, receipt)
                self.assertIs(target["included_in_tag"], True)
                self.assertIs(target["artifact_verified"], True)
                self.assertIs(target["installed_working"], passed)
                self.assertEqual(target["installed_reason"], reason)
                for other in old, port:
                    self.assertIsNone(other["installed_working"])
                    self.assertEqual(other["installed_reason"], "different_tag")

    def test_missing_prerequisite_is_unknown(self):
        self.select("installed-handoff")
        matrix = json.loads(self.raw)
        matrix[0]["results"][1].update(status="missing_prerequisite", step="claude")
        self.replace(json.dumps(matrix).encode())
        self.assertIsNone(self.observe()["passed"])

    def test_all_pass_still_only_covers_one_probe(self):
        matrix = json.loads(self.raw)
        for row in matrix[0]["results"]:
            row.update(status="pass")
            row.pop("step", None)
        self.replace(json.dumps(matrix).encode())
        with self.assertRaises(ValueError):
            self.observe()  # contradictory process status
        self.run["exit_code"] = 0
        receipt = self.observe()
        self.assertIs(receipt["passed"], True)
        with self.assertRaises(ValueError):
            report(self.repo, dict(self.query, probe="installed-handoff"), self.releases, receipt)

    def test_failed_shared_probe_cannot_coexist_with_a_pass(self):
        matrix = json.loads(self.raw)
        rows = matrix[0]["results"]
        rows[1]["step"] = "--help"
        self.replace(json.dumps(matrix).encode())
        with self.assertRaises(ValueError):
            self.observe()
        for row in rows:
            row.update(status="incompatible_response", step="--help")
        self.replace(json.dumps(matrix).encode())
        self.assertIs(self.observe()["passed"], False)

    def test_complete_version_failure_and_limits_through_coverage(self):
        for probe in ("verify-citations", "codex-workflow"):
            self.select(probe)
            matrix = json.loads(self.raw)
            matrix[0]["version"] = None
            for step, status, reason in (
                ("--version", "incompatible_response", "probe_failed"),
                ("--version timeout", "inconclusive", "result_missing"),
                ("--version output limit", "inconclusive", "result_missing"),
                ("binary", "missing_prerequisite", "result_missing"),
            ):
                with self.subTest(probe=probe, step=step):
                    for row in matrix[0]["results"]:
                        row.update(status=status, step=step)
                    self.replace(json.dumps(matrix).encode())
                    results = report(self.repo, self.query, self.releases, self.observe())
                    self.assertEqual(results[1]["installed_reason"], reason)

    def test_reject_inconsistent_version_failure(self):
        matrix = json.loads(self.raw)
        for row in matrix[0]["results"]:
            row.update(status="incompatible_response", step="--version")
        self.replace(json.dumps(matrix).encode())  # version was present
        with self.assertRaises(ValueError):
            self.observe()
        matrix[0]["version"] = None
        matrix[0]["results"][0]["status"] = "inconclusive"
        self.replace(json.dumps(matrix).encode())
        with self.assertRaises(ValueError):
            self.observe()

    def test_same_version_different_executable_and_scope_mismatches(self):
        for key, bad in (
            ("binary_sha256", "c" * 64), ("checkout_head", self.query["revision"]),
            ("checkout_clean", False), ("checkout_clean", 1), ("platform", "linux-x64"),
            ("tag", "v1"), ("project", "other"), ("repository", "else/where"),
            ("issue", True), ("issue", 2), ("revision", CHECKOUT), ("acceptance_id", "other"),
            ("probe", "installed-handoff"), ("exit_code", True), ("exit_code", 2),
            ("matrix_sha256", "0" * 64), ("extra", "unexpected"),
        ):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                collect(self.query, self.install, dict(self.run, **{key: bad}), CHECKOUT, self.raw)
        with self.assertRaises(ValueError):
            collect(self.query, self.install, self.run, "d" * 40, self.raw)
        with self.assertRaises(ValueError):
            collect(self.query, self.install, self.run, CHECKOUT, self.raw + b" ")

    def test_independent_installation_and_query_must_agree(self):
        for key, bad in (("binary_sha256", "c" * 64), ("version", "0.1.0"),
                         ("sha256", "short"), ("platform", "other"), ("tag", "v1"),
                         ("repository", "other"), ("project", "other")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                collect(self.query, dict(self.install, **{key: bad}), self.run, CHECKOUT, self.raw)
        self.install["platform"] = self.run["platform"] = "linux-x64"
        with self.assertRaises(ValueError):
            self.observe()

    def test_package_and_executable_digests_are_distinct(self):
        self.install["sha256"] = "f" * 64
        row = report(self.repo, self.query, self.releases, self.observe())[1]
        self.assertEqual(row["installed_reason"], "different_build")
        self.assertIsNone(row["installed_working"])

    def test_partial_ambiguous_and_malformed_matrices(self):
        entry = json.loads(self.raw)[0]
        rows = entry["results"]
        for matrix in ([], [entry, entry], [dict(entry, version=None)], [dict(entry, extra=0)],
                       [dict(entry, results=rows[:-1])], [dict(entry, results=rows[:3] + rows[:1])]):
            with self.subTest(matrix=matrix), self.assertRaises(ValueError):
                self.replace(json.dumps(matrix).encode())
                self.observe()
        for change in (dict(workflow="unknown"), dict(status="skipped"), dict(step=""),
                       dict(status="pass"), dict(status=[]), dict(extra="detail")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                modified = deepcopy(entry)
                modified["results"][2].update(change)
                self.replace(json.dumps([modified]).encode())
                self.observe()
        del rows[1]["step"]
        self.replace(json.dumps([entry]).encode())
        with self.assertRaises(ValueError):
            self.observe()

    def test_opt_in_requires_its_own_identity_and_full_result(self):
        self.select("codex-workflow")
        entry = json.loads(self.raw)[0]
        for change in (dict(binary_sha256=None), dict(binary_sha256="c" * 64),
                       dict(checkout_head="d" * 40), dict(results=[])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.replace(json.dumps([dict(entry, **change)]).encode())
                self.observe()

    def test_codex_pass_with_independent_git_object_formats(self):
        self.select("codex-workflow")
        matrix = json.loads(self.raw)
        matrix[0]["results"] = [dict(workflow="codex-workflow", status="pass")]
        self.run["exit_code"] = 0
        for algorithm, width in (("sha256", 40), ("sha1", 64)):
            with self.subTest(algorithm=algorithm):
                repo = self.root / algorithm
                query, releases, _ = example(repo, algorithm)
                query["probe"] = self.run["probe"]
                self.run["revision"] = query["revision"]
                checkout = "c" * width
                self.run["checkout_head"] = matrix[0]["checkout_head"] = checkout
                self.replace(json.dumps(matrix).encode())
                receipt = collect(query, self.install, self.run, checkout, self.raw)
                row = report(repo, query, releases, receipt)[1]
                self.assertEqual(row["installed_reason"], "probe_passed")

    def test_checkout_must_be_a_full_commit_id(self):
        for checkout in ("b" * 39, "b" * 41, "b" * 65, "z" * 40, None):
            with self.subTest(checkout=checkout), self.assertRaisesRegex(
                    ValueError, "^invalid release receipt evidence$"):
                run = dict(self.run, checkout_head=checkout)
                collect(self.query, self.install, run, checkout, self.raw)

    def cli(self, module, *args):
        return subprocess.run([sys.executable, "-m", module, *args], capture_output=True,
                              timeout=15, env=dict(HOME=str(self.root), PATH=os.defpath,
                                                  PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1"))

    def collector(self):
        args = ["--checkout-commit", CHECKOUT, "--matrix", self.root / "matrix"]
        for name, value in (("query", self.query), ("installation", self.install), ("run", self.run)):
            path = self.root / name
            path.write_text(json.dumps(value), encoding="ascii")
            args.extend(["--" + name, path])
        return self.cli("integrations.exograph.release_receipts", *args)

    def test_cli_receipt_consumed_unchanged(self):
        (self.root / "matrix").write_bytes(self.raw)
        result = self.collector()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.observe())
        (self.root / "receipt").write_bytes(result.stdout)
        (self.root / "releases").write_text(json.dumps(self.releases), encoding="ascii")
        coverage = self.cli("metrics.release_coverage", "--repo", self.repo,
                            "--query", self.root / "query", "--receipt", self.root / "receipt",
                            "--releases", self.root / "releases")
        self.assertEqual(coverage.returncode, 0, coverage.stderr)
        self.assertEqual(json.loads(coverage.stdout)[1]["installed_reason"], "probe_passed")

    def test_cli_rejects_unsafe_input_without_echo(self):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            target = Path(directory) / "matrix"
            target.write_bytes(self.raw)
            path = self.root / "matrix"
            path.unlink(missing_ok=True)
            path.symlink_to(target)
            self.rejected()
            path.unlink()
            for raw in (self.raw.replace(b'"version":', b'"version":"hidden","version":'),
                        self.raw + b" " * (1024 * 1024), b"\xff", b"[" * 2000, b"hidden"):
                self.replace(raw)
                path.write_bytes(raw)
                self.rejected()

    def rejected(self):
        result = self.collector()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"Invalid arguments, scope or evidence. See --help.\n")
