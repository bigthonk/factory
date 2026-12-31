"""Turn what was read into the snapshot an operator queue can use, with nothing assumed."""
from collections import Counter
from datetime import datetime, timezone

from integrations.github.outcomes import _verdict

from .collect import GONE

VERSION = 1


def _iso(seconds):
    return None if seconds is None else datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _order(identity):
    name, number = identity.rsplit("#", 1)
    return name, int(number)


def _whole(part):
    return part["whole"] and part["next"] is None


def _coverage(name, source, held, now, max_age):
    entry = held["entry"]
    age = entry and now - entry["started"]
    if entry is None:
        status = "missing"
    elif not held["finished"] or not entry["whole"]:
        status = "partial"
    elif not 0 <= age <= max_age:  # A read that starts in the future has no known age.
        status = "stale"
    else:
        status = "stale" if (held["reason"] or "").startswith(GONE) else "complete"
    return {
        "repository": name, "source": source, "status": status, "reason": held["reason"],
        "observed_at": entry and _iso(entry["started"]), "age_seconds": age,
        "items": len(entry["items"]) if entry else 0, "expected": entry and entry["expected"],
        "resume_after": _iso(held["resume_after"]),
    }


_PART_FIELDS = {"references": "links", "closing": "closes", "keywords": "closes", "decision": "review",
                "requested": "review", "reviews": "review"}


def _unknown(item):
    """Name the reported fields that rest on something GitHub did not give in full."""
    names = set(item["unknown"]) | {name for name, part in item["parts"].items() if not _whole(part)}
    return sorted({_PART_FIELDS.get(name, name) for name in names})


def _items(held):
    """Yield (number, item, when its read began), letting newer pages correct the last whole read."""
    rows = {}
    for entry in [held["entry"], *held["fresh"]] if held["entry"] else ():
        for number, item in entry["items"].items():
            old, started = rows.get(number, (None, None))
            if old and item["updated_at"] < old["updated_at"]:
                continue
            if old and item["updated_at"] == old["updated_at"] and _unknown(item):
                # Nothing says that the old copy is wrong, so keep it and add the links seen since.
                item = dict(old, parts=dict(old["parts"], **{
                    name: dict(old["parts"][name], rows={**old["parts"][name]["rows"], **item["parts"][name]["rows"]})
                    for name in ("links", "references", "closing") if name in old["parts"]}))
            else:
                started = entry["started"]
            rows[number] = item, started
    return [(number, *row) for number, row in rows.items()]


def _pull(identity, item, default, known):
    reviews = item["parts"]["reviews"]["rows"].values()
    given = Counter((row["state"], row["revision"] == item["head"]) for row in reviews)
    checks = item["parts"]["checks"]
    verdict, failing = _verdict({"items": checks["rows"], "complete": _whole(checks)}, item["head"])
    closes = {}
    for basis, issues in (("github", item["parts"]["closing"]["rows"]), ("keyword", item["keywords"])):
        for issue in set(issues) - known:  # A keyword can name a pull request by its number.
            closes.setdefault(issue, []).append(basis)
    return {
        "id": identity, "state": item["state"], "draft": item["draft"],
        "created_at": item["created_at"], "updated_at": item["updated_at"],
        "merged_at": item["merged_at"], "closed_at": item["closed_at"],
        "base": item["base"], "into_default": item["base"] == default if default else None,
        "head": item["head"], "merge_commit": item["merge_commit"],
        "review": {
            "decision": item["decision"], "requested": item["requested"],
            "approved": given["approved", True], "approved_older_revision": given["approved", False],
            "changes_requested": given["changes_requested", True] + given["changes_requested", False],
        },
        "checks": {"verdict": verdict, "failing": failing},
        "closes": [{"issue": issue, "basis": closes[issue]} for issue in sorted(closes, key=_order)],
        "unknown": _unknown(item),
    }


def _later(*copies):
    """Prefer the copy that changed last. Either side may have been read first, or miss a time."""
    return max(copies, key=lambda row: (row["updated_at"], row["merged_at"] is not None))


def _links(identity, item, pulls, closers, settled):
    """Join what the issue says about pull requests with what the pull requests say about it.

    A link is `certain` if no unread description could turn a mention into a closing reference.
    """
    found = {}

    def add(pull, basis, summary):
        row = found.setdefault(pull, {"basis": set(), "summary": summary})
        row["basis"].add(basis)
        row["summary"] = _later(row["summary"], summary)

    for pull, summary in item["parts"]["links"]["rows"].items():
        add(pull, "github", summary)
    for pull, summary in item["parts"]["references"]["rows"].items():
        add(pull, "github" if summary["declared"] else "mention", summary)
    closers_seen = (item["last_close"] or {"pulls": {}})["pulls"]
    for pull, summary in closers_seen.items():
        # A commit proves a pull request closed the issue only if no other holds it and it had merged.
        sole = len(closers_seen) == 1 and "last_close" not in item["unknown"]
        merged = summary["merged_at"] and summary["merged_at"] <= item["last_close"]["at"]
        proven = item["last_close"]["by"] == "pull" or (sole and merged)
        add(pull, "closed_it" if proven else "mention", summary)
    for pull in closers.get(identity, ()):
        # What a description said counts only while nothing newer is known about the pull request.
        current = pull not in found or pulls[pull]["updated_at"] >= found[pull]["summary"]["updated_at"]
        for basis in next(row["basis"] for row in pulls[pull]["closes"] if row["issue"] == identity):
            add(pull, basis if current else "mention", pulls[pull])
    result = []
    for pull in sorted(found, key=_order):
        basis = found[pull]["basis"]
        summary = _later(found[pull]["summary"], pulls.get(pull, found[pull]["summary"]))
        firm = basis - {"mention"}
        result.append({
            "pull": pull, "relation": "closes" if firm else "mentions", "basis": sorted(firm or basis),
            "state": summary["state"], "draft": summary["draft"],
            "updated_at": summary["updated_at"], "merged_at": summary["merged_at"],
            "into_default": summary["into_default"],
            # GitHub itself lists what closes an issue on the default branch. It ignores closing
            # keywords aimed at other branches, so there only the description can tell.
            "certain": bool(firm or summary["into_default"] or settled.get(pull, "") >= summary["updated_at"]),
        })
    return result


def _work(item, links, started, reads, closing_complete):
    """Say what GitHub shows about work on an issue, and why. It never speaks about a worker."""
    if item["state"] != "open":
        return "closed", None
    closing = [link for link in links if link["relation"] == "closes"]
    if any(link["state"] == "open" for link in closing):
        return "pull_open", None  # One sighting is enough, whatever else is missing.
    for source, status in reads.items():
        if status != "complete":
            return "unknown", "%s of this repository are %s" % (source, status)
    if {"links", "reopens"} & set(_unknown(item)):
        return "unknown", "the links of this issue were not read in full"
    if any(link["state"] == "merged" and not link["merged_at"] for link in links):
        return "unknown", "the time of a merge was not given"
    since = [link["merged_at"] for link in closing
             if link["merged_at"] and link["merged_at"] > (item["reopened_at"] or "")]
    if any(at >= _iso(started) for at in since):
        return "unknown", "a pull request merged during the read"
    if since:
        return "merged_issue_open", None
    if any((link["state"] == "open" or (link["merged_at"] or "") > (item["reopened_at"] or ""))
           and not link["certain"] for link in links):
        return "unknown", "a pull request that mentions this issue was not read in full"
    if any(link["state"] == "open" for link in links):
        return "mentioned_by_open_pull", None
    if not closing_complete:
        return "unknown", "some pull request closing references were not read"
    return "no_pull_seen", None


def build(reports, now, max_age, origin):
    coverage, issues, pulls, closers = [], [], {}, {}
    rows = {(name, source): _items(held) for name, report in reports for source, held in report.items()}
    # A link on any issue can show that a pull request changed after its description was read.
    latest = {"%s#%s" % (name, number): item["updated_at"]
              for (name, source), held in rows.items() if source == "pulls" for number, item, _ in held}
    for (_, source), held in rows.items():
        for _, item, _ in held if source == "issues" else ():
            for summaries in (item["parts"]["links"]["rows"], item["parts"]["references"]["rows"],
                              (item["last_close"] or {"pulls": {}})["pulls"]):
                for pull, summary in summaries.items():
                    latest[pull] = max(latest.get(pull, ""), summary["updated_at"])
    known = set(latest)
    for name, report in reports:
        coverage += [_coverage(name, source, held, now, max_age) for source, held in report.items()]
        entry = report["pulls"]["entry"]
        for number, item, _ in rows[name, "pulls"]:
            identity = "%s#%s" % (name, number)
            pulls[identity] = _pull(identity, item, entry["default_branch"], known)
            for row in pulls[identity]["closes"]:
                closers.setdefault(row["issue"], []).append(identity)
    whole = {row["repository"] for row in coverage if (row["source"], row["status"]) == ("pulls", "complete")}
    # When each description was last known to have been read, so a later change to it is not missed.
    settled = {identity: row["updated_at"] for identity, row in pulls.items()
               if identity.split("#")[0] in whole and "closes" not in row["unknown"]}
    # A keyword in any named repository may be the only link to an issue in another one.
    closing_complete = len(whole) == len(reports) and all(
        settled.get(pull, "") >= updated for pull, updated in latest.items() if pull.split("#")[0] in whole)
    missing = set() if closing_complete else {"links"}
    for name, report in reports:
        reads = {row["source"]: row["status"] for row in coverage if row["repository"] == name}
        for number, item, started in rows[name, "issues"]:
            identity = "%s#%s" % (name, number)
            links = _links(identity, item, pulls, closers, settled)
            work, reason = _work(item, links, started, reads, closing_complete)
            closed = item["last_close"]
            issues.append({
                "id": identity, "state": item["state"], "state_reason": item["state_reason"],
                "labels": sorted(item["parts"]["labels"]["rows"]), "assignees": item["assignees"],
                "updated_at": item["updated_at"], "closed_at": item["closed_at"],
                "last_close": closed and dict(closed, pulls=sorted(closed["pulls"], key=_order)),
                "reopens": item["reopens"], "reopened_at": item["reopened_at"],
                "links": links, "work": work, "work_reason": reason, "worker": "unknown",
                "unknown": sorted(missing.union(_unknown(item))),
            })
    for row in coverage:
        items = issues if row["source"] == "issues" else pulls.values()
        row["items_with_unknowns"] = sum(
            bool(item["unknown"]) for item in items if item["id"].split("#")[0] == row["repository"])
    return {
        "version": VERSION, "origin": origin, "as_of": _iso(now), "max_age_seconds": max_age,
        "coverage": coverage,
        "issues": sorted(issues, key=lambda row: _order(row["id"])),
        "pulls": [pulls[identity] for identity in sorted(pulls, key=_order)],
    }


def counts(snapshot):
    """Reduce a snapshot to numbers, for a check whose result may be published. It names nothing."""
    links = [link for issue in snapshot["issues"] for link in issue["links"]]
    coverage = {}
    for source in ("issues", "pulls"):
        rows = [row for row in snapshot["coverage"] if row["source"] == source]
        coverage[source] = dict(
            Counter(row["status"] for row in rows), items=sum(row["items"] for row in rows),
            items_with_unknowns=sum(row["items_with_unknowns"] for row in rows))
    return {
        "coverage": coverage,
        "issues": dict(sorted(Counter(row["work"] for row in snapshot["issues"]).items())),
        "reopened": sum(bool(row["reopens"]) for row in snapshot["issues"]),
        "pulls": dict(sorted(Counter(row["state"] for row in snapshot["pulls"]).items())),
        "links": dict(sorted(Counter(row["relation"] for row in links).items())),
        "cross_repository_links": sum(
            link["pull"].split("#")[0] != row["id"].split("#")[0]
            for row in snapshot["issues"] for link in row["links"]),
        "checks": dict(sorted(Counter(row["checks"]["verdict"] for row in snapshot["pulls"]).items())),
    }
