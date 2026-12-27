"""Compare one tested PR merge with exported main attempts, offline."""
import argparse
from collections import defaultdict
import json
import re
import sys

from integrations.github.failure_clusters import clusters


CONCLUSIONS = ("success", "failure", "cancelled", "skipped", "neutral", "timed_out",
               "action_required", "stale", "startup_failure")


def valid_sha(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{40}", value) is not None


def mainline(export, gaps):
    """Walk only verified first-parent edges, then report oldest first."""
    base, head, merge, start = (export.get(k) for k in ("base", "head", "merge", "start"))
    parents = export.get("parents", {})
    if (not all(map(valid_sha, (base, head, merge, start)))
            or len({base, head, merge}) != 3 or not isinstance(parents, dict)):
        raise ValueError
    if parents.get(merge) != [base, head]:
        gaps.append(dict(reason="unverified_merge_parents"))
        return []

    history = []
    seen = {merge, head}
    revision = base
    while True:
        if revision in seen:
            raise ValueError
        history.append(revision)
        seen.add(revision)
        if revision == start:
            break
        edges = parents.get(revision)
        if not edges:
            gaps.append(dict(reason="incomplete_ancestry", revision=revision))
            break
        if not isinstance(edges, list) or not valid_sha(edges[0]):
            raise ValueError
        revision = edges[0]
    return history[::-1]


def attempts(export, history, root, gaps):
    """Keep every browser attempt, including successes and out-of-window jobs."""
    by_revision = defaultdict(list)
    rows = []
    window = []
    run_keys = {}
    numbers = defaultdict(set)
    names = set()
    ancestors = set(history)
    for job in clusters.unique_jobs(export["jobs"]):
        tested, target = job.get("tested_revision"), job.get("target")
        outside = (target == "main" and valid_sha(tested)
                   and tested == job.get("revision") and tested not in ancestors)
        if not outside:
            window.append(job)
        if not clusters.valid_metadata(job) or job["kind"] != "browser":
            continue  # The cluster report records metadata gaps inside the window.
        ref = clusters.reference(job)
        run, number, job_id = ref["run_id"], ref["run_attempt"], ref["job_id"]
        outcome = job.get("conclusion")
        row = dict(ref, link=f"{root}/actions/runs/{run}/job/{job_id}",
                   conclusion=outcome if outcome in CONCLUSIONS else "unknown",
                   tested_revision=tested if valid_sha(tested) else None,
                   target=target if target in ("pr", "main") else "unknown")
        rows.append(row)
        if row["target"] != "unknown" and row["tested_revision"]:
            key = (target, job["revision"], tested)
            if run_keys.setdefault(run, key) != key:
                raise ValueError
        if outside:
            row["excluded"] = "outside_verified_ancestry"
            continue
        names.add(job["name"])
        if len(names) > 1 or number in numbers[run]:
            raise ValueError
        numbers[run].add(number)

        if target == "pr" and job["revision"] == export["head"] and tested == export["merge"]:
            by_revision[tested].append(job)
        elif target == "main" and job["revision"] == tested:
            by_revision[tested].append(job)
        else:
            row["excluded"] = "unverified_checkout"
            gaps.append(dict(reason=row["excluded"], job_id=job_id))
    for run, seen in numbers.items():
        if len(seen) != max(seen):
            gaps.append(dict(reason="missing_run_attempt", run_id=run))
    return rows, by_revision, window


def controls(export, history, by_revision, gaps):
    """Only comparable test sources can corroborate a parsed PR assertion."""
    sources = export.get("sources", {})
    if not isinstance(sources, dict):
        raise ValueError
    merge = export["merge"]
    source = sources.get(merge)
    if not by_revision[merge]:
        gaps.append(dict(reason="missing_pr_attempt", revision=merge))
    if not valid_sha(source):
        gaps.append(dict(reason="missing_test_source", revision=merge))

    comparable = {}
    for revision in history:
        jobs = by_revision[revision]
        if not jobs:
            gaps.append(dict(reason="missing_main_attempt", revision=revision))
            continue
        if not valid_sha(sources.get(revision)):
            gaps.append(dict(reason="missing_test_source", revision=revision))
        elif valid_sha(source):
            if sources[revision] != source:
                gaps.append(dict(reason="changed_test_source", revision=revision))
            else:
                comparable[revision] = [job["job_id"] for job in jobs]
        for job in jobs:
            if job.get("suite_complete") is not True:
                gaps.append(dict(reason="unconfirmed_test_coverage", job_id=job["job_id"]))
    return comparable


def analyze(export):
    if not isinstance(export, dict) or not isinstance(export.get("jobs"), list):
        raise ValueError
    repo = export.get("repository")
    if not isinstance(repo, str) or not re.fullmatch(
            r"[A-Za-z0-9-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repo):
        raise ValueError
    root = f"https://github.com/{repo}"
    gaps = []
    history = mainline(export, gaps)
    rows, by_revision, window = attempts(export, history, root, gaps)
    report = clusters.analyze(dict(jobs=window, complete=export.get("complete")))
    gaps.extend(report["gaps"])
    if not report["inventory_complete"]:
        gaps.append(dict(reason="incomplete_inventory"))
    comparable = controls(export, history, by_revision, gaps)
    pr_ids = {job["job_id"] for job in by_revision[export["merge"]]}
    observations = []
    # Join by job identity inside each full-signature group. Display digests
    # are deliberately lossy and must never serve as matching keys.
    for group in report["candidates"] + report["single_revision"]:
        failed = {job["job_id"] for job in group["failed_jobs"]}
        pr_failures = sorted(failed & pr_ids)
        if not pr_failures:
            continue
        matches = []
        for revision, ids in comparable.items():
            matching = sorted(failed.intersection(ids))
            if matching:
                matches.append(dict(revision=revision, job_ids=matching,
                                    link=f"{root}/commit/{revision}"))
        status = "inconclusive" if gaps else "branch_only"
        if matches:
            status = "pre_existing"
        on_base = any(m["revision"] == export["base"] for m in matches)
        observations.append(dict(
            signature=group["signature"], pr_failure_job_ids=pr_failures,
            observation=status, main_matches=matches,
            first_observed_main_failure=matches[0]["revision"] if matches else None,
            observed_on_base=on_base if on_base or not gaps else None,
        ))
    return dict(repository=repo, start=export["start"],
                base=export["base"], head=export["head"], merge=export["merge"],
                mainline=history, attempts=rows, observations=observations,
                coverage="partial" if gaps else "complete", gaps=gaps,
                confidence_limit="Exported attempts only. The first match may follow earlier failures.",
                cause="unknown", flakiness="unknown", required_checks_waived=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", help="local JSON job export with revision evidence")
    args = parser.parse_args()
    try:
        with open(args.export, encoding="utf-8") as stream:
            result = analyze(json.load(stream, object_pairs_hook=clusters.unique_fields))
    except (OSError, ValueError, RecursionError):
        print("Cannot read or validate the failure origin export.", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
