"""Prepare local JSON for the published Exograph retry register. No writer."""
from dataclasses import asdict, dataclass
from hashlib import sha256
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


@dataclass(frozen=True)
class Handoff:
    """Trusted dispatcher record. Keep the reservation with the #314 receipt."""
    attempt_id: str
    approval: Approval
    receipt: str


def _reference(project, category, body):
    # #1194 hashes the dated statement without its Markdown bullet.
    line = f"[{category}] {body} #stated (2026-03-20)"
    return f"org/exploration/{project}.md#^{sha256(line.encode()).hexdigest()[:12]}"


# Only the three original public sample lines, in a1, b1, c1 order.
FINDINGS = tuple(_reference(source.project, "finding", f"{seq} retry_after_ack_loss duplicate_save")
                 for seq, source in enumerate(PREMISE.sources, 1))


def _available(closures, attempt_id, result_ref, request_id, closed_seq):
    """Check the complete raw [closed] snapshot, including manual closures."""
    if not isinstance(closures, (tuple, list)) or not is_count(closed_seq, 4):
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
    """Revalidate the private measurement for an authorized local exporter."""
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
                or approval.premise != PREMISE or findings != FINDINGS
                or not isinstance(history, list) or result.trial not in history):
            return withheld

        # Pin the exact proposal charged by the retry executor. A release
        # for a file control or a suppressed retry answers another question.
        proposal = approval.proposal
        expected = Proposal(PROJECT, proposal.candidate, "duplicate-after-retry", "model-1",
                            executor.RETRY, {s.ref: s.revision for s in PREMISE.sources})
        candidate = parse(proposal.candidate)
        if (proposal != expected
                or not _available(closures, attempt, output, candidate.identity, closed_seq)):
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
        request = json.loads(OFFER)["request"]
        request["evidence_refs"] = list(findings)
        receipt = dict(request_ref=_reference("history", "request", json.dumps(request)),
                       attempt=dict(id=attempt, ref=output, error=None, counts=counts))
        closed = dict(closed_seq=closed_seq,
                      receipt_ref=_reference(PROJECT, "receipt", json.dumps(receipt)),
                      result=dict(version=1, request_id=candidate.identity, attempt_id=attempt,
                                  result_refs=[output], outcome=measured["outcome"],
                                  limitations=["Synthetic local note and discarded reply only."]))
        return dict(status="preview", scope=dict(report["scope"]), budget=asdict(candidate.budget),
                    request=request, receipt=receipt, closed=closed)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        return withheld
