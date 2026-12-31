"""Describe dependency readiness in a trusted, local projection of issue evidence."""

from collections import defaultdict

from dispatcher import plan as dispatch
from scheduling.idle.snapshot import identifier
from scheduling.unlock import planner as unlock


OPEN = ("open", "reopened")
STATUSES = (*OPEN, "in_progress", "closed_without_landing", "merged_elsewhere",
            "landed", "unknown", None)


def _providers(values):
    if values is None:
        return None
    return [identifier(p) for p in dispatch.names(values, "providers")]


def _load(snapshot, repositories):
    dispatch.fields(snapshot, "snapshot", ("queue", "outcomes", "completed", "held_providers"))
    allowed = set(dispatch.names(repositories, "repositories"))
    if not allowed:
        raise ValueError("supply authorized repositories")
    for repo in allowed:
        identifier(repo + "#1", issue=True)

    def authorized(key):
        if identifier(key, issue=True).partition("#")[0] not in allowed:
            raise ValueError("issue outside authorized repositories")
        return key

    held = _providers(snapshot["held_providers"])
    completed = snapshot["completed"]
    if completed is not None:
        completed = {authorized(key) for key in dispatch.names(completed, "completed")}
    outcomes = snapshot["outcomes"]
    if outcomes is None:
        outcomes = {}
    if not isinstance(outcomes, dict):
        raise ValueError("expected outcome map")
    for key, status in outcomes.items():
        authorized(key)
        if status not in STATUSES:
            raise ValueError("invalid issue outcome")

    queue = snapshot["queue"]
    if queue is not None and not isinstance(queue, list):
        raise ValueError("expected queue list")
    tasks = {}
    for row in queue or []:
        dispatch.fields(row, "queue", ("issue", "requires", "priority", "providers", "approved"))
        key = authorized(row["issue"])
        if key in tasks:
            raise ValueError("duplicate issue")
        if row["approved"] is not None and type(row["approved"]) is not bool:
            raise ValueError("invalid approval")
        if row["priority"] is not None:
            dispatch.integer(row["priority"], "priority")
        deps = row["requires"]
        if deps is not None:
            deps = [identifier(i, issue=True) for i in dispatch.names(deps, "requires")]
        tasks[key] = dict(row, requires=deps, providers=_providers(row["providers"]))
    return allowed, held, completed, outcomes, tasks


def _constraints(task, status, held, completed):
    key = task["issue"]
    providers = task["providers"]
    eligible = None if held is None or providers is None else sorted(set(providers) - set(held))
    holds, gaps = [], []
    if status in (None, "unknown"):
        gaps.append("outcome_unknown")
    elif status not in OPEN:
        if status != "landed" or completed is not None:
            holds.append("unverified_landing" if status == "landed" else status)
    if completed is None:
        gaps.append("completions_unknown")
    elif key in completed:
        gaps.append("completion_conflict")
    for field in ("priority", "requires", "approved", "providers"):
        if task[field] is None:
            gaps.append(field + "_unknown")
    if task["approved"] is False:
        holds.append("approval_hold")
    if held is None:
        gaps.append("provider_holds_unknown")
    if providers == []:
        holds.append("no_allowed_provider")
    elif eligible == []:
        holds.append("provider_hold")

    return eligible, holds, gaps


def frontier(snapshot, repositories):
    """Return known roots and blockers, without changing or ordering the queue."""
    return _report(snapshot, *_load(snapshot, repositories))


def _report(snapshot, allowed, held, completed, outcomes, tasks):
    missing = sorted(name for name, value in snapshot.items() if value is None)
    if snapshot["queue"] is None:
        return dict(unknown=True, missing_sources=missing, roots=None, issues=None,
                    distinct_downstream=None, most_downstream=None)

    done = {i for i in completed or () if outcomes.get(i) == "landed"}
    # Keep held tasks in the graph for cycle diagnostics. A landed requirement
    # with no verified completion is still a barrier, never a new candidate.
    graph = {i: sorted(set(task["requires"] or ()) - done)
             for i, task in tasks.items() if i not in done}
    issues = {}
    children = defaultdict(set)
    excluded = set()
    for key in sorted(graph):
        task = tasks[key]
        eligible, holds, gaps = _constraints(task, outcomes.get(key), held, completed)
        waiting = {}
        cycle = dispatch.find_cycle(key, graph)
        if cycle:
            holds.append("cycle")
        for dep in graph[key]:
            if dep.partition("#")[0] not in allowed:
                gaps.append("inaccessible_predecessor")
                continue
            children[dep].add(key)
            state = outcomes.get(dep)
            waiting[dep] = state
            if completed is not None and dep in completed:
                gaps.append("completion_conflict")
            if state in (None, "unknown"):
                gaps.append("predecessor_unknown")
            elif state == "landed":
                if completed is not None:
                    holds.append("unverified_landing")
            elif state not in OPEN:
                holds.append(state)
            elif dep not in tasks:
                gaps.append("missing_declaration")
        if holds or gaps:
            excluded.add(key)
        issues[key] = dict(priority=task["priority"], providers=task["providers"], eligible=eligible,
                           waiting_on=waiting, cycle=cycle, holds=sorted(set(holds)),
                           unknowns=sorted(set(gaps)))

    unknown = bool(missing) or any(row["unknowns"] for row in issues.values())
    return dict(unknown=unknown, missing_sources=missing, issues=issues,
                **_scores(issues, graph, children, excluded))


def _scores(issues, graph, children, excluded):
    # A branch with a hold, a cycle or missing evidence cannot be unlocked by
    # these roots. Mark its entire tail once, including joins with valid work.
    stack = list(excluded)
    while stack:
        for child in children[stack.pop()]:
            if child not in excluded:
                excluded.add(child)
                stack.append(child)

    candidates = []
    for key, row in issues.items():
        row["excluded"] = key in excluded
        if not row["excluded"]:
            candidates.append(dict(issue=key, requires=graph[key], priority=row["priority"],
                                   reads=[], writes=[], estimate=None))
    # Use only the existing unlock scores. No budget, slot or scope decisions.
    scores = unlock.plan(dict(tasks=candidates, completed=[], claims=[],
                              capacity=0, budget_remaining=None))["scores"]
    roots = {}
    for key, score in scores.items():
        released = sorted(child for child in children[key] if child not in excluded
                          and graph[child] == [key])
        roots[key] = dict(downstream=score["dependents"], releases=released)
    peak = max((r["downstream"] for r in roots.values()), default=0)
    leaders = sorted(i for i, r in roots.items() if peak and r["downstream"] == peak)
    return dict(roots=roots, most_downstream=leaders,
                distinct_downstream=len(candidates) - len(roots))
