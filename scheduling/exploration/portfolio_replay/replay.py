"""Compare two schedules for a frozen synthetic portfolio, inside the dispatcher."""
from dataclasses import dataclass
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional

from examples.proposal_roundtrip.roundtrip import Scope
from experiments.proposal_intake.intake import Policy, Source
from providers.budget.policy import label
from scheduling.exploration.__main__ import ROUTE, observe
from scheduling.exploration.candidate import parse
from scheduling.exploration.compatibility.preflight import check
from scheduling.exploration.scheduler import Allocation, Scheduler
from scheduling.pressure.gate import Policy as Pressure, Work
from scheduling.quota.planner import Offer, Pool, Task, natural
from scheduling.runway.replay import stamp


SET = Scope("set_add", "retry_same_key_once", "set-v1", "in_memory")
END = 6


@dataclass(frozen=True)
class Question:
    recipient: str
    scope: Scope
    separate: str
    shared: str
    sources: tuple[Source, ...]


@dataclass(frozen=True)
class Grant:
    """Independent approval of the exact question, both plans and source pins."""
    question: Question
    policy: Policy
    readable: tuple[Source, ...]
    expires: int
    share: bool = False
    withdrawn: Optional[int] = None


def _measurement(candidate):
    item = json.loads(candidate.envelope)
    del item["request"]["id"]
    # Both wordings are independently pinned by the grant. The registered
    # hypothesis, rules, test, evidence and resource limits must still match.
    del item["request"]["question"]
    return item


def _pins(request, sources):
    refs = request["evidence_refs"] + request["decision_refs"]
    if (not isinstance(sources, tuple) or len(set(refs)) != len(refs)
            or len(sources) != len(refs)
            or not all(isinstance(s, Source) and all(
                isinstance(t, str) and t.strip() for t in (s.ref, s.project, s.revision)
            ) for s in sources)
            or {s.ref for s in sources} != set(refs)):
        raise ValueError("expected one pinned source per reference")
    return frozenset(sources)


def _index(portfolio, grants):
    """Reject ambiguous work IDs before either simulation can spend."""
    questions, measurements, identities = {}, {}, {}
    for q in portfolio:
        label(q.recipient, "recipient")
        separate, shared = parse(q.separate), parse(q.shared)
        measurement = _measurement(separate)
        request = measurement["request"]
        pins = _pins(request, q.sources)
        binding = shared, q.scope, pins
        identity = request["test_id"], q.scope, pins
        if (separate.identity in questions or measurement != _measurement(shared)
                or identities.setdefault(identity, shared.identity) != shared.identity
                or measurements.setdefault(shared.identity, binding) != binding):
            raise ValueError("ambiguous question or measurement")
        questions[separate.identity] = q
    if questions.keys() & measurements.keys():
        raise ValueError("separate and shared IDs must be distinct")

    approvals = {}
    for grant in grants:
        key = parse(grant.question.separate).identity
        # Ambiguous records grant nothing, even if one copy would suffice.
        approvals[key] = grant if key not in approvals else None
    return questions, approvals


def _authorized(q, grant, now):
    return (isinstance(grant, Grant) and grant.question == q
            and q.scope == SET and type(grant.share) is bool
            and natural(grant.expires) and now < grant.expires
            and (grant.withdrawn is None or
                 (natural(grant.withdrawn) and now < grant.withdrawn))
            and isinstance(grant.policy, Policy)
            and isinstance(grant.policy.granted_projects, frozenset)
            and grant.readable == q.sources
            and all(s.project in grant.policy.granted_projects for s in q.sources))


def _scheduler(home):
    budget = json.dumps({
        "version": 1,
        "grants": {"plan": {"kind": "allowance", "unit": "tokens", "amount": 11,
                            "expires": stamp(END + 1), "routes": ["codex"]}},
        "routes": {"codex": {"access": "subscription", "funding": {"plan": 3}}},
    })
    trial = Scheduler(Path(home) / "trial.sqlite", budget,
                      {"shared": Pool("tokens", 1, review_reserve=2, priority_reserve=1)},
                      {"codex": "shared"}, {"blue": 1}, Pressure(cap=3),
                      {ROUTE: Allocation("reserved", "plan", 1, 11, (END + 1) * 60)})
    return trial, budget


def _priority(trial):
    """Probe the general slot and included allowance, then drop both holds."""
    work = Work(ROUTE[0], "priority", ROUTE[1], "build")
    decision, = trial.gate.poll(trial.now, trial.host, (work,)).decisions
    if not decision.admitted:
        return False
    try:
        task = Task(work.key, work.repo, 0, (Offer(work.provider, "tokens", 1),))
        quota, = trial.planner.poll(trial.now, (task,), trial.rows)
        if not quota.proposal:
            return False
        trial.planner.settle(work.key, cancelled=True)
        return True
    finally:
        trial.gate.cancel(work)


def _preflight(trial, budget, candidate, question, grant):
    if not _authorized(question, grant, trial.now):
        return "withheld"
    plan = check(trial, ROUTE, candidate.envelope, policy=grant.policy, budget_json=budget)
    if plan["status"] == "compatible" and trial.now + plan["steps"] >= grant.expires:
        return "withheld"
    return plan["status"]


def _run(home, questions, approvals, shared, arrival, allowance):
    trial, budget = _scheduler(home)
    status = dict.fromkeys(questions, "withheld")
    groups = {}
    for key, q in questions.items():
        grant = approvals.get(key)
        if not _authorized(q, grant, 0):
            continue
        candidate = parse(q.shared if shared and grant.share else q.separate)
        groups.setdefault(candidate, []).append(key)
        status[key] = "pending"

    wait = active = None
    for now in range(END + 1):
        release = arrival is not None and now == arrival // 60 + 1
        observe(trial, now, short=allowance, weekly=allowance, priority=release,
                rows=() if allowance is None else None)
        if active is not None:
            outcome = trial.history[-1]["outcome"]
            for key in groups[active]:
                if not _authorized(questions[key], approvals[key], now):
                    status[key] = "withheld"
                else:
                    status[key] = outcome
            if outcome != "checkpoint":
                del groups[active]
            active = None
        if release and wait is None and _priority(trial):
            wait = now * 60 - arrival
        if now == END:
            break

        for candidate, members in groups.items():
            eligible = []
            for key in members:
                status[key] = _preflight(trial, budget, candidate, questions[key], approvals[key])
                if status[key] == "compatible":
                    eligible.append(key)
            if not eligible:
                continue
            decision = trial.claim(now, *ROUTE, candidate.envelope)
            for key in eligible:
                status[key] = decision
            if decision == "started":
                groups[candidate] = eligible
                active = candidate
                break

        if arrival is not None and now == arrival // 60:
            trial.demand(arrival)
            if _priority(trial):
                wait = 0

    attempts = [{field: a[field] for field in ("minute", "tokens", "seconds")}
                for a in trial.history]
    return dict(attempts=attempts, tokens=sum(a["tokens"] for a in attempts),
                seconds=sum(a["seconds"] for a in attempts), priority_wait_seconds=wait,
                questions=status, unresolved=[k for k, v in status.items()
                                              if v not in ("supported", "refuted")])


def compare(portfolio, grants, *, arrival=None, allowance=14):
    """Return dispatcher-only reports for two independent six-minute simulations."""
    if arrival is not None and not (natural(arrival) and arrival % 60 and arrival < END * 60):
        raise ValueError("expected a mid-minute priority arrival in seconds")
    if allowance is not None and not natural(allowance):
        raise ValueError("expected an included balance or None")
    questions, approvals = _index(portfolio, grants)
    with TemporaryDirectory() as separate, TemporaryDirectory() as shared:
        return dict(separate=_run(separate, questions, approvals, False, arrival, allowance),
                    shared=_run(shared, questions, approvals, True, arrival, allowance))
