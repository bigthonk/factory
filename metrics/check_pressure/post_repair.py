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
        "A result of this job for the current head is still outstanding. Wait for the PR's own "
        "check. Earlier heads, stale checkouts and the main pass do not count."),
    investigate_recurrence=(
        "The tested tree contains the repair and the same assertion failed. A main result does "
        "not cover this head. Compare this job with the head's own changes before any rerun."),
    compare_changed_test=(
        "The tested tree contains the repair, but its copy of the file differs from the repaired "
        "version, so the same position may be different code. Compare the two versions before "
        "attributing this failure to the repaired assertion."),
    collect_parents=(
        "The tested tree cannot be placed relative to the repair. Save the missing checkout or "
        "parent evidence from records you may already read, then run this report again. Until "
        "then neither a rerun nor a branch update is supported by evidence."),
    find_current_check=(
        "No result of this job is saved for the current head. Establish whether its check was "
        "requested there and save that evidence. Earlier heads and the main pass do not count."),
    inspect_latest_result=(
        "The latest result of this job on the current head did not pass and did not report the "
        "repaired assertion at its saved position. Inspect that job. The assertion may have "
        "moved if same_file_failures lists other positions."),
    none="The PR's own latest result for this job passed on a verified checkout of its head.",
)
MAIN_NOTE = dict(
    passed=" Also compare it with the saved main job that passed on a tree with the repair.",
    not_passed=" The saved main results for this job name do not establish a pass on a tree "
               "with the repair, so the repair itself is unconfirmed.",
    not_saved=" No main result is saved for this job name, so the repair itself is unconfirmed.")
PASS_NOTE = dict(
    contains=" That tree contains the repair. Nothing is left to verify for this assertion.",
    lacks=" That tree lacks the repair, so the pass says nothing about the repair.",
    unknown=" That tree could not be placed, so the pass may not have tested the repair.")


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
    # A cycle would end a walk without reaching a root, which must never read as absence.
    children, waiting = defaultdict(list), {}
    for child, listed in graph.items():
        known = [parent for parent in listed if parent in graph]
        waiting[child] = len(known)
        for parent in known:
            children[parent].append(child)
    ready = [child for child, count in waiting.items() if not count]
    for revision in ready:
        for child in children[revision]:
            waiting[child] -= 1
            if not waiting[child]:
                ready.append(child)
    if len(ready) != len(graph):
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
    """Without the repaired blob nothing can be said about a difference from it."""
    if not blob or not fixed:
        return "unknown"
    if blob == fixed:
        return "repaired"
    if blob == prior:
        return "prior"
    return "changed" if prior or tree == "contains" else "unknown"


def main_push(row):
    return row.get("event") == "push" and row.get("ref") == "refs/heads/main"


def main_results(rows, repo, placed, pr_jobs, pr_runs):
    """A name passed on main only if every saved push attempt on a repaired tree succeeded."""
    if not isinstance(rows, list):
        raise ValueError
    jobs, attempts, numbers = {}, {}, defaultdict(set)
    for row in rows:
        job, run, attempt = (number(row[k]) for k in ("job_id", "run_id", "run_attempt"))
        key = run, label(row["checkRun"]["name"]), attempt
        # A job or run recorded for a PR can never also serve as the main result.
        if (row.get("repository", repo) != repo or job in pr_jobs or run in pr_runs
                or jobs.setdefault(job, row) != row or attempts.setdefault(key, job) != job):
            raise ValueError
        numbers[run].add(attempt)
    gaps = [dict(run_id=run, reason="missing main attempt")
            for run, seen in sorted(numbers.items()) if len(seen) < max(seen)]
    results, repaired = [], defaultdict(list)
    for (run, name, attempt), job in sorted(attempts.items()):
        row = jobs[job]
        tested = row.get("tested_revision")
        tree = placed(tested)[0] if commit(tested) else "unknown"
        conclusion = row["checkRun"].get("conclusion")
        # Only a saved push to main is a main result. A PR job on a repaired tree is not.
        pushed = main_push(row)
        results.append(dict(name=name, run_id=run, run_attempt=attempt, job_id=job,
                            url=annotations.job_link(repo, run, job), conclusion=conclusion,
                            tested_revision=tested if commit(tested) else None, tree=tree,
                            main_push=pushed))
        repaired[name].extend([conclusion == "SUCCESS" and pushed] if tree == "contains" else [])
    status = {name: "passed" if seen and all(seen) else "not_passed"
              for name, seen in repaired.items()}
    return results, status, gaps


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
        action = dict(other="inspect_latest_result", pending="await_current_checks").get(
            row and row["kind"], "find_current_check")
    detail = STEPS[action]
    if action == "investigate_recurrence":
        detail += MAIN_NOTE[main]
    elif action == "none":
        detail += PASS_NOTE[row["tree"]]
    result = dict(action=action, detail=detail)
    if action == "collect_parents":
        result.update(checkout=row["checkout"], missing_parents=row["missing_parents"])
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

    def placed(tested):
        return place(tested, graph, repair, before)

    heads, _ = mapping(data)
    jobs, latest, _ = annotations.index_checks(data["checks"], repo)
    if any(map(main_push, jobs.values())):
        raise ValueError  # A push to main filed under a PR could pass as that PR's result.
    main, main_status, main_gaps = main_results(
        evidence.get("main_checks", []), repo, placed, jobs,
        {row["run_id"] for row in jobs.values()})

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

    names, current, verified_attempts = defaultdict(set), defaultdict(list), defaultdict(list)
    for job in matched:
        names[jobs[job]["pr"]].add(jobs[job]["checkRun"]["name"])
    for job, row in jobs.items():
        if annotations.verified_checkout(row, checkouts):
            verified_attempts[row["run_id"], row["checkRun"]["name"]].append(
                (row["run_attempt"], job))
    for (run, name), (attempt, job) in latest.items():
        row = jobs[job]
        head = heads.get((repo, row["pr"]))
        if name in names.get(row["pr"], ()) and head and head[0] == row.get("head_sha"):
            current[row["pr"], name].append(job)
            # An unverified later attempt cannot replace the last verified one of its run.
            kept = max(verified_attempts[run, name], default=(attempt, job))[1]
            if kept != job:
                current[row["pr"], name].append(kept)

    def observe(job):
        row = jobs[job]
        check = row["checkRun"]
        conclusion, when = check.get("conclusion"), optional_time(check.get("completedAt"))
        tested = row.get("tested_revision") if commit(row.get("tested_revision")) else None
        item = dict(job_id=job, run_id=row["run_id"], run_attempt=row["run_attempt"],
                    url=annotations.job_link(repo, row["run_id"], job), conclusion=conclusion,
                    completed_at=when.isoformat() if when else None, tested_revision=tested)
        verified = annotations.verified_checkout(row, checkouts)
        if verified:
            item["checkout"] = "head" if tested == row["head_sha"] else "merge"
            item["tree"], item["missing_parents"] = placed(tested)
        else:
            item.update(checkout="unverified", tree="unknown", missing_parents=[])
        if job in matched:
            item.update(kind="failing", state=BY_TREE[item["tree"]],
                        test=file_identity(blobs.get(tested), fixed, prior, item["tree"]))
        elif conclusion == "SUCCESS":
            # A pass that cannot be tied to this head's checkout clears nothing.
            item.update(kind="passed", state="cleared" if verified else "unknown_ancestry")
        else:
            item.update(kind="pending" if conclusion is None else "other",
                        state="no_current_result")
            if elsewhere.get(job):
                item["same_file_failures"] = sorted(elsewhere[job], key=lambda f: (
                    f["line"], f["column"] or 0, f["normalized_failure"]))
        return item, when if verified else None, when

    prs, unmapped, gaps = [], [], report["gaps"] + main_gaps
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
            rows = []
            for item, _, when in timed:
                # Only a strictly later known completion of the same job name on a verified
                # checkout of this head supersedes, and never an earlier attempt of the run.
                # A failure seen with the repair yields only to a result that also had it.
                sticky = item["state"] == "failing_descendant"
                later = [trusted for other, trusted, _ in timed if trusted and not (
                    other["run_id"] == item["run_id"]
                    and other["run_attempt"] <= item["run_attempt"])
                    and not (sticky and other["tree"] != "contains")]
                item["decides"] = not (when and later and when < max(later))
                rows.append(item)
            deciding = sorted((o for o in rows if o["decides"]),
                              key=lambda o: (STATES.index(o["state"]), o["job_id"]))
            state = deciding[0]["state"] if deciding else "no_current_result"
            first = deciding[0] if deciding else None
            checks.append(dict(name=name, state=state, main=main_status.get(name, "not_saved"),
                               observations=rows))
            for item in deciding:
                where = dict(pr=pr, job_id=item["job_id"], url=item["url"])
                if item["missing_parents"]:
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
