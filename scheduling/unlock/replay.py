"""Compare two dry-run planners on the same synthetic, two-worker release."""

from dispatcher.plan import plan as fifo
from scheduling.unlock.planner import plan


GUIDE, INDEX = "demo/docs#1", "demo/docs#2"
BASE, APP, LIB, RELEASE = "demo/lib#1", "demo/app#1", "demo/lib#2", "demo/ship#1"
MINUTES = {GUIDE: 6, INDEX: 6, BASE: 3, APP: 4, LIB: 2, RELEASE: 1}
REQUIRES = {APP: [BASE], LIB: [BASE], RELEASE: [APP, LIB]}


def simulate(planner):
    # All tasks have one priority. Longest ready wait, then lexical ID for
    # simultaneous arrivals, gives FIFO in the stock dispatcher.
    queued = {
        i: dict(issue=i, priority=1, requires=REQUIRES.get(i, []),
                reads=[], writes=[i], estimate=1)
        for i in MINUTES
    }
    finish = {}
    now = 0
    while queued:
        result = planner(dict(
            capacity=2, budget_remaining=None, tasks=list(queued.values()),
            completed=[i for i, end in finish.items() if end <= now],
            claims=[dict(issue=i, reads=[], writes=[i])
                    for i, end in finish.items() if end > now],
        ))
        for row in result["deferred"]:
            queued[row["issue"]]["waited"] = row["next_waited"]
        for row in result["assigned"]:
            issue = row["issue"]
            del queued[issue]
            finish[issue] = now + MINUTES[issue]
        next_events = [end for end in finish.values() if end > now]
        if not next_events:
            raise ValueError("release graph stalled")
        now = min(next_events)
    return finish


def main():
    baseline = simulate(fifo)
    unlock = simulate(lambda snapshot: plan(snapshot, MINUTES))
    print("Synthetic completion times (minutes)")
    print("issue          FIFO  unlock  delay")
    for issue in (RELEASE, GUIDE, INDEX):
        delay = unlock[issue] - baseline[issue]
        print(f"{issue:13} {baseline[issue]:5} {unlock[issue]:7} {delay:+6}")


if __name__ == "__main__":
    main()
