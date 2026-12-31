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
from integrations.exograph.trial_closure.preview import FINDINGS, Handoff, preview, preview_register
from integrations.exograph.trial_closure.register import Line, Profile
from integrations.exograph.trial_closure.sample import sample
# Share the published-reader measurements used by trial_closure.verify_reader.
from integrations.exograph.trial_closure.test_register import (
    CASES, RECOVERED, FixtureDate, access, entry,
)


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


def run_once(path, fixture, fault, review):
    approval = approved()
    if bind(path, approval=approval, attempt_id=ATTEMPT, now=9, **review) != "bound":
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


def register_snapshot(directory, case):
    """Stage the two published synthetic layouts with the same private IDs."""
    day, projects, start, fault = case
    refs = []
    rows = [entry("history", "scope", " ".join(projects), day)]
    for index, project in enumerate(projects):
        rows.append(entry(project, "project", project, day))
        data = f"{start + index}\u00a0retry_after_ack_loss duplicate_save"
        rows.append(entry(project, "finding", data, day))
        refs.append(rows[-1].ref)
    rows.append(entry(projects[0], "context", "Résumé — 再試行", day))
    rows.append(entry(projects[1], "finding", f"{start + 7} other café", day))
    request = dict(json.loads(OFFER)["request"], evidence_refs=refs)
    data = json.dumps(request, sort_keys=True, separators=(",", ":")) if fault else json.dumps(request)
    rows.append(entry("history", "request", data, day))
    profile = Profile("grant-1", ATTEMPT, OUTPUT, frozenset({"reader"}), "org",
                      frozenset(projects), projects[-1] if fault else projects[1],
                      tuple(refs), rows[-1].ref, day)
    directory.mkdir()
    records = []
    for project in ("history", *projects):
        path = directory / f"{project}.md"
        lines = [row for row in rows if row.ref.startswith(f"org/exploration/{path.name}#")]
        path.write_bytes(b"".join(row.quote.encode() + b"\n" for row in lines))
        quotes = path.read_bytes().decode().splitlines()
        records.extend(Line(row.ref, quote) for row, quote in zip(lines, quotes))
    pending = dict(request_id=request["id"], evidence_refs=sorted(refs),
                   test_id=request["test_id"], outcome="pending")
    return dict(profile=profile, records=tuple(records), grant=access(profile, rows),
                reader=dict(coverage="complete", prior=[pending], candidates=[]))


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

    def restart(self, fault=None, *, path=None, register=None):
        path = path or self.path
        fixture = path.parent / "attempt"
        review = {"profile": register["profile"]} if register is not None else {}
        with ProcessPoolExecutor(1, mp_context=SPAWN) as pool:
            job = pool.submit(run_once, path, fixture, fault, review)
            report, receipt, proposal, outcome = job.result()
        self.assertEqual(outcome, "outage")
        history = [Trial(Proposal(**proposal), outcome)]
        original = approved()
        recovered = reconcile(OFFER, current=SOURCES, approval=executor.Approval(POLICY, executor.RETRY),
                              fixture=fixture, report=report, receipt=receipt, history=history)
        self.assertEqual(recovered["status"], "equivalent")
        record = Result(original.approval_id, original.result_ref, SOURCES, history[-1])
        current = Access("grant-1", "reader", PROJECT, POLICY, SOURCES, 10, 11)
        if register is None:
            register = dict(findings=FINDINGS, closures=[], closed_seq=9)
        return dict(approval=original, receipt=receipt, result=record, current=current, now=10,
                    fixture=fixture, report=report, history=history, **register)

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

    @patch("integrations.exograph.trial_closure.register.date", FixtureDate)
    def test_reopen_both_registers_cross_revoke_and_replay(self):
        root = self.path.parent
        second = root / "second" / "reservations"
        second.parent.mkdir(mode=0o700)
        initialize(second)
        paths = [self.path, second]
        registers = [register_snapshot(path.parent / "notes", case)
                     for path, case in zip(paths, CASES)]
        trials = [self.restart(case[-1], path=path, register=register)
                  for case, path, register in zip(CASES, paths, registers)]

        def files():
            return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

        before = files()
        with patch("subprocess.Popen", side_effect=AssertionError), \
                patch("socket.socket", side_effect=AssertionError):
            for i, (path, args) in enumerate(zip(paths, trials)):
                profile = args["profile"]
                request, receipt, _, counts = RECOVERED[profile.destination]
                history = args["history"].copy()
                response = recover_preview(path, **args)
                self.assertEqual(response["status"], "preview")
                self.assertEqual(response["receipt"]["attempt"],
                                 dict(id=ATTEMPT, ref=OUTPUT, error=None, counts=counts))
                self.assertEqual(response["receipt"]["request_ref"],
                                 f"org/exploration/history.md#^{request}")
                self.assertEqual(response["closed"]["receipt_ref"],
                                 f"org/exploration/{profile.destination}.md#^{receipt}")
                self.assertEqual(response["closed"]["closed_seq"], CASES[i][2] + 8)
                outcome = "refuted" if i else "supported"
                self.assertEqual(response["closed"]["result"]["outcome"], outcome)
                self.assertEqual(set(response["lines"]), {"closed", "receipt"})
                # Both registers have the same approval, attempt and output IDs.
                crossed = dict(args, **registers[1 - i])
                self.assertEqual(recover_preview(path, **crossed), WITHHELD)
                if i == 0:
                    renewed = replace(args["current"], observed_at=11, expires_at=12)
                    revoked = dict(args, now=11, current=renewed, grant=None)
                    self.assertEqual(recover_preview(path, **revoked), WITHHELD)
                    self.assertEqual(recover_preview(path, **dict(revoked, grant=args["grant"])),
                                     WITHHELD)
                    grant = replace(args["grant"], observed_at=11, expires_at=12)
                    self.assertEqual(recover_preview(path, **dict(revoked, grant=grant)), response)
                self.assertEqual(recover_preview(path, **args), response)
                self.assertEqual(args["history"], history)
                self.assertEqual([t.outcome for t in history], ["outage", outcome])
                self.assertTrue(all(t.proposal == args["approval"].proposal for t in history))
                self.assertEqual(bind(path, approval=args["approval"], attempt_id=ATTEMPT,
                                      profile=profile, now=10), "held")
                _, row = path.read_bytes().splitlines()
                self.assertEqual(json.loads(row)[1]["attempts"], 1)
                self.assertNotIn(profile.destination.encode(), row)
        self.assertEqual(files(), before)

    @patch("integrations.exograph.trial_closure.register.date", FixtureDate)
    def test_only_the_original_profile_can_use_the_binding(self):
        register = register_snapshot(self.path.parent / "notes", CASES[0])
        profile = register["profile"]
        for invalid in (None, replace(profile, approval_id="other"),
                        replace(profile, attempt_id="c" * 32), replace(profile, result_ref="d" * 32),
                        replace(profile, audience=frozenset({"other"})),
                        replace(profile, destination="Ash")):
            self.assertEqual(bind(self.path, approval=approved(), attempt_id=ATTEMPT,
                                  now=9, profile=invalid), "held")
        args = self.restart(register=register)
        for change in (dict(destination="River"), dict(audience=profile.audience | {"other"}),
                       dict(day="2025-05-08"), dict(attempt_id="c" * 32),
                       dict(findings=profile.findings[::-1])):
            changed = replace(profile, **change)
            swapped = dict(args, profile=changed, grant=replace(args["grant"], profile=changed))
            self.assertEqual(recover_preview(self.path, **swapped), WITHHELD)

        # Even a newly authorized reserialization of the identical request
        # is a different scheduled statement. The preview alone trusts it.
        request = dict(json.loads(OFFER)["request"], evidence_refs=list(profile.findings))
        revised = entry("history", "request", json.dumps(request, sort_keys=True), profile.day)
        self.assertNotEqual(revised.ref, profile.request_ref)
        records = tuple(revised if r.ref == profile.request_ref else r for r in args["records"])
        changed = replace(profile, request_ref=revised.ref)
        updated = dict(args, profile=changed, grant=access(changed, records), records=records)
        self.assertEqual(recover_preview(self.path, **updated), WITHHELD)
        handoff = Handoff(ATTEMPT, updated.pop("approval"), updated.pop("receipt"))
        self.assertEqual(preview_register(handoff, **updated)["status"], "preview")

        sample_args = {k: v for k, v in args.items() if k not in register}
        sample_args.update(findings=FINDINGS, closures=[], closed_seq=9)
        self.assertEqual(recover_preview(self.path, **sample_args), WITHHELD)
        legacy = self.path.with_name("sample")
        initialize(legacy)
        self.assertEqual(bind(legacy, approval=approved(), attempt_id=ATTEMPT, now=9), "bound")
        self.assertEqual(recover_preview(legacy, **sample_args)["status"], "preview")
        self.assertEqual(recover_preview(legacy, **args), WITHHELD)

    @patch("integrations.exograph.trial_closure.register.date", FixtureDate)
    def test_changes_and_missing_evidence_never_refute(self):
        register = register_snapshot(self.path.parent / "notes", CASES[1])
        args = self.restart("idempotent", register=register)
        response = recover_preview(self.path, **args)
        self.assertEqual(response["status"], "preview")
        self.assertEqual(response["closed"]["result"]["outcome"], "refuted")
        current, result = args["current"], args["result"]
        revised = (replace(SOURCES[0], revision="r2"), *SOURCES[1:])
        records = args["records"]
        changed = replace(records[-1], quote=records[-1].quote.replace("\u00a0", " "))
        self.assertNotEqual(changed, records[-1])
        report = dict(args["report"], max_attempts=True)
        receipt = receipt_for(executor.Approval(POLICY, executor.RETRY), args["fixture"], report)
        for change in (dict(approval=None), dict(receipt=None), dict(result=None), dict(history=[]),
                       dict(history=args["history"][:-1]), dict(history=args["history"][1:]),
                       dict(result=replace(result, sources=revised)),
                       dict(current=replace(current, readable=revised)),
                       dict(current=replace(current, recipient="other")),
                       dict(approval=replace(args["approval"], recipient="other"),
                            current=replace(current, recipient="other")),
                       dict(current=None), dict(grant=replace(args["grant"], expires_at=10)),
                       dict(reader=None), dict(reader=dict(args["reader"], coverage="incomplete")),
                       dict(records=records[:-1]), dict(records=records[:-1] + (changed,)),
                       dict(report=report, receipt=receipt), dict(report=None), dict(profile=None)):
            with self.subTest(fields=list(change)):
                self.assertEqual(recover_preview(self.path, **dict(args, **change)), WITHHELD)
        args["fixture"].unlink()
        self.assertEqual(recover_preview(self.path, **args), WITHHELD)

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
