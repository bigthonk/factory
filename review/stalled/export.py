"""Turn saved export pages into plain facts. What was not read is named, never guessed."""
import json
import re
from collections import namedtuple
from datetime import datetime
from pathlib import Path

GOOD = ("SUCCESS", "NEUTRAL", "SKIPPED")
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
TIMELINE = {
    "HeadRefForcePushedEvent": "head was force-pushed",
    "ReadyForReviewEvent": "marked ready for review",
    "BaseRefChangedEvent": "base branch changed",
    "ReopenedEvent": "reopened",
}

# What each exported field is evidence for. A gap anywhere inside a field leaves its topic unknown.
TOPICS = {
    "author": "ownership", "assignees": "ownership",
    "mergeable": "mergeability", "mergeStateStatus": "mergeability",
    "mergeQueueEntry": "merge requests", "autoMergeRequest": "merge requests",
    "baseRef": "dependencies", "closingIssuesReferences": "dependencies",
    "reviewDecision": "reviews", "reviewRequests": "reviews", "latestOpinionatedReviews": "reviews",
    "dismissed": "reviews", "reviewThreads": "review threads",
    "progress": "progress", "requested": "progress", "commits": "checks",
}

# One result of one check on the head. `group` is the workflow and trigger it belongs to.
Run = namedtuple("Run", "order group name status conclusion started completed")
Suite = namedtuple("Suite", "group name status conclusion created runs")


def when(value):
    if not isinstance(value, str) or not STAMP.fullmatch(value):
        raise ValueError("expected a UTC time such as 2026-01-01T00:00:00Z")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")


def drop_refused(page):
    """Delete each field GitHub refused and mark its pull request, so it cannot read as an empty answer."""
    for error in page.get("errors") or []:
        path = error.get("path")
        if not path:
            raise ValueError("the export failed: GitHub returned an error with no location")
        parent = page["data"]
        if path[:3] == ["repository", "pullRequests", "nodes"] and len(path) > 4:
            pull = parent["repository"]["pullRequests"]["nodes"][path[3]]
            if pull:
                pull.setdefault("refused", []).append(path[4])
        for step in path[:-1]:
            below = parent[step] if isinstance(parent, list) else parent.get(step)
            if below is None:
                break  # GitHub blanked the parent too. Drop the outermost blank.
            parent = below
        else:
            step = path[-1]
        if isinstance(parent, list):
            parent[step] = None
        else:
            parent.pop(step, None)


def rows(node, key):
    """Return the entries of a list field and whether that is all of them."""
    found = node.get(key)
    if found is None:
        return [], False
    entries = [entry for entry in found["nodes"] if entry is not None]
    more = found.get("pageInfo", {}).get("hasNextPage", False)
    return entries, not more and len(entries) == len(found["nodes"])


def name_of(repository, number):
    return "%s#%d" % (repository, number)


class Pull:
    """Facts about one open pull request. `unknown` maps a topic to why it cannot be judged."""

    def __init__(self, raw, repository, trunks, shared):
        self.key, self.repository = name_of(repository, raw["number"]), repository
        self.head, self.draft = raw["headRefOid"], raw["isDraft"]
        self.notes = []
        self.unknown = {topic: "GitHub refused part of it, or the export lacks it" for field, topic in TOPICS.items()
                        if field not in raw or field in raw.get("refused", [])}
        self.events = [(when(raw["createdAt"]), "opened")]  # (time, what moved the change)
        self.stamps = [when(raw["createdAt"])]  # times set by GitHub itself
        if not isinstance(self.head, str) or not self.head or type(self.draft) is not bool:
            raise ValueError("a pull request has no head or draft state")
        self.read_owner(raw, shared)
        self.read_merge(raw)
        self.read_dependencies(raw, trunks)
        self.read_reviews(raw)
        self.read_timeline(raw)
        self.read_checks(raw)

    def read_owner(self, raw, shared):
        """An owner is an assignee, or else a personal author. A shared account is neither."""
        def personal(login):
            return isinstance(login, str) and login.casefold() not in shared

        author = raw.get("author") or {}
        assignees, whole = rows(raw, "assignees")
        self.owner = "none"
        self.logins = {entry["login"] for entry in assignees if personal(entry["login"])}
        if self.logins:
            self.owner = "assignee"
        if author.get("__typename") in ("User", "EnterpriseUserAccount") and personal(author["login"]):
            self.logins.add(author["login"])
            if self.owner == "none":
                self.owner = "author"
        if self.owner == "none" and (not whole or "ownership" in self.unknown):
            self.owner = "unknown"
            self.unknown.setdefault("ownership", "not every assignee was read")

    def read_merge(self, raw):
        self.mergeable, self.merge_state = raw.get("mergeable"), raw.get("mergeStateStatus")
        # When someone asked GitHub to merge it, or None.
        asked = [(raw.get("mergeQueueEntry") or {}).get("enqueuedAt"),
                 (raw.get("autoMergeRequest") or {}).get("enabledAt")]
        self.queued_at = max((when(at) for at in asked if at), default=None)
        self.stamps += [self.queued_at] if self.queued_at else []
        if self.merge_state == "DIRTY":
            self.mergeable = "CONFLICTING"
        elif self.mergeable != "CONFLICTING" and "UNKNOWN" in (
                self.mergeable or "UNKNOWN", self.merge_state or "UNKNOWN"):
            self.unknown.setdefault("mergeability", "GitHub had not worked it out yet")

    def read_dependencies(self, raw, trunks):
        self.parents, self.finished_base = [], None
        self.closes, self.blockers, self.blocks = [], [], []
        gaps = []
        if raw["baseRefName"] not in trunks and "baseRef" in raw:
            if raw["baseRef"] is None:
                self.finished_base = "its base branch was deleted"
            else:
                carriers, whole = rows(raw["baseRef"], "associatedPullRequests")
                self.parents = [name_of(self.repository, entry["number"]) for entry in carriers
                                if entry["state"] == "OPEN"]
                if not whole:
                    gaps.append("not every pull request from the base branch was read")
                elif not self.parents and carriers:
                    last = max(carriers, key=lambda entry: entry["number"])
                    self.finished_base = "its base branch belongs to #%d, which is already %s" % (
                        last["number"], last["state"].lower())
                elif not self.parents:
                    self.notes.append("the base is not a default branch and has no pull request of its own")
        issues, whole = rows(raw, "closingIssuesReferences")
        if not whole:
            gaps.append("not every linked issue was read")
        for issue in issues:
            key = name_of(issue["repository"]["nameWithOwner"], issue["number"])
            self.closes.append(key)
            if issue["state"] != "OPEN":
                continue
            for field, found in (("blockedBy", self.blockers), ("blocking", self.blocks)):
                seen = [entry for entry in rows(issue, field)[0] if entry["state"] == "OPEN"]
                found += [(key, name_of(entry["repository"]["nameWithOwner"], entry["number"])) for entry in seen]
                total = (issue.get("issueDependenciesSummary") or {}).get(field)
                if total is None or total > len(seen):
                    gaps.append("some issues linked to %s were not readable" % key)
        self.blockers = [link for link in self.blockers if link[1] not in self.closes]
        if gaps:
            self.unknown.setdefault("dependencies", "; ".join(dict.fromkeys(gaps)))

    def read_reviews(self, raw):
        opinions, whole = rows(raw, "latestOpinionatedReviews")
        self.opinions = [(entry["state"], (entry.get("commit") or {}).get("oid"), when(entry["submittedAt"]))
                         for entry in opinions
                         if entry["state"] != "DISMISSED" and entry.get("commit", {}) != {}]  # {} was refused.
        # Branch protection dismisses an approval when the head moves. Only the event says it was one.
        dismissed, dismissed_whole = rows(raw, "dismissed")
        self.withdrawn = [((entry.get("review") or {}).get("commit") or {}).get("oid") for entry in dismissed
                          if entry["previousReviewState"] == "APPROVED"]
        self.stamps += [at for _, _, at in self.opinions]
        self.events += [(at, "review of the current head") for state, commit, at in self.opinions
                        if commit == self.head]
        self.decision = raw.get("reviewDecision")
        asked = raw.get("reviewRequests")
        self.asked = bool(asked and asked["totalCount"])
        if not (whole and dismissed_whole):
            self.unknown.setdefault("reviews", "not every review was read")
        threads, whole = rows(raw, "reviewThreads")
        if not whole:
            self.unknown.setdefault("review threads", "not every review thread was read")
        # The side that did not write the last comment has the next turn.
        self.owner_threads, self.reviewer_threads = [], []
        for thread in threads:
            if thread["isResolved"]:
                continue
            last = (rows(thread, "comments")[0] or [{}])[-1]
            if "author" not in last or "createdAt" not in last or last["author"] == {}:
                continue  # Whose turn it is was refused, and the topic is already marked.
            answered = (last["author"] or {}).get("login") in self.logins
            (self.reviewer_threads if answered else self.owner_threads).append(when(last["createdAt"]))

    def read_timeline(self, raw):
        moved, _ = rows(raw, "progress")
        self.events += [(when(entry["createdAt"]), TIMELINE[entry["__typename"]]) for entry in moved]
        requests, _ = rows(raw, "requested")
        self.asked_at = when(requests[-1]["createdAt"]) if requests else None
        self.stamps += [at for at, _ in self.events] + ([self.asked_at] if requests else [])

    def read_checks(self, raw):
        self.runs, self.suites, self.statuses = [], [], []
        commits, _ = rows(raw, "commits")
        commit = commits[-1]["commit"] if commits else None
        if not commit or commit["oid"] != self.head:
            self.unknown.setdefault("checks", "results for the current head were not read")
            return
        self.events.append((when(commit["committedDate"]), "head commit was made"))
        suites, whole = rows(commit, "checkSuites")
        for status in (commit.get("status") or {}).get("contexts", []):
            self.statuses.append((status["context"], status["state"], when(status["createdAt"])))
        for suite in suites:
            workflow, app = suite.get("workflowRun"), (suite.get("app") or {}).get("slug")
            name = workflow["workflow"]["name"] if workflow else app
            group = (app, name, workflow["event"] if workflow else None)
            found, all_runs = rows(suite, "checkRuns")
            whole = whole and all_runs
            created = when(suite["createdAt"])
            self.stamps.append(created)
            runs = [Run(entry["databaseId"], group, entry["name"], entry["status"], entry["conclusion"],
                        entry["startedAt"] and when(entry["startedAt"]),
                        entry["completedAt"] and when(entry["completedAt"])) for entry in found]
            self.runs += runs
            # Apps open suites they never use. Only a workflow with no jobs means anything.
            if runs or workflow:
                self.suites.append(Suite(group, name, suite["status"], suite["conclusion"], created, len(runs)))
        if not whole:
            self.unknown.setdefault("checks", "not every check on the current head was read")


def read(paths, trunks=(), shared=()):
    """Return the open pull requests by key, and the repositories whose list is incomplete."""
    pulls, partial = {}, set()
    shared = {login.casefold() for login in shared}
    for path in paths:
        pages = json.loads(Path(path).read_text(encoding="utf-8"))
        try:
            whole, seen, total, repository = False, set(), 0, None
            for page in pages if isinstance(pages, list) else [pages]:
                drop_refused(page)
                source = page["data"].get("repository")
                if source is None:
                    raise ValueError("the export failed: GitHub did not return the repository")
                repository = source["nameWithOwner"]
                default = {source["defaultBranchRef"]["name"]}
                listing = source["pullRequests"]
                found, _ = rows(source, "pullRequests")
                whole, total = not listing["pageInfo"]["hasNextPage"], listing["totalCount"]
                for raw in found:
                    seen.add(raw["number"])
                    if raw["state"] == "OPEN":
                        pull = Pull(raw, repository, default | set(trunks), shared)
                        pulls[pull.key] = pull
            if repository is None:
                raise ValueError("the export holds no pages")
            if not whole or len(seen) < total:
                partial.add(repository)
        except (KeyError, TypeError, AttributeError, IndexError) as error:
            raise ValueError("not a usable export: a field that every entry needs is missing or refused (%s: %s)" % (
                type(error).__name__, error)) from error
    return pulls, partial
