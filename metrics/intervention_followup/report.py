"""Follow one landed repair through observed browser assertion executions."""
from collections import Counter, defaultdict
from graphlib import TopologicalSorter
import json

from integrations.github.failure_clusters.clusters import valid_metadata
from integrations.github.failure_ownership.ownership import scope
from integrations.github.rerun_comparison.compare import EXECUTED, git_id, observed, receipt
from metrics.verified.report import is_number, is_plain, is_time


IDENTITY = ("suite", "case", "assertion")


def check_access(value, repo, workflow):
    """One authorization for the whole export. Reject denials or mixed scopes."""
    if isinstance(value, dict):
        if (value.get("authorized", True) is not True or value.get("repository", repo) != repo
                or value.get("workflow_id", workflow) != workflow):
            raise ValueError
        for child in value.values():
            check_access(child, repo, workflow)
    elif isinstance(value, list):
        for child in value:
            check_access(child, repo, workflow)


def lineage(parents, repair):
    """Classify checkouts from all known parents. Missing edges aren't roots."""
    if not isinstance(parents, dict) or not git_id(repair):
        raise ValueError
    for commit, edges in parents.items():
        if not git_id(commit) or not isinstance(edges, list) or not all(map(git_id, edges)):
            raise ValueError
    if not parents.get(repair):
        raise ValueError
    base = parents[repair][0]
    classes = {}
    for commit in TopologicalSorter(parents).static_order():
        inherited = {classes[p] for p in parents.get(commit, [])}
        if commit == repair or "repaired" in inherited:
            classes[commit] = "repaired"
        elif commit == base:
            classes[commit] = "baseline"
        elif commit not in parents or "unknown" in inherited:
            classes[commit] = "unknown"
        elif "baseline" in inherited:
            classes[commit] = "baseline"
        else:
            classes[commit] = "outside"
    return classes


def observation(job, checkout, sources, target):
    if job is None:
        return "missing_run"
    if job["kind"] != "browser" or job["name"] != target["name"]:
        return "different_job"
    if job.get("conclusion") == "skipped":
        return "skipped_job"
    if job.get("tested_revision") != checkout:
        return "unconfirmed_checkout"
    if (job.get("status", "completed") != "completed"
            or job.get("conclusion") not in ("success", "failure")):
        return "unfinished_or_unsupported"
    source = sources.get(checkout)
    if source is None:
        return "unknown_definition"
    if source != target["source"]:
        return "changed_definition"
    proof = receipt(job)
    if not proof or not all(observed(proof.get(k)) for k in IDENTITY):
        return "missing_receipt"
    if any(proof[k] != target[k] for k in IDENTITY):
        return "different_assertion"
    case, result = proof.get("case_result"), proof.get("assertion_result")
    if "skipped" in (case, result):
        return "skipped_assertion"
    if case not in EXECUTED or result not in EXECUTED or (case == "passed" and result == "failed"):
        return "inconclusive_receipt"
    return result


def attempts(data, classes):
    """Bind one expected opportunity to at most one physical job."""
    sources, target = data["sources"], data["target"]
    if (not isinstance(sources, dict)
            or not all(git_id(k) and git_id(v) for k, v in sources.items())
            or not isinstance(target, dict) or not git_id(target.get("source"))
            or not all(observed(target.get(k)) for k in (*IDENTITY, "name"))
            or not isinstance(data["attempts"], list)):
        raise ValueError
    jobs, runs = {}, {}
    missing = set()
    numbers = defaultdict(dict)
    windows = {"before": [], "after": []}
    excluded = Counter()
    gaps = set()
    for entry in data["attempts"]:
        issue, at, checkout, job = entry["issue"], entry["at"], entry["checkout"], entry["job"]
        if not is_number(issue) or not is_time(at) or not git_id(checkout):
            raise ValueError
        row = dict(issue=issue, at=at, checkout=checkout, job_id=None)
        if job is None:
            key = issue, checkout, at
            if key in missing:
                continue
            missing.add(key)
        else:
            if (not isinstance(job, dict) or not valid_metadata(job) or not git_id(job["revision"])
                    or not is_number(job["job_id"])):
                raise ValueError
            run, attempt, jid = job["run_id"], job["run_attempt"], job["job_id"]
            if jid in jobs:
                if json.dumps(jobs[jid], sort_keys=True) != json.dumps(entry, sort_keys=True):
                    raise ValueError
                continue
            jobs[jid] = entry
            binding = issue, checkout, job["revision"]
            if runs.setdefault(run, binding) != binding or attempt in numbers[run]:
                raise ValueError
            numbers[run][attempt] = at
            row.update(job_id=jid, run_id=run, run_attempt=attempt)

        if not data["start"] <= at < data["end"]:
            excluded["outside_window"] += 1
            continue
        period = "before" if at < data["landed_at"] else "after"
        expected = "baseline" if period == "before" else "repaired"
        ancestry = classes.get(checkout, "unknown")
        if job and job.get("tested_revision") not in (None, checkout):
            row["result"] = "unconfirmed_checkout"
        elif ancestry == "unknown":
            row["result"] = "unknown_ancestry"
        elif ancestry != expected or checkout == data["repair"]:
            excluded["ineligible_revision"] += 1
            continue
        else:
            row["result"] = observation(job, checkout, sources, target)
        windows[period].append(row)

    for seen in numbers.values():
        if len(seen) != max(seen):
            gaps.add("missing_attempt")
        times = [seen[n] for n in sorted(seen)]
        if times != sorted(times):
            raise ValueError
    if data.get("complete") is not True:
        gaps.add("incomplete_inventory")
    return windows, dict(excluded), sorted(gaps)


def verified_issues(data):
    """Read a scoped metrics.verified report, keeping inadequate follow-up unknown."""
    report = data.get("verified")
    if report is None or data.get("independent") is not True:
        return {}, None, None
    repo = data["repository"]
    if set(report["repositories"]) != {repo} or not isinstance(report["issues"], list):
        raise ValueError
    summary = report["repositories"][repo]
    as_of, read, watched = report["as_of"], summary["read_at"], summary.get("observed_through")
    if (not is_time(as_of) or not is_time(read) or read > as_of
            or watched is not None and (not is_time(watched) or watched > read)):
        raise ValueError
    outcomes = {}
    for row in report["issues"]:
        issue, state = row["issue"], row["state"]
        if row["repository"] != repo or not is_number(issue) or issue in outcomes:
            raise ValueError
        at = row.get("accepted_at")
        if state == "accepted":
            recorded = row.get("evidence_recorded_at")
            if (not is_time(at) or at > read or not is_time(recorded) or recorded > as_of
                    or not is_plain(row.get("evidence")) or not isinstance(row.get("pulls"), list)
                    or not row["pulls"] or not all(map(is_number, row["pulls"]))):
                raise ValueError
        elif state not in ("unverified", "not_landed", "unclear") or at is not None:
            raise ValueError
        outcomes[issue] = "unknown" if state == "unclear" else at
    return outcomes, as_of, watched if data.get("outcomes_complete") is True else None


def downstream(starts, outcomes, watched, end):
    """Count each exposed issue once, only after the specified observation."""
    counts = Counter()
    rows = []
    for issue, start in sorted(starts.items()):
        at = outcomes.get(issue, "unknown")
        if at == "unknown":
            state = "unknown"
        elif at and at <= start:
            state = "already_accepted"
        elif at and at < end:
            state = "accepted"
        else:
            state = "no_acceptance_observed" if watched and watched >= end else "unknown"
        counts[state] += 1
        rows.append(dict(issue=issue, outcome=state))
    return dict(issues=rows, accepted=counts["accepted"], unknown=counts["unknown"],
                no_acceptance_observed=counts["no_acceptance_observed"],
                already_accepted=counts["already_accepted"])


def summarize(rows):
    rows.sort(key=lambda r: (r["at"], r["issue"], r["job_id"] or 0, r["checkout"]))
    executed = [r for r in rows if r["result"] in EXECUTED]
    issues = {r["issue"] for r in executed}
    failed = {r["issue"] for r in executed if r["result"] == "failed"}
    gaps = Counter(r["result"] for r in rows if r["result"] not in EXECUTED)
    runs = {r["run_id"] for r in executed}
    return dict(expected=len(rows), executions=len(executed), tasks=sorted(issues),
                affected_tasks=sorted(failed), failures=sum(r["result"] == "failed" for r in executed),
                reruns=len(executed) - len(runs), gaps=dict(gaps), observations=rows)


def analyze(data):
    if not isinstance(data, dict) or data.get("authorized") is not True or not scope(data):
        raise ValueError
    check_access(data, *scope(data))
    if (not all(is_time(data[k]) for k in ("start", "landed_at", "end"))
            or not data["start"] < data["landed_at"] < data["end"]):
        raise ValueError
    classes = lineage(data["parents"], data["repair"])
    windows, excluded, gaps = attempts(data, classes)
    before, after = (summarize(windows[k]) for k in ("before", "after"))
    outcomes, as_of, watched = verified_issues(data)
    for period, end in ((before, data["landed_at"]), (after, data["end"])):
        starts = {}
        for row in period["observations"]:
            if row["result"] in EXECUTED:
                starts.setdefault(row["issue"], row["at"])
        period["downstream"] = downstream(starts, outcomes, watched, end)

    blocked = {issue: data["landed_at"] for issue in before["affected_tasks"]}
    follow_up = downstream(blocked, outcomes, watched, data["end"])
    follow_up["rechecked"] = sorted(blocked.keys() & set(after["tasks"]))
    recurrence = "unknown"
    if before["failures"] and after["failures"]:
        recurrence = "observed"
    elif before["failures"] and after["executions"] and not after["gaps"] and not gaps:
        recurrence = "no_observed_recurrence"
    return dict(repository=data["repository"], workflow_id=data["workflow_id"],
                repair=data["repair"], start=data["start"], landed_at=data["landed_at"],
                end=data["end"], before=before, after=after, previously_blocked=follow_up,
                verified_as_of=as_of, outcomes_through=watched,
                excluded=excluded, inventory_gaps=gaps, recurrence=recurrence,
                causal_effect="unknown")
