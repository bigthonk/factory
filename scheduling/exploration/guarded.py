"""Wire the repeat guard into local exploration planning before reserving capacity."""
from dataclasses import dataclass, replace
import json
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Mapping, Optional

from experiments.repeat_guard.guard import Proposal, Trial, assess
from providers.budget.policy import label
from scheduling.pressure.gate import Work

from .candidate import parse


def _freeze_revisions(revisions):
    if not isinstance(revisions, Mapping):
        raise ValueError("expected evidence_revisions mapping")
    frozen = {}
    for ref, rev in revisions.items():
        if type(ref) is not str or not ref.strip():
            raise ValueError("expected evidence reference string")
        if type(rev) is not str:
            raise ValueError("expected revision string")
        label(rev, "revision")
        frozen[ref] = rev
    return MappingProxyType(frozen)


@dataclass(frozen=True)
class ExperimentIdentity:
    """Explicit experiment identity and evidence revisions carried across states."""
    project: str
    request_id: str
    hypothesis_id: str
    model_version: str
    fixture_revision: str
    evidence_revisions: Mapping[str, str]

    def __post_init__(self):
        if type(self.project) is not str:
            raise ValueError("expected project string")
        label(self.project, "project")
        if type(self.request_id) is not str or not self.request_id.strip():
            raise ValueError("expected request_id")
        for field_name in ("hypothesis_id", "model_version", "fixture_revision"):
            value = getattr(self, field_name)
            if type(value) is not str:
                raise ValueError(f"expected {field_name} string")
            label(value, field_name)
        object.__setattr__(self, "evidence_revisions",
                           _freeze_revisions(self.evidence_revisions))

    def to_dict(self):
        return {
            "project": self.project,
            "request_id": self.request_id,
            "hypothesis_id": self.hypothesis_id,
            "model_version": self.model_version,
            "fixture_revision": self.fixture_revision,
            "evidence_revisions": dict(self.evidence_revisions),
        }


@dataclass(frozen=True)
class ReplicationApproval:
    """Operator authorization scoped to one exact independent replication proposal."""
    project: str
    request_id: str
    hypothesis_id: str
    model_version: str
    fixture_revision: str
    evidence_revisions: Mapping[str, str]
    candidate: str

    def __post_init__(self):
        if type(self.project) is not str:
            raise ValueError("expected project string")
        label(self.project, "project")
        if type(self.request_id) is not str or not self.request_id.strip():
            raise ValueError("expected request_id")
        for field_name in ("hypothesis_id", "model_version", "fixture_revision"):
            value = getattr(self, field_name)
            if type(value) is not str:
                raise ValueError(f"expected {field_name} string")
            label(value, field_name)
        frozen = _freeze_revisions(self.evidence_revisions)
        if type(self.candidate) is not str:
            raise ValueError("expected candidate JSON text")
        parsed = parse(self.candidate)
        if parsed.identity != self.request_id:
            raise ValueError("approval request_id must match candidate")
        refs = json.loads(parsed.envelope)["request"]["evidence_refs"]
        if len(set(refs)) != len(refs) or set(refs) != set(frozen):
            raise ValueError("approval evidence_revisions must match candidate evidence_refs")
        object.__setattr__(self, "evidence_revisions", frozen)
        object.__setattr__(self, "candidate", parsed.envelope)

    @classmethod
    def for_proposal(cls, proposal):
        """Create an operator approval bound to one validated proposal."""
        if not isinstance(proposal, Proposal) or not isinstance(proposal.candidate, str):
            raise ValueError("expected a Proposal")
        candidate = parse(proposal.candidate)
        return cls(
            project=proposal.project,
            request_id=candidate.identity,
            hypothesis_id=proposal.hypothesis_id,
            model_version=proposal.model_version,
            fixture_revision=proposal.fixture_revision,
            evidence_revisions=proposal.evidence_revisions,
            candidate=candidate.envelope,
        )

    def matches(self, proposal, request_id):
        if not isinstance(proposal, Proposal) or not isinstance(proposal.candidate, str):
            return False
        try:
            envelope = parse(proposal.candidate).envelope
        except ValueError:
            return False
        return (
            self.project == proposal.project
            and self.request_id == request_id
            and self.hypothesis_id == proposal.hypothesis_id
            and self.model_version == proposal.model_version
            and self.fixture_revision == proposal.fixture_revision
            and dict(self.evidence_revisions) == dict(proposal.evidence_revisions)
            and self.candidate == envelope
        )


@dataclass(frozen=True)
class Reservation:
    """Active or settled reservation carrying explicit identity and disposition."""
    minute: int
    attempt_id: str
    provider: str
    identity: ExperimentIdentity
    commission_disposition: str
    disposition: str
    outcome: str
    tokens: int
    seconds: int

    def to_dict(self):
        return {
            "minute": self.minute,
            "attempt_id": self.attempt_id,
            "provider": self.provider,
            **self.identity.to_dict(),
            "commission_disposition": self.commission_disposition,
            "disposition": self.disposition,
            "outcome": self.outcome,
            "tokens": self.tokens,
            "seconds": self.seconds,
        }


@dataclass(frozen=True)
class PlanDecision:
    """Result of one guarded local planning offer. No jobs are launched."""
    status: str
    disposition: str
    reason: str
    reserved: bool
    provider: str
    identity: Optional[ExperimentIdentity] = None
    attempt_id: Optional[str] = None
    commission_disposition: Optional[str] = None
    prior_outcome: Optional[str] = None

    def to_dict(self):
        return {
            "status": self.status,
            "disposition": self.disposition,
            "reason": self.reason,
            "reserved": self.reserved,
            "provider": self.provider,
            "identity": self.identity.to_dict() if self.identity else None,
            "attempt_id": self.attempt_id,
            "commission_disposition": self.commission_disposition,
            "prior_outcome": self.prior_outcome,
        }


def extract_identity(proposal):
    """Build an ExperimentIdentity if the proposal's candidate and metadata validate."""
    if type(proposal) is not Proposal or type(proposal.candidate) is not str:
        return None
    try:
        candidate = parse(proposal.candidate)
        refs = json.loads(candidate.envelope)["request"]["evidence_refs"]
        revisions = proposal.evidence_revisions
        if (not isinstance(revisions, Mapping) or len(set(refs)) != len(refs)
                or set(refs) != set(revisions)):
            return None
        return ExperimentIdentity(
            project=proposal.project,
            request_id=candidate.identity,
            hypothesis_id=proposal.hypothesis_id,
            model_version=proposal.model_version,
            fixture_revision=proposal.fixture_revision,
            evidence_revisions=revisions,
        )
    except (TypeError, ValueError):
        return None


def is_missing_evidence_revisions(proposal):
    if type(proposal) is not Proposal or type(proposal.candidate) is not str:
        return False
    try:
        candidate = parse(proposal.candidate)
        for field_name in ("hypothesis_id", "model_version", "fixture_revision"):
            val = getattr(proposal, field_name)
            if type(val) is not str:
                return False
            label(val, field_name)
    except (TypeError, ValueError):
        return False
    refs = json.loads(candidate.envelope)["request"]["evidence_refs"]
    if len(set(refs)) != len(refs):
        return False
    revisions = proposal.evidence_revisions
    if not isinstance(revisions, Mapping) or set(refs) != set(revisions):
        return True
    for rev in revisions.values():
        if type(rev) is not str:
            return True
        try:
            label(rev, "revision")
        except (TypeError, ValueError):
            return True
    return False


def _history_has_missing_evidence_revisions(project, history):
    if not isinstance(history, (list, tuple)):
        return False
    for trial in history:
        if (type(trial) is Trial and type(trial.proposal) is Proposal
                and trial.proposal.project == project
                and is_missing_evidence_revisions(trial.proposal)):
            return True
    return False


def _history_contains_request_id(project, history, request_id):
    if not isinstance(history, (list, tuple)):
        return False
    for trial in history:
        if (isinstance(trial, Trial) and isinstance(trial.proposal, Proposal)
                and trial.proposal.project == project):
            ident = extract_identity(trial.proposal)
            if ident is not None and ident.request_id == request_id:
                return True
    return False


def evaluate_proposal(project, proposal, history, *, replication=False, approval=None):
    """Run the existing repeat guard and separate all planning dispositions."""
    if type(proposal) is not Proposal or proposal.project != project:
        return False, "review", "review", "project mismatch", None
    if type(replication) is not bool:
        return False, "review", "review", "unknown replication intent", extract_identity(proposal)
    if approval is not None and type(approval) is not ReplicationApproval:
        return False, "review", "review", "invalid replication approval", extract_identity(proposal)
    if not replication and approval is not None:
        return (False, "review", "review",
                "replication approval requires replication=True", extract_identity(proposal))

    identity = extract_identity(proposal)
    base = assess(project, proposal, history, replication=False)

    if base.status == "review":
        allow_conflict_replication = (
            replication and base.reason == "conflicting measurements for these inputs"
        )
        if not allow_conflict_replication:
            if base.reason in (
                "history unavailable",
                "missing measurement, check for outage or unfinished work",
            ):
                disposition = "missing_evidence"
            elif base.reason == "invalid candidate or incomplete trial metadata" and (
                is_missing_evidence_revisions(proposal)
                or _history_has_missing_evidence_revisions(project, history)
            ):
                disposition = "missing_evidence"
            else:
                disposition = "review"
            return False, "review", disposition, base.reason, identity

    # The guard can accept text subclasses that cannot form a reservation identity.
    if identity is None:
        return False, "review", "review", "invalid experiment identity", None

    if replication:
        rep = assess(project, proposal, history, replication=True)
        if approval is None:
            return False, "review", "replication_review", rep.reason, identity
        if not approval.matches(proposal, identity.request_id):
            return (False, "review", "review",
                    "replication approval does not match proposal", identity)
        if _history_contains_request_id(project, history, identity.request_id):
            return (False, "review", "review",
                    "independent replication requires a fresh request ID", identity)
        if (base.status == "equivalent"
                or base.reason == "conflicting measurements for these inputs"):
            return (True, "admit", "independent_replication",
                    "operator-authorized independent replication", identity)
        return (False, "review", "review",
                "independent replication requires prior measured inputs", identity)

    if base.status == "equivalent":
        return False, "equivalent", "equivalent", base.reason, identity
    if base.status == "new":
        return True, "admit", "new", base.reason, identity
    if base.status == "repeat":
        return True, "admit", "changed_condition", base.reason, identity
    return False, "review", "review", base.reason, identity


def _candidate_with(base_text, key, **fields):
    item = json.loads(base_text)
    item["request"]["id"] = key
    item["request"].update(fields)
    return json.dumps(item)


def replay_guarded():
    """Run offline synthetic verification scenarios covering guard + planner composition."""
    from .__main__ import CANDIDATE, ROUTE, fixture, observe
    from .scheduler import Allocation

    project, provider = ROUTE
    base_a = Proposal(
        project, CANDIDATE, "duplicate-after-retry", "model-1",
        "store-1", {"report-a": "r1", "report-b": "r1"},
    )
    base_b = replace(
        base_a,
        candidate=_candidate_with(
            CANDIDATE, "retry-b",
            question="Can one retry leave two copies of the decision?",
        ),
    )
    rep_proposal = replace(base_a, candidate=_candidate_with(CANDIDATE, "rep-1"))
    rep_approval = ReplicationApproval.for_proposal(rep_proposal)

    # 1. Opposite orders: duplicate never debits twice and never starves replication.
    opposite_orders = {}
    for name, pair in (("a_then_b", (base_a, base_b)), ("b_then_a", (base_b, base_a))):
        with TemporaryDirectory() as home:
            # Spare allowance covers baseline (3 actual, peak 5) plus one replication
            # (3 actual, peak 8), leaving no headroom if a duplicate consumed a slot.
            allocs = {ROUTE: Allocation("spare-only", "plan", 2, 8, 240)}
            trial = fixture(home, allocations=allocs, cap=4, grant=8)
            observe(trial, 296)
            observe(trial, 297)
            first = trial.plan(297, project, provider, pair[0])
            second_same_minute = trial.plan(297, project, provider, pair[1])
            observe(trial, 298)
            resume_first = trial.plan(298, project, provider, pair[0])
            observe(trial, 299)
            second_after_measure = trial.plan(299, project, provider, pair[1])
            unauth_rep = trial.plan(299, project, provider, rep_proposal, replication=True)
            auth_rep = trial.plan(
                299, project, provider, rep_proposal,
                replication=True, approval=rep_approval,
            )
            observe(trial, 300, short=12, weekly=29, reset=600)
            observe(trial, 596, short=12, weekly=29, reset=600)
            observe(trial, 597, short=12, weekly=29, reset=600)
            resume_rep = trial.plan(
                597, project, provider, rep_proposal,
                replication=True, approval=rep_approval,
            )
            observe(trial, 598, short=12, weekly=29, reset=600)
            opposite_orders[name] = {
                "first": first.to_dict(),
                "second_same_minute": second_same_minute.to_dict(),
                "resume_first": resume_first.to_dict(),
                "second_after_measure": second_after_measure.to_dict(),
                "unauth_replication": unauth_rep.to_dict(),
                "auth_replication": auth_rep.to_dict(),
                "resume_replication": resume_rep.to_dict(),
                "committed_tokens": trial.ledger.summary()["grants"]["plan"]["committed"],
                "reservations": [row.to_dict() for row in trial.reservations],
            }

    # 2. Two projects sharing a pool/grant: blue's duplicate does not starve red.
    with TemporaryDirectory() as home:
        red_route = ("red", "gemini")
        allocs = {
            ROUTE: Allocation("spare-only", "plan", 1, 8, 240),
            red_route: Allocation("spare-only", "plan", 1, 8, 240),
        }
        trial = fixture(home, allocations=allocs, cap=4, grant=8)
        observe(trial, 296)
        observe(trial, 297)
        trial.plan(297, project, provider, base_a)
        observe(trial, 298)
        trial.plan(298, project, provider, base_a)
        observe(trial, 299)
        blue_dup = trial.plan(299, project, provider, base_b)
        red_proposal = Proposal(
            "red", _candidate_with(CANDIDATE, "red-1"),
            "duplicate-after-retry", "model-1", "store-1",
            {"report-a": "r1", "report-b": "r1"},
        )
        red_first = trial.plan(299, "red", "gemini", red_proposal)
        observe(trial, 300, short=12, weekly=27, reset=600)
        observe(trial, 596, short=12, weekly=27, reset=600)
        observe(trial, 597, short=12, weekly=27, reset=600)
        red_resume = trial.plan(597, "red", "gemini", red_proposal)
        observe(trial, 598, short=12, weekly=27, reset=600)
        two_projects = {
            "blue_duplicate": blue_dup.to_dict(),
            "red_first": red_first.to_dict(),
            "red_resume": red_resume.to_dict(),
            "committed_tokens": trial.ledger.summary()["grants"]["plan"]["committed"],
            "reservations": [row.to_dict() for row in trial.reservations],
        }

    # 3. Interrupted resume with priority demand + changed condition after reset.
    with TemporaryDirectory() as home:
        trial = fixture(home, allocations={ROUTE: Allocation("spare-only", "plan", 1, 12, 240)})
        observe(trial, 296)
        observe(trial, 297)
        start = trial.plan(297, project, provider, base_a)
        arrival = 297 * 60 + 15
        predicted_wait = trial.demand(arrival)
        priority_build = Work(project, "priority", provider, "build")
        first_poll, = trial.gate.poll(297, trial.host, (priority_build,)).decisions
        observe(trial, 298, priority=True, held=1)
        second_poll, = trial.gate.poll(298, trial.host, (priority_build,)).decisions
        wait_seconds = 0 if first_poll.admitted else (298 * 60 - arrival)
        during_priority = trial.plan(298, project, provider, base_a)
        trial.gate.cancel(priority_build)
        observe(trial, 299, short=11, weekly=29)
        dup_while_checkpoint = trial.plan(299, project, provider, base_b)
        observe(trial, 300, short=12, weekly=29, reset=600)
        observe(trial, 596, short=12, weekly=29, reset=600)
        observe(trial, 597, short=12, weekly=29, reset=600)
        resumed = trial.plan(597, project, provider, base_a)
        observe(trial, 598, short=12, weekly=29, reset=600)
        dup_after_reset = trial.plan(598, project, provider, base_b)
        changed = replace(
            base_a,
            candidate=_candidate_with(CANDIDATE, "retry-changed"),
            model_version="model-2",
        )
        changed_after_reset = trial.plan(598, project, provider, changed)
        observe(trial, 599, short=12, weekly=29, reset=600)
        resume_changed = trial.plan(599, project, provider, changed)
        observe(trial, 600, short=12, weekly=29, reset=900)
        totals = trial.ledger.summary()
        interrupted_and_changed = {
            "start": start.to_dict(),
            "predicted_wait": predicted_wait,
            "priority_wait_seconds": wait_seconds,
            "priority_admitted": second_poll.admitted,
            "during_priority": during_priority.to_dict(),
            "dup_while_checkpoint": dup_while_checkpoint.to_dict(),
            "resumed": resumed.to_dict(),
            "dup_after_reset": dup_after_reset.to_dict(),
            "changed_after_reset": changed_after_reset.to_dict(),
            "resume_changed": resume_changed.to_dict(),
            "committed_tokens": totals["grants"]["plan"]["committed"],
            "paid_cents": totals["cash"]["committed"] + totals["credit"]["committed"],
            "reservations": [row.to_dict() for row in trial.reservations],
        }

    return {
        "opposite_orders": opposite_orders,
        "two_projects": two_projects,
        "interrupted_and_changed": interrupted_and_changed,
    }


if __name__ == "__main__":
    from scheduling.exploration.guarded import replay_guarded as _replay_guarded
    print(json.dumps(_replay_guarded(), indent=2))
