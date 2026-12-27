"""Compare actual release coverage outputs using disposable local history."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from metrics.release_coverage.capability import report
from metrics.release_coverage.demo import git
from metrics.release_regressions import compare
from metrics.release_regressions.demo import history, pair


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        self.repo = self.home / "repo"
        self.env = dict(HOME=str(self.home), PATH=os.defpath,
                        PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
        self.inputs = history(self.repo)
        self.spec, self.releases, self.receipts = pair(self.inputs, "v4", "v5")
        self.asset = self.releases[1]["assets"][0]

    def result(self):
        return compare(self.repo, self.spec, self.releases, self.receipts)

    def test_demo_matches_documented_pairs(self):
        output = subprocess.check_output(
            [sys.executable, "-m", "metrics.release_regressions.demo"],
            env=self.env, timeout=20)
        observed = [(r["before"]["tag"], r["after"]["tag"], r["change"], r["regression"])
                    for r in json.loads(output)]
        self.assertEqual(observed, [
            ("v4", "v5", "confirmed_broken", True),
            ("v4", "v6", "newly_missing", None),
            ("v5", "v7", "recovered", None),
            ("v4", "v7", "preserved", False),
        ])

    def test_all_worker_transitions(self):
        states = (True, False, None)
        for old, changes in (
            (True, ("preserved", "confirmed_broken", "newly_missing")),
            (False, ("recovered", "still_broken", "now_unknown")),
            (None, ("newly_verified", "newly_failed", "still_unknown")),
        ):
            for new, change in zip(states, changes):
                with self.subTest(old=old, new=new):
                    self.receipts[1]["passed"] = old
                    self.receipts[3]["passed"] = new
                    expected = {True: False, False: True, None: None}[new] if old is True else None
                    result = self.result()
                    for item in (result, result["rows"][1]):
                        self.assertIs(item["before"]["verified"], old)
                        self.assertIs(item["after"]["verified"], new)
                        self.assertEqual(item["change"], change)
                        self.assertIs(item["regression"], expected)

    def test_partial_release_and_recovery_with_exact_references(self):
        self.releases.reverse()
        self.receipts.reverse()
        result = self.result()
        self.assertIs(result["regression"], True)
        self.assertEqual(result["after"]["asset_ref"], "releases#/0/assets/0")
        observer, worker, summary = result["rows"]
        self.assertEqual(observer["change"], "preserved")
        self.assertEqual(summary["change"], "still_unknown")
        self.assertEqual(worker["change"], "confirmed_broken")
        self.assertEqual(worker["before"]["receipt_ref"], "receipts#/2")
        self.assertEqual(worker["after"]["receipt_ref"], "receipts#/0")
        self.assertEqual(worker["after"]["installed_reason"], "probe_failed")
        self.assertEqual(worker["stages"]["included_in_tag"], "preserved")
        self.assertEqual(worker["stages"]["installed_working"], "confirmed_broken")
        fixed = compare(self.repo, *pair(self.inputs, "v5", "v7"))
        self.assertEqual(fixed["change"], "recovered")
        self.assertEqual(fixed["rows"][1]["change"], "recovered")
        self.assertIs(fixed["after"]["verified"], True)
        self.assertIsNone(fixed["regression"])

    def test_missing_or_unbound_probe_never_implies_loss_or_success(self):
        worker = self.receipts[-1]
        for change, reason in ((dict(passed=None), "result_missing"),
                               (dict(platform="linux-x64"), "platform_mismatch"),
                               (dict(sha256=self.receipts[0]["sha256"]), "different_build")):
            with self.subTest(reason=reason), patch.dict(worker, change):
                result = self.result()
                self.assertIsNone(result["regression"])
                self.assertIsNone(result["after"]["verified"])
                row = result["rows"][1]
                self.assertEqual(row["change"], "newly_missing")
                self.assertEqual(row["after"]["installed_reason"], reason)
                self.assertIsNone(row["after"]["receipt_ref"])
                self.assertEqual(row["after"]["unused_receipt_ref"], "receipts#/3")
        self.receipts.pop()
        result = self.result()
        self.assertIsNone(result["regression"])
        self.assertEqual(result["change"], "newly_missing")
        self.assertIsNone(result["rows"][1]["after"]["unused_receipt_ref"])
        self.receipts.clear()
        self.assertEqual(self.result()["change"], "still_unknown")

    def test_wrong_platform_and_disjoint_successes_cannot_complete_a_build(self):
        result = compare(self.repo, *pair(self.inputs, "v4", "v6"))
        self.assertIsNone(result["after"]["asset_ref"])
        self.assertIsNone(result["regression"])
        self.assertIsNone(result["after"]["verified"])
        self.assertEqual(result["rows"][0]["after"]["artifact_reason"], "platform_mismatch")
        self.receipts = self.receipts[1:3]  # Only v4 worker and v5 observer passed.
        result = self.result()
        self.assertIsNone(result["before"]["verified"])
        self.assertIsNone(result["after"]["verified"])
        self.assertEqual(result["rows"][0]["change"], "newly_verified")
        self.assertIsNone(result["regression"])

    def test_optional_loss_is_visible_but_cannot_block_mandatory_rows(self):
        self.spec["rows"][1]["required"] = False
        result = self.result()
        self.assertIs(result["rows"][1]["regression"], True)
        self.assertEqual(result["change"], "preserved")
        self.assertIs(result["regression"], False)
        self.assertIs(result["after"]["verified"], True)

    def test_newly_absent_revision_even_without_a_probe(self):
        # A later maintenance release contains only the observer.
        git(self.repo, "tag", "-f", "v5", "v2")
        revision = git(self.repo, "rev-parse", "v2^{commit}")
        self.releases[1]["revision"] = self.asset["revision"] = revision
        self.receipts.pop()
        result = self.result()
        self.assertIs(result["regression"], True)
        worker = result["rows"][1]
        self.assertEqual(worker["after"]["tag_reason"], "not_ancestor_no_backport_claim")
        self.assertEqual(worker["stages"]["included_in_tag"], "confirmed_broken")
        self.assertEqual(worker["stages"]["installed_working"], "newly_missing")

    def test_asset_checks_survive_passing_probes(self):
        self.receipts[-1]["passed"] = True
        for change, expected, stage in (
            (dict(withdrawn=True), True, "available"),
            (dict(observed_sha256=None), None, "artifact_verified"),
            (dict(observed_sha256="0" * 64), True, "artifact_verified"),
        ):
            with self.subTest(stage=stage), patch.dict(self.asset, change):
                result = self.result()
                self.assertIs(result["regression"], expected)
                worker = result["rows"][1]
                self.assertEqual(worker["stages"][stage], result["change"])
                self.assertEqual(worker["stages"]["installed_working"], "preserved")

    def test_ambiguous_or_foreign_evidence_rejected_before_git(self):
        with patch("metrics.release_coverage.capability.inclusion", side_effect=AssertionError):
            for target, change in (
                (self.spec, dict(tags=["v4"])),
                (self.spec, dict(tags=["v4", "v4"])),
                (self.spec["rows"][0], dict(required=1)),
                (self.releases[1], dict(assets=[self.asset, dict(self.asset, sha256="0" * 64)])),
                (self.receipts[-1], dict(project="other")),
                (self.receipts[-1], dict(repository="example/other")),
                (self.receipts[-1], dict(tag="v7")),
                (self.receipts[-1], dict(probe="other")),
                (self.receipts[-1], dict(revision="0" * 40)),
            ):
                with self.subTest(change=change), patch.dict(target, change), self.assertRaises(ValueError):
                    self.result()
            self.receipts.append(dict(self.receipts[0], passed=False))
            with self.assertRaises(ValueError):
                self.result()

    def cli(self, *extra):
        args = [sys.executable, "-m", "metrics.release_regressions", "--repo", self.repo]
        for key, value in (("capability", self.spec), ("releases", self.releases),
                           ("receipts", self.receipts)):
            path = self.home / key
            path.write_text(json.dumps(value), encoding="ascii")
            args.extend(["--" + key, path])
        return subprocess.run([*args, *extra], capture_output=True, timeout=20, env=self.env)

    def test_saved_reports_must_match_replay_and_errors_do_not_disclose_inputs(self):
        paths = []
        for tag in self.spec["tags"]:
            saved = report(self.repo, dict(self.spec, tags=[tag]),
                           [r for r in self.releases if r["tag"] == tag],
                           [r for r in self.receipts if r["tag"] == tag])
            path = self.home / tag
            path.write_text(json.dumps(saved), encoding="ascii")
            paths.append(path)
        result = self.cli("--reports", *paths)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.result())
        self.assertNotIn(self.asset["sha256"].encode(), result.stdout)
        self.assertNotIn(b"acceptance/widgets", result.stdout)
        for target, change in ((saved, dict(platform="other")),
                               (saved["releases"][0], dict(verified=0)),
                               (saved["releases"][0]["rows"][1], dict(required=False))):
            with self.subTest(change=change), patch.dict(target, change):
                path.write_text(json.dumps(saved), encoding="ascii")
                self.assert_rejected(self.cli("--reports", *paths))
        path.write_text(json.dumps(saved), encoding="ascii")
        self.receipts.pop()
        self.assert_rejected(self.cli("--reports", *paths))
        path.unlink()
        path.symlink_to(paths[0])
        self.assert_rejected(self.cli("--reports", *paths))

    def assert_rejected(self, process):
        self.assertEqual(process.returncode, 2)
        self.assertEqual(process.stdout, b"")
        self.assertEqual(process.stderr, b"Invalid arguments, scope or input. See --help.\n")
