"""Find candidate shared Playwright failures in one offline GitHub job export."""
import argparse
from collections import defaultdict
from dataclasses import asdict, dataclass
import hashlib
import json
import re
import sys


@dataclass(frozen=True, order=True)
class Signature:
    project: str
    suite: tuple
    test: str
    assertion: str
    locator: str
    expected: str
    file: str
    line: int
    column: int

    def describe(self, show_signatures):
        fields = asdict(self)
        if not show_signatures:
            # Even test names, selectors and filenames can contain private data.
            for key, value in fields.items():
                if isinstance(value, (str, tuple)):
                    data = json.dumps(value, ensure_ascii=True).encode()
                    fields[key] = hashlib.sha256(data).hexdigest()[:24]
        return fields


ANSI = re.compile(r"\x1b\[[0-9;]*m")
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z\s+")
# Include partial or projectless titles as boundaries, but not numbered
# setup messages or the HTML elements listed by strict-mode diagnostics.
BLOCK_START = re.compile(r"\d+\)\s+(?:\[|[^\s<].*:\d+:\d+\s+›)")
HEADER = re.compile(r"\d+\)\s+\[([^]]+)\] › (.+?):\d+:\d+ › (.+)")
EXPECT = re.compile(
    r"Error: (?:Timed out [\d.]+m?s waiting for )?"
    r"(expect\(locator\)\.(?:not\.)?to\w+\([^)]*\))(?: failed)?"
)
FRAME = re.compile(r"at (.+):([1-9][0-9]{0,8}):([1-9][0-9]{0,8})")


def parse_block(lines):
    """Require a numbered test, one locator assertion and its own source frame."""
    header = HEADER.fullmatch(lines[0])
    if not header:
        return None
    project, file, title = header.groups()
    file = file.replace("\\", "/")
    if ":" in file or any(part in ("", ".", "..") for part in file.split("/")):
        return None
    *suite, test = re.sub(r"\s+─+$", "", title).split(" › ")
    assertion = locator = expected = ""
    for line in lines[1:]:
        if line.startswith("Error:"):
            match = EXPECT.fullmatch(line)
            if assertion or not match:
                return None
            assertion = match[1]
        elif line.startswith("Locator:"):
            if not assertion or locator:
                return None
            locator = line[8:].strip()
        elif locator and re.match(r"Expected(?: \w+)?:", line):
            if expected:
                return None
            expected = line
        elif line.startswith("at "):
            frame = FRAME.fullmatch(line)
            if not frame or not (assertion and locator and test):
                return None
            path, row, col = frame.groups()
            path = path.replace("\\", "/")
            if path == file or (re.match(r"^(?:[A-Za-z]:)?/", path)
                                and path.endswith("/" + file)):
                return Signature(project, tuple(suite), test, assertion, locator,
                                 expected, file, int(row), int(col))
            return None
    return None


def failure_blocks(log):
    """Retries and multiple errors can share a test title, never a frame."""
    block = []
    in_error = in_locator = False
    for raw in log.splitlines():
        line = TIMESTAMP.sub("", ANSI.sub("", raw)).strip()
        if BLOCK_START.match(line):
            if block:
                yield block
            block = [line]
            in_error = in_locator = False
        elif block and line.startswith("Retry #"):
            yield block
            block = [block[0]]
            in_error = in_locator = False
        elif block:
            # Playwright prints these details between the locator and frame.
            if in_locator and (line == "Error: element(s) not found"
                               or line.startswith("Error: strict mode violation:")):
                continue
            if line.startswith("Error:"):
                if in_error:
                    yield block
                    block = [block[0]]
                in_error = True
                in_locator = False
            elif line.startswith("Locator:") and in_error:
                in_locator = True
            elif line.startswith("at "):
                in_locator = False
            block.append(line)
    if block:
        yield block


def unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError
    return record


def unique_jobs(rows):
    jobs = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError
        job_id = row.get("job_id")
        if type(job_id) is not int or job_id < 1:
            raise ValueError
        # Compare JSON types too, since True == 1 in Python.
        if (job_id in jobs
                and json.dumps(jobs[job_id], sort_keys=True) != json.dumps(row, sort_keys=True)):
            raise ValueError
        jobs[job_id] = row
    return [jobs[key] for key in sorted(jobs)]


def valid_metadata(job):
    return (all(type(job.get(key)) is int and job[key] > 0
                for key in ("run_id", "run_attempt"))
            and isinstance(job.get("revision"), str)
            and re.fullmatch("[0-9a-f]{40}", job["revision"])
            and isinstance(job.get("name"), str) and job["name"].strip()
            and job.get("kind") in ("browser", "aggregate"))


def reference(job):
    return {key: job[key] for key in ("run_id", "run_attempt", "job_id", "revision")}


def analyze(export, show_signatures=False):
    if not isinstance(export, dict) or not isinstance(export.get("jobs"), list):
        raise ValueError
    failures = defaultdict(list)
    successes = defaultdict(list)
    aggregates, gaps = [], []
    for job in unique_jobs(export["jobs"]):
        if not valid_metadata(job):
            gaps.append(dict(job_id=job["job_id"], reason="incomplete_metadata"))
            continue
        if job.get("conclusion") not in ("success", "failure"):
            gaps.append(dict(reference(job), reason="unsupported_conclusion"))
            continue
        if job["kind"] == "aggregate":
            if job["conclusion"] == "failure":
                aggregates.append(reference(job))
            continue
        if job["conclusion"] == "success":
            successes[job["run_id"], job["revision"], job["name"]].append(reference(job))
            continue
        if not isinstance(job.get("log"), str) or not job["log"].strip():
            gaps.append(dict(reference(job), reason="missing_log"))
            continue
        if job.get("log_complete") is not True:
            gaps.append(dict(reference(job), reason="unconfirmed_or_truncated_log"))
            continue
        signatures = {parse_block(block) for block in failure_blocks(job["log"])}
        if None in signatures or not signatures:
            gaps.append(dict(reference(job), reason="unsupported_or_partial_failure"))
            signatures.discard(None)
        for signature in signatures:
            failures[signature].append(job)

    candidates, isolated = [], []
    for signature, jobs in sorted(failures.items()):
        revisions = sorted({job["revision"] for job in jobs})
        observations = []
        for job in jobs:
            key = job["run_id"], job["revision"], job["name"]
            later = [ref for ref in successes[key] if ref["run_attempt"] > job["run_attempt"]]
            observations.append(dict(reference(job), later_successes=later))
        group = dict(signature=signature.describe(show_signatures),
                     revisions=revisions, failed_jobs=observations)
        (candidates if len(revisions) > 1 else isolated).append(group)
    inventory_complete = export.get("complete") is True
    return dict(inventory_complete=inventory_complete, gaps=gaps,
                coverage="complete" if inventory_complete and not gaps else "partial",
                candidates=candidates, single_revision=isolated,
                aggregate_failures=aggregates, cause="unknown", flakiness="unknown")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", help="local JSON file containing job metadata and inline logs")
    parser.add_argument("--show-signatures", action="store_true",
                        help="reveal potentially sensitive parsed fields for local inspection")
    args = parser.parse_args()
    try:
        with open(args.export, encoding="utf-8") as stream:
            result = analyze(json.load(stream, object_pairs_hook=unique_fields), args.show_signatures)
    except (OSError, ValueError, RecursionError):
        print("Cannot read or validate the job export.", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
