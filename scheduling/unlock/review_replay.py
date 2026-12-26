"""Three synthetic planning minutes with one build slot held through review."""

from scheduling.unlock.planner import plan

BASE, LIB, SHIP = "demo/lib#1", "demo/lib#2", "demo/lib#3"
GUIDE, INDEX = "demo/docs#1", "demo/docs#2"
FAILED, BLOCKED = "demo/lib#8", "demo/lib#9"
REQUIRES = {BASE: [], LIB: [BASE], SHIP: [LIB], GUIDE: [], INDEX: [GUIDE],
            BLOCKED: [GUIDE, FAILED]}
# Actual review service and synthetic acceptance outcomes, separate from
# the observations the planner sees. Only a serviced issue can complete.
SERVICE = {10: {"claude"}, 11: {"claude"}, 12: {"claude", "gemini"}}
VERIFIED = {GUIDE, BASE}


def reviewer(issue):
    return "claude" if issue in (GUIDE, INDEX) else "gemini"


def handoff(role, issue, provider):
    route = dict(route=provider + "-plan", provider=provider, model=provider + "-example",
                 access="subscription", reasons=["operator_primary"])
    return dict(schema="factory.provider-eligibility/0", request=role + ":" + issue,
                eligible=[route], pause_reasons=[])


def evidence(issues, minute):
    # The minute-11 export predates the outage. The next fresh export
    # confirms that the library reviewer has returned.
    return dict(
        observed=5 if minute == 11 else minute, prs=[],
        queue={i: "approved" for i in issues},
        builds={i: handoff("build", i, "codex") for i in issues},
        reviews={i: handoff("review", i, reviewer(i)) for i in issues},
        free=dict(claude=1, gemini=int(minute != 10)),
    )


def simulate(aware):
    queued = {i: dict(issue=i, priority=1, requires=deps, reads=[], writes=[i], estimate=1)
              for i, deps in REQUIRES.items()}
    completed, ready_since, history = [], {}, []
    pending = None
    for minute, available in SERVICE.items():
        for issue, task in queued.items():
            if set(task["requires"]) <= set(completed):
                ready_since.setdefault(issue, minute)
        claims = [] if pending is None else [dict(issue=pending, reads=[], writes=[pending])]
        snapshot = dict(capacity=1, budget_remaining=None, tasks=list(queued.values()),
                        claims=claims, completed=completed)
        options = dict(review=evidence(queued, minute), minute=minute) if aware else {}
        result = plan(snapshot, **options)
        for row in result["deferred"]:
            queued[row["issue"]]["waited"] = row["next_waited"]
        start = None
        if result["assigned"]:
            start = pending = result["assigned"][0]["issue"]
            del queued[start]
        if pending in VERIFIED and reviewer(pending) in available:
            completed.append(pending)
            del ready_since[pending]
            pending = None
        oldest = min(ready_since, key=lambda i: (ready_since[i], i), default=None)
        age = None if oldest is None else minute + 1 - ready_since[oldest]
        history.append(dict(minute=minute, start=start, verified=list(completed),
                            oldest=oldest, wait=age))
    return history


if __name__ == "__main__":
    print("Synthetic policy  minute  start         verified  oldest waiting (min)")
    for policy, aware in (("critical path", False), ("review aware", True)):
        for row in simulate(aware):
            print(f"{policy:16} {row['minute']:7}  {row['start'] or '-':13} "
                  f"{len(row['verified']):8}  {row['oldest']} ({row['wait']})")
