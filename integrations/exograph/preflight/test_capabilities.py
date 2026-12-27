"""Run only disposable synthetic executables, including the handoff itself."""
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from examples.exograph_retry_executor.executor import Diagnostic, Local
from integrations.exograph.preflight import Status, retrieve
from integrations.exograph.preflight.__main__ import CATALOG, HISTORY, QUERY, Fixture
from integrations.exograph.preflight.capabilities import Build, checked_client
from integrations.exograph.reconciliation.cross_check import supported


READ = ("call",)
RECOVER = ("call", "reconcile-append")
SCRIPT = """#!/bin/sh
test "$HOME" = "$PWD" && test "$TMPDIR" = "$HOME" || exit 3
test -z "$SYNTHETIC_CANARY" || exit 4
test ! -e probe-ran || exit 5
echo checked > probe-ran
case "$*" in
    --version) echo 'exograph 0.2.0' ;;
    'call --help') echo 'Usage: exograph call TOOL [JSON]' ;;
    'reconcile-append --help') %s ;;
    *) exit 6 ;;
esac
"""
FULL = "echo 'exograph reconcile-append capture|check FILE'"
LIMITED = "echo 'exograph: reconcile-append is unsupported in this build'; exit 1"


@unittest.skipUnless(os.name == "posix", "synthetic shell executables need POSIX")
class CapabilityTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name).resolve()
        self.full, self.a = self.install("full", FULL)
        self.limited, self.b = self.install("limited", LIMITED)
        self.approved = frozenset({self.a, self.b})

    def install(self, name, answer):
        content = (SCRIPT % answer).encode()
        path = self.root / name
        path.write_bytes(content)
        path.chmod(0o700)
        host = os.uname()
        return path, Build(sha256(content).hexdigest(), host.sysname, host.machine)

    def version(self, path):
        with TemporaryDirectory(dir=self.root) as home:
            return subprocess.check_output(
                [path, "--version"], cwd=home, env={"HOME": home, "TMPDIR": home},
                timeout=2)

    def test_same_version_different_support_and_ordinary_read(self):
        self.assertEqual(self.version(self.full), b"exograph 0.2.0\n")
        self.assertEqual(self.version(self.limited), self.version(self.full))
        with checked_client(self.full, RECOVER, approved=self.approved) as (report, binary):
            self.assertEqual((report.status, report.build), ("supported", self.a))
            self.assertEqual(report.supported, RECOVER)
            self.assertEqual(sha256(binary.read_bytes()).hexdigest(), self.a.sha256)
        self.assertFalse(binary.exists())
        with checked_client(self.limited, RECOVER, approved=self.approved) as (report, binary):
            self.assertEqual((report.status, report.build), ("unsupported", self.b))
            self.assertEqual(report.supported, READ)
            self.assertEqual(report.unsupported, ("reconcile-append",))
            self.assertIsNone(binary)
        with patch("subprocess.run", wraps=subprocess.run) as run:
            with checked_client(self.limited, READ, approved=self.approved) as (report, binary):
                self.assertEqual(report.status, "supported")
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0], [binary, "call", "--help"])
                self.assertEqual(retrieve(QUERY, Fixture(HISTORY), CATALOG).status, Status.OK)

    def test_disposable_reconciliation_uses_checked_copy_after_replacement(self):
        with checked_client(self.full, RECOVER, approved=self.approved) as (report, binary):
            self.assertEqual(report.status, "supported")
            self.limited.replace(self.full)
            with TemporaryDirectory(dir=self.root) as home:
                local = Local(binary, Path(home), monotonic() + 2, Diagnostic())
                self.assertTrue(supported(local))
        with checked_client(self.full, RECOVER, approved=self.approved) as (report, binary):
            self.assertEqual((report.status, report.build), ("unsupported", self.b))
            self.assertIsNone(binary)

    def test_alias_retargeted_and_regular_file_replaced(self):
        alias = self.root / "assigned"
        alias.symlink_to(self.full)
        with checked_client(alias, RECOVER, approved=self.approved) as (report, binary):
            self.assertEqual(report.build, self.a)
            alias.unlink()
            alias.symlink_to(self.limited)
            self.assertEqual(binary.read_bytes(), self.full.read_bytes())
        with checked_client(alias, RECOVER, approved=self.approved) as (report, binary):
            self.assertEqual((report.status, report.build), ("unsupported", self.b))
            self.assertIsNone(binary)
        self.full.replace(self.limited)
        with checked_client(alias, RECOVER, approved=self.approved) as (report, binary):
            self.assertEqual((report.status, report.build), ("supported", self.a))
            self.assertEqual(self.version(binary), b"exograph 0.2.0\n")

    def test_change_during_probe_discards_result_and_next_attempt_reprobes(self):
        run = subprocess.run

        def replace_before_launch(*args, **kwargs):
            self.limited.replace(self.full)
            return run(*args, **kwargs)

        with patch("subprocess.run", side_effect=replace_before_launch) as launch:
            with checked_client(self.full, READ, approved=self.approved) as (report, binary):
                launch.assert_called_once()
                self.assertEqual(report.status, "incomplete")
                self.assertIsNone(report.build)
                self.assertIsNone(binary)
        with checked_client(self.full, RECOVER, approved=self.approved) as (report, binary):
            self.assertEqual((report.status, report.build), ("unsupported", self.b))

    def test_wrong_digest_platform_or_no_approval_never_runs(self):
        with patch("subprocess.run") as launch:
            for builds in [(), (self.b,), (replace(self.a, system="other"),),
                           (replace(self.a, machine="other"),)]:
                with checked_client(self.full, READ, approved=frozenset(builds)) as (report, binary):
                    self.assertEqual(report.status, "unapproved")
                    self.assertIsNone(report.build)
                    self.assertIsNone(binary)
            launch.assert_not_called()

    def test_untrusted_requirements_never_become_argv_or_diagnostics(self):
        with patch("subprocess.run") as launch:
            for required in [(), "call", ("call", "call"), ("--version",),
                             ("call", "unknown"), ("call; echo canary",), ([],)]:
                with checked_client(self.full, required, approved=self.approved) as (report, binary):
                    self.assertEqual(report.status, "incomplete")
                    self.assertNotIn("canary", repr(report))
                    self.assertIsNone(binary)
            launch.assert_not_called()

    def test_missing_non_executable_and_path_lookup_are_incomplete(self):
        self.full.chmod(0o600)
        loop = self.root / "loop"
        loop.symlink_to(loop)
        with patch("subprocess.run") as launch:
            for path in (self.full, self.root, Path("limited"), self.root / "absent", loop):
                with checked_client(path, READ, approved=self.approved) as (report, binary):
                    self.assertEqual(report.status, "incomplete")
                    self.assertIsNone(binary)
            launch.assert_not_called()

    def test_version_unknown_command_and_ambiguous_output_are_incomplete(self):
        for answer in ["echo 'exograph 0.2.0'", "echo 'unknown command' >&2; exit 2",
                       "echo 'canary'; exit 1", "echo 'exograph call TOOL [JSON]'",
                       FULL + "; exit 1", FULL + "; echo 'unknown command' >&2",
                       FULL + "; printf '%65536s' ' '",
                       "echo 'exograph reconcile-append capture FILE'", "exit 0"]:
            with self.subTest(answer=answer):
                path, build = self.install("other", answer)
                with checked_client(path, RECOVER, approved=frozenset({build})) as (report, binary):
                    self.assertEqual((report.status, report.build), ("incomplete", build))
                    self.assertEqual(report.supported, READ)
                    self.assertEqual(report.incomplete, ("reconcile-append",))
                    self.assertEqual(report.unsupported, ())
                    self.assertIsNone(binary)
                    self.assertNotIn("canary", repr(report))

    def test_timeout_and_access_failure_stay_private(self):
        for failure in (subprocess.TimeoutExpired("canary", 2), PermissionError("canary")):
            with patch("subprocess.run", side_effect=failure):
                with checked_client(self.full, READ, approved=self.approved) as (report, binary):
                    self.assertEqual(report.incomplete, READ)
                    self.assertEqual(report.status, "incomplete")
                    self.assertIsNone(binary)
                    self.assertNotIn("canary", repr(report))

    def test_fresh_homes_and_handoff_errors(self):
        with patch.dict(os.environ, SYNTHETIC_CANARY="private"), self.assertRaises(PermissionError):
            with checked_client(self.full, RECOVER, approved=self.approved) as (report, binary):
                self.assertEqual(report.status, "supported")
                self.assertEqual(list(binary.parent.iterdir()), [binary])
                self.assertNotIn(str(self.root), repr(report))
                raise PermissionError
        self.assertFalse(binary.exists())
