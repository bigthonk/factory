"""Offline tests with synthetic evidence, including real local process launches."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from examples.exograph_retry_executor import executor
from examples.exograph_retry_executor.test_executor import Fixture, HEADER
from examples.proposal_roundtrip.roundtrip import PROJECT
from examples.recovered_proposal.recovery import DeliveryReceipt, deliver, receipt_for, reconcile
from examples.recovered_proposal.verify import LostReply, verify
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.intake import check
from experiments.proposal_intake.release import Access, Approval
from experiments.repeat_guard.guard import Proposal, Trial, assess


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


def synthetic_binary(directory):
    binary = Path(directory).absolute() / "synthetic"
    root = Path(__file__).resolve().parents[2]
    prefix = f"#!{sys.executable} -B\nimport sys\nsys.path.insert(0, {str(root)!r})\n"
    binary.write_text(prefix + CLI)
    binary.chmod(0o700)
    return binary


class HandoffTests(unittest.TestCase):
    def test_separate_processes(self):
        with TemporaryDirectory() as directory:
            binary = synthetic_binary(directory)
            self.assertEqual(verify(binary), dict(
                status="equivalent", replay="equivalent", original_launches=8,
                recovery_launches=0, stage="rebuild_verified", history=["outage", "supported"],
                observation="duplicate_save", outcome="supported", copies=2))
            self.assertEqual(verify(binary, expire=True), dict(
                status="incomplete", replay="review", original_launches=8,
                recovery_launches=0, stage="sync_verified", history=["outage"]))


WITHHELD = b'{"status": "withheld"}'
RELEASED = b'{"status": "released", "result_ref": "record-1"}'


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, HOME=home.name)
        environment.start()
        self.addCleanup(environment.stop)
        self.fixture = Path(home.name).absolute() / "attempt"
        commands = patch.object(subprocess, "Popen", wraps=subprocess.Popen)
        self.commands = commands.start()
        self.addCleanup(commands.stop)

    def interrupt(self, arm=executor.RETRY):
        candidate = check(OFFER, policy=POLICY, premise=PREMISE, current=SOURCES).candidate
        proposal = Proposal(PROJECT, candidate.envelope, "duplicate-after-retry", "model-1",
                            arm, {s.ref: s.revision for s in SOURCES})
        original = Approval("approval-1", "reader", proposal, PREMISE, POLICY, "record-1", 15)
        approval = executor.Approval(POLICY, arm)
        self.history = []
        output = StringIO()
        with patch.object(executor, "TemporaryDirectory", LostReply), \
                redirect_stdout(output), redirect_stderr(output):
            report = executor.run(OFFER, current=SOURCES, approval=approval,
                                  binary=synthetic_binary(self.fixture.parent),
                                  fixture=self.fixture, history=self.history)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(report["diagnostic"]["last_confirmed"], "rebuild_verified")
        self.assertEqual(self.history, [Trial(proposal, "outage")])
        self.count = 8 if arm == executor.RETRY else 7
        self.assertEqual(self.commands.call_count, self.count)
        self.receipt = DeliveryReceipt(original, receipt_for(approval, self.fixture, report))
        self.args = dict(offer=OFFER, current=SOURCES, approval=approval, history=self.history,
                         fixture=self.fixture, report=report, receipt=self.receipt)
        self.access = Access("approval-1", "reader", PROJECT, POLICY, SOURCES, 10, 14)

    def recipient(self, expected, access, tick=10, **changes):
        output = StringIO()
        args = dict(self.args, read_access=lambda: access, clock=lambda: tick)
        with redirect_stdout(output), redirect_stderr(output):
            response = deliver(**dict(args, **changes))
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(json.dumps(response).encode(), expected)
        self.assertEqual(self.commands.call_count, self.count)

    def test_revoke_before_recovery_then_reinstate(self):
        self.interrupt()
        charge, = self.history
        note = self.fixture.read_bytes()
        revoked = replace(POLICY, granted_projects=POLICY.granted_projects - {"Atlas"})

        def read_access():
            self.assertEqual(self.history, [charge, Trial(charge.proposal, "supported")])
            return replace(self.access, policy=revoked)

        reader = Mock(side_effect=read_access)
        self.recipient(WITHHELD, None, read_access=reader)
        reader.assert_called_once_with()
        self.assertEqual(self.history, [charge, Trial(charge.proposal, "supported")])
        completion = self.history[1]
        self.assertEqual(assess(PROJECT, charge.proposal, self.history).status, "equivalent")

        renewed = replace(self.access, observed_at=11)
        self.recipient(RELEASED, renewed, tick=11)
        self.recipient(WITHHELD, renewed, tick=12)
        self.recipient(WITHHELD, replace(renewed, observed_at=12, destination="Atlas"), tick=12)
        self.assertEqual(self.history, [charge, completion])
        self.assertIs(self.history[1], completion)
        self.assertEqual(self.fixture.read_bytes(), note)

    def test_only_current_matching_grant_can_release(self):
        self.interrupt()
        for change in (dict(recipient="other"), dict(approval_id="other"),
                       dict(readable=SOURCES[:-1]), dict(expires_at=10),
                       dict(observed_at=9), dict(policy=None)):
            with self.subTest(change=change):
                self.recipient(WITHHELD, replace(self.access, **change))
        self.recipient(WITHHELD, None)
        for name, error in (("read_access", TimeoutError), ("read_access", RuntimeError),
                            ("clock", ValueError), ("clock", TypeError)):
            with self.subTest(callback=name, error=error):
                failed = Mock(side_effect=error("private diagnostic"))
                self.recipient(WITHHELD, self.access, **{name: failed})
                failed.assert_called_once_with()
        self.recipient(WITHHELD, self.access, clock=None)
        self.recipient(WITHHELD, replace(self.access, observed_at=15, expires_at=16), tick=15)
        original = self.receipt.original
        other = replace(original, proposal=replace(original.proposal, fixture_revision="other"))
        self.recipient(WITHHELD, self.access, receipt=replace(self.receipt, original=other))
        self.assertEqual([t.outcome for t in self.history], ["outage", "supported"])

    def test_missing_evidence_cannot_release_even_after_a_verified_negative(self):
        self.interrupt(executor.READ_FIRST)
        self.recipient(WITHHELD, self.access, receipt=None)
        self.recipient(WITHHELD, self.access, report=None)
        self.recipient(WITHHELD, self.access, current=SOURCES[:-1])
        self.assertEqual([t.outcome for t in self.history], ["outage"])
        self.recipient(RELEASED, self.access)
        self.assertEqual([t.outcome for t in self.history], ["outage", "refuted"])
        self.fixture.unlink()
        self.recipient(WITHHELD, self.access)
        self.assertEqual([t.outcome for t in self.history], ["outage", "refuted"])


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
