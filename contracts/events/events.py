"""Validate Factory v1 JSON Lines and emit unique events in source order."""
import argparse
import json
import re
import sys
from pathlib import Path

MAX_INT = 2**53 - 1
KINDS = ("started", "passed", "review", "landed")
FIELDS = {"version", "id", "seq", "issue", "attempt", "revision", "kind",
          "event_ms", "ingest_ms"}


def unique_keys(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate JSON key")
    return row


def require_id(row, key):
    value = row.get(key)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._:-]+", value):
        raise ValueError(f"invalid or missing {key}")


def require_int(row, key, minimum=0):
    value = row.get(key)
    if type(value) is not int or not minimum <= value <= MAX_INT:
        raise ValueError(f"invalid or missing {key}")


def check_fields(row):
    if type(row.get("version")) is not int or row["version"] != 1:
        raise ValueError("expected version 1")
    for key in row.keys() - FIELDS:
        if not re.fullmatch(r"x_[A-Za-z0-9_]+", key) or not isinstance(row[key], str):
            raise ValueError("unknown field or invalid extension")
        row[key].encode("utf-8")  # Reject escaped, unpaired surrogates.
    require_id(row, "attempt")
    require_int(row, "seq", 1)
    require_int(row, "event_ms")
    if "ingest_ms" in row:
        require_int(row, "ingest_ms", row["event_ms"])
    if row["kind"] == "started":
        if "revision" in row:
            raise ValueError("started cannot name a revision")
    else:
        require_id(row, "revision")


def migrate(row, seq):
    """Map one first-seen starter observation into a synthetic v1 stream."""
    issue = row["issue"]
    event = dict(version=1, id=row["id"], issue=issue, attempt=issue + ":1",
                 kind=row["kind"], seq=seq, event_ms=row["minute"] * 60_000)
    if row["kind"] != "started":
        event["revision"] = issue + ":r1"
    return event


def check_history(events):
    active = {}
    attempts = set()
    revisions = {}
    last_ms = {}
    for line, row in events:
        issue, attempt = row["issue"], row["attempt"]
        if row["event_ms"] < last_ms.get(issue, 0):
            raise ValueError(f"line {line}: event time went backwards for issue")
        last_ms[issue] = row["event_ms"]
        if issue in active and active[issue] is None:
            raise ValueError(f"line {line}: issue already landed")
        if row["kind"] == "started":
            if attempt in attempts:
                raise ValueError(f"line {line}: reused attempt ID")
            attempts.add(attempt)
            active[issue] = attempt
        else:
            if active.get(issue) != attempt:
                raise ValueError(f"line {line}: expected active attempt for issue")
            if revisions.setdefault(row["revision"], attempt) != attempt:
                raise ValueError(f"line {line}: conflicting revision ID")
            if row["kind"] == "landed":
                active[issue] = None


def validate(lines, *, starter=False):
    """Read binary lines. Return a whole validated history or raise ValueError."""
    seen = {}
    sequences = set()
    events = []
    last_minute = 0
    for line, raw in enumerate(lines, 1):
        try:
            row = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
            if not isinstance(row, dict):
                raise ValueError("expected JSON object")
            require_id(row, "id")
            require_id(row, "issue")
            if row.get("kind") not in KINDS:
                raise ValueError("invalid or missing kind")
            if starter:
                if row.keys() != {"id", "issue", "minute", "kind"}:
                    raise ValueError("expected starter fields")
                require_int(row, "minute")
            else:
                check_fields(row)

            # Check types before comparing. In Python, True == 1 == 1.0.
            if row["id"] in seen:
                if seen[row["id"]] != row:
                    raise ValueError("conflicting event ID")
                continue
            seen[row["id"]] = row
            if starter:
                if row["minute"] < last_minute:
                    raise ValueError("expected ordered starter minutes")
                last_minute = row["minute"]
                row = migrate(row, len(seen))
                check_fields(row)
            if row["seq"] in sequences:
                raise ValueError("conflicting sequence number")
            sequences.add(row["seq"])
            events.append((line, row))
        except (ValueError, RecursionError) as exc:
            raise ValueError(f"line {line}: {exc}") from exc

    if not events:
        raise ValueError("empty stream")
    events.sort(key=lambda item: item[1]["seq"])
    check_history(events)
    return [row for _, row in events]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help="input stream")
    parser.add_argument("--migrate", action="store_true", help="read starter format")
    args = parser.parse_args()
    try:
        with args.path.open("rb") as stream:
            events = validate(stream, starter=args.migrate)
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    for event in events:
        print(json.dumps(event, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
