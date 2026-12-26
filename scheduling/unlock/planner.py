"""Preview downstream-aware tie breaks using the unmodified dry-run dispatcher."""

from collections import defaultdict, deque
from collections.abc import Mapping

from dispatcher import plan as dispatcher
from scheduling.unlock import coverage


def _scores(tasks, claims, completed, minutes):
    """Score dependency-ready roots on the portion that can eventually finish."""
    children = defaultdict(list)
    pending = {}
    roots = []
    for issue, task in tasks.items():
        if issue in claims:
            continue
        needed = set(task["requires"]) - completed
        if not needed:
            roots.append(issue)
        # Claims can eventually complete but cannot make an issue ready now.
        pending[issue] = len(needed - claims.keys())
        for parent in needed:
            children[parent].append(issue)

    # Missing parents never drain. Neither do cycles or their descendants.
    queue = deque(i for i in pending if not pending[i])
    order = []
    while queue:
        issue = queue.popleft()
        order.append(issue)
        for child in children[issue]:
            pending[child] -= 1
            if not pending[child]:
                queue.append(child)

    longest = {}
    for issue in reversed(order):
        longest[issue] = minutes.get(issue, 1) + max(
            (longest[c] for c in children[issue] if c in longest), default=0
        )

    # Traverse once per ready root, keeping only one visited set at a time.
    scores = {}
    for root in sorted(roots):
        seen = {root}
        stack = [root]
        while stack:
            for child in children[stack.pop()]:
                if child in longest and child not in seen:
                    seen.add(child)
                    stack.append(child)
        scores[root] = {"dependents": len(seen) - 1, "critical_minutes": longest[root]}
    return scores


def plan(snapshot, minutes=None, *, review=None, minute=None):
    """Preview unlock order, optionally requiring current independent review."""
    tasks, claims, completed = dispatcher.load(snapshot)
    patience = snapshot.get("patience", dispatcher.PATIENCE)
    if minutes is None:
        minutes = {}
    if not isinstance(minutes, Mapping):
        raise ValueError("minutes must map issue IDs to durations")
    for issue, duration in minutes.items():
        if issue not in tasks and issue not in claims and issue not in completed:
            raise ValueError(f"minutes: unknown issue {issue!r}")
        dispatcher.integer(duration, f"{issue} minutes", 1)
    if review is None and minute is not None:
        raise ValueError("minute requires a review snapshot")
    if review is not None:
        evidence = coverage.Evidence(review, minute, tasks)
        slots = max(0, snapshot["capacity"] - len(claims))
        snapshot = evidence.with_ownership(snapshot)
        _, owners, _ = dispatcher.load(snapshot)
        # All owners protect paths. An owner on a held or failed queued
        # task is not evidence its branch can eventually complete.
        scorable = {i: t for i, t in tasks.items() if evidence.approved(i)}
        claims = {i: c for i, c in owners.items() if i not in tasks or i in scorable}
    else:
        scorable = tasks
    scores = _scores(scorable, claims, completed, minutes)

    def promotion(issue):
        return tasks[issue]["waited"] // patience

    def level(issue):
        return max(0, tasks[issue]["priority"] - promotion(issue))

    def rank(issue):
        waited = tasks[issue]["waited"]
        score = scores.get(issue)
        count = length = 0
        # Preserve the dispatcher's order among potential path holders.
        if waited < patience and score and score["dependents"]:
            count, length = score["dependents"], score["critical_minutes"]
        return level(issue), -waited, -count, -length, issue

    # The planner has no sort hook. Encode the order as temporary priority
    # levels, compensating for its promotion without touching waited or scopes.
    position = {i: n for n, i in enumerate(sorted(tasks, key=rank))}
    rows = []
    for task in snapshot["tasks"]:
        issue = task["issue"]
        rows.append(dict(task, priority=position[issue] + promotion(issue)))
    ranked = dict(snapshot, tasks=rows)
    if review is None:
        result = dispatcher.plan(ranked)
    else:
        result = evidence.place(ranked, tasks, patience, slots)
    for row in result["assigned"] + result["deferred"]:
        issue = row["issue"]
        row.update(priority=tasks[issue]["priority"], effective_priority=level(issue))
    return dict(result, scores=scores)
