"""Two schedulers that read the same recorded input. Neither can start anything by itself."""
import hashlib
import json
import sys
from collections import Counter
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from threading import Lock
from typing import Optional

from dispatcher.plan import plan
from metrics.usage.quota import assess
from scheduling.pressure.gate import Gate, Policy, Snapshot, Work
from scheduling.quota.planner import Offer, Pool, Task
from scheduling.runway.planner import EPOCH, Runway
from scheduling.runway.replay import stamp

# The provider modules import one another by bare name, so their directory must be importable.
sys.path.append(str(Path(__file__).resolve().parents[2] / "providers"))
from clients import client_type  # noqa: E402
from config import parse_config  # noqa: E402
from contract import Budget, Request  # noqa: E402
from selection import run  # noqa: E402

UNIT = "turns"
UNLIMITED = 10 ** 9  # For limits that the global cap already covers.
# Selection needs an attempt budget. These values never bind, and spend stays at zero.
BUDGET = Budget(attempt_seconds=60, total_seconds=600, attempt_tokens=1, total_tokens=10)
# Runway reasons that are quota causes. The operator decides whether each one permits a
# fallback. Every other reason is a delay, so new wording can never cause a switch.
QUOTA_CAUSES = (
    ("unknown (", "quota_unavailable"),
    ("protected reserve", "quota_unavailable"),
    ("insufficient allowance", "quota_exhausted"),
)


class Rules:
    """Trusted operator settings, shared by both schedulers and the simulator."""

    def __init__(self, row):
        self.config = parse_config(row["operator"])
        self.pools, self.route_pool = row["pools"], row["route_pool"]
        self.repos, self.cap = row["repos"], row["global_cap"]
        self.load, self.review_turns = row["load_percent"], row["review_turns"]
        limits = [n for pool in self.pools.values() for n in pool["limits"].values()]
        included = {name for name, route in self.config.routes.items()
                    if route.access == "subscription"}
        if (set(row) != {"operator", "pools", "route_pool", "repos", "global_cap", "load_percent",
                         "review_turns"}
                or set(self.route_pool) != included
                or not set(self.route_pool.values()) <= set(self.pools)
                or any(set(pool["limits"]) != {"5h", "week"} for pool in self.pools.values())
                or set(self.load) != {"build", "light", "review", "recovery"}
                or not all(type(n) is int and n >= 0
                           for n in [*limits, *self.repos.values(), *self.load.values()])
                or type(self.review_turns) is not int or self.review_turns < 1):
            raise ValueError("unusable rules")


@dataclass(frozen=True)
class Decision:
    """What one scheduler wants for one item. `steps` explains how it got there."""
    key: str
    route: Optional[str]
    reason: str
    steps: tuple
    next_waited: Optional[int] = None


def item_of(key):
    """The repository and issue of an attempt key such as orchard/search#2."""
    return key.rpartition("#")[0]


def digest(text):
    """Identify an input by its exact bytes."""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def quota_rows(record):
    """Turn each pool's last report into the two #7 snapshots that #44 expects."""
    return [
        dict(provider=report["provider"], pool=pool, funding="allowance", units=UNIT,
             source="simulated", observed_at=stamp(report["observed"]), window=window,
             remaining=str(limit["remaining"]), resets_at=stamp(limit["resets"]))
        for pool, report in record["reports"].items()
        for window, limit in report["windows"].items()
    ]


class Existing:
    """The merged tools as they are: one #3 plan per repository, then #10 selection.

    An issue keeps its claim, and so its slot, until its change is accepted. Its review
    and any recovery run in that slot.
    """
    # What the audit should hold this scheduler to.
    max_age, keeps_reserves, keeps_cap = 15, False, False

    def __init__(self, rules):
        self.rules = rules
        self._lock = Lock()
        self._refused = {}  # route -> minute of the report that was wrong about it
        self.kept = ()  # turns held for earlier starts in the latest minute

    def decide(self, text, start=None):
        """Decide every item in one JSON record. Return its digest and the decisions.

        `start(work, route)` asks the simulated provider and returns False if it has no
        allowance left. A shadow pass omits it, so it cannot act.
        """
        record = json.loads(text)
        with self._lock:
            self._prepare(record)
            ready, decisions = self._ready(record)
            for work, waited in ready:
                decision = self._place(work, record, start)
                if waited is not None and decision.route is None:
                    # #3 counts a pass for each ready task that has to wait.
                    decision = replace(decision, next_waited=waited + 1)
                decisions.append(decision)
        return digest(text), decisions

    def _prepare(self, record):
        """Read #7 snapshots once per record, with their default 15-minute age limit."""
        now = EPOCH + timedelta(minutes=record["minute"])
        self._statuses = {}
        for row in quota_rows(record):
            self._statuses.setdefault(row["pool"], set()).add(assess(row, now)["status"])

    def _capacity(self, queue):
        return queue["capacity"]

    def _reserve(self, work, route, record):
        """Return (quota cause, reason, steps). A reason means the work cannot start here."""
        return None, None, [("started", route, work["turns"])]

    def _release(self, work, taken, reason):
        """Undo a reservation and return the steps to record. Here nothing was held."""
        return []

    def _ready(self, record):
        """Claimed follow-ups first, then each repository's plan, merged by its ranking."""
        ready = [(work, None) for work in record["followups"]]
        ranked, deferred = [], []
        for repo, queue in record["queues"].items():
            waited = {task["issue"]: task["waited"] for task in queue["tasks"]}
            result = plan(dict(queue, capacity=self._capacity(queue)))
            for row in result["assigned"]:
                work = record["work"][f"{repo}/{row['issue']}"]
                rank = work["backlog"], row["effective_priority"], -waited[row["issue"]]
                ranked.append((rank, work["key"], work, waited[row["issue"]]))
            for row in result["deferred"]:
                code = row["reasons"][0]["code"]
                deferred.append(Decision(record["work"][f"{repo}/{row['issue']}"]["key"], None, code,
                                         (("delayed", "planner", code),), row["next_waited"]))
        ready += [(work, waited) for _, _, work, waited in sorted(ranked, key=lambda r: r[:2])]
        return ready, deferred

    def _place(self, work, record, start):
        """Follow operator policy until a route can take the work, or explain why none can."""
        request = Request(
            id=work["key"], issue=work["issue"], policy=work["policy"], budget=BUDGET,
            instructions="synthetic",
            permission="read-only" if work["stage"] == "review" else "workspace-write",
            output="findings" if work["stage"] == "review" else "text",
            exclude_providers=frozenset(work["exclude"]))
        steps, seen, details, observed = [], [], {}, {}
        for name in self.rules.config.routes:
            state, details[name] = self._state(name, record, work)
            observed[name] = {"state": state,
                              "overages_off": record["overages_off"].get(name) is True}
        while True:
            choice = run(self.rules.config, request, observed)
            # Each pass repeats the log of the one before, so keep only what is new.
            for entry in choice.log:
                if entry not in seen:
                    seen.append(entry)
                    steps += self._steps(entry, details)
            if choice.state != "selected":
                return Decision(work["key"], None, choice.reason, tuple(steps))
            route = choice.route
            cause, reason, taken = self._reserve(work, route, record)
            if reason is None and (start is None or start(work, route)):
                return Decision(work["key"], route, "start", (*steps, *taken))
            if reason is None:
                cause, reason = "quota_exhausted", "provider refused the start"
                taken = self._release(work, taken, reason)
                self._refused[route] = self._report_minute(route, record)
            steps += taken
            if cause is None:
                return Decision(work["key"], None, reason, tuple(steps))
            observed[route] = dict(observed[route], state=cause)
            details[route] = reason

    @staticmethod
    def _steps(entry, details):
        if entry["event"] in ("unavailable", "passed_over"):
            yield "refused", entry["route"], entry["reason"], details.get(entry["route"], "")
        elif entry["event"] == "switched":
            yield "fallback", entry["source"], entry["route"], entry["reason"]
        elif entry["event"] == "paused":
            yield "paused", entry["route"], entry["reason"], entry["why"]

    def _report_minute(self, route, record):
        report = record["reports"].get(self.rules.route_pool.get(route))
        return report["observed"] if report else -1

    def _was_refused(self, route, record):
        """A provider's refusal stands until a newer report, as in #10's run_all."""
        return route in self._refused and self._report_minute(route, record) <= self._refused[route]

    def _state(self, route, record, work):
        """What the last report says about this route's pool, and any detail to record."""
        if route not in self.rules.route_pool:
            return "available", ""  # Metered. Policy must rule it out, not a missing reading.
        if self._was_refused(route, record):
            return "quota_exhausted", ""
        found = self._statuses.get(self.rules.route_pool[route], {"unknown"})
        if "unknown" in found:
            return "quota_unavailable", ""
        return ("quota_exhausted" if "exhausted" in found else "available"), ""


class Allowance(Runway):
    """The #44 runway, plus a way to ask about work without holding turns for it."""

    def check(self, task):
        """Why `task` cannot have its first offer now, or None. Uses the latest poll."""
        with self._lock:
            fits, reason = self._capacity(task, task.offers[0])
        return None if fits else reason


class Proposed(Existing):
    """The same eligibility and policy, plus #43 admission and #44 reservations.

    Holds last for one minute. Everything started earlier is in the record, so the same
    code serves a shadow pass over another scheduler's work and a run of its own.
    """
    max_age, keeps_reserves, keeps_cap = 5, True, True

    def __init__(self, rules):
        super().__init__(rules)
        self._policy = Policy(cap=rules.cap)
        self._gate = Gate(self._policy)
        # Holds here include turns used by attempts that have ended, so they say nothing about
        # busy workers. The global cap limits those.
        self._quota = Allowance(
            {name: Pool(UNIT, UNLIMITED, pool["review_reserve"], pool["priority_reserve"])
             for name, pool in rules.pools.items()},
            rules.route_pool, dict.fromkeys(rules.repos, UNLIMITED), max_age=self.max_age)
        self._minute = -1
        self._slots, self._turns = {}, set()  # this minute's holds
        self._closed = {}  # pool -> why earlier starts could not be covered

    def _capacity(self, queue):
        # As #43 suggests, offer all eligible work and let the global gate limit it.
        return len(queue["claims"]) + len(queue["tasks"])

    def _state(self, route, record, work):
        """Leave allowance to the runway, which judges it when the work is reserved."""
        if self._was_refused(route, record):
            return "quota_exhausted", ""
        if route in self.rules.route_pool and record["overages_off"].get(route) is not True:
            # Selection will not offer this route, so ask now. #10 lets work leave a route that
            # is short of allowance, but pauses at one that might bill for more. Nothing is held.
            reason = (self._closed.get(self.rules.route_pool[route])
                      or self._quota.check(self._task(work, route)))
            cause = self._cause(reason)
            if cause:
                return cause, reason
        return "available", ""

    def _prepare(self, record):
        minute = record["minute"]
        if minute < self._minute:
            raise ValueError("records must be in time order")
        rows = quota_rows(record)
        if minute > self._minute:
            for slot in self._slots.values():
                self._gate.cancel(slot)
            for key in self._turns:
                self._quota.settle(key, cancelled=True)
            self._slots, self._turns, self._closed = {}, set(), {}
            # Hold the turns of everything the last report could not show, finished or not.
            kept = []
            for row in record["unreported"]:
                pool, reason = self.rules.route_pool[row["route"]], ""
                hold = Task(row["key"], row["repo"], 0,
                            (Offer(row["route"], UNIT, row["turns"]),), kind="review")
                decision = self._quota.poll(minute, [hold], rows)[0]
                if decision.proposal:
                    self._turns.add(row["key"])
                else:
                    reason = self._closed[pool] = decision.reason.partition(": ")[2]
                kept.append((row["key"], pool, row["turns"],
                             self._report_minute(row["route"], record), reason))
            self.kept = tuple(kept)
        self._minute = minute
        self._rows = rows
        host = record["host"]
        # The gate matches claims to attempts by exact key, but a claim names an issue.
        # `_duplicate` compares issues instead.
        self._sample = host and Snapshot(
            host["observed"], host["host_percent"], host["ci_wait"], host["pending_reviews"],
            tuple(self._slot(row, row["route"]) for row in host["running"]), (), ())
        # Both must see every minute, even one with nothing to decide.
        if self._sample:
            self._gate.poll(minute, self._sample, ())
        self._quota.poll(minute, [], rows)

    def _slot(self, row, route):
        return Work(row["repo"], row["key"], self.rules.config.routes[route].provider, row["kind"])

    def _reserve(self, work, route, record):
        key, slot, retry = work["key"], self._slot(work, route), record["minute"] + 1
        reason = self._duplicate(work, record)
        if reason:
            return None, reason, [("delayed", "claims", reason, retry)]
        if not self._sample:
            return None, "missing_sample", [("delayed", "pressure", "missing_sample", retry)]
        result = self._gate.poll(record["minute"], self._sample, (slot,))
        reason = result.decisions[0].reason
        if reason != "admitted":
            return None, reason, [("delayed", "pressure", reason, result.next_evaluation)]
        self._slots[key] = slot
        taken = [("slot",)]
        reason = self._over_cap(work, record)
        if reason:
            return None, reason, (self._release(work, taken, reason)
                                  + [("delayed", "cap", reason, retry)])
        cause, reason = self._fund(work, route, record)
        if not reason:
            return None, None, taken + [
                ("reserved", route, work["turns"], self._runway(self.rules.route_pool[route]))]
        taken = self._release(work, taken, reason)
        return cause, reason, taken + ([] if cause else [("delayed", "quota", reason, retry)])

    def _fund(self, work, route, record):
        """Hold turns on this route, or return (quota cause, reason) if the runway refuses."""
        reason = self._closed.get(self.rules.route_pool[route])
        if not reason:
            task = self._task(work, route)
            decision = self._quota.poll(record["minute"], [task], self._rows)[0]
            if decision.proposal:
                self._turns.add(work["key"])
                return None, None
            reason = decision.reason.partition(": ")[2] or decision.reason
        return self._cause(reason), reason

    @staticmethod
    def _task(work, route):
        """This work as the runway sees it, on one route."""
        kind = "review" if work["stage"] == "review" else (
            "regression" if work["backlog"] else "build")
        return Task(work["key"], work["repo"], work["priority"],
                    (Offer(route, UNIT, work["turns"]),),
                    kind=kind, backlog=work["backlog"], approved=work["backlog"])

    @staticmethod
    def _cause(reason):
        """The quota cause behind a runway reason, or None for a delay or no reason."""
        return next((c for text, c in QUOTA_CAUSES if (reason or "").startswith(text)), None)

    def _duplicate(self, work, record):
        """Allow one attempt per issue at a time, and only follow-ups on a claimed issue."""
        item = item_of(work["key"])
        busy = [row["key"] for row in record["active"]] + list(self._slots)
        if item in map(item_of, busy):
            return "already_occupied"
        follow_up = work["key"] in {row["key"] for row in record["followups"]}
        claimed = record["host"]["claims"] if record["host"] else ()
        return "already_claimed" if item in claimed and not follow_up else None

    def _over_cap(self, work, record):
        """Check the cap and slot reserves against the dispatcher's own list of active work.

        The gate's sample can be some minutes old and miss work it did not admit itself.
        """
        kinds = {row["key"]: row["kind"] for row in record["active"]}
        kinds.update((key, slot.kind) for key, slot in self._slots.items() if key != work["key"])
        free = self.rules.cap - len(kinds)
        if free <= 0:
            return "global_cap"
        return "reserved_slots" if self._policy.protects_other_slots(
            work["kind"], Counter(kinds.values()), free) else None

    def _runway(self, pool):
        """Describe the tighter window after this reservation."""
        forecasts = self._quota.forecast(pool)
        name, tight = min(forecasts.items(), key=lambda pair: pair[1].free)
        return f"{tight.free} left in {name}, reserve reached {tight.outlook}"

    def _release(self, work, taken, reason):
        key, held = work["key"], "the slot"
        self._gate.cancel(self._slots.pop(key))
        if key in self._turns:
            self._turns.remove(key)
            self._quota.settle(key, cancelled=True)
            held = "the slot and turns"
        return taken + [("released", held, reason)]
