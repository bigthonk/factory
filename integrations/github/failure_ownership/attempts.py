"""Route shared failures from an offline workflow inventory and per-job text files."""
import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

from integrations.github.failure_clusters import clusters
from integrations.github.failure_origin.origin import valid_sha
from integrations.github.failure_ownership import ownership


def read_log(directory, job):
    """Only open the file identified by validated metadata from the inventory."""
    if job.get("log_complete") is not True:
        return None, "unconfirmed_or_truncated_log"
    name = "{run_id}-{run_attempt}-{job_id}-{tested_revision}.txt".format(**job)
    path = directory / name
    try:
        expected = path.lstat()
        if not stat.S_ISREG(expected.st_mode):
            return None, "unavailable_log"
        with open(path, "rb", opener=no_follow) as stream:
            # Check the opened file even on systems without O_NOFOLLOW.
            if not os.path.samestat(expected, os.fstat(stream.fileno())):
                return None, "unavailable_log"
            data = stream.read()
        if hashlib.sha256(data).hexdigest() != job.get("log_sha256"):
            return None, "unverified_log_digest"
        return data.decode("utf-8-sig"), None
    except (OSError, UnicodeError):
        return None, "unavailable_log"


def no_follow(path, flags):
    # A FIFO substituted between lstat and open must not block the reader.
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def inventory(workflow, gaps):
    """Reject ambiguous deliveries and contradictory checked heads within a run."""
    jobs = {}
    conflicts = set()
    heads = defaultdict(set)
    logical_jobs = defaultdict(set)
    for row in workflow["jobs"]:
        if not isinstance(row, dict) or not ownership.positive(row.get("job_id")):
            raise ValueError
        job_id = row["job_id"]
        if job_id in jobs:
            # As in clusters.unique_jobs, True and 1 are different deliveries.
            if json.dumps(jobs[job_id], sort_keys=True) != json.dumps(row, sort_keys=True):
                conflicts.add(job_id)
        jobs[job_id] = row
        run = row.get("run_id")
        if ownership.positive(run):
            if valid_sha(row.get("revision")):
                heads[run].add(row["revision"])
            if ownership.positive(row.get("run_attempt")) and isinstance(row.get("name"), str):
                logical_jobs[run, row["run_attempt"], row["name"]].add(job_id)

    for job_id, job in sorted(jobs.items()):
        if job_id in conflicts:
            gaps.append(dict(job_id=job_id, reason="conflicting_job"))
        elif ownership.scope({**workflow, **job}) != ownership.scope(workflow):
            gaps.append(dict(job_id=job_id, reason="job_scope_mismatch"))
        elif not clusters.valid_metadata(job):
            gaps.append(dict(job_id=job_id, reason="incomplete_metadata"))
        elif len(heads[job["run_id"]]) != 1:
            gaps.append(dict(job_id=job_id, reason="conflicting_run_head"))
        elif len(logical_jobs[job["run_id"], job["run_attempt"], job["name"]]) > 1:
            gaps.append(dict(job_id=job_id, reason="ambiguous_attempt"))
        else:
            yield job


def missing_ranges(numbers, last):
    """Inclusive gaps, without expanding a potentially huge attempt number."""
    ranges = []
    start = 1
    for number in sorted(numbers):
        if number > start:
            ranges.append([start, number - 1])
        start = number + 1
    if start <= last:
        ranges.append([start, last])
    return ranges


def chronology(groups, last_attempt, first_assertions, gaps, root):
    """Keep job outcomes even when the log cannot supply an assertion."""
    # Unassignable gaps can affect any history. Registry gaps affect routing only.
    uncertain_runs = {gap.get("run_id") for gap in gaps}
    histories = []
    failed_jobs = 0
    for (run, tested, name), jobs in sorted(groups.items()):
        records = []
        first = None
        for job in sorted(jobs, key=lambda j: j["run_attempt"]):
            ref = clusters.reference(job)
            add_links(ref, root, job)
            outcome = job.get("conclusion")
            ref["outcome"] = outcome if outcome in ("success", "failure") else "unknown"
            if outcome == "failure":
                failed_jobs += 1
                ref["first_assertion"] = first_assertions.get(job["job_id"])
                if first is None:
                    first = job["job_id"]
            records.append(ref)
        missing = missing_ranges([j["run_attempt"] for j in jobs], last_attempt[run])
        complete = not missing and None not in uncertain_runs and run not in uncertain_runs
        histories.append(dict(
            run_id=run, tested_revision=tested,
            name_digest=hashlib.sha256(json.dumps(name).encode()).hexdigest()[:24],
            coverage="complete" if complete else "unknown",
            missing_attempt_ranges=missing, attempts=records,
            first_failure_job_id=first,
            latest_job_id=records[-1]["job_id"], latest_outcome=records[-1]["outcome"],
        ))
    complete = histories and not gaps and all(h["coverage"] == "complete" for h in histories)
    return dict(coverage="complete" if complete else "unknown",
                failed_jobs=failed_jobs, histories=histories)


def analyze(workflow, directory, registry=None):
    if not isinstance(workflow, dict) or not isinstance(workflow.get("jobs"), list):
        raise ValueError
    scope = ownership.scope(workflow)
    if not scope:
        raise ValueError
    repository, workflow_id = scope
    root = f"https://github.com/{repository}"
    jobs, gaps = [], []
    metadata = {}
    numbers = defaultdict(set)
    groups = defaultdict(list)
    first_assertions = {}
    for job in inventory(workflow, gaps):
        ref = clusters.reference(job)
        metadata[job["job_id"]] = job
        numbers[job["run_id"]].add(job["run_attempt"])
        # Never forward inline text, paths or other fields from the inventory.
        row = dict(ref, name=job["name"], kind=job["kind"], conclusion=job.get("conclusion"))
        if job["kind"] == "browser":
            tested = job.get("tested_revision")
            if not valid_sha(tested):
                gaps.append(dict(ref, reason="unknown_checkout"))
                continue
            groups[job["run_id"], tested, job["name"]].append(job)
            row["revision"] = tested
            if row["conclusion"] == "failure":
                log, reason = read_log(directory, job)
                if reason:
                    gaps.append(dict(ref, reason=reason))
                    continue
                # Cluster groups are sorted by signature, not by log position.
                block = next(clusters.failure_blocks(log), None)
                signature = clusters.parse_block(block) if block else None
                if signature:
                    first_assertions[job["job_id"]] = signature.describe(show_signatures=False)
                row.update(log=log, log_complete=True)
        jobs.append(row)

    if workflow.get("complete") is not True or not workflow["jobs"]:
        gaps.append(dict(reason="incomplete_inventory"))
    last_attempt = {run: max(values) for run, values in numbers.items()}
    for run, last in sorted(last_attempt.items()):
        missing = missing_ranges(numbers[run], last)
        if missing:
            gaps.append(dict(run_id=run, reason="missing_run_attempt",
                             missing_attempt_ranges=missing))

    # The original registry contract describes checked heads. Require explicit
    # review for checkouts before using its revision index on tested commits.
    if isinstance(registry, dict) and registry.get("revision_basis") != "tested_revision":
        registry = dict(registry, reviewed=False)
    complete = not any(g["reason"] in ("missing_run_attempt", "incomplete_inventory") for g in gaps)
    export = dict(repository=repository, workflow_id=workflow_id, jobs=jobs, complete=complete)
    report = ownership.analyze(export, registry)
    report.update(repository=repository, workflow_id=workflow_id)
    for group in report["candidates"] + report["single_revision"]:
        group["tested_revisions"] = group.pop("revisions")
        for failure in group["failed_jobs"]:
            failure["later_successes"].sort(key=lambda j: j["run_attempt"])
            for ref in [failure] + failure["later_successes"]:
                add_links(ref, root, metadata[ref["job_id"]])
            if failure["owner"]:
                issue = failure["owner"].split("#")[1]
                failure["issue_url"] = f"{root}/issues/{issue}"
    for gap in gaps:
        gap.update(ownership.local(gap["reason"]))
    report["gaps"].extend(gaps)
    for ref in report["aggregate_failures"] + report["gaps"]:
        if "revision" in ref:
            add_links(ref, root, metadata[ref["job_id"]])
    report["chronology"] = chronology(groups, last_attempt, first_assertions, report["gaps"], root)
    if report["chronology"]["coverage"] == "unknown":
        report["coverage"] = "partial"
    if report["candidates"]:
        report["shared_failure"] = "observed"
    else:
        report["shared_failure"] = "no_match" if report["coverage"] == "complete" else "unknown"
    return report


def add_links(ref, root, job):
    ref.pop("revision", None)  # A later success can appear in multiple groups.
    run = f"{root}/actions/runs/{ref['run_id']}"
    ref.update(head_sha=job["revision"], job_url=f"{run}/job/{ref['job_id']}",
               attempt_url=f"{run}/attempts/{ref['run_attempt']}")
    if job["kind"] == "browser" and valid_sha(job.get("tested_revision")):
        ref["tested_revision"] = job["tested_revision"]
        ref["commit_url"] = f"{root}/commit/{job['tested_revision']}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", type=Path, help="workflow inventory beside the exported logs")
    parser.add_argument("registry", nargs="?", help="reviewed ownership by tested revision")
    args = parser.parse_args()
    try:
        result = analyze(ownership.read(args.workflow), args.workflow.parent,
                         ownership.read(args.registry) if args.registry else None)
    except (OSError, ValueError, RecursionError):
        print("Cannot read or validate attempt inputs.", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
