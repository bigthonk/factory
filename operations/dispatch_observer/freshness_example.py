"""Replay an hour of fresh queue exports while a fictional dispatcher publishes nothing."""
from integrations.queue_export.example import sample
from integrations.queue_export.export import export
from .freshness import summarize
from .observer import observe

APPLE, BERRY = "demo/apple", "demo/berry"
PRODUCER = "stream-a"
OUTAGE = range(1, 61)
# The queue keeps moving while the dispatcher is silent.
OPENED = {10: "work-06", 20: "work-07", 40: "work-08"}
CLOSED = {30: "work-01"}
# Claims made during the silence. No export shows them before minute 61.
STARTED = {12: (APPLE, "work-06"), 25: (APPLE, "work-07"), 33: (BERRY, "work-01")}


def truth(minute):
    """Open issues and actual claims per project, including what the reader cannot see."""
    apple = [f"work-{n:02}" for n in range(6)]
    apple += [issue for at, issue in OPENED.items() if at <= minute]
    apple = [issue for issue in apple
             if not any(at <= minute and issue == gone for at, gone in CLOSED.items())]
    claims = {APPLE: {"work-00", "work-01"} & set(apple), BERRY: set()}
    for at, (repo, issue) in STARTED.items():
        if at <= minute:
            claims[repo].add(issue)
    return {APPLE: (apple, claims[APPLE]),
            BERRY: ([f"work-{n:02}" for n in range(3)], claims[BERRY])}


def bundle(minute):
    """Queue exporter input. Dispatcher and lease sources are null during the outage."""
    visible = minute not in OUTAGE
    projects = {}
    for repo, (issues, claims) in truth(minute).items():
        tasks = [dict(issue=issue, priority=1, requires=[], reads=["guide"],
                      writes=[f"parts/{issue}"], estimate=1) for issue in issues]
        snapshot = dict(capacity=2, budget_remaining=None, completed=[], claims=[], tasks=tasks)
        leases = [dict(id=f"attempt-{issue}", issue=issue, reads=[],
                       writes=[f"parts/{issue}"], expires=minute + 5)
                  for issue in sorted(claims)]
        projects[repo] = dict(
            target=2, queue=sample(minute, dict.fromkeys(issues, "approved")),
            dispatcher=sample(minute, snapshot) if visible else None,
            assignments=sample(minute, leases) if visible else None,
            prs=sample(minute, []))
    return dict(projects=projects)


def heartbeat(minute):
    if minute in OUTAGE:
        return None
    return dict(producer=PRODUCER, generation=1, observed=minute, status="active",
                reconciled=True)


def probe(minute):
    """What the operator recorded: nothing at first, then a check every minute."""
    if minute < 5:
        return None
    outcome = "unreachable" if minute < 45 else "inconclusive" if minute < 50 else "reachable"
    return dict(producer=PRODUCER, observed=minute, outcome=outcome)


def steps():
    """Yield (minute, queue export, heartbeat, probe) from healthy start to reconnect."""
    for minute in range(62):
        yield minute, export(bundle(minute), minute)[0], heartbeat(minute), probe(minute)


def rows():
    state, memory = dict(version=1, heartbeat=None, projects={}), None
    for minute, queue, pulse, check in steps():
        before = state
        state, report = observe(queue, pulse, state, minute)
        # In memory, each saved state is simply stamped with its minute.
        fresh, memory = summarize(queue, report, check, minute, before, state, memory,
                                  memory and memory["stamp"], minute)
        for repo, row in fresh["projects"].items():
            issues, claims = truth(minute)[repo]
            known, bound = row["last_known"], row["unclaimed"]
            yield minute, (
                repo, f"{row['condition']:<19}",
                f"probe {fresh['probe']['problem'] or fresh['probe']['outcome']:<12}",
                f"open {row['queue']['open']}",
                f"last known {known['claims']} at {known['reconciled']!s:<2} "
                f"({row['holds']['in_queue']} held open)",
                f"unclaimed {bound['lower']}..{bound['upper']}",
                # Every fictional issue here lacks an open PR.
                f"no-PR count {len(issues)}", f"actual {len(set(issues) - claims)}")


def main():
    spans = {}
    for minute, row in rows():
        # Merge consecutive minutes with an identical line.
        if row in spans and spans[row][-1][1] == minute - 1:
            spans[row][-1][1] = minute
        else:
            spans.setdefault(row, []).append([minute, minute])
    lines = sorted((first, last, row) for row, runs in spans.items() for first, last in runs)
    for first, last, row in lines:
        when = str(first) if first == last else f"{first}-{last}"
        print(f"{when:>5}  " + "  ".join(row))


if __name__ == "__main__":
    main()
