"""Read-only refill report for authorized project snapshots."""
import re
from collections import Counter
from dataclasses import dataclass
from typing import Optional

from dispatcher import plan as dispatch

MAX_AGE = 3
HOLDS = {"umbrella": "decision_only", "decision_only": "decision_only",
         "approval_required": "blocked", "blocked": "blocked", "ambiguous": "ambiguous"}


def age(now, observed):
    return None if observed is None else now - dispatch.integer(observed, "observed")


def problem(minutes):
    if minutes is None:
        return "missing"
    if minutes < 0:
        return "future"
    if minutes > MAX_AGE:
        return "stale"
    return None


@dataclass
class Sample:
    age: Optional[int]
    problem: Optional[str] = None
    window: Optional[int] = None
    counts: Optional[Counter] = None


def starts(history, projects, now):
    """Allocate each issue start to just its project, irrespective of worker pools."""
    if history is None:
        return Sample(None, "missing")
    dispatch.fields(history, "history", ("start", "observed", "events"))
    start, end, events = history["start"], history["observed"], history["events"]
    minutes_old = age(now, end)
    if start is not None:
        dispatch.integer(start, "start")
        if end is not None and end < start:
            raise ValueError("invalid history window")
    if events is not None and not isinstance(events, list):
        raise ValueError("invalid start history")
    seen, issues = {}, set()
    for row in events or ():
        dispatch.fields(row, "event", ("id", "project", "issue", "kind", "minute"), ("worker",))
        dispatch.names([row["id"], row["project"], row["issue"]], "event IDs")
        if "worker" in row:
            dispatch.names([row["worker"]], "worker")
        if row["project"] not in projects or row["kind"] not in (
                "started", "passed", "review", "landed"):
            raise ValueError("unknown project or event kind")
        minute = dispatch.integer(row["minute"], "event minute")
        if (start is not None and minute < start) or (end is not None and minute > end):
            raise ValueError("event outside history window")
        if seen.setdefault(row["id"], row) != row:
            raise ValueError("conflicting event ID")
        if row["kind"] == "started":
            issues.add((row["project"], row["issue"]))
    if start is None or events is None:
        return Sample(minutes_old, "missing")
    if problem(minutes_old):
        return Sample(minutes_old, problem(minutes_old))
    return Sample(minutes_old, window=end - start + 1, counts=Counter(repo for repo, _ in issues))


def forecast(sample, project, inventory, target, snapshot_age):
    """Time until the first start that would take inventory below target."""
    n = None if sample.counts is None else sample.counts[project]
    result = dict(sample_age=sample.age, sample_problem=sample.problem,
                  window_minutes=sample.window, starts=n,
                  minutes=None, faster_minutes=None, slower_minutes=None)
    if inventory is None:
        return dict(result, basis="unknown_inventory")
    if inventory < target:
        return dict(result, basis="refill_now", minutes=0)
    if sample.problem or n < 3:
        return dict(result, basis=sample.problem or ("no_starts" if not n else "thin_sample"))

    def eta(count):
        duration = (inventory - target + 1) * sample.window / count
        return round(max(0, duration - snapshot_age), 2)

    return dict(result, basis="observed_starts", minutes=eta(n),
                faster_minutes=eta(n + 1), slower_minutes=eta(n - 1))


def inventory(queue, snapshot, unknown):
    """Validate supplied data even when some observations are unavailable."""
    for issue, state in (queue or {}).items():
        dispatch.names([issue], "queue issue")
        if state is not None and state not in ("approved", *HOLDS):
            raise ValueError("unknown queue state")
    if snapshot is None:
        return None
    # Only explicit null collections are unavailable. Keep omitted keys
    # missing so the dispatcher rejects them. Never plan with placeholders.
    missing = {key: [] for key in ("claims", "tasks", "completed")
               if key in snapshot and snapshot[key] is None}
    tasks, claims, completed = dispatch.load({**snapshot, **missing})
    unknown.update(dict.fromkeys(missing, "missing"))
    if unknown:
        return None
    if set(queue) & completed:
        unknown["queue"] = "open_and_completed"
        return None
    if any(not (claim["reads"] or claim["writes"]) for claim in claims.values()):
        unknown["claims"] = "missing_scope"
        return None

    excluded = {}
    candidates = []
    for issue, state in sorted(queue.items()):
        if issue in claims:
            excluded[issue] = dict(category="claimed", reasons=["already_claimed"])
        elif state != "approved":
            excluded[issue] = dict(category=HOLDS.get(state, "ambiguous"),
                                   reasons=[state or "unknown_approval"])
        elif issue not in tasks:
            excluded[issue] = dict(category="ambiguous", reasons=["missing_task"])
        elif not (tasks[issue]["reads"] or tasks[issue]["writes"]):
            excluded[issue] = dict(category="ambiguous", reasons=["missing_scope"])
        else:
            candidates.append(issue)

    # With no slots, the full dependency graph remains visible, the budget
    # stays intact and no proposal owns paths. Ignore artificial wait holds.
    selected = set(candidates)
    available = dispatch.plan(dict(snapshot, capacity=0))
    for row in available["deferred"]:
        if row["issue"] not in selected:
            continue
        reasons = [r["code"] for r in row["reasons"]
                   if r["code"] not in ("no_capacity", "held_for_waiting_task")]
        if reasons:
            category = "ambiguous" if set(reasons) == {"unknown_estimate"} else "blocked"
            excluded[row["issue"]] = dict(category=category, reasons=sorted(set(reasons)))
    ready = [i for i in candidates if i not in excluded]
    # Only approved candidates may reserve paths or spend budget.
    batch = dispatch.plan(dict(snapshot, capacity=len(claims) + len(candidates),
                               tasks=[t for t in snapshot["tasks"] if t["issue"] in selected]))
    for row in batch["deferred"]:
        if row["issue"] not in excluded:
            excluded[row["issue"]] = dict(category="incompatible",
                                          reasons=sorted({r["code"] for r in row["reasons"]}))
    independent = [row["issue"] for row in batch["assigned"]]
    counts = Counter(row["category"] for row in excluded.values())
    categories = ("claimed", "blocked", "ambiguous", "decision_only", "incompatible")
    return dict(open=len(queue), ready=len(ready), independent=len(independent),
                **{key: counts[key] for key in categories},
                ready_issues=ready, independent_issues=independent, excluded=excluded)


def preview(data, now):
    dispatch.integer(now, "minute")
    dispatch.fields(data, "input", ("projects",), ("history",))
    projects = data["projects"]
    if not isinstance(projects, dict) or not projects:
        raise ValueError("expected projects")
    sample = starts(data.get("history"), projects, now)
    report = {}
    for name, source in sorted(projects.items()):
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", name):
            raise ValueError("expected lowercase owner/repository")
        dispatch.fields(source, "project", ("target", "observed", "queue", "dispatcher"))
        target = dispatch.integer(source["target"], "target", 1)
        dispatch.fields(source["observed"], "observed", ("queue", "dispatcher"))
        ages = {key: age(now, minute) for key, minute in source["observed"].items()}
        unknown = {key: problem(value) for key, value in ages.items() if problem(value)}
        for key in ages:
            if source[key] is None:
                unknown[key] = "missing"
            elif not isinstance(source[key], dict):
                raise ValueError("invalid project export")
        stock = inventory(source["queue"], source["dispatcher"], unknown)
        count = stock["independent"] if stock else None
        deficit = None if count is None else max(0, target - count)
        status = "unknown" if unknown else "refill" if deficit else "healthy"
        snapshot_age = None if unknown else max(ages.values())
        report[name] = dict(target=target, ages=ages, unknown=unknown, status=status,
                            deficit=deficit, inventory=stock,
                            forecast=forecast(sample, name, count, target, snapshot_age))
    return dict(version=1, minute=now, projects=report)
