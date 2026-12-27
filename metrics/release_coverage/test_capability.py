"""Offline capability checks with isolated synthetic history and client evidence."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from metrics.release_coverage.capability import report
from metrics.release_coverage.capability_demo import scenario
from metrics.release_coverage.demo import git


class CapabilityTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        self.repo = self.home / "repo"
        self.spec, self.releases, self.receipts = scenario(self.repo)
        self.observer, self.worker, self.summary = self.spec["rows"]
        self.build = self.releases[-1]["assets"][0]

    def result(self):
        return report(self.repo, self.spec, self.releases, self.receipts)

    def cli(self, *extra, single=False):
        args = [sys.executable, "-m", "metrics.release_coverage", "--repo", self.repo]
        mode, query = "capability", self.spec
        if single:
            mode = "query"
            query = dict(project=self.spec["project"], platform=self.spec["platform"],
                         tags=self.spec["tags"], acceptance=self.observer["acceptance"],
                         revision=self.observer["revision"], probe=self.observer["probe"])
        for name, data in ((mode, query), ("releases", self.releases),
                           ("receipts", self.receipts)):
            if data is not None:
                path = self.home / name
                path.write_text(json.dumps(data), encoding="ascii")
                args.extend(["--" + name, path])
        return subprocess.run([*args, *extra], capture_output=True, timeout=20,
                              env=dict(HOME=str(self.home), PATH=os.defpath,
                                       PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1"))

    def test_partial_backport_split_change_mismatch_and_complete_release(self):
        self.releases.reverse()
        self.receipts.reverse()
        process = self.cli()
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn(b"acceptance/widgets", process.stdout)
        self.assertNotIn(self.worker["revision"].encode(), process.stdout)
        result = json.loads(process.stdout)
        self.assertEqual(result["capability"], "act-on-evidence")
        self.assertEqual(result["platform"], "linux-arm64")
        self.assertEqual(result["first_verified"], "v4")
        partial, split, mismatch, complete = result["releases"]
        self.assertEqual(partial["rows"][0]["tag_reason"], "attested_backport")
        self.assertEqual(split["rows"][0]["tag_reason"], "ancestor")
        for release in (partial, split):
            observer, worker, _ = release["rows"]
            self.assertTrue(observer["verified"])
            self.assertIs(worker["included_in_tag"], False)
            self.assertTrue(worker["artifact_verified"])
            self.assertIs(worker["installed_working"], False)
            self.assertIs(release["verified"], False)
            self.assertEqual([gap["stage"] for gap in release["failed"]], ["tag", "installed"])
        self.assertTrue(all(r["installed_working"] for r in mismatch["rows"][:2]))
        self.assertEqual(mismatch["failed"], [dict(stage="artifact", reason="digest_mismatch",
                                                   rows=["observer", "worker"])])
        self.assertTrue(complete["verified"])
        self.assertEqual(complete["missing"], [])
        self.assertIsNone(complete["rows"][2]["verified"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_packed_sha256_history_with_backports_and_receipts(self):
        repo = self.home / "sha256"
        spec, releases, receipts = scenario(repo, "sha256")
        releases[0]["backports"] = [releases[0].pop("backport")]
        git(repo, "gc", "--quiet")
        self.assertEqual(report(repo, spec, releases, receipts), self.result())

    def test_no_receipts_keeps_unknown_and_does_not_mask_negative_evidence(self):
        self.receipts = None
        process = self.cli()
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertIsNone(result["first_verified"])
        self.assertEqual(result["least_missing_tag"], "v4")
        partial, _, mismatch, complete = result["releases"]
        self.assertIs(partial["verified"], False)
        self.assertIs(mismatch["verified"], False)
        self.assertIsNone(complete["verified"])
        self.assertEqual(complete["missing"], [
            dict(stage="installed", reason="receipt_missing", rows=[name])
            for name in ("observer", "worker")])

    def test_distinct_probes_cannot_pool_passes_across_tags_builds_or_platforms(self):
        # Both releases now have correct artifacts, but each lacks a different probe.
        earlier = self.releases[2]["assets"][0]
        earlier["observed_sha256"] = earlier["sha256"]
        self.receipts.pop(-4)
        worker = self.receipts[-1]
        for change, reason in ((dict(platform="linux-x64"), "platform_mismatch"),
                               (dict(sha256=earlier["sha256"]), "different_build"),
                               (dict(passed=None), "result_missing")):
            with self.subTest(reason=reason), patch.dict(worker, change):
                result = self.result()
                self.assertIsNone(result["first_verified"])
                self.assertEqual(result["least_missing_tag"], "v3")
                v3, v4 = result["releases"][-2:]
                self.assertIsNone(v3["verified"])
                self.assertIsNone(v4["verified"])
                self.assertEqual(v4["missing"], [dict(stage="installed", reason=reason,
                                                      rows=["worker"])])
                self.assertTrue(v4["rows"][0]["verified"])
        self.assertEqual(self.result()["first_verified"], "v4")

    def test_smallest_set_counts_shared_artifact_once_and_uses_declared_order(self):
        self.spec["tags"][-2:] = ["v4", "v3"]
        earlier = self.releases[2]["assets"][0]
        earlier["observed_sha256"] = earlier["sha256"]
        self.assertEqual(self.result()["first_verified"], "v4")
        del earlier["observed_sha256"]
        del self.receipts[-2:]
        result = self.result()
        self.assertEqual(result["least_missing_tag"], "v3")
        self.assertEqual(result["releases"][-1]["missing"], [
            dict(stage="artifact", reason="verification_missing", rows=["observer", "worker"])])
        self.releases[2]["assets"] = []
        self.receipts[-1]["passed"] = None
        self.assertEqual(self.result()["releases"][-1]["missing"], [
            dict(stage="artifact", reason="asset_missing", rows=["observer", "worker"]),
            dict(stage="installed", reason="result_missing", rows=["worker"])])

    def test_optional_failure_does_not_block_but_withdrawal_does(self):
        self.receipts.append(dict(self.receipts[-1], acceptance_id="r09", issue=6,
                                  revision=self.summary["revision"], probe="summarize", passed=False))
        complete = self.result()["releases"][-1]
        self.assertTrue(complete["verified"])
        self.assertIs(complete["rows"][2]["verified"], False)
        self.build["withdrawn"] = True
        result = self.result()
        self.assertIsNone(result["first_verified"])
        self.assertIsNone(result["least_missing_tag"])
        self.assertTrue(result["releases"][-1]["rows"][0]["artifact_verified"])
        self.assertEqual(result["releases"][-1]["failed"][0]["reason"], "withdrawn")

    def test_backports_and_multiple_checks_on_one_revision_are_independent(self):
        partial = self.releases[0]
        port = partial.pop("backport")
        partial["backports"] = [port, dict(source=self.worker["revision"],
                                           target=self.worker["revision"], evidence="other")]
        self.spec["rows"].append(dict(self.observer, name="details", probe="details"))
        del port["evidence"]
        result = self.result()
        partial = result["releases"][0]
        self.assertEqual(partial["rows"][1]["tag_reason"], "backport_not_in_tag")
        self.assertEqual(partial["missing"][0], dict(stage="tag", reason="backport_missing_equivalence",
                                                     rows=["observer", "details"]))
        self.assertEqual(result["releases"][-1]["missing"], [
            dict(stage="installed", reason="receipt_missing", rows=["details"])])

    def test_moved_tag_is_one_gap_and_preserves_matching_probes(self):
        git(self.repo, "tag", "-f", "v4", "v1")
        result = self.result()["releases"][-1]
        self.assertIsNone(result["verified"])
        self.assertEqual(result["missing"], [dict(stage="tag", reason="tag_revision_mismatch",
                                                  rows=["observer", "worker"])])
        self.assertTrue(result["rows"][1]["installed_working"])

    def test_reject_invalid_or_ambiguous_scope_before_git(self):
        accept = self.summary["acceptance"]
        port = self.releases[0]["backport"]
        with patch("metrics.release_coverage.capability.inclusion", side_effect=AssertionError):
            for obj, changes in (
                (self.spec, dict(rows=[self.summary])),
                (self.spec, dict(capability="")),
                (self.spec, dict(rows=[self.worker, dict(self.worker, name="alias")])),
                (self.worker, dict(name="observer")),
                (self.worker, dict(required=1)),
                (self.summary, dict(revision="0" * 64)),
                (accept, dict(repository="example/other")),
                (accept, dict(id="r03")),
                (self.releases[-1], dict(project="other")),
                (port, dict(source="0" * 40)),
                (self.releases[1], dict(backports=[port, port])),
                (self.receipts[-1], dict(project="other")),
                (self.receipts[-1], dict(issue=True)),
                (self.receipts[-1], dict(tag="unrequested")),
                (self.receipts[-1], dict(acceptance_id="r03")),
                (self.receipts[-1], dict(probe="observe")),
                (self.receipts[-1], dict(revision=self.observer["revision"])),
            ):
                with self.subTest(changes=changes), patch.dict(obj, changes), self.assertRaises(ValueError):
                    self.result()
            self.receipts.append(deepcopy(self.receipts[-1]))
            with self.assertRaises(ValueError):
                self.result()

    def test_cli_rejects_mixed_modes_or_untrusted_scope_without_disclosure(self):
        mixed = [self.cli("--receipt", "unused"), self.cli(single=True)]
        self.receipts[-1]["repository"] = "example/other"
        for process in [*mixed, self.cli()]:
            self.assertEqual(process.returncode, 2)
            self.assertEqual(process.stdout, b"")
            self.assertEqual(process.stderr, b"Invalid arguments, scope or input. See --help.\n")
