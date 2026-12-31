"""Offline integration with the landing analyzer and exact binary verifier."""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples import verified_binary
from metrics.release_coverage import candidate
from metrics.release_coverage.candidate_demo import ACCESS, REVISION, digest, retained, scenario
from workers.build_isolation import Artifact


class CandidateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        home = TemporaryDirectory()
        cls.addClassCleanup(home.cleanup)
        env = patch.dict(os.environ, HOME=home.name, PYTHONNOUSERSITE="1")
        env.start()
        cls.addClassCleanup(env.stop)
        cls.inputs = scenario()

    def setUp(self):
        self.spec, self.releases, self.checkpoint, self.plan, self.workflows = deepcopy(self.inputs)
        self.x86, self.arm = self.spec["claims"]
        self.asset = self.releases[0]["assets"][0]
        self.workflow = self.workflows[0]
        self.job = next(j for j in self.workflow["jobs"] if j["job_id"] == 15)
        self.good = retained(self.spec, self.x86)

    def rows(self, *attempts):
        return candidate.report(self.spec, self.releases, self.checkpoint, self.plan,
                                self.workflows, attempts, access=ACCESS)

    def check(self, status, reason, *attempts):
        row = self.rows(*attempts)[0]
        self.assertEqual(row["status"], status)
        self.assertIn(reason, row["reasons"])

    def test_same_version_rebuild_needs_independent_byte_equality(self):
        bravo = retained(self.spec, self.x86, "bravo")
        self.assertNotEqual(self.good.launch.artifact.sha256, bravo.launch.artifact.sha256)
        self.check("wrong_artifact", "receipt_digest_mismatch", bravo)
        self.asset["observed_sha256"] = digest("bravo")
        self.check("wrong_artifact", "digest_mismatch", self.good)
        self.asset.pop("observed_sha256")
        self.check("unresolved_provenance", "verification_missing", self.good)
        self.asset["observed_sha256"] = digest("alpha")
        self.assertEqual(self.rows(self.good)[0]["status"], "verified")

    def test_receipt_cannot_clear_another_platform_even_with_identical_bytes(self):
        other = retained(self.spec, self.arm)
        first, second = self.rows(self.good, other)
        self.assertEqual(first["status"], "verified")
        self.assertEqual(second["status"], "wrong_artifact")
        self.assertEqual(second["reasons"], ["platform_mismatch"])
        arm = retained(self.spec, self.arm, target="linux-arm64")
        self.assertEqual([r["status"] for r in self.rows(arm)],
                         ["unresolved_provenance", "verified"])
        self.releases[0]["assets"].pop()
        self.assertEqual(self.rows(arm)[1]["status"], "unresolved_provenance")

    def test_receipt_os_must_agree_even_when_target_matches(self):
        self.x86["platform"] = self.asset["platform"] = "other-x86_64"
        attempt = retained(self.spec, self.x86, target=self.asset["platform"])
        self.check("wrong_artifact", "platform_mismatch", attempt)

    def test_cancelled_job_green_successor_and_exact_rerun(self):
        self.workflow["jobs"].reverse()
        row = self.rows(self.good)[0]
        self.assertEqual(row["status"], "verified")
        check, = row["checks"]
        self.assertEqual((check["evidence"], check["run_attempt"], check["job_id"]),
                         ("verified_rerun", 2, 15))
        self.workflow["jobs"].remove(self.job)
        self.assertTrue(any(j["job_id"] == 14 and j["conclusion"] == "success"
                            for j in self.workflow["jobs"]))
        self.check("missing_check", "cancelled_job", self.good)

    def test_newer_cancelled_attempt_without_jobs_blocks_credit(self):
        self.workflow["cancellations"].append(dict(
            self.workflow["cancellations"][-1], run_attempt=3, cancelled_at="2026-01-03T00:04:00Z"))
        row = self.rows(self.good)[0]
        self.assertEqual(row["status"], "missing_check")
        self.assertIn("cancellation_without_inventory_attempt", row["checks"][0]["gaps"])

    def test_rerun_needs_its_own_receipt_and_expected_case(self):
        for job in [(7, 102, 1, 13), (7, 103, 1, 14), (8, 102, 2, 15), (7, 102, 2, 16)]:
            with self.subTest(job=job):
                self.check("unresolved_provenance", "attempt_missing",
                           retained(self.spec, self.x86, job=job))
        for change, reason in [(dict(output="another"), "different_case"),
                               (dict(time="00:00:00"), "outside_job_window"),
                               (dict(time="00:03:36"), "outside_job_window")]:
            self.check("unresolved_provenance", reason, retained(self.spec, self.x86, **change))
        self.check("wrong_artifact", "receipt_revision_mismatch",
                   retained(self.spec, self.x86, revision="c" * 40))

    def test_all_required_jobs_must_check_each_capability(self):
        claim = next(r for r in self.plan["claims"] if r["issue"] == 3)
        claim["required"].append(dict(claim["required"][0], name="second"))
        self.workflow["jobs"].append(dict(self.job, name="second", job_id=16))
        self.spec["claims"].append(dict(self.x86, capability="filter"))
        self.check("unresolved_provenance", "attempt_missing", self.good)
        second = retained(self.spec, self.x86, job=(7, 102, 2, 16))
        first, _, last = self.rows(self.good, second)
        self.assertEqual(first["status"], "verified")
        self.assertEqual([c["job_id"] for c in first["checks"]], [15, 16])
        self.assertEqual(last["status"], "unresolved_provenance")
        self.workflow["jobs"].pop()
        self.check("missing_check", "job_unobserved", self.good, second)

    def test_unknown_receipts_and_negative_results_are_distinct(self):
        self.check("unresolved_provenance", "attempt_missing")
        for record in (None, self.good.record + " "):
            self.check("unresolved_provenance", "receipt_unverified",
                       replace(self.good, record=record))
        self.check("failed", "probe_failed", retained(self.spec, self.x86, outcome="failed"))
        self.job["conclusion"] = "failure"
        self.check("failed", "required_failure", self.good)

    def test_unknown_requirements_inventory_validation_and_landing(self):
        with patch.dict(self.workflow, complete=False):
            self.assertEqual(self.rows(self.good)[0]["status"], "missing_check")
        with patch.dict(self.plan, validations=[]):
            self.check("unresolved_provenance", "missing_validation", self.good)
        with patch.dict(self.plan, claims=[]):
            self.check("unresolved_provenance", "landing_unknown", self.good)
        claim = next(r for r in self.plan["claims"] if r["issue"] == 3)
        claim["complete"] = False
        self.check("missing_check", "requirements_unknown", self.good)

    def test_manifest_revision_availability_and_landing(self):
        with patch.dict(self.x86, issue=4, pull=33):
            self.check("wrong_artifact", "different_landing", self.good)
        with patch.dict(self.asset, withdrawn=True):
            self.check("failed", "withdrawn", self.good)
        with patch.dict(self.asset, revision="c" * 40):
            self.check("wrong_artifact", "build_revision_mismatch", self.good)
        self.releases[0]["revision"] = "c" * 40
        self.check("wrong_artifact", "candidate_revision_mismatch", self.good)
        self.releases.clear()
        self.check("unresolved_provenance", "release_missing", self.good)

    def test_scope_access_ambiguity_and_output(self):
        with self.assertRaises(PermissionError):
            candidate.report(None, None, None, None, None, None, access="denied")
        for item in (self.spec, self.releases[0], self.checkpoint, self.plan, self.workflow, self.job):
            with patch.dict(item, repository="example/other"), self.assertRaises(ValueError):
                self.rows(self.good)
        with self.assertRaises(ValueError):
            self.rows(self.good, self.good)
        with patch.dict(self.spec, claims=[self.x86, self.x86]), self.assertRaises(ValueError):
            self.rows(self.good)
        with patch.dict(self.releases[0], assets=[self.asset] * 2), self.assertRaises(ValueError):
            self.rows(self.good)
        output = json.dumps(self.rows(self.good))
        for value in [self.spec["repository"], REVISION, digest("alpha"), self.good.plan.run_id,
                      self.x86["output"], self.job["name"]]:
            self.assertNotIn(value, output)

    @unittest.skipUnless(hasattr(os, "memfd_create"), "sealed probe requires Linux")
    def test_pinned_same_version_probes_and_reproducible_fixture(self):
        with TemporaryDirectory() as directory:
            def stage(name, flavor):
                path = Path(directory) / name
                path.write_text(f'#!/bin/sh\n# {flavor}\n'
                                'if [ "$1" = --version ]; then echo 1.0; exit 0; fi\n'
                                'test "$2" = found\n', encoding="ascii")
                path.chmod(0o700)
                return path, sha256(path.read_bytes()).hexdigest()

            _, self.asset["sha256"] = stage("candidate", "alpha")
            _, self.asset["observed_sha256"] = stage("measurement", "alpha")
            for flavor in ("bravo", "alpha"):
                path, measured = stage("probe", flavor)
                build = Artifact(measured, self.asset["platform"], REVISION)
                plan = verified_binary.TestPlan(self.good.plan.run_id, replace(build), "found")
                with patch.object(verified_binary, "_now", return_value=self.good.started_at):
                    attempt = verified_binary.observe(path, build, plan, access=ACCESS)
                self.assertEqual(verified_binary.verify(build, attempt, access=ACCESS)["verdict"],
                                 "passed")
                if flavor == "bravo":
                    self.check("wrong_artifact", "receipt_digest_mismatch", attempt)
                else:
                    self.assertEqual(self.rows(attempt)[0]["status"], "verified")
