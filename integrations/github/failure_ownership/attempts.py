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
    attempts = defaultdict(set)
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
            if ownership.positive(row.get("run_attempt")):
                attempts[run].add(row["run_attempt"])
                if isinstance(row.get("name"), str):
                    logical_jobs[run, row["run_attempt"], row["name"]].add(job_id)

    for run, numbers in sorted(attempts.items()):
        if len(numbers) != max(numbers):
            gaps.append(dict(run_id=run, reason="missing_run_attempt"))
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
    for job in inventory(workflow, gaps):
        ref = clusters.reference(job)
        metadata[job["job_id"]] = job
        # Never forward inline text, paths or other fields from the inventory.
        row = dict(ref, name=job["name"], kind=job["kind"], conclusion=job.get("conclusion"))
        if job["kind"] == "browser":
            tested = job.get("tested_revision")
            if not valid_sha(tested):
                gaps.append(dict(ref, reason="unknown_checkout"))
                continue
            row["revision"] = tested
            if row["conclusion"] == "failure":
                log, reason = read_log(directory, job)
                if reason:
                    gaps.append(dict(ref, reason=reason))
                    continue
                row.update(log=log, log_complete=True)
        jobs.append(row)

    # The original registry contract describes checked heads. Require explicit
    # review for checkouts before using its revision index on tested commits.
    if isinstance(registry, dict) and registry.get("revision_basis") != "tested_revision":
        registry = dict(registry, reviewed=False)
    complete = (workflow.get("complete") is True and bool(workflow["jobs"])
                and not any(g["reason"] == "missing_run_attempt" for g in gaps))
    export = dict(repository=repository, workflow_id=workflow_id, jobs=jobs, complete=complete)
    report = ownership.analyze(export, registry)
    report.update(repository=repository, workflow_id=workflow_id)
    for group in report["candidates"] + report["single_revision"]:
        group["tested_revisions"] = group.pop("revisions")
        for failure in group["failed_jobs"]:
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
    if gaps:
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
