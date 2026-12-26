"""Read-only advice for commissioning a new exploration request."""
from dataclasses import dataclass, replace
import json
from types import MappingProxyType
from typing import Mapping, Optional

from providers.budget.policy import label
from scheduling.exploration.candidate import parse


@dataclass(frozen=True)
class Proposal:
    project: str
    candidate: str
    hypothesis_id: str
    model_version: str
    fixture_revision: str
    evidence_revisions: Mapping[str, str]

    def __post_init__(self):
        # A later update to the caller's revision map must not rewrite history.
        if isinstance(self.evidence_revisions, Mapping):
            object.__setattr__(self, "evidence_revisions",
                               MappingProxyType(dict(self.evidence_revisions)))


@dataclass(frozen=True)
class Trial:
    proposal: Proposal
    outcome: Optional[str]


@dataclass(frozen=True)
class Decision:
    status: str
    reason: str


def _request(proposal):
    if not isinstance(proposal.candidate, str):
        raise ValueError("expected candidate JSON text")
    candidate = parse(proposal.candidate)
    request = json.loads(candidate.envelope)["request"]
    for field in ("hypothesis_id", "model_version", "fixture_revision"):
        label(getattr(proposal, field), field)
    refs = request["evidence_refs"]
    revisions = proposal.evidence_revisions
    if (not isinstance(revisions, Mapping) or len(set(refs)) != len(refs)
            or set(refs) != set(revisions)):
        raise ValueError("expected one revision per evidence reference")
    for revision in revisions.values():
        label(revision, "revision")
    # The parser also checks the registered test and its outcome rules.
    scope = (request["test_id"], frozenset(request["decision_refs"]), frozenset(refs))
    return candidate, scope


def _changes(proposal, past):
    material = ("model_version", "fixture_revision", "evidence_revisions")
    return [field for field in material if getattr(proposal, field) != getattr(past, field)]


def assess(project, proposal, history, *, replication=False):
    """Compare an authorized proposal to a complete snapshot, without claiming it."""
    if not isinstance(proposal, Proposal) or proposal.project != project:
        return Decision("review", "project mismatch")
    if type(replication) is not bool:
        return Decision("review", "unknown replication intent")
    if replication:
        return Decision("review", "independent replication requires separate approval")
    if not isinstance(history, (list, tuple)):
        return Decision("review", "history unavailable")

    # Group by request so checkpoints and duplicate completions count only once.
    previous = {}
    measurements = {}
    try:
        label(project, "project")
        candidate, scope = _request(proposal)
        hypotheses = {candidate.identity: proposal.hypothesis_id}
        for trial in history:
            if not isinstance(trial, Trial) or not isinstance(trial.proposal, Proposal):
                return Decision("review", "invalid trial history")
            past = trial.proposal
            label(past.project, "project")
            if past.project != project:
                continue
            parsed, past_scope = _request(past)
            key = parsed.identity
            if hypotheses.setdefault(key, past.hypothesis_id) != past.hypothesis_id:
                return Decision("review", "request ID reused across hypotheses")
            if past.hypothesis_id != proposal.hypothesis_id:
                continue
            if past_scope != scope:
                return Decision("review", "test or reference set changed")
            past = replace(past, candidate=parsed.envelope)
            if previous.setdefault(key, past) != past:
                return Decision("review", "inconsistent request history")
            if trial.outcome in ("supported", "refuted"):
                measurements.setdefault(key, set()).add(trial.outcome)
            elif trial.outcome not in (None, "pending", "checkpoint", "outage"):
                return Decision("review", "unknown disposition")
    except (TypeError, ValueError):
        return Decision("review", "invalid candidate or incomplete trial metadata")

    if not previous:
        return Decision("new", "no prior trial for this hypothesis")

    matches = set()
    for key, past in previous.items():
        changes = _changes(proposal, past)
        if key == candidate.identity and changes:
            return Decision("review", "changed inputs require a fresh request ID")
        if not changes:
            matches.update(measurements.get(key, ()))

    if len(matches) > 1:
        return Decision("review", "conflicting measurements for these inputs")
    if matches:
        return Decision("equivalent", "same inputs already measured as " + matches.pop())
    if len(measurements) != len(previous):
        return Decision("review", "missing measurement, check for outage or unfinished work")
    if any(len(results) > 1 for results in measurements.values()):
        return Decision("review", "conflicting prior measurements")
    if len(previous) >= 2:
        return Decision("review", "one repeat already commissioned for this hypothesis")
    baseline, = previous.values()
    changes = _changes(proposal, baseline)
    return Decision("repeat", "one repeat available for changed " + ", ".join(changes))
