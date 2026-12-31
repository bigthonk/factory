"""Plan issue assignments from a snapshot. Dry run: prints a plan, launches nothing."""
import argparse
import json
import re
from collections import deque
from pathlib import Path

SAMPLE = Path(__file__).with_name("queue.json")
PATIENCE = 4


def unique(pairs):
    """Refuse repeated JSON keys, which would otherwise silently replace a limit or scope."""
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError(f"repeated key among {sorted(key for key, _ in pairs)}")
    return row


def fields(row, where, required, optional=()):
    """Reject misspelled or missing fields rather than guess at a safety limit."""
    if not isinstance(row, dict):
        raise ValueError(f"{where}: expected an object")
    missing = sorted(set(required) - set(row))
    unknown = sorted(set(row) - set(required) - set(optional))
    if missing or unknown:
        raise ValueError(f"{where}: missing fields {missing}, unknown fields {unknown}")


def integer(value, where, least=0):
    if type(value) is not int or value < least:
        raise ValueError(f"{where}: expected an integer of at least {least}")
    return value


def names(value, where):
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"{where}: expected a list of nonempty strings")
    return sorted(set(value))


def scope(value, where):
    """Turn repository paths into component tuples. The root "." becomes ()."""
    paths = set()
    for path in names(value, where):
        parts = tuple(part for part in path.split("/") if part not in ("", "."))
        absolute = path[0] == "/" or (parts and re.match("[A-Za-z]:", parts[0]))
        if path != path.strip() or absolute or ".." in parts or set(path) & set("\\*?[]{}\0"):
            raise ValueError(f"{where}: expected a plain path inside the repository, got {path!r}")
        paths.add(parts)
    return sorted(paths)


def by_issue(rows, where, required, optional=()):
    if not isinstance(rows, list):
        raise ValueError(f"{where}: expected a list")
    result = {}
    for row in rows:
        fields(row, where, required, optional)
        issue = names([row["issue"]], f"{where} issue")[0]
        if issue in result:
            raise ValueError(f"{where}: duplicate issue {issue!r}")
        result[issue] = dict(
            row,
            reads=scope(row["reads"], f"{issue} reads"),
            writes=scope(row["writes"], f"{issue} writes"),
        )
    return result


def load(snapshot):
    """Validate a snapshot without changing it."""
    fields(snapshot, "snapshot",
           ("capacity", "budget_remaining", "completed", "claims", "tasks"), ("patience",))
    integer(snapshot["capacity"], "capacity")
    integer(snapshot.get("patience", PATIENCE), "patience", 1)
    if snapshot["budget_remaining"] is not None:
        integer(snapshot["budget_remaining"], "budget_remaining")
    completed = set(names(snapshot["completed"], "completed"))
    claims = by_issue(snapshot["claims"], "claims", ("issue", "reads", "writes"))
    tasks = by_issue(snapshot["tasks"], "tasks",
                     ("issue", "priority", "requires", "reads", "writes", "estimate"), ("waited",))
    for issue in claims:
        if issue in completed:
            raise ValueError(f"claims: {issue!r} is both claimed and completed")
    for issue, task in tasks.items():
        if issue in completed:
            raise ValueError(f"tasks: {issue!r} is both queued and completed")
        integer(task["priority"], f"{issue} priority")
        task["waited"] = integer(task.get("waited", 0), f"{issue} waited")
        task["requires"] = names(task["requires"], f"{issue} requires")
        if task["estimate"] is not None:
            integer(task["estimate"], f"{issue} estimate")
    return tasks, claims, completed


def collision(a, b):
    """Describe the first overlap that involves a write, or return None."""
    for mine, theirs in (("writes", "writes"), ("writes", "reads"), ("reads", "writes")):
        for x in a[mine]:
            for y in b[theirs]:
                shared = min(len(x), len(y))
                if x[:shared] == y[:shared]:
                    return f"{mine} {'/'.join(x) or '.'}, which overlaps {theirs} {'/'.join(y) or '.'}"
    return None


def find_cycle(start, graph):
    """Return a shortest prerequisite path from start back to itself, or None."""
    came_from, queue = {}, deque([start])
    while queue:
        node = queue.popleft()
        for following in graph.get(node, ()):
            if following == start:
                path = [start]
                while node != start:
                    path.append(node)
                    node = came_from[node]
                return [start] + path[:0:-1] + [start]
            if following not in came_from:
                came_from[following] = node
                queue.append(following)
    return None


def reason(code, message, *issues):
    return {"code": code, "issues": list(issues), "message": message}


def plan(snapshot):
    """Return assignments and the reasons each remaining task was deferred.

    Scope, capacity and budget reasons appear only once a task is ready.
    """
    tasks, claims, completed = load(snapshot)
    patience = snapshot.get("patience", PATIENCE)
    budget = budget_left = snapshot["budget_remaining"]
    slots = max(0, snapshot["capacity"] - len(claims))
    # A claimed task is already running, so its prerequisites no longer hold it back.
    graph = {issue: [r for r in task["requires"] if r not in completed]
             for issue, task in tasks.items() if issue not in claims}

    def level(issue):
        return max(0, tasks[issue]["priority"] - tasks[issue]["waited"] // patience)

    def summary(issue):
        return {"issue": issue, "priority": tasks[issue]["priority"],
                "effective_priority": level(issue)}

    # Each holder is (reason code, description, issue, scopes).
    holders = [("conflicts_with_claim", "active claim", issue, claims[issue])
               for issue in sorted(claims)]
    assigned, deferred = [], []
    for issue in sorted(tasks, key=lambda i: (level(i), -tasks[i]["waited"], i)):
        task, reasons = tasks[issue], []
        waited, estimate = task["waited"], task["estimate"]
        if issue in claims:
            reasons.append(reason("already_claimed", "a worker already holds this issue", issue))
        else:
            cycle = find_cycle(issue, graph)
            if cycle:
                reasons.append(reason("cycle", "prerequisites form a cycle: " + " -> ".join(cycle),
                                      *cycle[:-1]))
            for needed in graph[issue]:
                if needed not in tasks and needed not in claims:
                    reasons.append(reason("missing_prerequisite",
                                          f"{needed} is not queued, claimed or completed", needed))
                elif not cycle or needed not in cycle:
                    state = "claimed" if needed in claims else "queued"
                    reasons.append(reason("waiting_on_prerequisite",
                                          f"{needed} is {state}, not completed", needed))
        ready = not reasons
        if ready:
            for code, description, holder, held in holders:
                overlap = collision(task, held)
                if overlap:
                    reasons.append(reason(code, f"{overlap} of {description} {holder}", holder))
            if not slots:
                reasons.append(reason("no_capacity", "every worker slot is in use"))
            if budget is not None and estimate is None:
                reasons.append(reason("unknown_estimate", "a limited budget needs an estimate"))
            elif budget is not None and estimate > budget_left:
                reasons.append(reason("over_budget",
                                      f"estimate {estimate} exceeds the {budget_left} left"))
        if not reasons:
            slots -= 1
            if budget is not None:
                budget_left -= estimate
            holders.append(("conflicts_with_assignment", "new assignment", issue, task))
            assigned.append(dict(summary(issue), estimate=estimate))
            continue
        if ready:
            # A task the whole budget cannot cover must not hold paths it cannot use.
            affordable = budget is None or (estimate is not None and estimate <= budget)
            if waited >= patience and affordable:
                holders.append(("held_for_waiting_task", "long-waiting task", issue, task))
            waited += 1
        deferred.append(dict(summary(issue), next_waited=waited, reasons=reasons))
    return {"dry_run": True, "assigned": assigned, "deferred": deferred,
            "slots_left": slots, "budget_left": budget_left}


def plan_intake(snapshot, minute, readings, *, row_limit, lookup_limit):
    """Preview one bounded pass over an authorized refill Snapshot.

    From the repository root run python3 -m doctest dispatcher/plan.py
    and python3 -m unittest discover -s dispatcher. This offline example
    uses the same ordered candidates as scheduling.idle.eligibility_replay.

    >>> from dispatcher.plan import plan_intake
    >>> from scheduling.idle.eligibility_replay import example
    >>> snapshot, _, readings = example()
    >>> result = plan_intake(snapshot, 60, readings, row_limit=36, lookup_limit=2)
    >>> [row["issue"] for row in result["assigned"]]
    ['work-24']
    >>> result["rows"], result["checks"], result["skipped_checks"], result["model_calls"]
    (36, 2, 34, 0)

    Use the inputs described in scheduling/refill/README.md. Supply the
    original export, priority-ordered resumes then backlog, current minute,
    trusted claim controls (including route authorization and reviewer
    independence), and free slots after external limits and reservations.
    Pass a fixed local Scope -> Reading map for that minute. A hold covers
    one account, provider, role and window across authorized projects.
    Keep inputs and results within one access boundary outside the checkout.
    Reports include attempt IDs. Refill's supplied order determines priority.
    This preview cannot verify attestations, reserve capacity, renew leases
    or dispatch. Each pass starts at the front with no saved holds or cursor.

    Full validation and inventory planning precede the candidate bounds.
    Each decision costs a row, including a final lookup_limit row when a
    fresh check would exceed the allowance. Only actual map probes count as
    checks. Confirmed holds can still be reused at zero remaining lookups.
    Missing evidence (None) leaves the affected work unassigned. A complete
    pass filled the slots or reached the end without gaps or unknowns.
    Inspect stop, gaps and decisions before interpreting an empty assignment.
    """
    # Refill itself imports this module for ordinary project plans.
    from scheduling.refill.intake import _candidates, _prepare, _scan
    from scheduling.resume_gate.gate import Gate

    integer(row_limit, "row limit")
    integer(lookup_limit, "lookup limit")
    prepared = _prepare(snapshot, minute)
    if readings is None:
        readings = {}
    checks = 0
    limited = False

    def check(scope):
        nonlocal checks, limited
        if checks == lookup_limit:
            limited = True
            return None
        checks += 1
        return readings.get(scope)

    def candidates():
        for row in _candidates(snapshot):
            yield row
            if limited:
                return

    result = _scan(prepared, candidates(), minute, check, Gate(), row_limit)
    decisions = result["decisions"]
    if limited:
        # Gate treats a withheld reading as unknown and consumes no slot.
        # Distinguish that last request from a real probe with missing data.
        decisions[-1]["reason"] = result["stop"] = "lookup_limit"
    elif result["stop"] == "limit":
        result["stop"] = "row_limit"
    complete = (result["stop"] in ("end", "filled")
                and all(row["reason"] != "unknown" for row in decisions))
    assigned = [row for row in decisions if row["reason"] == "eligible"]
    return dict(result, dry_run=True, rows=len(decisions), checks=checks, model_calls=0,
                complete=complete, assigned=assigned)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", nargs="?", type=Path, default=SAMPLE)
    args = parser.parse_args(argv)
    try:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"), object_pairs_hook=unique)
        output = json.dumps(plan(snapshot), indent=2)
    except (OSError, ValueError, RecursionError) as error:
        parser.error(str(error))
    print(output)


if __name__ == "__main__":
    main()
