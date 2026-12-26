"""Build invented exports in GitHub's shape. Run this file to rewrite fixtures/export.json."""
import json
from pathlib import Path

SAMPLE = Path(__file__).with_name("fixtures") / "export.json"
WORKFLOWS = {"tests": 1, "docs": 2}
AS_OF = "2026-02-10T12:00:00Z"
REPOSITORY = "demo/app"


def at(day, hour, minute=0):
    return "2026-02-%02dT%02d:%02d:00Z" % (day, hour, minute)


def listing(*nodes, more=False):
    return {"pageInfo": {"hasNextPage": more}, "nodes": list(nodes)}


def run(order, name="unit", conclusion="SUCCESS", start=at(9, 1), end=at(9, 2)):
    """One check run. A conclusion of None is still running."""
    return {"databaseId": order, "name": name, "status": "COMPLETED" if conclusion else "IN_PROGRESS",
            "conclusion": conclusion, "startedAt": start, "completedAt": end if conclusion else None}


def suite(*runs, workflow="tests", status="COMPLETED", conclusion="SUCCESS", created=at(9, 1), app="github-actions",
          number=None):
    return {"status": status, "conclusion": conclusion, "createdAt": created, "app": {"slug": app},
            "workflowRun": {"event": "pull_request", "workflow": {
                "databaseId": number or WORKFLOWS[workflow], "name": workflow}} if workflow else None,
            "checkRuns": listing(*runs)}


def review(state="APPROVED", commit=None, submitted=at(9, 3)):
    return {"state": state, "submittedAt": submitted, "commit": commit and {"oid": commit}}


def thread(login="reviewer", resolved=False, created=at(9, 4)):
    return {"isResolved": resolved, "comments": {"nodes": [{"createdAt": created, "author": {"login": login}}]}}


def linked(number, state="OPEN", repository=REPOSITORY):
    return {"number": number, "state": state, "repository": {"nameWithOwner": repository}}


def issue(number, blocked_by=(), blocking=(), state="OPEN"):
    return dict(linked(number, state), blockedBy={"nodes": list(blocked_by)}, blocking={"nodes": list(blocking)},
                issueDependenciesSummary={"blockedBy": sum(row["state"] == "OPEN" for row in blocked_by),
                                          "blocking": sum(row["state"] == "OPEN" for row in blocking)})


def pull(number, base="main", parents=(), suites=None, reviews=None, threads=(), closes=(),
         withdrawn=(), requested=None, statuses=None, committed=at(9, 0), moved=(), **fields):
    """An open pull request with a passing check and a current approval, unless told otherwise."""
    head = "head-%d" % number
    raw = {
        "number": number, "state": "OPEN", "isDraft": False, "createdAt": at(8, 0),
        "headRefOid": head, "baseRefName": base, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
        "reviewDecision": None, "mergeQueueEntry": None, "autoMergeRequest": None,
        "author": {"__typename": "User", "login": "author"}, "assignees": {"nodes": []},
        "reviewRequests": {"totalCount": 1 if requested else 0},
        "baseRef": {"associatedPullRequests": listing(*parents)},
        "closingIssuesReferences": listing(*closes),
        "latestOpinionatedReviews": listing(*([review(commit=head)] if reviews is None else reviews)),
        "reviewThreads": listing(*threads),
        "progress": {"nodes": [{"__typename": kind, "createdAt": time} for kind, time in moved]},
        "requested": {"nodes": [{"createdAt": requested}] if requested else []},
        "dismissed": {"pageInfo": {"hasPreviousPage": False}, "nodes": [
            {"previousReviewState": state, "review": {"commit": commit and {"oid": commit}}}
            for state, commit in withdrawn]},
        "commits": {"nodes": [{"commit": {
            "oid": head, "committedDate": committed, "status": statuses and {"contexts": statuses},
            "checkSuites": listing(*([suite(run(number * 10))] if suites is None else suites))}}]},
    }
    return dict(raw, **fields)


def page(*pulls, total=None, more=False, errors=None, repository=REPOSITORY):
    result = {"data": {"repository": {
        "nameWithOwner": repository, "defaultBranchRef": {"name": "main"},
        "pullRequests": dict(listing(*pulls, more=more), totalCount=len(pulls) if total is None else total)}}}
    return dict(result, errors=errors) if errors else result


def sample():
    failed = suite(run(141, conclusion="FAILURE", start=at(9, 1), end=at(9, 2)), conclusion="FAILURE")
    retried = suite(run(121, conclusion="FAILURE", start=at(9, 1), end=at(9, 2)),
                    run(122, start=at(9, 5), end=at(9, 6)))
    flaky = suite(run(181, start=at(9, 1), end=at(9, 2)),
                  run(182, conclusion="FAILURE", start=at(9, 5), end=at(9, 6)), conclusion="FAILURE")
    running = suite(run(231, conclusion=None, start=at(10, 11)), status="IN_PROGRESS", conclusion=None,
                    created=at(10, 11))
    refused = pull(22)
    refused["commits"]["nodes"][0]["commit"]["checkSuites"] = None
    first = [
        # A new commit after approval. Branch protection dismissed the approval of the old head.
        pull(11, reviews=[], withdrawn=[("APPROVED", "head-11-old")], reviewDecision="REVIEW_REQUIRED",
             mergeStateStatus="BLOCKED", committed=at(9, 12), suites=[suite(run(110, start=at(9, 12), end=at(9, 13)))]),
        pull(12, suites=[retried]),  # The failed check was superseded by a passing rerun.
        pull(13, isDraft=True, suites=[failed], reviews=[]),
        # A stack of three. The bottom has a genuine failure.
        pull(14, suites=[failed], closes=[issue(4, blocking=[linked(5)])], mergeStateStatus="BLOCKED"),
        pull(15, base="part-1", parents=[{"number": 14, "state": "OPEN"}]),
        pull(16, base="part-2", parents=[{"number": 15, "state": "OPEN"}]),
    ]
    second = [
        pull(17, mergeable="CONFLICTING", mergeStateStatus="DIRTY", closes=[issue(6, blocking=[linked(7)])]),
        pull(18, suites=[flaky], mergeStateStatus="UNSTABLE"),  # It passed, then failed on the same head.
        pull(19, threads=[thread(), thread(resolved=True)]),
        pull(20, mergeable="CONFLICTING", mergeStateStatus="DIRTY", author={"__typename": "Bot", "login": "updates"}),
        pull(21, closes=[issue(5, blocked_by=[linked(4)])]),
        refused,
        pull(23, suites=[running], committed=at(10, 11), mergeStateStatus="UNSTABLE"),
    ]
    path = ["repository", "pullRequests", "nodes", 5, "commits", "nodes", 0, "commit", "checkSuites"]
    return [page(*first, total=13, more=True),
            page(*second, total=13, errors=[{"type": "FORBIDDEN", "path": path, "message": "refused"}])]


def write(pages, path):
    """Write one pull request per line."""
    text = json.dumps(pages, separators=(",", ":"))
    path.write_text(text.replace('{"number":', '\n{"number":') + "\n", encoding="utf-8")


if __name__ == "__main__":
    write(sample(), SAMPLE)
