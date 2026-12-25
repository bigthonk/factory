"""Reconstruct what reached the default branch from one complete snapshot."""
from collections import Counter
from urllib.parse import quote

ACCEPTABLE = ("success", "neutral", "skipped")


def _verdict(entry, sha):
    """Judge the check runs that name this exact revision."""
    if entry is None:
        return "unknown", []
    latest = {}
    for run in sorted(entry["items"].values(), key=lambda run: run["id"]):
        if run["revision"] != sha:
            continue
        latest[run["suite"], run["name"]] = run  # A rerun replaces the run before it.
    runs = latest.values()
    failing = sorted({run["name"] for run in runs
                      if run["status"] == "completed" and run["conclusion"] not in ACCEPTABLE})
    if not entry["complete"]:
        return "unknown", failing  # What was not read may hold a failure, or a rerun of one.
    if failing:
        return "failed", failing
    if not runs:
        return "missing", []
    if any(run["status"] != "completed" for run in runs):
        return "pending", []
    if not any(run["conclusion"] == "success" for run in runs):
        return "inconclusive", []
    return "passed", []


def _checks(pull, snapshot):
    """Judge the recorded head. A green result for another revision never counts."""
    def verdict(sha):
        return _verdict(snapshot.get("commits/%s/check-runs" % quote(sha, safe="")), sha)

    state, failing = verdict(pull["head"])
    others = [sha for sha in snapshot["pulls/%d/commits" % pull["number"]]["items"]
              if sha != pull["head"] and verdict(sha)[0] == "passed"]
    return {"verdict": state, "revision": pull["head"], "failing": failing, "other_green_revisions": others}


def _landings(pulls, snapshot):
    """Decide for each merged pull request whether and when it reached the default branch.

    Two times are tracked. `dated` is the earliest landing the evidence proves. `possible` is
    the earliest one it leaves open. A date is reported only when they agree.
    """
    default = snapshot[""]["items"]["default_branch"]
    history = snapshot["commits"]
    merged = [pull for pull in pulls.values() if pull["state"] == "merged"]
    commits = {pull["number"]: snapshot["pulls/%d/commits" % pull["number"]] for pull in merged}
    present, carriers, suspects = {}, {}, {}
    for pull in merged:
        number, commit = pull["number"], pull["merge_commit"]
        # Without a recorded merge commit there is nothing to look for, so absence proves nothing.
        present[number] = (True if commit in history["items"]
                           else False if commit and history["complete"] else None)
        later = [other["number"] for other in merged
                 if other is not pull and other["merged_at"] >= pull["merged_at"]]
        carriers[number] = [other for other in later if commit in commits[other]["items"]]
        suspects[number] = [other for other in later
                            if other in carriers[number] or not commits[other]["complete"]]
    direct = {pull["number"] for pull in merged if pull["base"] == default}
    stacked = [pull["number"] for pull in merged if pull["number"] not in direct]
    merged_at = {pull["number"]: pull["merged_at"] for pull in merged}

    # A stacked merge lands when a pull request that contains it lands. Repeat for deep stacks.
    landed = {number for number in present if present[number]}
    dated = {number: (merged_at[number], number) for number in direct & landed}
    changed = True
    while changed:
        changed = False
        for number in stacked:
            if number not in landed and landed.intersection(carriers[number]):
                landed.add(number)
                changed = True
            best = min((dated[other] for other in carriers[number] if other in dated), default=None)
            if best and (number not in dated or best < dated[number]):
                dated[number] = best
                changed = True

    possible = {number: merged_at[number] for number in present
                if number in direct or (present[number] is not False and number not in dated)}
    changed = True
    while changed:
        changed = False
        for number in stacked:
            first = min((possible[other] for other in suspects[number] if other in possible), default=None)
            if first and (number not in possible or first < possible[number]):
                possible[number] = first
                changed = True

    result = {}
    for pull in pulls.values():
        number = pull["number"]
        at = via = None
        if pull["state"] != "merged":
            state, evidence = "not_merged", None
        elif number in landed:
            state = "landed"
            evidence = ("merge commit on the default branch" if present[number]
                        else "merge commit contained in a pull request that landed")
            if number in dated and dated[number][0] == possible[number]:
                at, via = dated[number]
            else:
                evidence += "; landing time unknown"
        elif number in possible:
            state = "unknown"
            evidence = ("merged into the default branch but absent from its history"
                        if number in direct and present[number] is False
                        else "branch history or a possible carrier is incomplete or unclear")
        else:
            state, evidence = "not_on_default", "merged into %s only" % pull["base"]
        result[number] = dict(state=state, at=at, not_before=possible.get(number), via=via, evidence=evidence)
    return result


def _associations(number, pulls, events, snapshot):
    """List the pull requests tied to an issue, with the basis for each tie."""
    ties = {}
    for pull in pulls.values():
        if number in pull["closes"]:
            ties[pull["number"]] = ("stated", "closing keyword in the pull request")
        elif number in pull["mentions"] + pull["replaces"]:
            ties[pull["number"]] = ("uncertain", "mentioned without a closing keyword")
    orphans, unresolved = [], []
    merged = [pull for pull in pulls.values() if pull["state"] == "merged"]
    whole = all(snapshot["pulls/%d/commits" % pull["number"]]["complete"] for pull in merged)
    for event in events:
        commit = event["commit"]
        if event["event"] != "closed" or not commit:
            continue
        exact = [pull["number"] for pull in merged if pull["merge_commit"] == commit]
        holders = exact or [pull["number"] for pull in merged
                            if commit in snapshot["pulls/%d/commits" % pull["number"]]["items"]]
        if len(holders) == 1 and (exact or whole):
            ties[holders[0]] = ("confirmed", "GitHub closed the issue with a commit of this pull request")
            continue
        unresolved.append(event["at"])
        for holder in holders:
            ties.setdefault(holder, ("uncertain", "holds the closing commit, but others do or might too"))
        if not holders:
            orphans.append(commit)
    rows = [dict(pull=pull, strength=ties[pull][0], basis=ties[pull][1]) for pull in sorted(ties)]
    return rows, orphans, unresolved


def _issue(issue, ties, orphans, unresolved, events, pulls, landings, default):
    """Judge one issue. `unresolved` holds the times of closing commits with no certain owner."""
    reopened = [event["at"] for event in events if event["event"] == "reopened"]
    last_reopen = max(reopened, default="")
    links = Counter(event["event"] for event in events)
    unidentified = max(0, links["connected"] - links["disconnected"])
    firm = [tie["pull"] for tie in ties if tie["strength"] != "uncertain"]
    loose = [tie["pull"] for tie in ties if tie["strength"] == "uncertain"]
    is_open = issue["state"] == "open"

    landed = [landings[pull] for pull in firm if landings[pull]["state"] == "landed"]
    unclear = [landings[pull] for pull in firm if landings[pull]["state"] == "unknown"]
    undated = [row for row in landed if not row["at"]]
    since = [row["at"] for row in landed if row["at"] and row["at"] > last_reopen]

    # Signs that a closed issue may have been delivered by something other than a firm association.
    hint = None
    if any(landings[pull]["state"] in ("landed", "unknown") for pull in loose):
        hint = "only an uncertain association may have landed"
    elif unidentified:
        hint = "linked by hand to a pull request that the events do not name"

    status, reason, landed_at = None, None, None
    if since or any(row["not_before"] > last_reopen for row in undated):
        status = "landed"
        first = min(since, default=None)
        # A merge straight into the default branch lands at once or not at all, so one from
        # before the last reopen says nothing about when work landed after it.
        earlier = [landings[pull]["not_before"] for pull in firm
                   if landings[pull]["state"] in ("landed", "unknown") and not landings[pull]["at"]
                   and (pulls[pull]["base"] != default or landings[pull]["not_before"] > last_reopen)]
        earlier += [at for at in unresolved if at > last_reopen]
        # A link to an unnamed pull request could hide a landing at any time.
        if first and not unidentified and not any(at < first for at in earlier):
            landed_at = first
        else:
            reason = "the first landing has no certain time"
    elif undated or unclear:
        status = "unknown"
        reason = ("cannot tell whether a landing followed the last reopen" if reopened
                  else "cannot tell whether a merged pull request reached the default branch")
    elif unresolved:
        status = "unknown"
        reason = ("closed by a commit not found in any pull request that was read" if orphans
                  else "closed by a commit that several pull requests hold or might hold")
    elif landed and is_open:
        status = "reopened"
    elif landed:
        status, reason = "unknown", "closed again after a reopen without a new landing"
    elif is_open and any(pulls[pull]["state"] == "open" for pull in firm):
        status = "in_progress"
    elif hint and not is_open and issue["state_reason"] not in ("not_planned", "duplicate"):
        status, reason = "unknown", hint
    elif any(landings[pull]["state"] == "not_on_default" for pull in firm):
        status = "merged_elsewhere"
    elif is_open:
        status = "open"
    else:
        status = "closed_without_landing"
    return {
        "status": status, "reason": reason, "landed_at": landed_at,
        "github_state": issue["state"], "reopens": len(reopened), "attempts": len(firm),
        "associations": ties, "unidentified_links": unidentified, "unidentified_commits": orphans,
    }


def _replacements(pulls, issues):
    """Name the pull request that followed each one closed without a merge."""
    result = {}
    for old in pulls.values():
        if old["state"] != "closed":
            continue
        newer = sorted((pull for pull in pulls.values()
                        if (pull["created_at"], pull["number"]) > (old["created_at"], old["number"])),
                       key=lambda pull: (pull["created_at"], pull["number"]))
        stated = [pull["number"] for pull in newer if old["number"] in pull["replaces"]]
        shared = [pull["number"] for pull in newer if set(pull["closes"]) & set(old["closes"]) & set(issues)]
        if stated:
            result[old["number"]] = dict(pull=stated[0], strength="stated")
        elif shared:
            result[old["number"]] = dict(pull=shared[0], strength="uncertain")
    return result


def reconstruct(snapshot):
    """Return one record per issue and per pull request. Each issue is counted once."""
    pulls = {pull["number"]: pull for pull in snapshot["pulls"]["items"].values()}
    issues = {issue["number"]: issue for issue in snapshot["issues"]["items"].values()}
    events = list(snapshot["issues/events"]["items"].values())
    landings = _landings(pulls, snapshot)
    replaced = _replacements(pulls, issues)
    default = snapshot[""]["items"]["default_branch"]
    issue_rows, pull_rows = {}, {}
    for number, issue in sorted(issues.items()):
        own = [event for event in events if event["issue"] == number]
        ties, orphans, unresolved = _associations(number, pulls, own, snapshot)
        issue_rows[number] = _issue(issue, ties, orphans, unresolved, own, pulls, landings, default)
    for number, pull in sorted(pulls.items()):
        known = set(pulls) | set(issues)
        pull_rows[number] = {
            "state": pull["state"], "base": pull["base"], "landing": landings[number],
            "checks": _checks(pull, snapshot), "replaced_by": replaced.get(number),
            "unresolved_references": sorted(
                set(pull["closes"] + pull["mentions"] + pull["replaces"]) - known),
        }
    return {
        "default_branch": default,
        "summary": dict(sorted(Counter(row["status"] for row in issue_rows.values()).items())),
        "issues": issue_rows,
        "pulls": pull_rows,
    }
