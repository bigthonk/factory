"""Place PR heads that showed a repaired assertion relative to the repair on main."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from integrations.github.failure_clusters.clusters import unique_fields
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
        "The tested tree cannot be placed relative to the repair. Save any missing head SHA, "
        "checkout or parent evidence from records you may already read, then run this report "
        "again. Until then neither a rerun nor a branch update is supported by evidence."),
    order_results=(
        "A result of this job on a tree containing the repair is saved for the current head, but "
        "saved attempt numbers and completion times do not place it after the stale failure. "
        "If times are missing, save them. If they are equal, look for a later verified result "
        "on a checkout of this head containing the repair. Run this report again with the new "
        "evidence. Do not rerun the stale checkout."),
    find_current_check=(
        "No result of this job is saved for the current head. Establish whether its check was "
        "requested there and save that evidence. Earlier heads and the main pass do not count."),
    inspect_latest_result=(
        "A deciding result of this job on the current head did not pass, and its saved detail "
        "does not show the repaired assertion at its saved position. Inspect that job. The "
        "assertion may have moved if same_file_failures lists other positions."),
    collect_result=(
        "The saved record of this job on the current head has no usable conclusion, so it is "
        "neither pending nor finished here. Save its result from records you may already read, "
        "then run this report again."),
    none="The PR's own deciding result for this job passed on a verified checkout of its head.",
)
# Finished without a pass. Only FAILURE is a verdict on the tested tree.
FINISHED = {"ACTION_REQUIRED", "CANCELLED", "FAILURE", "NEUTRAL", "SKIPPED", "STALE",
            "STARTUP_FAILURE", "TIMED_OUT"}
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


def main_ref(row):
    return row.get("ref") == "refs/heads/main"


def main_results(rows, repo, placed, pr_jobs, pr_runs, pr_merges):
    """A name passed on main only by successful pushes on every tree that may hold the repair."""
    if not isinstance(rows, list):
        raise ValueError
    jobs, attempts, numbers = {}, {}, defaultdict(set)
    for row in rows:
        job, run, attempt = (number(row[k]) for k in ("job_id", "run_id", "run_attempt"))
        key = run, label(row["checkRun"]["name"]), attempt
        # A job or run recorded for a PR can never also serve as the main result.
        if (row.get("repository", repo) != repo or job in pr_jobs or run in pr_runs
                or row.get("tested_revision") in pr_merges
                or jobs.setdefault(job, row) != row or attempts.setdefault(key, job) != job):
            raise ValueError
        numbers[run].add(attempt)
    gaps = [dict(run_id=run, reason="missing main attempt")
            for run, seen in sorted(numbers.items()) if len(seen) < max(seen)]
    results, relevant = [], defaultdict(list)
    for (run, name, attempt), job in sorted(attempts.items()):
        row = jobs[job]
        tested = row.get("tested_revision") if commit(row.get("tested_revision")) else None
        tree, missing = placed(tested) if tested else ("unknown", [])
        conclusion = row["checkRun"].get("conclusion")
        # Only a saved push to main is a main result. A PR job on a repaired tree is not.
        pushed = row.get("event") == "push" and main_ref(row)
        url = annotations.job_link(repo, run, job)
        results.append(dict(name=name, run_id=run, run_attempt=attempt, job_id=job, url=url,
                            conclusion=conclusion, tested_revision=tested, tree=tree,
                            main_push=pushed))
        counted = relevant[name]
        if tree == "unknown":
            # An unplaced result may have tested the repair, so it also has to be a pass.
            gaps.append(dict(run_id=run, job_id=job, url=url, reason="unplaced main result",
                             commits=missing))
        if tree != "lacks":
            counted.append((tree == "contains", conclusion == "SUCCESS" and pushed))
    status = {name: "passed" if any(on and ok for on, ok in counted)
              and all(ok for _, ok in counted) else "not_passed"
              for name, counted in relevant.items()}
    return results, status, gaps


def step(state, name_rows, row, main):
    if state == "failing_descendant":
        changed = row["test"] in ("changed", "prior")
        action = "compare_changed_test" if changed else "investigate_recurrence"
    elif state == "unknown_ancestry":
        action = "collect_parents"
    elif state == "pre_fix_head":
        # A checkout with the repair is already saved. Settle its result before any update.
        corrected = [o for o in name_rows if o["decides"] and o["tree"] == "contains"]
        if corrected:
            row = corrected[0]
            action = dict(pending="await_current_checks", unknown="collect_result",
                          other="inspect_latest_result").get(row["kind"], "order_results")
        else:
            action = "update_then_verify" if main == "passed" else "confirm_repair_on_main"
    elif state == "cleared":
        action = "none"
    else:
        action = dict(other="inspect_latest_result", pending="await_current_checks",
                      unknown="collect_result").get(row and row["kind"], "find_current_check")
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
            or not all(commit(k) and commit(v) for k, v in blobs.items())
            or not all(blob is None or commit(blob) for blob in (fixed, prior))):
        raise ValueError
    checkouts = data.get("parents", {})
    graph = edges(checkouts, evidence.get("parents", {}))
    before = ancestors(graph, repair)
    # The file at the repair and at its first parent has one identity each.
    fixed = fixed or blobs.get(repair)
    first_parent = (graph.get(repair) or [None])[0]
    prior = prior or blobs.get(first_parent)
    if blobs.get(repair, fixed) != fixed or blobs.get(first_parent, prior) != prior:
        raise ValueError
    blobs = dict(blobs, **{revision: blob for revision, blob in
                           ((repair, fixed), (first_parent, prior)) if revision and blob})

    def placed(tested):
        return place(tested, graph, repair, before)

    heads, _ = mapping(data)
    jobs, _, _ = annotations.index_checks(data["checks"], repo)
    # A PR's synthetic merge is the tested commit whose saved parents are its base and head,
    # whichever file holds them. It is never a commit on main.
    merges = {row.get("tested_revision") for row in jobs.values()
              if commit(row.get("tested_revision"))
              and row["tested_revision"] != row.get("head_sha")
              and graph.get(row["tested_revision"]) == [row.get("base_sha"), row.get("head_sha")]}
    if any(map(main_ref, jobs.values())) or repair in merges:
        raise ValueError  # A result on main filed under a PR could pass as that PR's result.
    main, main_status, main_gaps = main_results(
        evidence.get("main_checks", []), repo, placed, jobs,
        {row["run_id"] for row in jobs.values()}, merges)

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
    for job, row in jobs.items():
        head, name = heads.get((repo, row["pr"])), row["checkRun"]["name"]
        # Only a known different head rules out this job. An unidentified checkout
        # can block clearance but cannot replace a verified result.
        saved_head = row.get("head_sha")
        if (name in names.get(row["pr"], ()) and head
                and (not commit(saved_head) or head[0] == saved_head)):
            current[row["pr"], name].append(job)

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
            if isinstance(conclusion, str) and conclusion in FINISHED:
                kind = "other"
            elif "conclusion" in check and conclusion is None and check.get("completedAt") is None:
                kind = "pending"
            else:
                kind = "unknown"  # Missing, unrecognized, or none despite a completion time.
            state = "no_current_result" if commit(row.get("head_sha")) else "unknown_ancestry"
            item.update(kind=kind, state=state)
            if elsewhere.get(job):
                item["same_file_failures"] = sorted(elsewhere[job], key=lambda f: (
                    f["line"], f["column"] or 0, f["normalized_failure"]))
        # Only a pass or a failure is a verdict that can replace an earlier result.
        return item, verified and conclusion in ("SUCCESS", "FAILURE"), when

    def sets_aside(new, old):
        """Only a verdict on a verified checkout of this head replaces another result."""
        (item, verdict, done), (other, _, when) = new, old
        if item is other or not verdict:
            return False
        # Any failure that may have run with the repair yields only to a tree that has it, so
        # only a verdict on a repaired tree can end a chain that starts at a recurrence.
        failed = other["conclusion"] == "FAILURE" and other["tree"] != "lacks"
        if failed and item["tree"] != "contains":
            return False
        if item["run_id"] == other["run_id"]:
            return item["run_attempt"] > other["run_attempt"]
        return bool(done and when and done > when)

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
            rows = [item for item, _, _ in timed]
            # A later attempt that finished before an earlier one of its run makes the two
            # orders contradict. Without that, replacement cannot loop, and here nothing is
            # replaced at all.
            runs = defaultdict(list)
            for item, _, when in timed:
                if when:
                    runs[item["run_id"]].append((item["run_attempt"], when))
            inverted = any(first < later and done > after for seen in runs.values()
                           for first, done in seen for later, after in seen)
            for old in timed:
                old[0]["decides"] = inverted or not any(sets_aside(new, old) for new in timed)
            deciding = sorted((o for o in rows if o["decides"]), key=lambda o: (
                STATES.index(o["state"]), o["tree"] == "contains", o["job_id"]))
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
            if inverted:
                gaps.append(dict(pr=pr, name=name, reason="contradictory attempt order"))
            if len(deciding) > 1:
                gaps.append(dict(pr=pr, name=name, reason="several deciding results"))
            rank = STATES.index(state), bool(first) and first["tree"] == "contains"
            if worst is None or rank < worst[0]:
                worst = rank, step(state, rows, first, checks[-1]["main"])
        prs.append(dict(pr=pr, head_sha=heads[repo, pr][0], state=STATES[worst[0][0]],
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
