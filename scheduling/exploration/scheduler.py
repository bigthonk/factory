"""One offline dispatcher. A worker owns at most the current simulated minute."""
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field, replace
from itertools import count
from threading import Lock

from providers.budget.ledger import Ledger, Proposal
from providers.budget.policy import ALLOWANCE, label, parse_policy
from scheduling.pressure.gate import Gate, Work
from scheduling.quota.planner import Offer, Task, natural
from scheduling.runway.planner import Runway
from scheduling.runway.replay import stamp

from .candidate import MIN_TOKENS, Candidate, parse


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


class Scheduler:
    def __init__(self, path, budget_json, pools, providers, project_slots, pressure, allocations):
        """Trusted controls. Use a fresh file and one scheduler for the entire run."""
        policy = parse_policy(budget_json)
        self.allocations = dict(allocations)
        for (project, provider), limit in self.allocations.items():
            label(project, "project")
            label(provider, "provider")
            if limit.mode == "off":
                continue
            grant = policy.grants.get(limit.grant)
            if (provider not in providers or grant is None or grant.kind != ALLOWANCE
                    or grant.unit != "tokens" or pools[providers[provider]].unit != "tokens"):
                raise ValueError("an included token pool and grant are required")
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
            job = self.jobs.get(key, Investigation(route, candidate))
            if job.route != route or job.candidate != candidate:
                return "request changed"
            if key in self.active:
                return "running"
            if job.outcome in ("refuted", "supported"):
                return "completed"
            budget = candidate.budget
            maximum = budget.attempt_tokens
            if (job.attempts >= candidate.attempts
                    or (job.attempts + 1) * 60 > budget.total_seconds
                    or job.tokens + maximum > budget.total_tokens):
                return "request limit"
            running = sum(a.job.route == route for a in self.active.values())
            if (running >= limit.workers or self.seconds[route] + 60 > limit.seconds
                    or self.tokens[route] + maximum > limit.tokens):
                return "allocation limit"
            reason = self._capacity(route, maximum)
            if reason:
                return reason

            attempt = f"explore-{next(self.serial)}"
            work = Work(project, attempt, provider, "build")
            decision, = self.gate.poll(now, self.host, (work,)).decisions
            if not decision.admitted:
                return decision.reason
            task = Task(attempt, project, 1, (Offer(provider, "tokens", maximum),),
                        kind="regression", approved=True, backlog=limit.mode == "spare-only")
            quota, = self.planner.poll(now, (task,), self.rows)
            if not quota.proposal:
                self.gate.cancel(work)
                return quota.reason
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
                return decision.reason

            self.jobs[key] = job
            self.active[key] = Attempt(task, work, job, limit.grant)
            self.tokens[route] += maximum
            self.seconds[route] += 60
            return "started"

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
        self.history.append(dict(minute=self.now, request_id=job.candidate.identity,
                                 attempt_id=task.key, tokens=actual, seconds=60,
                                 outcome=job.outcome))
