"""Read one project from a local export, preserving source positions for audit."""
import json

from metrics.memory import report as memory
from metrics.scorecard import scorecard


def require(ok):
    if not ok:
        raise ValueError("invalid audit export")


def key(row):
    return row["issue"], row["attempt"]


def load(path, project):
    with open(path, encoding="utf-8") as stream:
        projects = json.load(stream, object_pairs_hook=memory.unique_fields)
    require(isinstance(projects, dict) and project in projects)
    return projects[project]


def fields(row, required, optional=()):
    require(isinstance(row, dict) and set(required) <= row.keys() <= set(required).union(optional))


def validate(row):
    base = ("id", "kind", "issue", "attempt", "minute")
    if row["kind"] == "outcome":
        counts = ("repeat_questions", "repeat_investigations", "review_rework")
        fields(row, base, (*counts, "failed", "connected"))
        for name in counts:
            require(name not in row or memory.is_count(row[name]))
        for name in ("failed", "connected"):
            require(name not in row or type(row[name]) is bool)
    else:
        require(row["kind"] == "handoff")
        fields(row, (*base, "evidence", "writer"), ("recorded", "request", "delivered", "actions"))
        for name in ("recorded", "delivered"):
            require(name not in row or type(row[name]) is bool)
        if "request" in row:
            require(row["request"] is False or scorecard.is_name(row["request"]))
        actions = row.get("actions", [])
        require(isinstance(actions, list))
        for action in actions:
            fields(action, ("id", "minute", "change"), ("superseded", "check"))
            require(scorecard.is_name(action["id"]) and scorecard.is_name(action["change"]))
            require(memory.is_count(action["minute"]) and action["minute"] <= row["minute"])
            if "superseded" in action and action["superseded"] is not False:
                old = action["superseded"]
                fields(old, ("minute", "correction"))
                require(memory.is_count(old["minute"]) and old["minute"] < action["minute"])
                require(scorecard.is_name(old["correction"]) and old["correction"] != row["evidence"])
            if "check" in action:
                check = action["check"]
                fields(check, ("minute", "by", "retained"))
                require(scorecard.is_name(check["by"]) and type(check["retained"]) is bool)
                require(memory.is_count(check["minute"]) and
                        action["minute"] <= check["minute"] <= row["minute"])
    for name in ("id", "issue", "attempt", "evidence", "writer"):
        require(name not in row or scorecard.is_name(row[name]))


class RowError(ValueError):
    """Public diagnostic restricted to the array and position."""


def stream(project, label, validator, as_of):
    """Order by occurrence, with original array order breaking ties."""
    rows = project.get(label, [])
    require(isinstance(rows, list))
    seen, result = {}, []
    for number, raw in enumerate(rows, 1):
        try:
            require(isinstance(raw, dict))
            event = raw.copy()
            minute = event["minute"]
            captured = event.pop("captured", minute)
            require(memory.is_count(minute) and memory.is_count(captured) and captured >= minute)
            validator(event)
            if event["id"] in seen:
                require(raw == seen[event["id"]])
                continue
        except (ValueError, TypeError, KeyError):
            raise RowError(f"Invalid {label} row {number}.") from None
        seen[event["id"]] = raw
        if captured <= as_of:
            result.append((number, event))
    return sorted(result, key=lambda pair: pair[1]["minute"])


def first_acceptances(events):
    """Keep the first completed acceptance even if the issue subsequently reopens."""
    # Let the scorecard resolve stacks with positions as its clock. This also
    # orders acceptance, landing and reopening within a single minute.
    ordered = [dict(e, minute=i) for i, (_, e) in enumerate(events)]
    reached = scorecard.collect(ordered)[3]
    reopened, accepted = {}, {}
    for i in reversed(range(len(events))):
        _, e = events[i]
        issue = e["issue"]
        if e["kind"] == "reopened":
            reopened[issue] = i
        if e["kind"] != "accepted":
            continue
        names = e.get("changes", [issue + " unnamed"])
        if not all(c in reached for c in names):
            continue
        position = max([i] + [reached[c] for c in names])
        if position >= reopened.get(issue, len(events)):
            continue
        if issue not in accepted or position <= accepted[issue][0]:
            accepted[issue] = position, i, names
    return sorted(accepted.items(), key=lambda item: item[1][:2])
