"""Offline tests with synthetic evidence, including real local process launches."""
from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.exograph_retry_executor import executor
from examples.exograph_retry_executor.test_executor import Fixture, HEADER
from examples.recovered_proposal.recovery import receipt_for, reconcile
from examples.recovered_proposal.verify import LostReply, verify
from experiments.proposal_intake.__main__ import OFFER, POLICY, SOURCES
from experiments.repeat_guard.guard import Trial, assess


# Run the existing fake CLI in separate interpreters. Only its disposable
# working directory survives between commands of the original trial.
CLI = """
import json
from pathlib import Path
import sys
from examples.exograph_retry_executor.test_executor import Fixture

state = Path("cli.json")
cli = Fixture()
if state.exists():
    vars(cli).update(json.loads(state.read_text()))
    for key in ("vault", "journal", "note"):
        if hasattr(cli, key):
            setattr(cli, key, Path(getattr(cli, key)))
result = cli.command(sys.argv, cwd=Path.cwd(), stdout=None)
state.write_text(json.dumps(vars(cli), default=str))
sys.stdout.buffer.write(result.stdout or b"")
"""


class HandoffTests(unittest.TestCase):
    def test_separate_processes(self):
        with TemporaryDirectory() as directory:
            binary = Path(directory).absolute() / "synthetic"
            root = Path(__file__).resolve().parents[2]
            prefix = f"#!{sys.executable} -B\nimport sys\nsys.path.insert(0, {str(root)!r})\n"
            binary.write_text(prefix + CLI)
            binary.chmod(0o700)
            self.assertEqual(verify(binary), dict(
                status="equivalent", replay="equivalent", original_launches=8,
                recovery_launches=0, stage="rebuild_verified", history=["outage", "supported"],
                observation="duplicate_save", outcome="supported", copies=2))
            self.assertEqual(verify(binary, expire=True), dict(
                status="incomplete", replay="review", original_launches=8,
                recovery_launches=0, stage="sync_verified", history=["outage"]))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).absolute()
        home = patch.dict(os.environ, {"HOME": str(self.home)})
        home.start()
        self.addCleanup(home.stop)
        self.command = patch.object(subprocess, "run", side_effect=Fixture().command)
        self.launch = self.command.start()
        self.addCleanup(self.command.stop)

    def attempt(self, arm=executor.RETRY):
        approval = executor.Approval(POLICY, arm)
        self.fixture = self.home / "attempt"
        self.history = []
        with patch.object(executor, "TemporaryDirectory", LostReply):
            report = executor.run(OFFER, current=SOURCES, approval=approval,
                                  binary=sys.executable, fixture=self.fixture, history=self.history)
        self.assertEqual(report["status"], "outage")
        self.assertEqual([t.outcome for t in self.history], ["outage"])
        self.args = dict(offer=OFFER, current=SOURCES, approval=approval, history=self.history,
                         fixture=self.fixture, report=report,
                         receipt=receipt_for(approval, self.fixture, report))
        self.launch.reset_mock()
        self.launch.side_effect = AssertionError("dispatched again")

    def withheld(self, status="incomplete", **changes):
        args = dict(self.args, **changes)
        before = None if args["history"] is None else list(args["history"])
        self.assertEqual(reconcile(**args), {"status": status})
        self.assertEqual(args["history"], before)
        self.launch.assert_not_called()

    def test_single_save_is_a_negative_and_recovery_is_idempotent(self):
        self.attempt(executor.READ_FIRST)
        for _ in range(2):
            self.assertEqual(reconcile(**self.args), dict(
                status="equivalent", copies=1, observation="single_save", outcome="refuted"))
        self.assertEqual([t.outcome for t in self.history], ["outage", "refuted"])
        self.assertEqual(self.history[0].proposal, self.history[1].proposal)
        self.launch.assert_not_called()

    def test_late_validation_cannot_complete(self):
        validate = executor.verify_read
        with patch.object(executor, "monotonic", return_value=0) as clock:
            def late(reply, text):
                validate(reply, text)
                if text.count("[decision]") == 3:
                    clock.return_value = 60

            with patch.object(executor, "verify_read", late):
                self.attempt()
        self.assertEqual(self.args["report"]["diagnostic"]["last_confirmed"], "sync_verified")
        self.assertEqual(self.fixture.read_bytes(), b"")
        self.withheld()
        proposal = self.history[0].proposal
        self.assertEqual(assess(proposal.project, proposal, self.history).status, "review")

    def test_changed_premise_or_authority_withheld_before_recovery(self):
        self.attempt()
        changed = (replace(SOURCES[0], revision="r2"),) + SOURCES[1:]
        limited = replace(POLICY, granted_projects=POLICY.granted_projects - {"Atlas"})
        with patch("examples.recovered_proposal.recovery.recover") as reader:
            self.withheld("denied", approval=None)
            self.withheld("denied", approval=executor.Approval(limited, executor.RETRY))
            self.withheld("changed", current=changed)
            self.withheld("changed", offer=OFFER.replace("Save one", "Store one"))
            self.withheld(current=SOURCES[:-1])
            other = replace(POLICY, max_minutes=7)
            self.withheld(approval=executor.Approval(other, executor.RETRY))
            self.withheld("review", approval=executor.Approval(POLICY, executor.READ_FIRST))
            reader.assert_not_called()

    def test_missing_or_conflicting_charge(self):
        self.attempt()
        charge, = self.history
        for history in (None, [], [replace(charge, outcome="pending")],
                        [Trial(replace(charge.proposal, project="Atlas"), "outage")],
                        [charge, replace(charge, outcome="refuted")],
                        [charge, Trial(replace(charge.proposal, model_version="other"), "outage")]):
            self.withheld("review", history=history)

    def test_altered_observation_receipt_and_operation(self):
        self.attempt()
        self.withheld(receipt=None)
        self.withheld(fixture=self.home / "other")
        report = deepcopy(self.args["report"])
        report["evidence"]["writes"][0]["line"] += " altered"
        self.withheld(report=report)
        for key, value in (("operation", "exclusive_file_create"),
                           ("retry_policy", "read_before_retry"),
                           ("durability_boundary", "closed_file_readback")):
            report = deepcopy(self.args["report"])
            report["scope"][key] = value
            self.withheld(report=report, receipt=receipt_for(
                self.args["approval"], self.fixture, report))
        with patch("examples.recovered_proposal.recovery.recover", return_value=dict(
                status="measured", request_id=report["request_id"], executor_id=executor.RETRY,
                observation="single_save", copies=1)):
            self.withheld()

    def test_exposed_damaged_and_missing_evidence(self):
        self.attempt()
        self.fixture.chmod(0o644)
        self.withheld()
        self.fixture.chmod(0o600)
        self.fixture.write_bytes(self.fixture.read_bytes()[:-1])
        self.withheld()
        self.fixture.unlink()
        self.withheld()

    def test_other_valid_note_at_same_path_does_not_match_rebuild(self):
        self.attempt()
        original = self.args
        self.fixture.unlink()
        # Simulate accidental reuse of the path by a separate synthetic trial.
        self.launch.side_effect = Fixture().command
        with patch("examples.exograph_retry_executor.test_executor.HEADER",
                   HEADER.replace("2026-01-01", "2026-01-02")):
            self.attempt()
        self.assertEqual(reconcile(**self.args)["status"], "equivalent")
        self.assertEqual(reconcile(**original), {"status": "incomplete"})
        self.assertEqual([t.outcome for t in original["history"]], ["outage"])
