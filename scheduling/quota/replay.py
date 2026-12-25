"""Compare two proposal policies on the same fictional workload."""
import json
from collections import Counter

from scheduling.quota.planner import Offer, Planner, Pool, Signal, Task


POOLS = {
    "shared": Pool("turns", workers=3, review_reserve=1, priority_reserve=1),
    "solo": Pool("requests", workers=2, review_reserve=1, priority_reserve=1),
    "other": Pool("jobs", workers=1, review_reserve=0, priority_reserve=0),
}
PERMITTED = {"Codex": "shared", "Gemini": "shared", "Claude": "solo", "Grok": "other"}
ALLOWANCE = {"shared": 6, "solo": 5, "other": 1}


def scenario():
    # Each poll supplies the latest outside allowance, excluding local usage.
    first = [Signal("shared", "turns", 6, 0, 5),
             Signal("solo", "requests", 5, 0, 5),
             Signal("other", "jobs", 1, 0)]
    initial = [
        Task("check", "blue", 2, (Offer("Codex", "turns", 2),
                                  Offer("Claude", "requests", 2))),
        Task("build", "red", 1, (Offer("Codex", "turns", 4),)),
        Task("lint", "blue", 1, (Offer("Grok", "jobs", 1),)),
    ]
    yield 0, first, initial, "hold"
    yield 0, first, initial, "finish holds"
    yield 1, first, [Task("withdrawn", "red", 1, (Offer("Claude", "requests", 1),))], "cancel"
    yield 2, first, [
        Task("extra", "red", 3, (Offer("Claude", "requests", 1),),
             kind="regression", backlog=True, approved=True),
        Task("optional", "blue", 3, (Offer("Gemini", "turns", 1),),
             kind="review", backlog=True, approved=True),
    ], "complete"
    yield 3, first, [
        Task("fix", "red", 1, (Offer("Codex", "turns", 1),)),
        Task("review", "blue", 2, (Offer("Gemini", "turns", 1),),
             dependencies=("build",), kind="review"),
    ], "complete"
    pending = Task("next", "red", 1, (Offer("Codex", "turns", 2),))
    yield 4, first, [pending], "complete"
    yield 5, first, [pending], "complete"
    refill = [Signal("shared", "turns", 6, 6, 12),
              Signal("solo", "requests", 5, 6, 12), first[2]]
    yield 6, refill, [pending, Task("stale", "blue", 2, (Offer("Grok", "jobs", 1),))], "complete"
    yield 7, refill[:2] + [Signal("other", "jobs", 1, 7)], [], "complete"


def replay(fixed=False):
    planner = Planner(POOLS, PERMITTED, {"red": 2, "blue": 2}, fixed=fixed)
    trace = []
    completed = []
    deferred = violations = 0
    charged = Counter()
    unused = Counter()
    for minute, signals, tasks, action in scenario():
        for decision in planner.poll(minute, tasks, signals):
            key, offer = decision.key, decision.proposal
            trace.append(f"{minute} {key} {decision.reason}")
            if offer is None:
                if decision.reason != "already reserved":
                    deferred += 1
                continue
            # Audit against the fixture's independent per-window spending caps.
            pool = PERMITTED[offer.provider]
            charged[pool] += offer.amount
            if (charged[pool] > ALLOWANCE[pool] or offer.extra_cents != 0
                    or offer.billing != "included"):
                violations += 1
            if action == "cancel":
                planner.settle(key, cancelled=True)
                charged[pool] -= offer.amount
        if action in ("complete", "finish holds"):
            for task in tasks:
                if planner.settle(task.key):
                    completed.append(task.key)
        if minute == 4:
            for pool in ("shared", "solo"):
                unused[pool] += planner.unused()[pool]
                charged[pool] = 0
        if minute == 5 and planner.unused()["shared"] is not None:
            raise AssertionError("reset timer supplied capacity without a fresh signal")

    unused.update(planner.unused())
    return {
        "completed": sorted(completed),
        "deferrals": deferred,
        "unused": {f"{p} ({POOLS[p].unit})": n for p, n in unused.items()},
        "budget_violations": violations,
        "trace": trace,
    }


if __name__ == "__main__":
    print(json.dumps({"fixed": replay(fixed=True), "planned": replay()}, indent=2))
