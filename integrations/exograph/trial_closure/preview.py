"""Prepare local JSON for the published Exograph retry register. No writer."""
from dataclasses import asdict, dataclass
import json
import re

from examples.exograph_retry_executor import executor
from examples.proposal_roundtrip.roundtrip import PROJECT
from examples.recovered_proposal.recovery import reconcile
from experiments.proposal_intake.__main__ import OFFER, PREMISE
from experiments.proposal_intake.release import Approval, release
from experiments.repeat_guard.guard import Proposal
from providers.contract import is_count
from scheduling.exploration.candidate import parse

from .register import Register, reference, resolve, statement


@dataclass(frozen=True)
class Handoff:
    """Trusted dispatcher record. Keep the reservation with the #314 receipt."""
    attempt_id: str
    approval: Approval
    receipt: str


# Only the three original public sample lines, in a1, b1, c1 order.
SAMPLE_DAY = "2026-03-20"
FINDINGS = tuple(
    reference("org", source.project,
              f"- [finding] {seq} retry_after_ack_loss duplicate_save #stated ({SAMPLE_DAY})")
    for seq, source in enumerate(PREMISE.sources, 1))
INVALID = (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError)


def _available(closures, attempt_id, result_ref, request_id, closed_seq):
    """Check the complete raw [closed] snapshot, including manual closures."""
    if not isinstance(closures, (tuple, list)) or not is_count(closed_seq):
        return False
    attempts, requests, outputs = {attempt_id}, {request_id}, {result_ref}
    for row in closures:
        result = row["result"]
        attempt, request = result["attempt_id"], result["request_id"]
        if (not all(isinstance(v, str) and v.strip() for v in (attempt, request))
                or attempt in attempts or request in requests
                or not is_count(row["closed_seq"]) or row["closed_seq"] >= closed_seq):
            return False
        attempts.add(attempt)
        requests.add(request)
        if "receipt_ref" in row:
            refs = result["result_refs"]
            if (not isinstance(refs, list) or len(refs) != 1
                    or not re.fullmatch("[0-9a-f]{32}", refs[0]) or refs[0] in outputs):
                return False
            outputs.add(refs[0])
    return True


def preview(handoff=None, *, result=None, current=None, now=None, history=None,
            fixture=None, report=None, findings=None, closures=None, closed_seq=None):
    """Compatibility entry point for the explicit dated #342 fixture only."""
    if findings != FINDINGS or not is_count(closed_seq, 4):
        return {"status": "withheld"}
    request = json.loads(OFFER)["request"]
    request["evidence_refs"] = list(FINDINGS)
    request_ref = reference("org", "history", statement("request", request, SAMPLE_DAY))
    register = Register(request, request_ref, closures, closed_seq, "org", PROJECT, SAMPLE_DAY)
    response = _preview(handoff, result, current, now, history, fixture, report, register)
    response.pop("lines", None)
    return response


def preview_register(handoff=None, *, result=None, current=None, now=None, history=None,
                     fixture=None, report=None, profile=None, grant=None, records=None,
                     reader=None):
    """Preview two new statements for a verified, already scheduled request."""
    try:
        register = resolve(profile, grant, records, reader, handoff,
                           current, now, json.loads(OFFER)["request"])
        return _preview(handoff, result, current, now, history, fixture, report, register)
    except INVALID:
        return {"status": "withheld"}


def _preview(handoff, result, current, now, history, fixture, report, register):
    withheld = {"status": "withheld"}
    if not isinstance(handoff, Handoff):
        return withheld
    try:
        approval = handoff.approval
        decision = release(result, approval=approval, current=current, now=now)
        if decision["status"] != "released":
            return withheld
        output = decision["result_ref"]
        attempt = handoff.attempt_id
        if (not all(re.fullmatch("[0-9a-f]{32}", v) for v in (attempt, output))
                or approval.premise != PREMISE
                or not isinstance(history, list) or result.trial not in history):
            return withheld

        # Pin the exact proposal charged by the retry executor. A release
        # for a file control or a suppressed retry answers another question.
        proposal = approval.proposal
        expected = Proposal(PROJECT, proposal.candidate, "duplicate-after-retry", "model-1",
                            executor.RETRY, {s.ref: s.revision for s in PREMISE.sources})
        candidate = parse(proposal.candidate)
        if (proposal != expected
                or not _available(register.closures, attempt, output, candidate.identity,
                                  register.closed_seq)):
            return withheld

        measured = reconcile(OFFER, current=current.readable,
                             approval=executor.Approval(approval.policy, executor.RETRY),
                             fixture=fixture, report=report, receipt=handoff.receipt,
                             history=history.copy())
        if (measured["status"] != "equivalent" or measured["outcome"] != result.trial.outcome):
            return withheld

        # The executor verifies exactly one first save before submitting
        # the retry. Its pre-rebuild journal excludes the setup line.
        evidence = report["evidence"]
        writes = evidence["writes"]
        if (evidence["retry"] != "submitted" or not isinstance(writes, list)
                or not re.fullmatch("[0-9a-f]{12}", evidence["retry_line_id"])
                or writes[0]["before"] != evidence["seed"]["after"]
                or writes[-1]["after"] != evidence["rebuilt_checksum"]):
            return withheld
        counts = [1, len(writes), measured["copies"]]
        receipt = dict(request_ref=register.request_ref,
                       attempt=dict(id=attempt, ref=output, error=None, counts=counts))
        line = statement("receipt", receipt, register.day)
        closed = dict(closed_seq=register.closed_seq,
                      receipt_ref=reference(register.vault, register.destination, line),
                      result=dict(version=1, request_id=candidate.identity, attempt_id=attempt,
                                  result_refs=[output], outcome=measured["outcome"],
                                  limitations=["Synthetic local note and discarded reply only."]))
        return dict(status="preview", scope=dict(report["scope"]), budget=asdict(candidate.budget),
                    request=register.request, receipt=receipt, closed=closed,
                    lines=dict(receipt=line, closed=statement("closed", closed, register.day)))
    except INVALID:
        return withheld
