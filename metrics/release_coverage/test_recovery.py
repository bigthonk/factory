"""Synthetic local build observations and real disposable Git history."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from integrations.exograph.preflight.capabilities import Build, Report
from integrations.exograph.preflight.test_capabilities import FULL, LIMITED, SCRIPT
from integrations.exograph.reconciliation.test_cross_check import Fixture
from metrics.release_coverage import capability, recovery
from metrics.release_coverage.recovery_demo import scenario


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        self.repo = self.home / "repo"
        self.query, self.releases, self.observations = scenario(self.repo)
        self.full = self.observations["complete"]

    def single(self, observation):
        query = dict(self.query, tags=["complete"])
        result = recovery.report(self.repo, query, self.releases[1:2], {"complete": observation})
        return result["releases"][0]

    def test_same_version_and_substituted_build_through_component_checker(self):
        result = recovery.report(self.repo, self.query, self.releases, self.observations)
        spec, receipts = recovery.evidence(self.query, self.observations)
        self.assertEqual(result, capability.report(self.repo, spec, self.releases, receipts))
        self.assertEqual(result["first_verified"], "complete")
        limited, complete, substituted = result["releases"]
        self.assertIs(limited["verified"], False)
        self.assertEqual(limited["failed"], [
            dict(stage="installed", reason="probe_failed", rows=["reconcile-append"])])
        self.assertEqual([gap["rows"] for gap in limited["missing"]],
                         [["lost_reply"], ["prior_identical"], ["dropped"]])
        self.assertTrue(all(row["verified"] for row in complete["rows"]))
        self.assertIsNone(substituted["verified"])
        self.assertEqual(len(substituted["missing"]), 5)
        self.assertEqual({gap["reason"] for gap in substituted["missing"]}, {"different_build"})
        self.assertNotIn(self.full.preflight.build.sha256, json.dumps(result))

    def test_help_only_generic_read_and_incomplete_probes_leave_requirements_open(self):
        check = self.full.preflight
        for preflight, missing in (
            (Report("supported", check.build, ("call",)), 4),
            (Report("incomplete", check.build, ("call",), incomplete=("reconcile-append",)), 4),
            (check, 3),
            (Report("unapproved"), 5),
        ):
            with self.subTest(preflight=preflight):
                row = self.single(recovery.Observation(preflight))
                self.assertIsNone(row["verified"])
                self.assertFalse(row["failed"])
                self.assertEqual(len(row["missing"]), missing)

    def test_unavailable_before_send_is_not_the_expected_hold(self):
        unavailable = dict(case="prior_identical", decision="hold", cli="unavailable", sends=0)
        row = self.single(replace(self.full, trials=(self.full.trials[0], unavailable)))
        self.assertIsNone(row["verified"])
        self.assertEqual(row["missing"], [
            dict(stage="installed", reason="result_missing", rows=["prior_identical"]),
            dict(stage="installed", reason="receipt_missing", rows=["dropped"])])

    def test_wrong_recovery_or_observer_result_fails_the_exact_case(self):
        for index, changes in (
            (0, dict(decision="hold")), (0, dict(worker="hold")), (0, dict(cli="unchanged")),
            (1, dict(decision="already_recorded")), (1, dict(cli="unresolved")),
            (1, dict(distinct_line_ids=2)), (1, dict(distinct_writes=1)),
            (2, dict(sends=1)), (2, dict(physical=2)), (2, dict(citations=0)),
        ):
            trial = self.full.trials[index]
            with self.subTest(changes=changes), patch.dict(trial, changes):
                row = self.single(self.full)
                self.assertIs(row["verified"], False)
                self.assertEqual(row["failed"], [
                    dict(stage="installed", reason="probe_failed", rows=[trial["case"]])])

    def test_other_platform_and_missing_artifact_verification(self):
        check = self.full.preflight
        for change in (dict(system="Other"), dict(machine="x86_64")):
            other = replace(check, build=replace(check.build, **change))
            result = self.single(replace(self.full, preflight=other))
            self.assertIsNone(result["verified"])
            self.assertEqual({gap["reason"] for gap in result["missing"]}, {"platform_mismatch"})
        del self.releases[1]["assets"][0]["observed_sha256"]
        result = recovery.report(self.repo, self.query, self.releases, self.observations)
        self.assertIsNone(result["first_verified"])
        self.assertEqual(result["least_missing_tag"], "complete")
        self.assertEqual(result["releases"][1]["missing"], [
            dict(stage="artifact", reason="verification_missing",
                 rows=["call", "reconcile-append", "lost_reply", "prior_identical", "dropped"])])

    def test_malformed_or_mixed_evidence_rejected_before_git(self):
        check, trials = self.full.preflight, self.full.trials
        with patch.object(capability, "inclusion", side_effect=AssertionError):
            for bad in (
                replace(self.full, trials=trials[::-1]),
                replace(self.full, trials=(trials[0], trials[0])),
                replace(self.full, trials=(dict(trials[0], sends=True),)),
                replace(self.full, trials=(dict(trials[0], physical=2.0),)),
                replace(self.full, trials=(dict(trials[0], worker="unavailable"),)),
                replace(self.full, trials=(dict(trials[0], extra="private"),)),
                replace(self.full, preflight=replace(check, supported=("call",))),
                replace(self.full, preflight=replace(check, unsupported=("call",))),
                replace(self.full, preflight=replace(check, status="unapproved")),
                replace(self.full, preflight=replace(check, build=None)),
                replace(self.full, preflight=replace(check, build=replace(check.build, sha256=""))),
            ):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    self.single(bad)
            with self.assertRaises(ValueError):
                recovery.report(self.repo, self.query, self.releases, {"outside": self.full})
            with self.assertRaises(ValueError):
                query = dict(self.query, probe="read")
                recovery.report(self.repo, query, self.releases, self.observations)

    def install(self, answer):
        binary = self.home / "assigned"
        content = (SCRIPT % answer).encode()
        binary.write_bytes(content)
        binary.chmod(0o700)
        host = os.uname()
        return binary, Build(sha256(content).hexdigest(), host.sysname, host.machine)

    def test_real_preflight_and_cross_check_on_disposable_copy_then_replacement(self):
        path, build = self.install(FULL)
        launch = subprocess.run
        clients = {}

        def simulate(argv, **kwargs):
            if kwargs["stdout"] != subprocess.PIPE and argv[-1] == "--help":
                return launch(argv, **kwargs)  # Existing executable preflight.
            home = kwargs["cwd"]
            if home not in clients:
                clients[home] = Fixture(home)
            return clients[home].run(argv, **kwargs)

        with patch("subprocess.run", side_effect=simulate):
            observed = recovery.observe(path, approved=build)
        self.assertEqual(observed.preflight.build, build)
        self.assertEqual(observed.trials, self.full.trials)
        self.assertEqual(len(clients), 3)
        copies = {args[0] for client in clients.values() for args, _ in client.calls}
        copy, = copies
        self.assertNotEqual(copy, path)
        self.assertFalse(copy.exists())
        self.assertTrue(all(not home.exists() for home in clients))

        # Bind the synthetic asset to the actual executable and host platform.
        self.query["platform"] = build.system + "-" + build.machine
        asset = self.releases[1]["assets"][0]
        asset.update(platform=self.query["platform"], sha256=build.sha256,
                     observed_sha256=build.sha256)
        self.assertIs(self.single(observed)["verified"], True)

        path, limited = self.install(LIMITED)
        with patch("subprocess.run") as run:
            rejected = recovery.observe(path, approved=build)
            self.assertEqual(rejected.preflight.status, "unapproved")
            run.assert_not_called()
        self.assertIsNone(self.single(rejected)["verified"])
        with patch.object(recovery.cross_check, "run") as trial:
            observed = recovery.observe(path, approved=limited)
            self.assertEqual(observed.preflight.unsupported, ("reconcile-append",))
            trial.assert_not_called()
        self.assertIsNone(self.single(observed)["verified"])
        asset.update(sha256=limited.sha256, observed_sha256=limited.sha256)
        self.assertIs(self.single(observed)["verified"], False)

    def test_incomplete_trial_stops_and_drops_private_diagnostic(self):
        path, build = self.install(FULL)
        with patch.object(recovery.cross_check, "run",
                          side_effect=[self.full.trials[0], PermissionError("private")]) as run:
            observed = recovery.observe(path, approved=build)
            self.assertEqual(run.call_count, 2)
        self.assertNotIn("private", repr(observed))
        self.assertEqual(observed.trials, self.full.trials[:1])
