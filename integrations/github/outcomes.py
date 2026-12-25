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
    """Decide for each merged pull request whether and when it reached the default branch."""
    default = snapshot[""]["items"]["default_branch"]
    history = snapshot["commits"]
    merged = [pull for pull in pulls.values() if pull["state"] == "merged"]
    commits = {pull["number"]: snapshot["pulls/%d/commits" % pull["number"]] for pull in merged}

    def on_default(pull):
        if pull["merge_commit"] in history["items"]:
            return True
        return False if history["complete"] else None

    def later(pull):
        return [other for other in merged
                if other is not pull and other["merged_at"] >= pull["merged_at"]]

    def carriers(pull):
        return [other["number"] for other in later(pull)
                if pull["merge_commit"] in commits[other["number"]]["items"]]

    found = {}
    for pull in merged:
        present, direct = on_default(pull), pull["base"] == default
        if direct and present is False:
            found[pull["number"]] = dict(state="unknown", at=None, via=None,
                                         evidence="merged into the default branch but absent from its history")
        elif direct and present:
            found[pull["number"]] = dict(state="landed", at=pull["merged_at"], via=pull["number"],
                                         evidence="merge commit on the default branch")
        elif present:
            found[pull["number"]] = dict(state="landed", at=None, via=None,
                                         evidence="merge commit on the default branch; landing time unknown")

    # A stacked merge lands when a pull request that contains it lands. Repeat for deep stacks.
    changed = True
    while changed:
        changed = False
        for pull in merged:
            number = pull["number"]
            if pull["base"] == default:  # Only the branch history can confirm these.
                continue
            landed = [found[other] for other in carriers(pull)
                      if found.get(other, {}).get("state") == "landed"]
            if not landed:
                continue
            at, via = min(((row["at"], row["via"]) for row in landed if row["at"]), default=(None, None))
            if number not in found or found[number]["at"] != at:
                found[number] = dict(state="landed", at=at, via=via,
                                     evidence="merge commit contained in a pull request that landed")
                changed = True

    # What is left did not land, unless a gap in the evidence could be hiding it.
    changed = True
    while changed:
        changed = False
        for pull in merged:
            if pull["number"] in found:
                continue
            hidden = any(found.get(other["number"], {}).get("state") in ("landed", "unknown")
                         and (not commits[other["number"]]["complete"] or other["number"] in carriers(pull))
                         for other in later(pull))
            if on_default(pull) is None or hidden:
                found[pull["number"]] = dict(state="unknown", at=None, via=None,
                                             evidence="branch history or a possible carrier is incomplete")
                changed = True

    # A date holds only if nothing unread, undated or unclear could have carried the merge earlier.
    undated = []
    for pull in merged:
        row = found.get(pull["number"])
        if not row or not row["at"] or pull["base"] == default:
            continue
        for other in later(pull):
            rival = found.get(other["number"], {})
            if (rival.get("state") in ("landed", "unknown")
                    and (not commits[other["number"]]["complete"] or other["number"] in carriers(pull))
                    and (rival["at"] or other["merged_at"]) < row["at"]):
                undated.append(row)
                break
    for row in undated:
        row.update(at=None, via=None, evidence="contained in a pull request that landed; landing time unknown")
    for pull in pulls.values():
        found.setdefault(pull["number"], dict(
            state="not_on_default" if pull["state"] == "merged" else "not_merged", at=None, via=None,
            evidence="merged into %s only" % pull["base"] if pull["state"] == "merged" else None))
    return found


def _associations(number, pulls, events, snapshot):
    """List the pull requests tied to an issue, with the basis for each tie."""
    ties = {}
    for pull in pulls.values():
        if number in pull["closes"]:
            ties[pull["number"]] = ("stated", "closing keyword in the pull request")
        elif number in pull["mentions"] + pull["replaces"]:
            ties[pull["number"]] = ("uncertain", "mentioned without a closing keyword")
    orphans = []
    merged = [pull for pull in pulls.values() if pull["state"] == "merged"]
    whole = all(snapshot["pulls/%d/commits" % pull["number"]]["complete"] for pull in merged)
    for commit in [event["commit"] for event in events if event["event"] == "closed" and event["commit"]]:
        exact = [pull["number"] for pull in pulls.values() if pull["merge_commit"] == commit]
        holders = exact or [pull["number"] for pull in merged
                            if commit in snapshot["pulls/%d/commits" % pull["number"]]["items"]]
        if len(holders) == 1 and (exact or whole):
            ties[holders[0]] = ("confirmed", "GitHub closed the issue with a commit of this pull request")
        for holder in holders:
            ties.setdefault(holder, ("uncertain", "holds the closing commit, but others do or might too"))
        if not holders:
            orphans.append(commit)
    return [dict(pull=pull, strength=ties[pull][0], basis=ties[pull][1]) for pull in sorted(ties)], orphans


def _issue(issue, ties, orphans, events, pulls, landings):
    reopened = [event["at"] for event in events if event["event"] == "reopened"]
    links = Counter(event["event"] for event in events)
    unidentified = max(0, links["connected"] - links["disconnected"])
    firm = [tie["pull"] for tie in ties if tie["strength"] != "uncertain"]
    loose = [tie["pull"] for tie in ties if tie["strength"] == "uncertain"]
    landed = [pull for pull in firm if landings[pull]["state"] == "landed"]
    is_open = issue["state"] == "open"
    unclear = any(landings[pull]["state"] == "unknown" for pull in firm)
    status, reason, landed_at = None, None, None

    # Signs that a closed issue may have been delivered by something other than a firm association.
    hint = None
    if orphans:
        hint = "closed by a commit that belongs to no known pull request"
    elif any(landings[pull]["state"] in ("landed", "unknown") for pull in loose):
        hint = "only an uncertain association may have landed"
    elif unidentified:
        hint = "linked by hand to a pull request that the events do not name"

    if landed:
        times = [landings[pull]["at"] for pull in landed]
        since = [at for at in times if at and (not reopened or at > max(reopened))]
        if since or not reopened:
            status = "landed"
            if None in times:
                reason = "a landing has no known time, so the first landing is unknown"
            else:
                landed_at = min(since)
        elif None in times or unclear:
            status, reason = "unknown", "cannot tell whether a landing followed the last reopen"
        elif is_open:
            status = "reopened"
        else:
            status, reason = "unknown", "closed again after a reopen without a new landing"
    elif unclear:
        status, reason = "unknown", "cannot tell whether a merged pull request reached the default branch"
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
    issue_rows, pull_rows = {}, {}
    for number, issue in sorted(issues.items()):
        own = [event for event in events if event["issue"] == number]
        ties, orphans = _associations(number, pulls, own, snapshot)
        issue_rows[number] = _issue(issue, ties, orphans, own, pulls, landings)
    for number, pull in sorted(pulls.items()):
        known = set(pulls) | set(issues)
        pull_rows[number] = {
            "state": pull["state"], "base": pull["base"], "landing": landings[number],
            "checks": _checks(pull, snapshot), "replaced_by": replaced.get(number),
            "unresolved_references": sorted(
                set(pull["closes"] + pull["mentions"] + pull["replaces"]) - known),
        }
    return {
        "default_branch": snapshot[""]["items"]["default_branch"],
        "summary": dict(sorted(Counter(row["status"] for row in issue_rows.values()).items())),
        "issues": issue_rows,
        "pulls": pull_rows,
    }
