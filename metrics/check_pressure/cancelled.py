"""Explain missing landing checks using local post-merge inventories and cancellations."""
import argparse
from collections import defaultdict
import json
import sys

from integrations.github.failure_origin.origin import valid_sha
from integrations.github.failure_ownership import ownership
from metrics.verified import post_merge, report, revalidate


def cancellation_index(exports):
    """A run can be cancelled before any jobs are visible."""
    index = defaultdict(dict)
    for export in exports:
        scope = ownership.scope(export)
        rows = export.get("cancellations", [])
        if not isinstance(rows, list):
            raise ValueError
        for row in rows:
            run, number = row["run_id"], row["run_attempt"]
            if (not report.is_number(run) or not report.is_number(number)
                    or ownership.scope({**export, **row}) != scope
                    or not valid_sha(row["revision"])
                    or not report.is_plain(row["branch"]) or not report.is_plain(row["event"])
                    or (row.get("cancelled_at") is not None and not report.is_time(row["cancelled_at"]))):
                raise ValueError
            attempts = index[scope, run]
            if attempts.setdefault(number, row) != row:
                raise ValueError
    return index


def exact_push(row, branch, revision):
    return (row.get("event") == "push" and row.get("branch") == branch
            and row["revision"] == revision)


def cancelled_job(job, check, branch, landing):
    # A job cancelled in the queue may never have had a checkout or finish time.
    end = job.get("completed_at")
    return (job.get("conclusion") == "cancelled" and job.get("status", "completed") == "completed"
            and exact_push(job, branch, landing["revision"]) and job["kind"] == check["kind"]
            and job.get("tested_revision") in (None, landing["revision"])
            and (end is None or (report.is_time(end) and end >= landing["landed_at"])))


def explain(check, name, landing, branch, jobs, cancellations):
    """Keep #412's current verdict separate from observations about earlier work."""
    history = {item["run_attempt"]: item for item in check["attempts"]}
    gaps = list(check["gaps"])
    attempts = []
    last_cancellation = None
    for number in sorted(jobs.keys() | cancellations.keys()):
        batch = jobs.get(number, {})
        job = batch.get(name)
        item = dict(history.get(number, dict(run_attempt=number, outcome="job_unobserved")))
        if job and cancelled_job(job, check, branch, landing):
            item = dict(run_attempt=number, job_id=job["job_id"], outcome="cancelled_job",
                        completed_at=job.get("completed_at"))
        end = item.get("completed_at")
        if last_cancellation and end and end < last_cancellation:
            gaps.append("inconsistent_cancellation_order")
        cancellation = cancellations.get(number)
        if cancellation:
            at = cancellation.get("cancelled_at")
            if (not exact_push(cancellation, branch, landing["revision"])
                    or (at and at < landing["landed_at"])):
                item["cancellation_gap"] = "unmatched_cancellation"
            else:
                item.update(run_cancelled=True, cancelled_at=at)
                if at:
                    if (end and end > at) or (last_cancellation and at < last_cancellation):
                        gaps.append("inconsistent_cancellation_order")
                    if item["outcome"] == "success" and end < at:
                        item["before_cancellation"] = True
                    last_cancellation = at
        attempts.append(item)

    # The jobs-only verifier cannot see a new attempt with no jobs yet.
    if cancellations and max(cancellations) > max(jobs, default=0):
        gaps.append("cancellation_without_inventory_attempt")
    if any("cancellation_gap" in item for item in attempts):
        gaps.append("unmatched_cancellation")

    if not attempts:
        evidence = "run_unobserved"
    elif check["state"] == "failure":
        evidence = "failed"
    elif check["state"] == "success" and not gaps:
        last = attempts[-1]
        if last["run_attempt"] > 1:
            evidence = "verified_rerun"
        elif last.get("before_cancellation"):
            evidence = "before_cancellation"
        else:
            evidence = "passed"
    else:
        evidence = attempts[-1]["outcome"]
        if evidence in ("success", "failure"):
            evidence = "unknown"
    return dict(check, attempts=attempts, gaps=list(dict.fromkeys(gaps)), evidence=evidence)


def build(checkpoint, selection, exports):
    verified = post_merge.build(checkpoint, selection, exports)
    branch = checkpoint["snapshot"][""]["items"]["default_branch"]
    workflows = revalidate.workflow_index(exports)
    cancellations = cancellation_index(exports)
    result = dict(repository=verified["repository"], post_merge_counts=verified["counts"], issues=[])
    for claim, landing in zip(selection["claims"], verified["issues"]):
        issue = {key: landing.get(key) for key in ("issue", "pull", "via", "revision", "landed_at")}
        issue.update(post_merge_state=landing["state"], post_merge_reason=landing.get("reason"),
                     covered=None, missing=None)
        result["issues"].append(issue)
        checks = landing["checks"]
        if not checks:
            continue
        covered, missing = [], []
        for index, check in enumerate(checks):
            required = claim["required"][index]
            scope = result["repository"], check["workflow_id"]
            runs, _ = workflows.get(scope, ({}, False))
            run = check["run_id"]
            row = explain(check, required["name"], landing, branch,
                          runs.get(run, {}), cancellations.get((scope, run), {}))
            row["required_index"] = index
            if row["state"] == "success" and not row["gaps"]:
                covered.append(row)
            else:
                missing.append(row)
        issue.update(covered=covered, missing=missing)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint")
    parser.add_argument("selection")
    parser.add_argument("workflows", nargs="*")
    args = parser.parse_args()
    try:
        result = build(ownership.read(args.checkpoint), ownership.read(args.selection),
                       [ownership.read(path) for path in args.workflows])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, IndexError):
        print("Cannot read or validate landing inputs.", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
