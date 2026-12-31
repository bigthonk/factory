"""One offline dispatcher. A worker owns at most the current simulated minute."""
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field, replace
from itertools import count
import json
from threading import Lock
from typing import Mapping

from experiments.repeat_guard.guard import Proposal as GuardProposal, Trial
from providers.budget.ledger import Ledger, Proposal
from providers.budget.policy import ALLOWANCE, label, parse_policy
from scheduling.pressure.gate import Gate, Work
from scheduling.quota.planner import Offer, Task, natural
from scheduling.runway.planner import Runway
from scheduling.runway.replay import stamp

from .candidate import MIN_TOKENS, Candidate, parse
from .guarded import (
    ExperimentIdentity,
    PlanDecision,
    ReplicationApproval,
    Reservation,
    evaluate_proposal,
    extract_identity,
    is_missing_evidence_revisions,
)


@dataclass(frozen=True)
class Allocation:
    mode: str = "off"
    grant: str = ""
    workers: int = 0
    tokens: int = 0
    seconds: int = 0

    def __post_init__(self):
        if self.mode not in ("off", "spare-only", "reserved"):
            raise ValueError("unknown mode")
        if not all(map(natural, (self.workers, self.tokens, self.seconds))):
            raise ValueError("expected whole nonnegative limits")
        if self.mode != "off":
            label(self.grant, "grant")


@dataclass
class Investigation:
    route: tuple
    candidate: Candidate
    attempts: int = 0
    tokens: int = 0
    saves: set = field(default_factory=set)
    outcome: str = "pending"

    def step(self):
        # First write loses its acknowledgement. Retry the same key on resume.
        before = len(self.saves)
        self.saves.add("decision")
        self.attempts += 1
        self.tokens += 1 + len(self.saves) - before  # one lookup, one per insertion
        if self.attempts == 2:
            self.outcome = "refuted" if len(self.saves) == 1 else "supported"
        else:
            self.outcome = "checkpoint"


@dataclass(frozen=True)
class Attempt:
    task: Task
    work: Work
    job: Investigation
    grant: str


@dataclass(frozen=True)
class _GuardedState:
    project: str
    route: tuple
    proposal: GuardProposal
    identity: ExperimentIdentity
    candidate: Candidate
    commission_disposition: str
    replication: bool
    approval: object


class Scheduler:
    def __init__(self, path, budget_json, pools, providers, project_slots, pressure,
                 allocations=None, *, history=None):
        """Trusted controls. Use a fresh file and one scheduler for the entire run."""
        policy = parse_policy(budget_json)
        self.allocations = dict(allocations or {})
        for (project, provider), limit in self.allocations.items():
            label(project, "project")
            label(provider, "provider")
            if limit.mode == "off":
                continue
            grant = policy.grants.get(limit.grant)
            if (provider not in providers or grant is None or grant.kind != ALLOWANCE
                    or grant.unit != "tokens" or pools[providers[provider]].unit != "tokens"):
                raise ValueError("an included token pool and grant are required")
        self._history_explicit = history is not None
        self._trials = {}
        self._corrupt_history = set()
        self._request_owners = {}
        if history is not None:
            if not isinstance(history, Mapping):
                raise ValueError("expected project history mapping")
            for project, entries in history.items():
                label(project, "project")
                if entries is None:
                    self._trials[project] = None
                elif isinstance(entries, (list, tuple)):
                    scoped = []
                    for entry in entries:
                        kind, req_id, normalized = self._classify_trial_entry(project, entry)
                        if kind == "foreign":
                            continue
                        if kind == "malformed":
                            self._corrupt_history.add(project)
                            continue
                        owner = self._request_owners.get(req_id)
                        if owner is not None and owner[0] != project:
                            raise ValueError("request ID used by multiple projects")
                        self._request_owners[req_id] = (project, "external")
                        scoped.append(normalized)
                    self._trials[project] = scoped
                else:
                    raise ValueError("expected list, tuple or None for project history")
        self.planner = Runway(pools, providers, project_slots)
        self.gate = Gate(pressure)
        self.ledger = Ledger(path)
        self.ledger.configure(budget_json)
        self.lock = Lock()
        self.now = -1
        self.serial = count(1)
        self.jobs = {}
        self.active = {}
        self.tokens = Counter()
        self.seconds = Counter()
        self.history = []
        self._guarded = {}
        self.active_reservations = {}
        self.reservations = []

    def begin(self, now, host, snapshots, *, priority=None, reservations=None):
        """End prior slices first. The caller supplies complete outside observations."""
        with self.lock:
            if not natural(now) or now <= self.now:
                raise ValueError("expected a later simulation minute")
            for attempt in self.active.values():
                self._finish(attempt)
            self.active.clear()
            self.now = now
            self.blocked = "unknown capacity"
            self.ledger.advance(stamp(now))
            self.rows = deepcopy(tuple(snapshots or ()))
            # A provider cannot attest to another pool's included balance.
            if any(row.get("funding") == "allowance"
                   and row.get("pool") in self.planner.pools
                   and self.planner.permitted.get(row.get("provider")) != row.get("pool")
                   for row in self.rows):
                self.rows = ()
            self.planner.poll(now, (), self.rows)
            self.host = host
            if host is None:
                return
            self.gate.poll(now, host, ())
            if host.observed != now or type(priority) is not bool:
                return
            self.outside = dict(reservations or {})
            self.blocked = "priority demand" if priority else None

    def demand(self, second):
        """Latch a mid-minute arrival and report time to release all local slots."""
        with self.lock:
            if not natural(second) or second // 60 != self.now:
                raise ValueError("arrival outside current minute")
            self.blocked = self.blocked or "priority demand"
            return (self.now + 1) * 60 - second if self.active else 0

    @staticmethod
    def _candidate_request_id(candidate_text):
        if not isinstance(candidate_text, str):
            return None
        try:
            return parse(candidate_text).identity
        except ValueError:
            return None

    @staticmethod
    def _classify_trial_entry(project, entry):
        """Validate and normalize an imported or recorded trial entry without retaining subclasses."""
        if type(entry) is not Trial or type(entry.proposal) is not GuardProposal:
            return "malformed", None, None
        past = entry.proposal
        if type(past.project) is not str:
            return "malformed", None, None
        try:
            label(past.project, "project")
        except (TypeError, ValueError):
            return "malformed", None, None
        if past.project != project:
            return "foreign", None, None
        if entry.outcome is not None and (
            type(entry.outcome) is not str
            or entry.outcome not in ("pending", "checkpoint", "outage",
                                     "supported", "refuted")
        ):
            return "malformed", None, None
        if type(past.candidate) is not str:
            return "malformed", None, None
        try:
            parsed = parse(past.candidate)
            for field_name in ("hypothesis_id", "model_version", "fixture_revision"):
                value = getattr(past, field_name)
                if type(value) is not str:
                    return "malformed", None, None
                label(value, field_name)
        except (TypeError, ValueError):
            return "malformed", None, None
        refs_list = json.loads(parsed.envelope)["request"]["evidence_refs"]
        if len(set(refs_list)) != len(refs_list):
            return "malformed", None, None
        refs = set(refs_list)
        revisions = past.evidence_revisions
        if not isinstance(revisions, Mapping):
            return "malformed", None, None
        clean_revisions = {}
        for ref, rev in revisions.items():
            if type(ref) is not str or ref not in refs or type(rev) is not str:
                return "malformed", None, None
            try:
                label(rev, "revision")
            except (TypeError, ValueError):
                return "malformed", None, None
            clean_revisions[ref] = rev
        normalized = Trial(
            GuardProposal(
                project=past.project,
                candidate=past.candidate,
                hypothesis_id=past.hypothesis_id,
                model_version=past.model_version,
                fixture_revision=past.fixture_revision,
                evidence_revisions=clean_revisions,
            ),
            entry.outcome,
        )
        return "valid", parsed.identity, normalized

    def project_history(self, project):
        """Return a read-only snapshot of one project's local trial history, or None if unavailable/corrupt."""
        label(project, "project")
        with self.lock:
            if project in self._corrupt_history:
                return None
            entries = self._project_trials(project)
            return None if entries is None else tuple(entries)

    def record_trial(self, project, trial):
        """Record an external project-local trial outcome (e.g. outage or missing result)."""
        label(project, "project")
        if type(trial) is not Trial or type(trial.proposal) is not GuardProposal:
            raise ValueError("expected a Trial with a Proposal")
        if trial.proposal.project != project:
            raise ValueError("project mismatch")
        kind, request_id, normalized = self._classify_trial_entry(project, trial)
        if kind != "valid":
            raise ValueError("malformed trial entry")
        parsed = parse(normalized.proposal.candidate)
        with self.lock:
            if project in self._corrupt_history:
                raise ValueError("cannot append to invalid project history")
            entries = self._project_trials(project)
            if entries is None:
                raise ValueError("cannot append to unavailable project history")
            owner = self._request_owners.get(request_id)
            if owner is not None and owner[0] != project:
                raise ValueError("request ID already used")
            if request_id in self.active:
                raise ValueError("cannot record external trial for an active reservation")
            job = self.jobs.get(request_id)
            if job is not None and job.candidate != parsed:
                raise ValueError("conflicting candidate for existing request ID")
            # Raw completions may not have been backfilled into project history yet.
            opposite = {"supported": "refuted", "refuted": "supported"}.get(normalized.outcome)
            if opposite is not None and owner is not None:
                if (job is not None and job.outcome == opposite) or any(
                    past.outcome == opposite
                    and self._candidate_request_id(past.proposal.candidate) == request_id
                    for past in entries
                ):
                    raise ValueError("conflicting outcome for existing request ID")
            if owner is None:
                self._request_owners[request_id] = (project, "external")
            entries.append(normalized)

    def _raw_external_conflict(self, project, request_id, candidate):
        entries = self._trials.get(project)
        if not entries:
            return False
        for trial in entries:
            if (type(trial) is Trial and type(trial.proposal) is GuardProposal
                    and trial.proposal.project == project
                    and self._candidate_request_id(trial.proposal.candidate) == request_id):
                if (parse(trial.proposal.candidate) != candidate
                        or trial.outcome in ("supported", "refuted", "outage", None)):
                    return True
        return False

    def _project_trials(self, project):
        if project in self._trials:
            return self._trials[project]
        if self._history_explicit:
            return None
        self._trials[project] = []
        return self._trials[project]

    def _external_checkpoint_conflict(self, existing):
        project = existing.project
        request_id = existing.identity.request_id
        if project in self._corrupt_history:
            return "review", "invalid trial history"
        entries = self._project_trials(project)
        if entries is None:
            return "missing_evidence", "history unavailable"
        for trial in entries:
            if type(trial) is not Trial or type(trial.proposal) is not GuardProposal:
                return "review", "invalid trial history"
            if trial.proposal.project != project:
                continue
            trial_req_id = self._candidate_request_id(trial.proposal.candidate)
            if trial_req_id is None:
                return "review", "invalid candidate or incomplete trial metadata"
            if trial_req_id != request_id:
                continue
            if trial.outcome not in (None, "pending", "checkpoint", "outage",
                                     "supported", "refuted"):
                return "review", "unknown disposition"
            ident = extract_identity(trial.proposal)
            if ident is None:
                if is_missing_evidence_revisions(trial.proposal):
                    return "missing_evidence", "invalid candidate or incomplete trial metadata"
                return "review", "invalid candidate or incomplete trial metadata"
            if (ident != existing.identity
                    or parse(trial.proposal.candidate) != existing.candidate):
                return "review", "inconsistent request history"
            if trial.outcome in ("supported", "refuted"):
                return "review", "inconsistent request history"
            if trial.outcome in ("outage", None):
                return "missing_evidence", "missing measurement, check for outage or unfinished work"
        return None

    def plan(self, now, project, provider, proposal, *, replication=False, approval=None):
        """Apply the repeat guard before reserving spare or earmarked capacity."""
        try:
            label(project, "project")
            label(provider, "provider")
        except (TypeError, ValueError):
            return PlanDecision("review", "review", "invalid project or provider", False,
                                str(provider))

        if type(proposal) is not GuardProposal or proposal.project != project:
            return PlanDecision("review", "review", "project mismatch", False, provider)
        if type(replication) is not bool:
            return PlanDecision("review", "review", "unknown replication intent", False,
                                provider, extract_identity(proposal))
        if approval is not None and type(approval) is not ReplicationApproval:
            return PlanDecision("review", "review", "invalid replication approval", False,
                                provider, extract_identity(proposal))
        if not replication and approval is not None:
            return PlanDecision("review", "review",
                                "replication approval requires replication=True", False,
                                provider, extract_identity(proposal))

        route = project, provider
        with self.lock:
            identity = extract_identity(proposal)
            if self.now < 0 or not natural(now) or now != self.now:
                return PlanDecision("stale claim", "stale", "stale claim", False,
                                    provider, identity)
            limit = self.allocations.get(route, Allocation())
            if limit.mode == "off":
                return PlanDecision("off", "off", "exploration disabled", False,
                                    provider, identity)

            # Check if this offer targets an existing guarded reservation in this scheduler.
            existing = self._guarded.get(identity.request_id) if identity is not None else None
            if existing is not None:
                if existing.project != project:
                    return PlanDecision("request changed", "request_changed",
                                        "request ID already used", False, provider, identity)
                candidate = parse(proposal.candidate)
                if (existing.route != route
                        or existing.identity != identity or existing.candidate != candidate
                        or existing.replication != replication
                        or existing.approval != approval):
                    return PlanDecision("request changed", "request_changed",
                                        "changed identity, evidence revisions or request on existing ID",
                                        False, provider, identity,
                                        commission_disposition=existing.commission_disposition)
                job = self.jobs[identity.request_id]
                if identity.request_id in self.active:
                    return PlanDecision("running", "running", "request already active", False,
                                        provider, identity,
                                        attempt_id=self.active_reservations[identity.request_id].attempt_id,
                                        commission_disposition=existing.commission_disposition,
                                        prior_outcome="pending")
                if job.outcome in ("refuted", "supported"):
                    return PlanDecision("completed", "completed",
                                        f"request already measured as {job.outcome}", False,
                                        provider, identity,
                                        commission_disposition=existing.commission_disposition,
                                        prior_outcome=job.outcome)
                conflict = self._external_checkpoint_conflict(existing)
                if conflict is not None:
                    disp, reason = conflict
                    return PlanDecision("review", disp, reason, False, provider, identity,
                                        commission_disposition=existing.commission_disposition,
                                        prior_outcome=job.outcome)
                disposition = "resume"
                commission_disposition = existing.commission_disposition
                prior_outcome = job.outcome
                reason = "resuming checkpointed reservation"
            else:
                if identity is not None:
                    owner = self._request_owners.get(identity.request_id)
                    if owner is not None and owner[0] != project:
                        return PlanDecision("request changed", "request_changed",
                                            "request ID already used", False, provider, identity)
                    if identity.request_id in self.jobs:
                        return PlanDecision("request changed", "request_changed",
                                            "request ID already used without guard metadata",
                                            False, provider, identity)
                if project in self._corrupt_history:
                    return PlanDecision("review", "review", "invalid trial history",
                                        False, provider, identity)
                history = self._project_trials(project)
                admit, status, disposition, reason, identity = evaluate_proposal(
                    project, proposal, history, replication=replication, approval=approval,
                )
                if not admit:
                    return PlanDecision(status, disposition, reason, False, provider, identity)
                candidate = parse(proposal.candidate)
                job = Investigation(route, candidate)
                commission_disposition = disposition
                prior_outcome = None

            if self.blocked:
                return PlanDecision(self.blocked, disposition, self.blocked, False, provider,
                                    identity, commission_disposition=commission_disposition,
                                    prior_outcome=prior_outcome)

            status, attempt_id = self._reserve_locked(now, route, candidate, job, limit)
            if status != "started":
                return PlanDecision(status, disposition, status, False, provider, identity,
                                    commission_disposition=commission_disposition,
                                    prior_outcome=prior_outcome)

            key = identity.request_id
            self._request_owners[key] = (project, "guarded")
            if existing is None:
                self._guarded[key] = _GuardedState(
                    project=project,
                    route=route,
                    proposal=proposal,
                    identity=identity,
                    candidate=candidate,
                    commission_disposition=commission_disposition,
                    replication=replication,
                    approval=approval,
                )
            self._project_trials(project).append(Trial(proposal, "pending"))
            self.active_reservations[key] = Reservation(
                minute=now,
                attempt_id=attempt_id,
                provider=provider,
                identity=identity,
                commission_disposition=commission_disposition,
                disposition=disposition,
                outcome="pending",
                tokens=candidate.budget.attempt_tokens,
                seconds=60,
            )
            return PlanDecision("started", disposition, reason, True, provider, identity,
                                attempt_id=attempt_id,
                                commission_disposition=commission_disposition,
                                prior_outcome=prior_outcome)

    def claim(self, now, project, provider, text):
        """Try one minute on an explicitly approved project and route."""
        candidate = parse(text)
        route = project, provider
        with self.lock:
            if self.now < 0 or not natural(now) or now != self.now:
                return "stale claim"
            limit = self.allocations.get(route, Allocation())
            if limit.mode == "off":
                return "off"
            if self.blocked:
                return self.blocked
            key = candidate.identity
            if key in self._guarded:
                return "request changed"
            owner = self._request_owners.get(key)
            if owner is not None and (owner[0] != project or owner[1] != "raw"):
                return "request changed"
            job = self.jobs.get(key, Investigation(route, candidate))
            if job.route != route or job.candidate != candidate:
                return "request changed"
            if key in self.active:
                return "running"
            if job.outcome in ("refuted", "supported"):
                return "completed"
            if key in self.jobs and self._raw_external_conflict(project, key, candidate):
                return "request changed"
            status, _ = self._reserve_locked(now, route, candidate, job, limit)
            if status == "started":
                self._request_owners[key] = (project, "raw")
            return status

    def _reserve_locked(self, now, route, candidate, job, limit):
        budget = candidate.budget
        maximum = budget.attempt_tokens
        if (job.attempts >= candidate.attempts
                or (job.attempts + 1) * 60 > budget.total_seconds
                or job.tokens + maximum > budget.total_tokens):
            return "request limit", None
        running = sum(a.job.route == route for a in self.active.values())
        if (running >= limit.workers or self.seconds[route] + 60 > limit.seconds
                or self.tokens[route] + maximum > limit.tokens):
            return "allocation limit", None
        reason = self._capacity(route, maximum)
        if reason:
            return reason, None

        project, provider = route
        attempt = f"explore-{next(self.serial)}"
        work = Work(project, attempt, provider, "build")
        decision, = self.gate.poll(now, self.host, (work,)).decisions
        if not decision.admitted:
            return decision.reason, None
        task = Task(attempt, project, 1, (Offer(provider, "tokens", maximum),),
                    kind="regression", approved=True, backlog=limit.mode == "spare-only")
        quota, = self.planner.poll(now, (task,), self.rows)
        if not quota.proposal:
            self.gate.cancel(work)
            return quota.reason, None
        proposal = Proposal(attempt, project, provider, "subscription", limit.grant,
                            maximum, 60)
        decision = self.ledger.reserve(proposal)
        if decision:
            decision = self.ledger.start(attempt)
            if not decision:
                self.ledger.cancel(attempt)
        if not decision:
            self.planner.settle(attempt, cancelled=True)
            self.gate.cancel(work)
            return decision.reason, None

        key = candidate.identity
        self.jobs[key] = job
        self.active[key] = Attempt(task, work, job, limit.grant)
        self.tokens[route] += maximum
        self.seconds[route] += 60
        return "started", attempt

    def _capacity(self, route, maximum):
        pool = self.planner.permitted[route[1]]
        outside = self.outside.get(pool)
        if not natural(outside):
            return "unknown reservations"
        # Spare work leaves every outstanding explicit allocation untouched.
        # Reserved work can draw its own share even away from reset.
        grant = self.allocations[route].grant
        protected = earmarked = 0
        for pair, limit in self.allocations.items():
            if (limit.mode == "reserved" and pair != route and limit.workers
                    and self.seconds[pair] + 60 <= limit.seconds):
                remaining = limit.tokens - self.tokens[pair]
                if remaining < MIN_TOKENS:
                    continue
                if self.planner.permitted[pair[1]] == pool:
                    protected += remaining
                if limit.grant == grant:
                    earmarked += remaining
        if earmarked:
            balance = self.ledger.summary()["grants"][grant]
            if balance["amount"] - balance["committed"] < maximum + earmarked:
                return "reserved grant"
        spare = self.allocations[route].mode == "spare-only"
        for forecast in self.planner.forecast(pool).values():
            if forecast is None:
                return "unknown allowance"
            free = forecast.projected_unused if spare else forecast.free
            if free is None:
                return "unknown demand"
            if free < maximum + outside + protected + forecast.reserve:
                return "insufficient headroom"
        return None

    def _finish(self, attempt):
        """Reconcile against the admission minute before advancing either clock."""
        task, job, grant = attempt.task, attempt.job, attempt.grant
        offer, = task.offers
        before = job.tokens
        job.step()
        actual = job.tokens - before
        self.ledger.finish(task.key)
        self.ledger.charge(task.key, task.key, grant, actual)
        if self.ledger.settle(task.key, {grant: actual}) != "settled":
            raise RuntimeError("unreconciled local statement")

        # Planner settles whole offers. Replace the hold with the measured
        # smaller debit under the same lock, clock, observations and route.
        self.planner.settle(task.key, cancelled=True)
        debit = replace(task, offers=(replace(offer, amount=actual),), backlog=False)
        decision, = self.planner.poll(self.now, (debit,), self.rows)
        if not decision.proposal or not self.planner.settle(task.key):
            raise RuntimeError("unreconciled quota")
        self.gate.cancel(attempt.work)
        self.tokens[job.route] -= offer.amount - actual
        key = job.candidate.identity
        entry = dict(minute=self.now, request_id=key,
                     attempt_id=task.key, tokens=actual, seconds=60,
                     outcome=job.outcome)
        active_res = self.active_reservations.pop(key, None)
        if active_res is not None:
            settled = replace(active_res, outcome=job.outcome, tokens=actual, seconds=60)
            self.reservations.append(settled)
            state = self._guarded[key]
            trials = self._project_trials(state.project)
            if trials is not None:
                trials.append(Trial(state.proposal, job.outcome))
            entry.update(
                project=state.project,
                provider=active_res.provider,
                hypothesis_id=state.identity.hypothesis_id,
                model_version=state.identity.model_version,
                fixture_revision=state.identity.fixture_revision,
                evidence_revisions=dict(state.identity.evidence_revisions),
                commission_disposition=active_res.commission_disposition,
                disposition=active_res.disposition,
            )
        self.history.append(entry)
