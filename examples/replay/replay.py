"""Summarize a synthetic stream. No external actions."""
import argparse
import json
from pathlib import Path

SAMPLE = Path(__file__).with_name("events.jsonl")


def replay(events, limit=5):
    if limit < 1:
        raise ValueError("limit must be positive")
    states, seen = {}, {}
    last = 0
    for event in events:
        key, issue = event["id"], event["issue"]
        if key in seen:
            if event != seen[key]:
                raise ValueError("conflicting event ID")
            continue
        seen[key] = event
        minute, kind = event["minute"], event["kind"]
        if type(minute) is not int or minute < last:
            raise ValueError("expected ordered, nonnegative minutes")
        last = minute
        if kind == "started" and issue not in states:
            states[issue] = dict(start=minute, reviews=0, state="working")
            continue
        row = states.get(issue)
        if not row or row["state"] == "landed":
            raise ValueError("event outside active issue")
        if kind == "passed":
            row["checks"] = "passed"
        elif kind == "review":
            row["reviews"] += 1
            row["state"] = "awaiting adjudication" if row["reviews"] >= limit else "in review"
        elif kind == "landed":
            row.update(state="landed", elapsed=minute - row["start"])
        else:
            raise ValueError("unexpected event")
    return states


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=5)
    args = parser.parse_args()
    with SAMPLE.open(encoding="utf-8") as stream:
        print(json.dumps(replay(map(json.loads, stream), args.limit), indent=2))
