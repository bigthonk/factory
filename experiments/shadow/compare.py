"""Compare two recorded decision streams for one queue snapshot. Reads files, prints a report."""
import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).parent
SNAPSHOT = {"id": str, "minute": int, "tasks": list}
TASK = {"issue": str, "blocked_by": list, "claims": list, "evidence": list}
COMMON = {"id": str, "snapshot": str, "minute": int, "issue": str, "kind": str}
DECISIONS = {
    "assign": dict(COMMON, worker=str, policy=str, budget=int, evidence=list),
    "defer": dict(COMMON, reason=str, evidence=list),
}


def check(record, fields, where):
    """Reject a record unless it has exactly the named fields with usable values."""
    if type(record) is not dict or set(record) != set(fields):
        raise ValueError(f"{where}: expected exactly the fields {', '.join(fields)}")
    for name, kind in fields.items():
        value = record[name]
        if type(value) is not kind or value == "" or (kind is int and value < 0):
            raise ValueError(f"{where}: unusable {name}")


def check_names(values, where):
    if not all(type(value) is str and value for value in values):
        raise ValueError(f"{where}: expected a list of nonempty strings")


def read_snapshot(snapshot):
    """Return the snapshot's tasks by issue."""
    check(snapshot, SNAPSHOT, "snapshot")
    tasks = {}
    for task in snapshot["tasks"]:
        check(task, TASK, "snapshot task")
        issue = task["issue"]
        for name in ("blocked_by", "claims", "evidence"):
            check_names(task[name], f"snapshot task {issue} {name}")
        if issue in tasks:
            raise ValueError(f"snapshot lists {issue} twice")
        tasks[issue] = task
    if not tasks:
        raise ValueError("snapshot has no tasks")
    return tasks


def read_stream(name, events, snapshot, tasks):
    """Return a stream's decisions by issue. Only assignments may repeat."""
    seen, decisions, last = {}, {}, snapshot["minute"]
    for event in events:
        kind = event.get("kind") if type(event) is dict else None
        if type(kind) is not str or kind not in DECISIONS:
            raise ValueError(f"{name}: expected an assign or defer decision")
        check(event, DECISIONS[kind], f"{name} {kind}")
        key, issue = event["id"], event["issue"]
        check_names(event["evidence"], f"{name} {key} evidence")
        if key in seen:
            if event != seen[key]:
                raise ValueError(f"{name}: conflicting decision ID {key}")
            continue
        seen[key] = event
        if event["snapshot"] != snapshot["id"]:
            raise ValueError(f"{name} {key}: decided from another snapshot")
        if issue not in tasks:
            raise ValueError(f"{name} {key}: {issue} is not in the snapshot")
        if event["minute"] < last:
            raise ValueError(f"{name} {key}: out of order or earlier than the snapshot")
        last = event["minute"]
        earlier = decisions.setdefault(issue, [])
        if earlier and (kind == "defer" or earlier[0]["kind"] == "defer"):
            raise ValueError(f"{name} {key}: a new decision on {issue} needs a new snapshot")
        earlier.append(event)
    return decisions


def outcome(decision):
    if decision is None:
        return "no decision"
    return "assign" if decision["kind"] == "assign" else "defer: " + decision["reason"]


def find_differences(existing, proposed, tolerance):
    """Yield (category, existing value, proposed value) for one issue."""
    if outcome(existing) != outcome(proposed):
        yield "eligibility", outcome(existing), outcome(proposed)
    if existing is None or proposed is None:
        return
    if existing["kind"] == proposed["kind"] == "assign":
        for category, field in (("ownership", "worker"), ("policy", "policy"), ("budget", "budget")):
            if existing[field] != proposed[field]:
                yield category, existing[field], proposed[field]
    if abs(existing["minute"] - proposed["minute"]) > tolerance:
        yield "timing", existing["minute"], proposed["minute"]


def find_flags(task, decisions):
    """Yield (flag, decision ID, detail) for one stream's decisions on one issue."""
    for position, decision in enumerate(decisions):
        key = decision["id"]
        if decision["kind"] == "assign":
            if task["claims"]:
                yield "duplicate claim", key, "snapshot claim by " + ", ".join(task["claims"])
            if position:
                yield "duplicate claim", key, "already assigned by " + decisions[0]["id"]
            if task["blocked_by"]:
                yield "missed blocker", key, "blocked by " + ", ".join(task["blocked_by"])
        unknown = [item for item in decision["evidence"] if item not in task["evidence"]]
        if not decision["evidence"]:
            yield "absent evidence", key, "nothing cited"
        elif unknown:
            yield "absent evidence", key, "not in snapshot: " + ", ".join(unknown)


def compare(snapshot, existing, proposed, tolerance=0):
    """Return a report. The first assignment of an issue is the one compared."""
    if type(tolerance) is not int or tolerance < 0:
        raise ValueError("tolerance must be a nonnegative integer")
    tasks = read_snapshot(snapshot)
    streams = {
        "existing": read_stream("existing", existing, snapshot, tasks),
        "proposed": read_stream("proposed", proposed, snapshot, tasks),
    }
    matching, undecided, differences, flags = [], [], [], []
    for issue, task in tasks.items():
        pair = [stream.get(issue, [None])[0] for stream in streams.values()]
        found = list(find_differences(*pair, tolerance))
        if pair == [None, None]:
            undecided.append(issue)
        elif not found:
            matching.append(issue)
        for category, before, after in found:
            differences.append(dict(issue=issue, category=category, existing=before, proposed=after))
        for name, stream in streams.items():
            for flag, key, detail in find_flags(task, stream.get(issue, [])):
                flags.append(dict(issue=issue, stream=name, flag=flag, decision=key, detail=detail))
    return dict(
        snapshot=snapshot["id"],
        tolerance=tolerance,
        issues=len(tasks),
        matching=matching,
        undecided=undecided,
        differences=differences,
        flags=flags,
    )


def needs_attention(report):
    return bool(report["undecided"] or report["differences"] or report["flags"])


def unique(pairs):
    """Build an object, refusing repeated keys because the last would silently win."""
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("repeated key in an object")
    return record


def parse(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique)


def load(path, lines=False):
    """Read one JSON document, or one per line, and name the file and line in any parse error."""
    place, rows = str(path), []
    try:
        with open(path, "rb") as stream:
            if not lines:
                return parse(stream.read())
            for number, line in enumerate(stream, 1):
                place = f"{path} line {number}"
                rows.append(parse(line))
        return rows
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{place}: {error}") from error


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Exit 0: every issue matches with no flags. 1: something needs review. 2: unusable input.",
    )
    parser.add_argument("--snapshot", default=HERE / "snapshot.json")
    parser.add_argument("--existing", default=HERE / "existing.jsonl")
    parser.add_argument("--proposed", default=HERE / "proposed-divergent.jsonl")
    parser.add_argument("--tolerance", type=int, default=0, help="minutes of timing difference to ignore")
    args = parser.parse_args()
    try:
        if Path(args.existing).resolve() == Path(args.proposed).resolve():
            raise ValueError("both streams come from the same file")
        streams = load(args.existing, lines=True), load(args.proposed, lines=True)
        report = compare(load(args.snapshot), *streams, args.tolerance)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"cannot compare: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 1 if needs_attention(report) else 0


if __name__ == "__main__":
    sys.exit(main())
