"""One serial, private dispatch. Keep the original outage and its receipt intact."""
from dataclasses import replace
from pathlib import Path
import subprocess
from unittest.mock import patch
from uuid import uuid4

from examples.closure_delivery.__main__ import require_equal
from examples.closure_delivery.stage import PROJECTS, REQUEST_REF
from examples.exograph_retry_executor import executor
from examples.proposal_roundtrip.roundtrip import PROJECT
from examples.recovered_proposal.recovery import receipt_for, reconcile
from examples.recovered_proposal.verify import LostReply
from experiments.attempt_reservation import reservation
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.release import Access, Approval, Result
from experiments.single_attempt.adapter import schedule
from integrations.exograph.result_export import evidence
from integrations.exograph.trial_closure.preview import FINDINGS, SAMPLE_DAY
from integrations.exograph.trial_closure.register import Grant, Profile, reference, statement
from providers.contract import strict_json
from scheduling.exploration.compatibility.__main__ import fixture as schedule_fixture


REQUEST = dict(strict_json(OFFER)["request"], evidence_refs=list(FINDINGS))
AUDIENCE = frozenset({"person:alex", "person:bob", "agent:scout", "agent:reader"})
SCOPE = reference("org", "history", f"- [scope] {' '.join(PROJECTS)} #stated ({SAMPLE_DAY})")
MARKERS = {reference("org", p, f"- [project] {p} #stated ({SAMPLE_DAY})") for p in PROJECTS}
READABLE = frozenset({SCOPE, REQUEST_REF, *FINDINGS, *MARKERS})


class Incompatible(ValueError):
    """Only fixed step names may leave the dispatcher."""


def check_join(step, actual, expected):
    try:
        require_equal(actual, expected)
    except ValueError as error:
        raise Incompatible(step) from error


def dispatch(root, binary, scheduler, budget):
    """Supply the optional completion path missing from #400's schedule API."""
    execution = executor.Approval(POLICY, executor.RETRY)
    history = []
    inputs = dict(current=SOURCES, approval=execution, history=history, binary=binary)
    completion = root / "completion"
    run, snapshot = executor.run, executor.snapshot
    counts = []
    original = {}

    def observe(home, identity):
        text, rows = snapshot(home, identity)
        counts.append(len(rows) - 1)  # exclude setup
        return text, rows

    def retain(offer, **kwargs):
        if original:
            raise ValueError("repeat launch")
        # Inject only the cleanup timeout. The executor verifies the physical
        # note, journal, refresh, retry and rebuilt read before this point.
        with patch.object(executor, "TemporaryDirectory", LostReply), \
                patch.object(executor, "snapshot", observe):
            report = run(offer, fixture=completion, **kwargs)
        original.update(report=report, receipt=receipt_for(execution, completion, report),
                        fixture=completion, history=history)
        return report

    with patch.object(executor, "run", retain):
        scheduled = schedule(scheduler, budget, OFFER, **inputs)
    require_equal(scheduled["status"], "outage")
    require_equal(original["report"]["reason"], "timeout")
    require_equal(counts[:2], [0, 1])
    require_equal(len(counts), 4)
    return original, counts[1:], inputs


def measure(root, binary, reader, records, *, verifier=None):
    """Return only the checked register payload and synthetic audit summary."""
    approval = Approval("retry", "person:bob", evidence.PROPOSAL, PREMISE, POLICY, uuid4().hex, 12)
    profile = Profile(approval.approval_id, uuid4().hex, approval.result_ref, AUDIENCE,
                      "org", frozenset(PROJECTS), PROJECT, FINDINGS, REQUEST_REF, SAMPLE_DAY)
    require_equal(reader, pending())
    require_equal(sorted(line.ref for line in records), sorted(READABLE))
    ledger = root / "bindings"
    reservation.initialize(ledger)
    require_equal(reservation.bind(ledger, approval=approval, attempt_id=profile.attempt_id,
                                   profile=profile, now=8), "bound")

    scheduler, budget = schedule_fixture(root)
    with patch.object(subprocess, "run", wraps=subprocess.run) as commands:
        original, counts, inputs = dispatch(root, binary, scheduler, budget)
        launches = commands.call_count
        require_equal(launches, 8)
        if any(Path(call.kwargs["cwd"]).exists() for call in commands.call_args_list):
            raise ValueError("executor home survived")
        recovered = reconcile(OFFER, current=SOURCES, approval=inputs["approval"], **original)
        check_join("outage_reconciliation", recovered["status"], "equivalent")
        require_equal(recovered["copies"], counts[-1])
        with patch.object(executor, "run", side_effect=ValueError("repeat launch")):
            replay = schedule(scheduler, budget, OFFER, **inputs)
        require_equal(replay, {"status": "equivalent"})
        attempt, = scheduler.history
        debit = scheduler.ledger.attempt(attempt["attempt_id"])
        require_equal(debit["state"], "settled")
        require_equal(debit["charged"], {"plan": 2})
        require_equal([attempt[k] for k in ("request_id", "tokens", "seconds", "outcome")],
                      [REQUEST["id"], 2, 60, "outage"])

        result = Result(approval.approval_id, approval.result_ref, SOURCES, inputs["history"][-1])
        current = Access(approval.approval_id, approval.recipient, PROJECT, POLICY, SOURCES, 10, 11)
        release = dict(approval=approval, result=result, current=current, now=10)
        saved, checked = retained(root, profile, original, counts, inputs["approval"], release)
        context = dict(**release, **original, profile=profile, records=records, reader=reader,
                       grant=Grant(profile, READABLE, 10, 11))
        payload, mismatch = preview(ledger, context, checked)
        repeats = commands.call_count - launches
        require_equal(repeats, 0)
    audit = dict(counts=counts, attempts=len(scheduler.history), tokens=attempt["tokens"],
                 seconds=attempt["seconds"], executor_launches=launches,
                 recovery_and_replay_launches=repeats, resubmission=replay["status"])
    if verifier is not None:
        # Still inside the authorized private handoff. Use the reserved ref,
        # never a path or an executable supplied by a register entry.
        audit["verified_protocol"] = verifier(root / (profile.result_ref + ".json"), saved, checked)
    return payload, audit, mismatch


def retained(root, profile, original, counts, execution, release):
    # #399 needs a measured report. Use the executor's actual read-only
    # measurement with the receipted evidence, never relabel the outage.
    fixture = original["fixture"]
    measured = executor.recover(OFFER, current=SOURCES, approval=execution, fixture=fixture)
    require_equal(measured["status"], "measured")
    for key in ("scope", "budget", "sources", "max_attempts", "evidence"):
        measured[key] = original["report"][key]
    binding = dict(release, attempt_id=profile.attempt_id)
    saved = evidence.export(root, **binding, report=measured, fixture=fixture)
    check_join("completion_export", saved["status"], "exported")
    wrong = dict(binding, attempt_id=uuid4().hex)
    require_equal(evidence.resolve(root, saved, **wrong), {"status": "incomplete"})
    expired = dict(binding, current=replace(binding["current"], expires_at=10))
    require_equal(evidence.resolve(root, saved, **expired), {"status": "withheld"})
    checked = evidence.resolve(root, saved, **binding)
    check_join("retained_export", checked["status"], "verified")
    check_join("export_receipt", checked["result"], saved["result"])
    check_join("physical_counts", checked["counts"], counts)
    require_equal(checked["write_ids"], [row["write_id"] for row in measured["evidence"]["writes"]])
    return saved, checked


def preview(ledger, context, checked):
    profile = context["profile"]
    other = replace(profile, attempt_id=uuid4().hex)
    mismatch = dict(context, profile=other, grant=replace(context["grant"], profile=other))
    expired = dict(context, current=replace(context["current"], expires_at=10))
    denied = reservation.recover_preview(ledger, **mismatch)
    require_equal(denied, {"status": "withheld"})
    for control in (expired, dict(context, grant=None)):
        require_equal(reservation.recover_preview(ledger, **control), {"status": "withheld"})

    proposed = reservation.recover_preview(ledger, **context)
    check_join("reviewed_preview", proposed["status"], "preview")
    receipt = dict(request_ref=profile.request_ref, attempt=dict(
        id=profile.attempt_id, ref=profile.result_ref, error=None, counts=checked["counts"]))
    receipt_line = statement("receipt", receipt, profile.day)
    closed = dict(closed_seq=4, receipt_ref=reference(profile.vault, profile.destination, receipt_line),
                  result=checked["result"])
    payload = {key: proposed[key] for key in ("request", "receipt", "closed")}
    check_join("preview_export_binding", payload, dict(request=REQUEST, receipt=receipt, closed=closed))
    check_join("preview_lines", proposed["lines"],
               dict(receipt=receipt_line, closed=statement("closed", closed, profile.day)))
    return payload, denied["status"]


def pending():
    row = dict(request_id=REQUEST["id"], test_id=REQUEST["test_id"],
               evidence_refs=sorted(FINDINGS), outcome="pending")
    return dict(coverage="complete", candidates=[], prior=[row])
