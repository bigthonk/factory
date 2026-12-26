"""Turn what was read into the snapshot an operator queue can use, with nothing assumed."""
from collections import Counter
from datetime import datetime, timezone

from integrations.github.outcomes import _verdict

VERSION = 1
_GONE = ("not_found", "refused", "renamed")


def _iso(seconds):
    return None if seconds is None else datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _order(identity):
    name, number = identity.rsplit("#", 1)
    return name, int(number)


def _whole(part):
    return part["whole"] and part["next"] is None


def _coverage(name, source, held, now, max_age):
    entry = held["entry"]
    if entry is not None and entry["expected"] is None:
        entry = None  # The read began, but no page arrived.
    age = entry and now - entry["started"]
    if entry is None:
        status = "missing"
    elif not held["finished"] or not entry["whole"]:
        status = "partial"
    elif not 0 <= age <= max_age:  # A read that starts in the future has no known age.
        status = "stale"
    else:  # GitHub no longer offers this repository, so what it said before no longer holds.
        status = "stale" if (held["reason"] or "").startswith(_GONE) else "complete"
    items = entry["items"].values() if entry else ()
    return {
        "repository": name, "source": source, "status": status, "reason": held["reason"],
        "observed_at": entry and _iso(entry["started"]), "age_seconds": age,
        "items": len(items), "expected": entry and entry["expected"],
        "items_with_unknowns": sum(bool(_unknown(item)) for item in items),
        "resume_after": _iso(held["resume_after"]),
    }


_PART_FIELDS = {"references": "links", "closing": "closes", "keywords": "closes", "decision": "review",
                "requested": "review", "reviews": "review"}


def _unknown(item):
    """Name the reported fields that rest on something GitHub did not give in full."""
    names = set(item["unknown"]) | {name for name, part in item["parts"].items() if not _whole(part)}
    return sorted({_PART_FIELDS.get(name, name) for name in names})


def _pull(identity, item, default):
    reviews = item["parts"]["reviews"]["rows"].values()
    given = Counter((row["state"], row["revision"] == item["head"]) for row in reviews)
    checks = item["parts"]["checks"]
    verdict, failing = _verdict({"items": checks["rows"], "complete": _whole(checks)}, item["head"])
    closes = {}
    for basis, issues in (("github", item["parts"]["closing"]["rows"]), ("keyword", item["keywords"])):
        for issue in issues:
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


def _links(identity, item, pulls, closers):
    """Join what the issue says about pull requests with what the pull requests say about it."""
    found = {}

    def add(pull, basis, summary):
        row = found.setdefault(pull, {"basis": set(), "summary": summary})
        row["basis"].add(basis)
        if row["summary"]["updated_at"] < summary["updated_at"]:
            row["summary"] = summary

    for pull in closers.get(identity, ()):
        for basis in next(row["basis"] for row in pulls[pull]["closes"] if row["issue"] == identity):
            add(pull, basis, pulls[pull])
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
    result = []
    for pull in sorted(found, key=_order):
        basis = found[pull]["basis"]
        # Prefer the copy that changed last. The issue may have been read before the pull request.
        summary = max([pulls[pull]] if pull in pulls else [], [found[pull]["summary"]],
                      key=lambda rows: rows[0]["updated_at"] if rows else "")[0]
        firm = basis - {"mention"}
        result.append({
            "pull": pull, "relation": "closes" if firm else "mentions", "basis": sorted(firm or basis),
            "state": summary["state"], "draft": summary["draft"],
            "updated_at": summary["updated_at"], "merged_at": summary["merged_at"],
            "into_default": summary["into_default"],
        })
    return result


def _work(item, links, started, reads, settled):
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
    since = [link["merged_at"] for link in closing
             if link["merged_at"] and link["merged_at"] > (item["reopened_at"] or "")]
    if any(at >= _iso(started) for at in since):
        return "unknown", "a pull request merged during the read"
    if since:
        return "merged_issue_open", None
    if any(link["merged_at"] and link["merged_at"] > (item["reopened_at"] or "")
           and not link["into_default"] and link["pull"] not in settled for link in links):
        # GitHub ignores closing keywords there, so only the description can tell.
        return "unknown", "a merged pull request that mentions this issue was not read in full"
    if any(link["state"] == "open" for link in links):
        return "mentioned_by_open_pull", None
    return "no_pull_seen", None


def build(reports, now, max_age, origin):
    coverage, issues, pulls, closers = [], [], {}, {}
    for name, report in reports:
        coverage += [_coverage(name, source, held, now, max_age) for source, held in report.items()]
        entry = report["pulls"]["entry"]
        for number, item in (entry["items"] if entry else {}).items():
            identity = "%s#%s" % (name, number)
            pulls[identity] = _pull(identity, item, entry["default_branch"])
            for row in pulls[identity]["closes"]:
                closers.setdefault(row["issue"], []).append(identity)
    whole = {row["repository"] for row in coverage if (row["source"], row["status"]) == ("pulls", "complete")}
    settled = {identity for identity, row in pulls.items()
               if identity.split("#")[0] in whole and "closes" not in row["unknown"]}
    for name, report in reports:
        entry = report["issues"]["entry"]
        reads = {row["source"]: row["status"] for row in coverage if row["repository"] == name}
        for number, item in (entry["items"] if entry else {}).items():
            identity = "%s#%s" % (name, number)
            links = _links(identity, item, pulls, closers)
            work, reason = _work(item, links, entry["started"], reads, settled)
            closed = item["last_close"]
            issues.append({
                "id": identity, "state": item["state"], "state_reason": item["state_reason"],
                "labels": sorted(item["parts"]["labels"]["rows"]), "assignees": item["assignees"],
                "updated_at": item["updated_at"], "closed_at": item["closed_at"],
                "last_close": closed and dict(closed, pulls=sorted(closed["pulls"], key=_order)),
                "reopens": item["reopens"], "reopened_at": item["reopened_at"],
                "links": links, "work": work, "work_reason": reason, "worker": "unknown",
                # Pull requests that were not read may hold more links.
                "unknown": sorted({*_unknown(item), *(["links"] if reads["pulls"] != "complete" else [])}),
            })
    return {
        "version": VERSION, "origin": origin, "as_of": _iso(now), "max_age_seconds": max_age,
        "coverage": coverage,
        "issues": sorted(issues, key=lambda row: _order(row["id"])),
        "pulls": [pulls[identity] for identity in sorted(pulls, key=_order)],
    }


def counts(snapshot):
    """Reduce a snapshot to numbers, for a check whose result may be published."""
    links = [link for issue in snapshot["issues"] for link in issue["links"]]
    return {
        "coverage": snapshot["coverage"],
        "issues": dict(sorted(Counter(row["work"] for row in snapshot["issues"]).items())),
        "reopened": sum(bool(row["reopens"]) for row in snapshot["issues"]),
        "pulls": dict(sorted(Counter(row["state"] for row in snapshot["pulls"]).items())),
        "links": dict(sorted(Counter(row["relation"] for row in links).items())),
        "cross_repository_links": sum(
            link["pull"].split("#")[0] != row["id"].split("#")[0]
            for row in snapshot["issues"] for link in row["links"]),
        "checks": dict(sorted(Counter(row["checks"]["verdict"] for row in snapshot["pulls"]).items())),
    }
