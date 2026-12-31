"""Rank shared assertion failures in saved, sanitized GraphQL check records."""

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

from integrations.github.failure_clusters.clusters import unique_fields
from integrations.github.failure_origin.origin import valid_sha
from metrics.check_pressure.pressure import mapping, optional_time
from metrics.ci_usage.ci_usage import label, number


def commit(value):
    return valid_sha(value) and value != "0" * 40


def verified_checkout(row, parents):
    head, base, tested = (row.get(k) for k in ("head_sha", "base_sha", "tested_revision"))
    return (commit(head) and commit(tested) and
            (tested == head or (commit(base) and len({head, base, tested}) == 3
                                and parents.get(tested) == [base, head])))


def index_checks(rows, repository):
    """Deduplicate deliveries before selecting the last attempt of each job."""
    if not isinstance(rows, list):
        raise ValueError
    jobs, runs, attempts, latest = {}, {}, {}, {}
    run_attempts = defaultdict(set)
    for row in rows:
        if row.get("repository", repository) != repository:
            raise ValueError
        row = dict(row, repository=repository)
        job, run, attempt = (number(row[k]) for k in ("job_id", "run_id", "run_attempt"))
        identity = number(row["pr"]), row.get("head_sha")
        if runs.setdefault(run, identity) != identity:
            raise ValueError
        if jobs.setdefault(job, row) != row:
            raise ValueError
        key = run, label(row["checkRun"]["name"])
        if attempts.setdefault((key, attempt), job) != job:
            raise ValueError
        run_attempts[run].add(attempt)
        latest[key] = max(latest.get(key, (0, 0)), (attempt, job))
    missing = sorted(run for run, numbers in run_attempts.items() if len(numbers) < max(numbers))
    return jobs, latest, missing


def signature(node):
    """Only the exporter's sanitized assertion is eligible, never raw messages."""
    path = node.get("path")
    failure = node.get("normalized_failure")
    location = node.get("location")
    start = location.get("start") if isinstance(location, dict) else None
    if (not isinstance(path, str) or not path.strip() or "\\" in path or ":" in path
            or any(part in ("", ".", "..") for part in path.split("/"))
            or not isinstance(start, dict) or not isinstance(failure, str)
            or not failure.strip()):
        return None
    line, column = start.get("line"), start.get("column")
    if (type(line) is not int or line < 1 or
            (column is not None and (type(column) is not int or column < 1))):
        return None
    if re.fullmatch(r"(?:process (?:completed|failed) with )?exit(?:ed)?(?: with)?"
                    r"(?: code| status)?[ :=]*-?\d+\.?", failure.strip(), re.I):
        return None
    return path, line, column, failure.strip()


def assertions(connection, gaps):
    if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list):
        gaps.add("missing annotations")
        return set()
    nodes = connection["nodes"]
    total = connection.get("totalCount")
    page = connection.get("pageInfo") or {}
    if (type(total) is not int or total != len(nodes) or page.get("hasNextPage")
            or page.get("hasPreviousPage")):
        gaps.add("incomplete annotations")
    matches = set()
    for node in nodes:
        if isinstance(node, dict) and node.get("annotationLevel") in ("NOTICE", "WARNING"):
            continue
        if isinstance(node, dict) and node.get("annotationLevel") == "FAILURE":
            key = signature(node)
            if key:
                matches.add(key)
                continue
        gaps.add("missing assertion detail")
    if not matches:
        gaps.add("missing assertion detail")
    return matches


def summarize(key, evidence):
    path, line, column, failure = key
    current = [e for e in evidence if e["state"] == "current"]
    heads = {e["pr"] for e in current}  # Exactly one mapped head per PR.
    known = [e for e in evidence if e["completed_at"]]
    first = min(known, key=lambda e: e["completed_at"], default=None)
    return dict(path=path, line=line, column=column, normalized_failure=failure,
                affected_heads=len(heads), current_prs=sorted(heads),
                current_bases=sorted({e["base_sha"] for e in current if e["base_sha"]}),
                earliest_known=first, evidence=evidence)


def job_link(repository, run, job):
    return f"https://github.com/{repository}/actions/runs/{run}/job/{job}"


def report(data):
    repo = data["repository"]
    if (not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repo)
            or repo.split("/")[1] in (".", "..")):
        raise ValueError
    heads, _ = mapping(data)
    if any(owner != repo or not commit(sha) for (owner, _), (sha, _) in heads.items()):
        raise ValueError
    jobs, latest, missing = index_checks(data["checks"], repo)
    groups = defaultdict(list)
    gaps, seen = [], set()
    failures = detailed = 0
    if data.get("complete") is not True:
        gaps.append(dict(reason="incomplete inventory"))
    if not heads:
        gaps.append(dict(reason="no mapped heads"))
    for run in missing:
        gaps.append(dict(run_id=run, reason="missing run attempt"))

    for job, row in sorted(jobs.items()):
        pr, run, attempt = row["pr"], row["run_id"], row["run_attempt"]
        check = row["checkRun"]
        url = job_link(repo, run, job)
        last_attempt, last_job = latest[run, check["name"]]
        reasons = set()
        head = heads.get((repo, pr))
        if not head:
            reasons.add("unmapped PR")
            state = "unmapped"
        elif head[0] != row.get("head_sha"):
            state = "superseded"
        else:
            seen.add(pr)
            state = "current" if last_attempt == attempt else "retried"

        conclusion = check.get("conclusion")
        verified = verified_checkout(row, data.get("parents", {}))
        if not verified:
            reasons.add("unverified checkout")
        if conclusion == "FAILURE":
            failures += 1
            keys = assertions(check.get("annotations"), reasons)
            if not verified:
                keys.clear()
            base = row.get("base_sha")
            if not commit(base):
                reasons.add("unknown base")
                base = None
            when = optional_time(check.get("completedAt"))
            if not when:
                reasons.add("missing completion time")
            if keys:
                detailed += 1
                evidence = dict(pr=pr, head_sha=row["head_sha"], base_sha=base,
                                tested_revision=row["tested_revision"], state=state,
                                run_id=run, run_attempt=attempt, job_id=job, url=url,
                                completed_at=when.isoformat() if when else None)
                if last_attempt > attempt:
                    outcome = jobs[last_job]["checkRun"].get("conclusion")
                    evidence["latest"] = dict(run_attempt=last_attempt, conclusion=outcome,
                                              url=job_link(repo, run, last_job))
                for key in keys:
                    groups[key].append(evidence)
        elif conclusion not in ("SUCCESS", "NEUTRAL", "SKIPPED", "TIMED_OUT"):
            reasons.add("unresolved check")
        for reason in sorted(reasons):
            gaps.append(dict(pr=pr, job_id=job, url=url, reason=reason))

    for _, pr in sorted(heads):
        if pr not in seen:
            gaps.append(dict(pr=pr, reason="no checks on current head"))
    matches = [summarize(k, v) for k, v in groups.items()]
    matches.sort(key=lambda m: (-m["affected_heads"], m["path"], m["line"],
                                m["column"] or 0, m["normalized_failure"]))
    coverage = dict(complete=not gaps, mapped_heads=len(heads), heads_with_checks=len(seen),
                    unique_jobs=len(jobs), failed_jobs=failures, with_assertions=detailed)
    return dict(repository=repo, coverage=coverage, gaps=gaps, observed_matches=matches,
                common_cause="unverified")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.export.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
        result = report(data)
    except (OSError, ValueError, OverflowError, KeyError, AttributeError, TypeError, RecursionError):
        parser.error("unreadable or malformed input, see README")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
