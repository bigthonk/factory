"""Decide whether one private, already charged result may leave the dispatcher."""
from dataclasses import dataclass
import json
from typing import Tuple

from experiments.repeat_guard.guard import Proposal, Trial
from providers.contract import is_count

from .intake import Policy, Premise, Source, _text, check


@dataclass(frozen=True)
class Approval:
    """Retained before dispatch, including the reserved result reference."""
    approval_id: str
    recipient: str
    proposal: Proposal
    premise: Premise
    policy: Policy
    result_ref: str
    expires_at: int


@dataclass(frozen=True)
class Access:
    """Independent destination grant and readable inputs at the release tick."""
    approval_id: str
    recipient: str
    destination: str
    policy: Policy
    readable: Tuple[Source, ...]
    observed_at: int
    expires_at: int


@dataclass(frozen=True)
class Result:
    """Private result index entry with the dispatcher's actual history row."""
    approval_id: str
    result_ref: str
    sources: Tuple[Source, ...]
    trial: Trial


def _authorized(approval, current, now):
    if (not isinstance(approval, Approval) or not isinstance(current, Access)
            or not isinstance(approval.proposal, Proposal)
            or not isinstance(approval.premise, Premise)):
        return False
    proposal = approval.proposal
    if (not all(map(_text, (approval.approval_id, approval.recipient, approval.result_ref,
                            proposal.project, proposal.fixture_revision, proposal.model_version,
                            proposal.hypothesis_id)))
            or current.approval_id != approval.approval_id
            or current.recipient != approval.recipient
            or current.destination != proposal.project):
        return False
    if (not all(map(is_count, (now, current.observed_at, current.expires_at, approval.expires_at)))
            or current.observed_at != now
            or now >= min(approval.expires_at, current.expires_at)):
        return False

    premise = approval.premise
    for policy, sources in ((approval.policy, premise.sources), (current.policy, current.readable)):
        decision = check(premise.proposal, premise=premise, policy=policy, current=sources)
        if (decision.status != "candidate" or proposal.project not in policy.granted_projects
                or decision.candidate.envelope != proposal.candidate):
            return False

    # The guard tracks evidence revisions only. Intake also checks decision refs.
    refs = json.loads(proposal.candidate)["request"]["evidence_refs"]
    return proposal.evidence_revisions == {
        source.ref: source.revision for source in premise.sources if source.ref in refs}


def release(result, *, approval=None, current=None, now=None):
    """Return only an admitted reference or a uniform, detail-free refusal."""
    if (not _authorized(approval, current, now)
            or not isinstance(result, Result)
            or result.approval_id != approval.approval_id
            or result.result_ref != approval.result_ref
            or result.sources != approval.premise.sources
            or not isinstance(result.trial, Trial)
            or result.trial.proposal != approval.proposal
            or result.trial.outcome not in ("supported", "refuted")):
        return {"status": "withheld"}
    return {"status": "released", "result_ref": approval.result_ref}
