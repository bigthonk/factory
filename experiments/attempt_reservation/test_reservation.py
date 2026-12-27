"""Offline dispatcher and replacement processes in disposable, private homes."""
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from examples.exograph_retry_executor import executor
from examples.exograph_retry_executor.test_executor import Fixture
from examples.proposal_roundtrip.roundtrip import PROJECT
from examples.recovered_proposal.recovery import receipt_for, reconcile
from examples.recovered_proposal.verify import LostReply
from experiments.attempt_reservation.reservation import bind, initialize, recover_preview
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.intake import check
from experiments.proposal_intake.release import Access, Approval, Result
from experiments.repeat_guard.guard import Proposal, Trial
from integrations.exograph.trial_closure.preview import FINDINGS, preview
from integrations.exograph.trial_closure.sample import sample


SPAWN = multiprocessing.get_context("spawn")
ATTEMPT = "a" * 32
OUTPUT = "b" * 32
WITHHELD = {"status": "withheld"}


def approved(offer=OFFER):
    premise = replace(PREMISE, proposal=offer)
    candidate = check(offer, policy=POLICY, premise=premise, current=SOURCES).candidate
    proposal = Proposal(PROJECT, candidate.envelope, "duplicate-after-retry", "model-1",
                        executor.RETRY, {s.ref: s.revision for s in SOURCES})
    return Approval("grant-1", "reader", proposal, premise, POLICY, OUTPUT, 12)


def contend(path, attempt, barrier):
    if barrier:
        barrier.wait(timeout=15)
    status = bind(path, approval=approved(), attempt_id=attempt, now=9)
    # Abrupt stop after the return, before any possible executor handoff.
    os._exit({"bound": 20, "held": 21}[status])


def run_once(path, fixture, fault):
    approval = approved()
    if bind(path, approval=approval, attempt_id=ATTEMPT, now=9) != "bound":
        raise AssertionError("expected first reservation")
    history = []
    execution = executor.Approval(POLICY, executor.RETRY)
    with patch.object(subprocess, "run", side_effect=Fixture(fault).command), \
            patch.object(executor, "TemporaryDirectory", LostReply):
        report = executor.run(OFFER, current=SOURCES, approval=execution, history=history,
                              fixture=fixture, binary=sys.executable)
    charge, = history
    # Transport the actual charge over the private pipe. No register attempt ID.
    proposal = dict(vars(charge.proposal), evidence_revisions=dict(charge.proposal.evidence_revisions))
    return report, receipt_for(execution, fixture, report), proposal, charge.outcome


class ReservationTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = patch.dict(os.environ, HOME=directory.name)
        home.start()
        self.addCleanup(home.stop)
        self.path = Path(directory.name).absolute() / "reservations"
        initialize(self.path)

    def race(self, *attempts):
        barrier = SPAWN.Barrier(len(attempts)) if len(attempts) > 1 else None
        children = [SPAWN.Process(target=contend, args=(self.path, attempt, barrier))
                    for attempt in attempts]
        for child in children:
            child.start()
        for child in children:
            child.join(timeout=25)
            if child.is_alive():
                child.kill()
                child.join()
        return [child.exitcode for child in children]

    def test_interrupted_before_handoff_both_replacements_hold(self):
        self.assertEqual(self.race(ATTEMPT), [20])
        original = self.path.read_bytes()
        self.assertEqual(self.race(ATTEMPT, "c" * 32), [21, 21])
        self.assertEqual(self.path.read_bytes(), original)
        _, row = original.splitlines()
        self.assertEqual(json.loads(row)[1]["attempt"], ATTEMPT)
        # The replacement can still reconstruct the exact handoff identity.
        # The real preview must withhold because there was no measurement.
        with patch("experiments.attempt_reservation.reservation.preview", wraps=preview) as checked:
            self.assertEqual(recover_preview(self.path, approval=approved(), now=10), WITHHELD)
            checked.assert_called_once()
            handoff, = checked.call_args.args
            self.assertEqual(handoff.approval, approved())
            self.assertEqual(handoff.attempt_id, ATTEMPT)
            self.assertIsNone(handoff.receipt)
        with self.assertRaises(FileExistsError):
            initialize(self.path)

    def test_simultaneous_first_claims_have_one_owner(self):
        attempts = [ATTEMPT, "c" * 32]
        codes = self.race(*attempts)
        self.assertCountEqual(codes, [20, 21])
        _, row = self.path.read_bytes().splitlines()
        saved = json.loads(row)[1]
        self.assertEqual(saved["attempt"], attempts[codes.index(20)])
        self.assertEqual(saved["request"], json.loads(OFFER)["request"]["id"])
        self.assertEqual(saved["result"], OUTPUT)
        self.assertEqual(saved["destination"], PROJECT)
        self.assertEqual(saved["max_minutes"], POLICY.max_minutes)
        self.assertEqual(saved["attempts"], 1)
        self.assertNotIn("duplicate_save", row.decode())
        self.assertNotIn("reader", row.decode())

    def test_each_identity_is_exclusive_across_requests(self):
        first = approved()
        self.assertEqual(bind(self.path, approval=first, attempt_id=ATTEMPT, now=9), "bound")
        offer = json.loads(OFFER)
        offer["request"]["id"] = "second"
        other = replace(approved(json.dumps(offer)), approval_id="grant-2", result_ref="d" * 32)
        fresh = "c" * 32
        for approval, attempt in (
                (replace(first, approval_id="grant-2", result_ref=other.result_ref), fresh),
                (replace(other, approval_id=first.approval_id), fresh),
                (other, ATTEMPT), (other, OUTPUT),
                (replace(other, result_ref=OUTPUT), fresh),
                (replace(other, result_ref=ATTEMPT), fresh)):
            self.assertEqual(bind(self.path, approval=approval, attempt_id=attempt, now=9), "held")
        self.assertEqual(bind(self.path, approval=other, attempt_id=fresh, now=9), "bound")

    def test_invalid_approval_or_ids_never_claim(self):
        original = self.path.read_bytes()
        good = approved()
        for attempt in (None, "", "A" * 32, "a" * 31, OUTPUT):
            self.assertEqual(bind(self.path, approval=good, attempt_id=attempt, now=9), "held")
        for invalid in (None, replace(good, expires_at=9), replace(good, result_ref="short"),
                        replace(good, policy=replace(POLICY, max_minutes=5)),
                        replace(good, proposal=replace(good.proposal, project="Atlas")),
                        replace(good, premise=replace(PREMISE, sources=SOURCES[:-1]))):
            self.assertEqual(bind(self.path, approval=invalid, attempt_id=ATTEMPT, now=9), "held")
        self.assertEqual(self.path.read_bytes(), original)

    def restart(self, fault=None):
        fixture = self.path.parent / "attempt"
        with ProcessPoolExecutor(1, mp_context=SPAWN) as pool:
            report, receipt, proposal, outcome = pool.submit(run_once, self.path, fixture, fault).result()
        self.assertEqual(outcome, "outage")
        history = [Trial(Proposal(**proposal), outcome)]
        original = approved()
        recovered = reconcile(OFFER, current=SOURCES, approval=executor.Approval(POLICY, executor.RETRY),
                              fixture=fixture, report=report, receipt=receipt, history=history)
        self.assertEqual(recovered["status"], "equivalent")
        record = Result(original.approval_id, original.result_ref, SOURCES, history[-1])
        access = Access("grant-1", "reader", PROJECT, POLICY, SOURCES, 10, 11)
        return dict(approval=original, receipt=receipt, result=record, current=access, now=10,
                    fixture=fixture, report=report, history=history, findings=FINDINGS,
                    closures=[], closed_seq=9)

    def test_restart_recovers_original_ids_without_executing(self):
        args = self.restart()
        before = self.path.read_bytes()
        history = args["history"].copy()
        with patch("subprocess.Popen", side_effect=AssertionError), \
                patch("socket.socket", side_effect=AssertionError):
            response = recover_preview(self.path, **args)
            self.assertEqual(response, recover_preview(self.path, **args))
        self.assertEqual(response["status"], "preview")
        self.assertEqual(response["receipt"]["attempt"],
                         dict(id=ATTEMPT, ref=OUTPUT, error=None, counts=[1, 2, 2]))
        closed = response["closed"]["result"]
        self.assertEqual(closed["request_id"], json.loads(OFFER)["request"]["id"])
        self.assertEqual(closed["attempt_id"], ATTEMPT)
        self.assertEqual(closed["result_refs"], [OUTPUT])
        self.assertEqual(closed["outcome"], "supported")
        self.assertEqual(response["budget"], json.loads(before.splitlines()[1])[1]["budget"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(args["history"], history)

    def test_only_verified_single_copy_refutes(self):
        args = self.restart("idempotent")
        response = recover_preview(self.path, **args)
        self.assertEqual(response["receipt"]["attempt"]["counts"], [1, 1, 1])
        self.assertEqual(response["closed"]["result"]["outcome"], "refuted")
        for change in (dict(receipt=None), dict(result=None), dict(history=[]), dict(current=None),
                       dict(current=replace(args["current"], readable=SOURCES[:-1])),
                       dict(now=11), dict(closures=[response["closed"]], closed_seq=10)):
            self.assertEqual(recover_preview(self.path, **dict(args, **change)), WITHHELD)
        args["fixture"].unlink()
        self.assertEqual(recover_preview(self.path, **args), WITHHELD)

    def test_report_ceiling_requires_exact_types_even_with_matching_receipt(self):
        args = self.restart()
        report = args["report"]
        execution = executor.Approval(POLICY, executor.RETRY)
        for changed in (dict(report, max_attempts=True),
                        dict(report, budget=dict(report["budget"], total_seconds=360.0))):
            receipt = receipt_for(execution, args["fixture"], changed)
            self.assertEqual(recover_preview(self.path, **dict(args, report=changed,
                                                               receipt=receipt)), WITHHELD)

    def test_substitution_even_when_approval_and_result_agree(self):
        with sample() as args:
            handoff = args.pop("handoff")
            original = handoff.approval
            self.assertEqual(bind(self.path, approval=original, attempt_id=ATTEMPT, now=9), "bound")
            swapped = replace(original, result_ref="d" * 32)
            result = replace(args["result"], result_ref=swapped.result_ref)
            # The existing preview has to trust its supplied reservation.
            self.assertEqual(preview(replace(handoff, approval=swapped),
                                     **dict(args, result=result))["status"], "preview")
            for approval, record in ((swapped, result), (original, result), (swapped, args["result"])):
                self.assertEqual(recover_preview(self.path, approval=approval, receipt=handoff.receipt,
                                                 **dict(args, result=record)), WITHHELD)
            for changed in (replace(original, policy=replace(POLICY, max_minutes=7)),
                            replace(original, recipient="other"), replace(original, expires_at=13),
                            replace(original, proposal=replace(original.proposal, project="Atlas")),
                            replace(original, premise=replace(PREMISE, proposal=OFFER + " "))):
                self.assertEqual(recover_preview(self.path, approval=changed,
                                                 receipt=handoff.receipt, **args), WITHHELD)

    def test_unavailable_corrupt_or_ambiguous_store_never_repairs_itself(self):
        args = self.restart()
        original = self.path.read_bytes()
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        link = self.path.with_name("alias")
        link.symlink_to(self.path)
        self.assertEqual(recover_preview(link, **args), WITHHELD)
        self.path.chmod(0o644)
        self.assertEqual(recover_preview(self.path, **args), WITHHELD)
        self.path.chmod(0o600)
        _, row = original.splitlines(keepends=True)
        for damaged in (b"", original[:-1], original + row, original + b"{",
                        original.replace(ATTEMPT.encode(), b"c" * 32)):
            self.path.write_bytes(damaged)
            self.assertEqual(recover_preview(self.path, **args), WITHHELD)
            self.assertEqual(bind(self.path, approval=approved(), attempt_id=ATTEMPT, now=9), "held")
            self.assertEqual(self.path.read_bytes(), damaged)
        self.path.unlink()
        self.assertEqual(recover_preview(self.path, **args), WITHHELD)
        self.assertEqual(bind(self.path, approval=approved(), attempt_id=ATTEMPT, now=9), "held")
        self.assertFalse(self.path.exists())
