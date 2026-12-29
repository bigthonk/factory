"""Place PR heads that showed a repaired assertion relative to the repair on main."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from integrations.github.failure_clusters.clusters import unique_fields
from integrations.github.failure_origin.origin import valid_sha
from metrics.check_pressure import annotations
from metrics.check_pressure.annotations import commit
from metrics.check_pressure.pressure import mapping, optional_time
from metrics.ci_usage.ci_usage import label, number

# Worst first. A PR takes the worst state among its deciding observations.
STATES = ("failing_descendant", "unknown_ancestry", "pre_fix_head", "no_current_result", "cleared")
BY_TREE = dict(contains="failing_descendant", unknown="unknown_ancestry", lacks="pre_fix_head")
STEPS = dict(
    update_then_verify=(
        "The tested tree lacks the repair commit, so a rerun of this checkout tests the same tree "
        "without it. Bring the repair into the tested tree under your own process, then read "
        "the checks of the new checkout together with its saved parents."),
    confirm_repair_on_main=(
        "The tested tree lacks the repair commit, and the saved main results for this job name do "
        "not establish a pass on a tree containing it. Save that main result before relying on the "
        "repair. Do not rerun this checkout."),
    await_current_checks=(
        "This job has no finished result that decides the current head. Wait for the PR's own "
        "check. Earlier heads, stale checkouts and the main pass do not count."),
    investigate_recurrence=(
        "The tested tree contains the repair and the same assertion failed. The main pass does "
        "not cover this head. Compare this job with the passing main job and the head's own "
        "changes before any rerun."),
    compare_changed_test=(
        "The tested tree contains the repair, but its copy of the file differs from the repaired "
        "version, so the same position may be different code. Compare the two versions before "
        "attributing this failure to the repaired assertion."),
    collect_parents=(
        "The tested tree cannot be placed relative to the repair. Save the missing checkout or "
        "parent evidence from records you may already read, then run this report again. Until "
        "then neither a rerun nor a branch update is supported by evidence."),
    inspect_latest_result=(
        "The latest result of this job on the current head did not pass and did not report the "
        "repaired assertion at its saved position. Inspect that job. The assertion may have "
        "moved if same_file_failures lists other positions."),
    none="The PR's own latest result for this job passed. Nothing is left to verify here.",
)


def edges(*maps):
    """Combine saved parent lists. Each list must be the commit's full ordered parents."""
    graph = {}
    for parents in maps:
        if not isinstance(parents, dict):
            raise ValueError
        for child, listed in parents.items():
            if (not commit(child) or not isinstance(listed, list) or child in listed
                    or not all(map(commit, listed)) or len(set(listed)) != len(listed)
                    or graph.setdefault(child, listed) != listed):
                raise ValueError
    return graph


def ancestors(graph, start):
    seen, stack = set(), list(graph.get(start, []))
    while stack:
        revision = stack.pop()
        if revision not in seen:
            seen.add(revision)
            stack.extend(graph.get(revision, []))
    return seen


def place(tested, graph, repair, before):
    """Only a walk that ends in known ancestors of the repair or in roots proves absence."""
    seen, stack, missing = set(), [tested], set()
    while stack:
        revision = stack.pop()
        if revision == repair:
            return "contains", []
        if revision in seen or revision in before:
            continue
        seen.add(revision)
        if revision in graph:
            stack.extend(graph[revision])
        else:
            missing.add(revision)
    return ("unknown", sorted(missing)) if missing else ("lacks", [])


def file_identity(blob, fixed, prior, tree):
    if blob and blob == fixed:
        return "repaired"
    if blob and blob == prior:
        return "prior"
    if blob and fixed and (prior or tree == "contains"):
        return "changed"
    return "unknown"


def main_results(rows, repo, placed):
    """A name passed on main only if every saved result on a repaired tree succeeded."""
    if not isinstance(rows, list):
        raise ValueError
    jobs, attempts, latest = {}, {}, {}
    for row in rows:
        job, run, attempt = (number(row[k]) for k in ("job_id", "run_id", "run_attempt"))
        key = run, label(row["checkRun"]["name"])
        if jobs.setdefault(job, row) != row or attempts.setdefault((key, attempt), job) != job:
            raise ValueError
        latest[key] = max(latest.get(key, (0, 0)), (attempt, job))
    results, repaired = [], defaultdict(list)
    for (run, name), (attempt, job) in sorted(latest.items()):
        tested = jobs[job].get("tested_revision")
        tree = placed(tested)[0] if commit(tested) else "unknown"
        conclusion = jobs[job]["checkRun"].get("conclusion")
        results.append(dict(name=name, run_id=run, run_attempt=attempt, job_id=job,
                            url=annotations.job_link(repo, run, job), conclusion=conclusion,
                            tested_revision=tested if commit(tested) else None, tree=tree))
        repaired[name].extend([conclusion == "SUCCESS"] if tree == "contains" else [])
    status = {name: "passed" if seen and all(seen) else "not_passed"
              for name, seen in repaired.items()}
    return results, status


def step(state, name_rows, row, main):
    if state == "failing_descendant":
        changed = row["test"] in ("changed", "prior")
        action = "compare_changed_test" if changed else "investigate_recurrence"
    elif state == "unknown_ancestry":
        action = "collect_parents"
    elif state == "pre_fix_head":
        running = [o for o in name_rows
                   if o["decides"] and o["kind"] == "pending" and o["tree"] == "contains"]
        if running:
            action, row = "await_current_checks", running[0]
        else:
            action = "update_then_verify" if main == "passed" else "confirm_repair_on_main"
    elif state == "cleared":
        action = "none"
    else:
        other = row and row["kind"] == "other"
        action = "inspect_latest_result" if other else "await_current_checks"
    result = dict(action=action, detail=STEPS[action])
    if row:
        result.update(job_id=row["job_id"], url=row["url"])
    return result


def classify(data, evidence):
    report = annotations.report(data)
    repo = report["repository"]
    fix = evidence["repair"]
    repair, fixed, prior = fix["commit"], fix.get("fixed_blob"), fix.get("prior_blob")
    target = annotations.signature(dict(
        path=fix["path"], normalized_failure=fix["normalized_failure"],
        location=dict(start=dict(line=fix["line"], column=fix.get("column")))))
    blobs = evidence.get("tested_blobs", {})
    if (evidence["repository"] != repo or not commit(repair) or not target
            or not isinstance(blobs, dict)
            or not all(commit(k) and valid_sha(v) for k, v in blobs.items())
            or not all(blob is None or valid_sha(blob) for blob in (fixed, prior))):
        raise ValueError
    checkouts = data.get("parents", {})
    graph = edges(checkouts, evidence.get("parents", {}))
    before = ancestors(graph, repair)
    if repair in before:
        raise ValueError

    def placed(tested):
        return place(tested, graph, repair, before)

    main, main_status = main_results(evidence.get("main_checks", []), repo, placed)
    heads, _ = mapping(data)
    jobs, latest, _ = annotations.index_checks(data["checks"], repo)

    # The #459 report supplies verified matches. Its checkout gaps hide the rest.
    matched, elsewhere = set(), defaultdict(list)
    for match in report["observed_matches"]:
        key = tuple(match[k] for k in ("path", "line", "column", "normalized_failure"))
        for item in match["evidence"]:
            if key == target:
                matched.add(item["job_id"])
            elif key[0] == target[0]:
                elsewhere[item["job_id"]].append(
                    dict(line=key[1], column=key[2], normalized_failure=key[3]))
    for gap in report["gaps"]:
        if gap["reason"] == "unverified checkout":
            check = jobs[gap["job_id"]]["checkRun"]
            if (check.get("conclusion") == "FAILURE"
                    and target in annotations.assertions(check.get("annotations"), set())):
                matched.add(gap["job_id"])

    names, current = defaultdict(set), defaultdict(list)
    for job in matched:
        names[jobs[job]["pr"]].add(jobs[job]["checkRun"]["name"])
    for (run, name), (attempt, job) in latest.items():
        row = jobs[job]
        head = heads.get((repo, row["pr"]))
        if name in names.get(row["pr"], ()) and head and head[0] == row.get("head_sha"):
            current[row["pr"], name].append(job)

    def observe(job):
        row = jobs[job]
        check = row["checkRun"]
        conclusion, when = check.get("conclusion"), optional_time(check.get("completedAt"))
        tested = row.get("tested_revision") if commit(row.get("tested_revision")) else None
        item = dict(job_id=job, run_id=row["run_id"], run_attempt=row["run_attempt"],
                    url=annotations.job_link(repo, row["run_id"], job), conclusion=conclusion,
                    completed_at=when.isoformat() if when else None, tested_revision=tested)
        if annotations.verified_checkout(row, checkouts):
            item["checkout"] = "head" if tested == row["head_sha"] else "merge"
            item["tree"], item["missing_parents"] = placed(tested)
        else:
            item.update(checkout="unverified", tree="unknown", missing_parents=[])
        if job in matched:
            item.update(kind="failing", state=BY_TREE[item["tree"]],
                        test=file_identity(blobs.get(tested), fixed, prior, item["tree"]))
        elif conclusion == "SUCCESS":
            item.update(kind="passed", state="cleared")
        else:
            item.update(kind="pending" if conclusion is None else "other",
                        state="no_current_result")
            if elsewhere.get(job):
                item["same_file_failures"] = sorted(elsewhere[job], key=lambda f: (
                    f["line"], f["column"] or 0, f["normalized_failure"]))
        return item, when

    prs, unmapped, gaps = [], [], list(report["gaps"])
    for name in sorted({n for group in names.values() for n in group}
                       - {n for n, status in main_status.items() if status == "passed"}):
        reason = "main result not passed" if name in main_status else "no saved main result"
        gaps.append(dict(name=name, reason=reason))
    for pr in sorted(names):
        if (repo, pr) not in heads:
            unmapped.append(pr)
            continue
        checks, worst = [], None
        for name in sorted(names[pr]):
            timed = [observe(job) for job in sorted(current[pr, name])]
            last = max((when for _, when in timed if when), default=None)
            rows = []
            for item, when in timed:
                # Only a strictly later known completion of the same job name supersedes.
                item["decides"] = not (when and when < last)
                rows.append(item)
            deciding = sorted((o for o in rows if o["decides"]),
                              key=lambda o: (STATES.index(o["state"]), o["job_id"]))
            state = deciding[0]["state"] if deciding else "no_current_result"
            first = deciding[0] if deciding else None
            checks.append(dict(name=name, state=state, main=main_status.get(name, "not_saved"),
                               observations=rows))
            for item in deciding:
                where = dict(pr=pr, job_id=item["job_id"], url=item["url"])
                if item["kind"] == "failing" and item["missing_parents"]:
                    gaps.append(dict(where, reason="missing parents",
                                     commits=item["missing_parents"]))
                if item["state"] == "failing_descendant" and item["test"] == "unknown":
                    gaps.append(dict(where, reason="unknown file identity"))
                if item["state"] == "no_current_result":
                    gaps.append(dict(where, reason="no deciding result"))
            if not deciding:
                gaps.append(dict(pr=pr, name=name, reason="no result on current head"))
            rank = STATES.index(state)
            if worst is None or rank < worst[0]:
                worst = rank, step(state, rows, first, checks[-1]["main"])
        prs.append(dict(pr=pr, head_sha=heads[repo, pr][0], state=STATES[worst[0]],
                        next_step=worst[1], matched_jobs=sum(jobs[j]["pr"] == pr for j in matched),
                        checks=checks))

    counts = Counter(row["state"] for row in prs)
    coverage = dict(complete=not gaps, assertion_report=report["coverage"], affected_prs=len(prs),
                    states={state: counts[state] for state in STATES})
    path, line, column, failure = target
    return dict(repository=repo,
                repair=dict(commit=repair, path=path, line=line, column=column,
                            normalized_failure=failure, main_checks=main),
                coverage=coverage, gaps=gaps, prs=prs, unmapped_prs=unmapped)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="the export read by the annotations report")
    parser.add_argument("repair", type=Path, help="saved repair, ancestry and main evidence")
    args = parser.parse_args()
    try:
        data, evidence = (json.loads(path.read_text(encoding="utf-8"),
                                     object_pairs_hook=unique_fields)
                          for path in (args.snapshot, args.repair))
        result = classify(data, evidence)
    except (OSError, ValueError, OverflowError, KeyError, AttributeError, TypeError, RecursionError):
        parser.error("unreadable or malformed input, see README")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
