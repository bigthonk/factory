"""Diagnose required checks from frozen Actions and policy exports, offline."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

from metrics.check_pressure.pressure import PENDING, mapping
from metrics.ci_usage.ci_usage import (
    ExportError, collect_jobs, index_export, label, number, timestamp,
)


def array(value):
    if not isinstance(value, list):
        raise ExportError("expected an array")
    return value


def validate_holds(item):
    for field in ("approval_required", "concurrency_blocked"):
        if item.get(field) is not None and type(item[field]) is not bool:
            raise ExportError("expected a boolean hold flag")


def inventory(actions):
    """Keep empty runs and distinguish a zero count from unreadable job pages."""
    start, end = timestamp(actions["start"]), timestamp(actions["end"])
    if start >= end:
        raise ExportError("invalid export window")
    array(actions["attempts"])
    _, attempts = index_export(actions)
    details = {}
    identities = {}
    links = {}
    for item in actions["attempts"]:
        validate_holds(item)
        array(item.get("pages", []))
        key = item["repository"], item["run_id"], item["run_attempt"]
        extra = {k: item.get(k) for k in ("status", "approval_required", "concurrency_blocked")}
        if details.setdefault(key, extra) != extra:
            raise ExportError("conflicting run evidence")
        identities[key[:2]] = attempts[key][0][:3]
        if item.get("check_suite_id") is not None:
            bind(links, key[0], key[1], number(item["check_suite_id"]))

    runs = defaultdict(list)
    seen = {}
    for key, (meta, pages) in sorted(attempts.items()):
        repo, run, attempt = key
        workflow, pr, sha, requested = meta
        if not start <= requested < end:
            continue
        warnings = []
        for page in pages:
            for job in array(page["jobs"]):
                validate_holds(job)
        jobs, _ = collect_jobs(key, sha, pages, seen, warnings.append)
        for job in jobs.values():
            if (job.get("repository", repo) != repo or job.get("pr", pr) != pr
                    or job.get("workflow", workflow) != workflow):
                raise ExportError("job metadata conflicts with run")
        # The usage report warns even for an explicitly empty page.
        complete = all(w == "no jobs observed" for w in warnings)
        runs[repo, pr, sha, workflow].append(
            dict(run_id=run, attempt=attempt, jobs=jobs, complete=complete, **details[key]))
    return runs, identities, links


def bind(links, repo, run, suite):
    """Require one consistent link in either direction across the export."""
    if (links.setdefault((repo, "run", run), suite) != suite
            or links.setdefault((repo, "suite", suite), run) != run):
        raise ExportError("conflicting run and suite IDs")


def policy(snapshot, identities, links):
    """Index suite evidence separately from the trusted required contexts."""
    array(snapshot["heads"])
    heads, _ = mapping(snapshot)
    suites = defaultdict(list)
    filtered = set()
    seen = {}
    for head in snapshot["heads"]:
        repo, pr = head["repository"], head["pr"]
        for field in ("merge_sha", "previous_merge_sha"):
            if head.get(field) is not None:
                label(head[field])
        previous = head.get("previous_merge_sha")
        if previous and previous in (head["head_sha"], head.get("merge_sha")):
            raise ExportError("superseded revision is still current")
        for item in array(head.get("path_filtered", [])):
            if item.get("repository", repo) != repo or number(item.get("pr", pr)) != pr:
                raise ExportError("filter does not belong to PR")
            filtered.add((repo, pr, label(item["head_sha"]), label(item["workflow"])))
        if head.get("suites") is None:
            continue
        for suite in array(head["suites"]):
            validate_holds(suite)
            key = repo, number(suite["id"])
            sha, workflow = label(suite["head_sha"]), label(suite["workflow"])
            if suite.get("repository", repo) != repo or number(suite.get("pr", pr)) != pr:
                raise ExportError("suite does not belong to PR")
            if key in seen:
                if seen[key] != (pr, suite):
                    raise ExportError("conflicting suite identity")
                continue
            seen[key] = pr, suite
            if suite.get("run_id") is not None:
                bind(links, repo, number(suite["run_id"]), suite["id"])
            run = links.get((repo, "suite", suite["id"]))
            if run is not None:
                identity = identities.get((repo, run))
                if identity and identity != (workflow, pr, sha):
                    raise ExportError("suite does not belong to run")
            suites[repo, pr, sha, workflow].append(dict(suite, run_id=run))
    return heads, suites, filtered


def diagnosis(state, reason, next_check, **evidence):
    return dict(state=state, reason=reason, next_check=next_check, **evidence)


def waiting(item, job=False):
    """A queue alone proves neither a concurrency lock nor runner scarcity."""
    status = item.get("status")
    if not isinstance(status, str) or status not in PENDING - {"in_progress"}:
        return diagnosis("unknown", "no confirmed wait",
                         "Inspect the run timeline and any skipped or renamed jobs.")
    approval = item.get("approval_required") is True
    locked = item.get("concurrency_blocked") is True
    idle = item.get("eligible_idle_runners") if job else None
    unavailable = idle is not None and number(idle, 0) == 0 and status == "queued"
    if sum((approval, locked, unavailable)) > 1:
        return diagnosis("unknown", "conflicting wait evidence",
                         "Compare the approval, concurrency and runner snapshots at one instant.")
    if approval:
        return diagnosis("awaiting_approval", "approval required",
                         "Inspect pending workflow or environment approvals on this run.")
    if locked:
        return diagnosis("concurrency_queue", "concurrency limit reached",
                         "Check which active run holds this concurrency group.")
    if unavailable:
        return diagnosis("unavailable_runner", "no idle eligible runner",
                         "Check online capacity and group access for every requested label.")
    return diagnosis("unknown", "pending without a confirmed cause",
                     "Check dependencies, approvals, concurrency and eligible runner capacity.")


def job_result(job, completed):
    conclusion = job.get("conclusion")
    status = job.get("status")
    finished = isinstance(conclusion, str) and bool(conclusion.strip())
    started = job.get("started_at") is not None or status == "in_progress"
    held = job.get("approval_required") or job.get("concurrency_blocked")
    if ((finished and status in PENDING) or (started and status in PENDING - {"in_progress"})
            or (held and (started or finished))
            or (completed and (status in PENDING or (started and not finished)))):
        return diagnosis("unknown", "conflicting job lifecycle evidence",
                         "Verify the job, run and linked suite status on the same attempt.")
    if finished:
        return diagnosis("completed", "job has a conclusion",
                         "Inspect the job conclusion and any annotations.", conclusion=conclusion)
    if job.get("completed_at") is not None or job.get("status") == "completed":
        return diagnosis("unknown", "completion without a conclusion",
                         "Refresh the job conclusion for this attempt.")
    if job.get("started_at") is not None:
        try:
            timestamp(job["started_at"])
        except ExportError:
            return diagnosis("unknown", "invalid start time", "Verify the attempt timestamps.")
    if started:
        return diagnosis("started", "job started", "Inspect the active job steps.")
    return waiting(job, job=True)


def explain(name, attempts, suites, filtered, actions_complete, suites_complete, unmapped):
    run_ids = {a["run_id"] for a in attempts}
    evidence = dict(run_ids=sorted(run_ids), suite_ids=sorted(s["id"] for s in suites))
    if unmapped:
        return diagnosis("unknown", "workflow run has no established PR",
                         "Verify the PR association for each unmapped run on this SHA.",
                         unmapped_run_ids=sorted({a["run_id"] for a in unmapped}), **evidence)
    if not actions_complete or any(not a["complete"] for a in attempts):
        return diagnosis("unknown", "incomplete run or job coverage",
                         "Verify Actions read access and all attempt-specific job pages.", **evidence)
    keys = {(r["run_id"], r["attempt"]) for r in attempts}
    if any(n > 1 and (run, n - 1) not in keys for run, n in keys):
        return diagnosis("unknown", "missing earlier attempt",
                         "Include all attempts for this workflow in the export window.", **evidence)
    if filtered and (attempts or suites):
        return diagnosis("unknown", "filter evidence conflicts with activity",
                         "Compare the trigger event and paths on this revision.", **evidence)

    # Inventory is ordered by run and attempt. A suite describes the latest attempt.
    latest_runs = {a["run_id"]: dict(a) for a in attempts}
    for suite in suites:
        item = latest_runs.get(suite["run_id"])
        if item is None:
            if suite["run_id"] is not None:
                return diagnosis("unknown", "suite references a missing run",
                                 "Verify the linked run is readable and inside the window.", **evidence)
            if attempts:
                return diagnosis("unknown", "suite has no established run",
                                 "Verify the suite to run association and job pages.", **evidence)
            continue
        if (suite.get("status") and item["status"] and
                (suite["status"] == "completed") != (item["status"] == "completed")):
            return diagnosis("unknown", "suite and run disagree on completion",
                             "Refresh both records for the same revision.", **evidence)
        for field in ("approval_required", "concurrency_blocked"):
            if item[field] is None:
                item[field] = suite.get(field)
            elif suite.get(field) is not None and suite[field] != item[field]:
                return diagnosis("unknown", "suite and run disagree on wait",
                                 "Refresh approval and concurrency evidence together.", **evidence)
    for item in latest_runs.values():
        if item["status"] == "completed" and (item["approval_required"] or item["concurrency_blocked"]):
            return diagnosis("unknown", "completed run still reports a hold",
                             "Refresh workflow status and hold evidence together.", **evidence)

    matches = [(a, j) for a in attempts for j in a["jobs"].values() if j["name"] == name]
    if matches:
        # Like check_pressure, retain siblings omitted from a partial retry.
        latest = max(a["attempt"] for a, _ in matches)
        selected = [(a, j) for a, j in matches if a["attempt"] == latest]
        if len({a["run_id"] for a, _ in matches}) != 1 or len(selected) != 1:
            return diagnosis("unknown", "ambiguous job",
                             "Compare run IDs and matrix names with the required producer.", **evidence)
        attempt, job = selected[0]
        run = attempt["run_id"]
        if any((r != run or a["attempt"] > latest) and a["status"] != "completed"
               for r, a in latest_runs.items()):
            return diagnosis("unknown", "another run or retry may produce this job",
                             "Refresh job pages after pending attempts finish.", **evidence)
        labels = job.get("labels")
        linked = [s for s in suites if s["run_id"] == run]
        completed = (latest_runs[run]["status"] == "completed"
                     or any(s.get("status") == "completed" for s in linked))
        return dict(job_result(job, completed), run_id=run, run_attempt=latest, job_id=job["id"],
                    suite_ids=sorted(s["id"] for s in linked),
                    labels=sorted(set(map(label, array(labels)))) if labels is not None else [])

    if not suites_complete:
        return diagnosis("unknown", "incomplete check suite coverage",
                         "Verify Checks read access and all suite pages on this SHA.", **evidence)
    if len(run_ids) > 1 or len(suites) > 1:
        return diagnosis("unknown", "ambiguous workflow evidence",
                         "Verify the suite to run association and exact workflow identity.", **evidence)
    if attempts or suites:
        item = next(iter(latest_runs.values())) if attempts else suites[0]
        if attempts and item.get("status") == "completed":
            return diagnosis("absent", "workflow completed without this job",
                             "Compare the exact required name with matrix expansion and job conditions.",
                             **evidence)
        return dict(waiting(item), **evidence)
    if filtered:
        return diagnosis("absent", "excluded by path filter",
                         "Compare changed paths with workflow path filters and required policy.",
                         **evidence)
    return diagnosis("absent", "no workflow run or suite in the window",
                     "Check the trigger event, branch and path filters and workflow enablement.",
                     **evidence)


def collect(actions, snapshot, checks=None):
    runs, identities, links = inventory(actions)
    heads, suites, filtered = policy(snapshot, identities, links)
    # Suite pages cover the whole revision, including optional workflows.
    linked_suites = defaultdict(set)
    for (repo, pr, sha, _), attempts in runs.items():
        for attempt in attempts:
            suite_id = links.get((repo, "run", attempt["run_id"]))
            if suite_id is not None:
                linked_suites[repo, pr, sha].add(suite_id)
    result = []
    for head in snapshot["heads"]:
        repo, pr = head["repository"], head["pr"]
        sha, required = heads[repo, pr]
        merge = head.get("merge_sha")
        if checks:
            target = sha if checks == "head" else label(merge)
            contexts = None if required is None else [
                dict(workflow=w, name=n) for w, n in sorted(required)]
            result.append(dict(repository=repo, pr=pr, head_sha=target, required=contexts))
            continue

        for ref, revision in (("head", sha), ("merge", merge)):
            row = dict(repository=repo, pr=pr, ref=ref, sha=revision)
            if not revision:
                result.append(dict(row, **diagnosis(
                    "unknown", "missing merge SHA", "Refresh the test merge ref for this PR.")))
                continue
            if required is None:
                result.append(dict(row, **diagnosis(
                    "unknown", "unknown policy", "Read the applicable required check policy.")))
                continue
            if not required:
                result.append(dict(row, **diagnosis(
                    "none_required", "policy lists no required checks",
                    "No required checks to inspect for this revision.")))
            observed = {s["id"] for s in head.get("suites") or [] if s["head_sha"] == revision}
            covered = (head.get("suites_complete") is True and head.get("suites") is not None
                       and linked_suites[repo, pr, revision] <= observed)
            for workflow, name in sorted(required):
                key = repo, pr, revision, workflow
                complete = actions.get("complete") is True
                detail = explain(name, runs[key], suites[key], key in filtered, complete, covered,
                                 runs[repo, None, revision, workflow])
                result.append(dict(row, workflow=workflow, name=name, suites_complete=covered, **detail))
        previous = head.get("previous_merge_sha")
        if previous and merge:
            result.append(dict(repository=repo, pr=pr, ref="previous_merge", sha=previous,
                               replacement=merge, **diagnosis(
                                   "superseded", "merge ref replaced",
                                   "Ignore results here and inspect the current merge SHA.")))
    return {"heads" if checks else "diagnoses": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("actions", type=Path)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--checks", choices=("head", "merge"),
                        help="emit the check_pressure mapping for one revision per PR")
    args = parser.parse_args()
    try:
        actions, snapshot = (json.loads(p.read_text(encoding="utf-8"))
                             for p in (args.actions, args.snapshot))
        result = collect(actions, snapshot, args.checks)
    except ExportError as error:
        parser.error(str(error))
    except (OSError, ValueError, OverflowError, KeyError, AttributeError, TypeError):
        parser.error("unreadable or malformed export, see README")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
