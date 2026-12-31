"""Inspect authorized holds in parallel without changing ownership."""
import argparse
import json
import os
from threading import Thread
from time import monotonic

from dispatcher.plan import fields, integer, unique
from . import observe

MAX_ENTRIES = 32
MAX_ACCESSES = 256
ENTRY_MS = 1000
TOTAL_MS = 5000


class AccessLimit(Exception):
    """Do not let the observer downgrade a budget stop to partial evidence."""


class DeadlineExpired(Exception):
    """Unlike TimeoutError, this bypasses the observer's OSError handlers."""


def roster(path):
    raw, _ = observe.read(path, private=True, binary=True)
    lines = raw.removesuffix(b"\n").split(b"\n")
    if not raw.strip() or len(lines) > MAX_ENTRIES:
        raise ValueError("invalid roster size")
    return lines


def inspect(line, now):
    entry = json.loads(line.decode("utf-8"), object_pairs_hook=unique)
    fields(entry, "entry", ("workspace", "owner", "attempt", "generation"), ("common",))
    for key in ("workspace", "owner", "common"):
        if key in entry:
            path = entry[key]
            if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
                    or path != os.path.normpath(path) or "\0" in path):
                raise ValueError("expected absolute physical path")
            path.encode("utf-8")
    return observe.observe(now=now, batch_keys=True, **entry)


class Read(Thread):
    """One daemon per bounded input. A stuck filesystem call cannot block peers."""

    def __init__(self, deadline, function, *args):
        super().__init__(daemon=True)
        self.deadline = deadline
        self.function = function
        self.args = args
        self.remaining = MAX_ACCESSES
        self.result = None
        if monotonic() < deadline:
            try:
                self.start()
            except RuntimeError:
                self.result = dict(status="reader_unavailable")

    def check(self):
        if monotonic() >= self.deadline:
            raise DeadlineExpired
        if not self.remaining:
            raise AccessLimit
        self.remaining -= 1

    def run(self):
        observe.before_access.set(self.check)
        try:
            result = self.function(*self.args)
        except DeadlineExpired:
            return  # finish() reports timeout for any unpublished result.
        except AccessLimit:
            result = dict(status="read_limit")
        except (ValueError, TypeError, OSError, RecursionError, OverflowError):
            result = dict(status="invalid_input")
        if monotonic() < self.deadline:
            self.result = result

    def finish(self):
        if self.ident is not None:
            self.join(max(0, self.deadline - monotonic()))
        return self.result or dict(status="timeout")


def distinct(reports):
    """Prefer confirmed progress coverage to a partial read of the same workspace."""
    def coverage(report):
        return (report.get("last_progress") is not None, report.get("evidence") == "empty",
                report.get("ci") == "running", "_job" in report)

    best = {}
    for report in reports:
        workspace = report.get("_workspace")
        if workspace is not None and (
                workspace not in best or coverage(report) > coverage(best[workspace])):
            best[workspace] = report
    for report in reports:
        workspace = report.pop("_workspace", None)
        if workspace is not None and best[workspace] is not report:
            yield dict(status="duplicate_workspace")
        else:
            yield report


def batch(path, now, entry_ms=ENTRY_MS, total_ms=TOTAL_MS):
    integer(now, "minute")
    if (integer(entry_ms, "entry", 1) > ENTRY_MS
            or integer(total_ms, "total", 1) > TOTAL_MS):
        raise ValueError("invalid time budget")
    deadline = monotonic() + total_ms / 1000
    lines = Read(deadline, roster, path).finish()
    if not isinstance(lines, list):
        raise ValueError("roster unavailable")

    reads = [Read(min(deadline, monotonic() + entry_ms / 1000), inspect, line, now)
             for line in lines]
    ranked, empty, missing = [], [], []
    waits, unidentified = {}, []
    reports = [read.finish() for read in reads]
    for number, report in enumerate(distinct(reports), 1):
        job = report.pop("_job", None)
        if job is not None:
            waits.setdefault(job, []).append(number)
        elif report.get("ci") == "running":
            unidentified.append(number)

        row = dict(line=number, **report)
        if report.get("last_progress") is not None:
            ranked.append(row)
        elif report.get("evidence") == "empty":
            empty.append(row)
        else:
            missing.append(row)

    # Stable ties follow roster order. Stage entry is never a progress event.
    for group in (ranked, empty):
        group.sort(key=lambda row: -row["quiet_minutes"])
    return dict(ranked=ranked, empty=empty, missing=missing,
                shared_ci=[group for group in waits.values() if len(group) > 1],
                unidentified_ci=unidentified, keep_all_holds=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster", required=True, help="private JSON Lines file")
    parser.add_argument("--minute", required=True, type=int, help="current Unix minute")
    parser.add_argument("--entry-ms", type=int, default=ENTRY_MS)
    parser.add_argument("--total-ms", type=int, default=TOTAL_MS)
    args = parser.parse_args()
    try:
        result = batch(args.roster, args.minute, args.entry_ms, args.total_ms)
    except ValueError:
        parser.error("invalid or unavailable private roster, minute or time budget")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
