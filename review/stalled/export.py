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
Run = namedtuple("Run", "order group name status conclusion started completed created")
Suite = namedtuple("Suite", "group name status conclusion created runs unfinished ended")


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


def each(entries, parse):
    """Parse every entry and say whether that worked for all of them. One bad entry must not cost the rest."""
    found = []
    for entry in entries:
        try:
            found.append(parse(entry))
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
    return found, len(found) == len(entries)


def rows(node, key, parse, paged=True):
    """Return the parsed entries of a list field and whether that is all of them.

    With `paged`, the query asked whether there are more, so a list that does not say is not whole."""
    field = node.get(key) or {}
    if not isinstance(field.get("nodes"), list):
        return [], False
    found, whole = each(field["nodes"], parse)
    if paged:
        info = field.get("pageInfo") or {}
        more = [info[flag] for flag in ("hasNextPage", "hasPreviousPage") if flag in info]
        whole = whole and len(more) == 1 and more[0] is False
    return found, whole


def text(value):
    if not isinstance(value, str) or not value:
        raise ValueError("expected text")
    return value


def flag(value):
    if type(value) is not bool:
        raise ValueError("expected true or false")
    return value


def number_of(entry):
    number = entry["number"]
    if type(number) is not int or number < 1:
        raise ValueError("expected a positive integer")
    return number


def conclusion_of(entry):
    value = entry["conclusion"]
    return None if value is None else text(value)


def state_of(entry):
    if entry["state"] not in ("OPEN", "CLOSED", "MERGED"):
        raise ValueError("expected a state")
    return entry["state"]


def inner(entry, key, below):
    """Read `below` inside a field that may be null. A refused one raises, unlike a null one."""
    return None if entry[key] is None else text(entry[key][below])


def name_of(repository, number):
    return "%s#%d" % (repository, number)


class Pull:
    """Facts about one open pull request. `unknown` maps a topic to why it cannot be judged."""

    def __init__(self, raw, repository, trunks, shared):
        self.key, self.repository = name_of(repository, raw["number"]), repository
        self.head, self.draft, self.base = text(raw["headRefOid"]), flag(raw["isDraft"]), text(raw["baseRefName"])
        self.notes = []
        self.unknown = {topic: "GitHub refused part of it, or the export lacks it" for field, topic in TOPICS.items()
                        if field not in raw or field in raw.get("refused", [])}
        self.events = [(when(raw["createdAt"]), "opened")]  # (time, what moved the change)
        self.stamps = [when(raw["createdAt"])]  # times set by GitHub itself
        self.read_owner(raw, shared)
        self.read_merge(raw)
        self.read_dependencies(raw, trunks)
        self.read_reviews(raw)
        self.read_timeline(raw)
        self.read_checks(raw)

    def gap(self, topic, reason):
        self.unknown.setdefault(topic, reason)

    def read_owner(self, raw, shared):
        """An owner is an assignee, or else a personal author. A shared account is neither."""
        def personal(login):
            return isinstance(login, str) and login.casefold() not in shared

        author = raw.get("author") or {}
        if raw.get("author") is not None and not (author.get("__typename") and author.get("login")):
            self.gap("ownership", "the author was not read")
        assignees, whole = rows(raw, "assignees", lambda entry: text(entry["login"]))
        if not whole:
            self.gap("ownership", "not every assignee was read")
        self.owner = "none"
        self.logins = {login for login in assignees if personal(login)}
        if self.logins:
            self.owner = "assignee"
        if author.get("__typename") in ("User", "EnterpriseUserAccount") and personal(author.get("login")):
            self.logins.add(author["login"])
            if self.owner == "none":
                self.owner = "author"
        if self.owner == "none" and "ownership" in self.unknown:
            self.owner = "unknown"

    def read_merge(self, raw):
        self.mergeable, self.merge_state = raw.get("mergeable"), raw.get("mergeStateStatus")
        if (self.mergeable not in ("MERGEABLE", "CONFLICTING", "UNKNOWN") or
                self.merge_state not in ("BEHIND", "BLOCKED", "CLEAN", "DIRTY", "DRAFT", "HAS_HOOKS",
                                         "UNKNOWN", "UNSTABLE")):
            self.gap("mergeability", "the export lacks a recognized merge state")
        # When someone asked GitHub to merge it, or None.
        asked, whole = each([(raw[field], key) for field, key in (
            ("mergeQueueEntry", "enqueuedAt"), ("autoMergeRequest", "enabledAt")) if raw.get(field) is not None],
            lambda entry: when(entry[0][entry[1]]))
        if not whole:
            self.gap("merge requests", "a merge was requested, but not when")
        self.queued_at = max(asked, default=None)
        self.stamps += [self.queued_at] if self.queued_at else []
        if self.merge_state == "DIRTY":
            self.mergeable = "CONFLICTING"
        elif self.mergeable != "CONFLICTING" and "UNKNOWN" in (
                self.mergeable or "UNKNOWN", self.merge_state or "UNKNOWN"):
            self.gap("mergeability", "GitHub had not worked it out yet")

    def read_dependencies(self, raw, trunks):
        self.parents, self.finished_base = [], None
        self.closes, self.blockers, self.blocks = [], [], []
        gaps = []
        if self.base not in trunks and "baseRef" in raw:
            if raw["baseRef"] is None:
                self.finished_base = "its base branch was deleted"
            else:
                carriers, whole = rows(raw["baseRef"], "associatedPullRequests",
                                       lambda entry: (number_of(entry), state_of(entry)))
                self.parents = [name_of(self.repository, number) for number, state in carriers if state == "OPEN"]
                if not whole:
                    gaps.append("not every pull request from the base branch was read")
                elif not self.parents and carriers:
                    self.finished_base = "its base branch belongs to #%d, which is already %s" % (
                        max(carriers)[0], max(carriers)[1].lower())
                elif not self.parents:
                    self.notes.append("the base is not a default branch and has no pull request of its own")

        def link(entry):
            return state_of(entry), name_of(text(entry["repository"]["nameWithOwner"]), number_of(entry))

        issues, whole = rows(raw, "closingIssuesReferences", lambda entry: (*link(entry), entry))
        if not whole:
            gaps.append("not every linked issue was read")
        for state, key, issue in issues:
            self.closes.append(key)
            if state != "OPEN":
                continue
            for field, found in (("blockedBy", self.blockers), ("blocking", self.blocks)):
                seen = [other for state, other in rows(issue, field, link, paged=False)[0] if state == "OPEN"]
                found += [(key, other) for other in seen]
                total = (issue.get("issueDependenciesSummary") or {}).get(field)
                if total is None or total > len(seen):
                    gaps.append("some issues linked to %s were not readable" % key)
        self.blockers = [link for link in self.blockers if link[1] not in self.closes]
        if gaps:
            self.gap("dependencies", "; ".join(dict.fromkeys(gaps)))

    def read_reviews(self, raw):
        opinions, whole = rows(raw, "latestOpinionatedReviews", lambda entry: (
            text(entry["state"]), inner(entry, "commit", "oid"), when(entry["submittedAt"])))
        self.opinions = [entry for entry in opinions if entry[0] != "DISMISSED"]
        # Branch protection dismisses an approval when the head moves. Only the event says it was one.
        dismissed, dismissed_whole = rows(raw, "dismissed", lambda entry: (
            text(entry["previousReviewState"]),
            None if entry["review"] is None else inner(entry["review"], "commit", "oid")))
        self.withdrawn = [commit for state, commit in dismissed if state == "APPROVED"]
        self.stamps += [at for _, _, at in self.opinions]
        self.events += [(at, "review of the current head") for state, commit, at in self.opinions
                        if commit == self.head]
        self.decision = raw.get("reviewDecision")
        asked = (raw.get("reviewRequests") or {}).get("totalCount")
        self.asked = None if asked is None else asked > 0  # None means that it was not readable.
        if not (whole and dismissed_whole) or self.asked is None:
            self.gap("reviews", "not every review or request was read")
        threads, whole = rows(raw, "reviewThreads", lambda entry: (flag(entry["isResolved"]), entry))
        # The side that did not write the last comment has the next turn.
        self.owner_threads, self.reviewer_threads, self.unread_threads = [], [], 0
        for resolved, thread in threads:
            if resolved:
                continue
            last, _ = rows(thread, "comments", lambda entry: (
                inner(entry, "author", "login"), when(entry["createdAt"])), paged=False)
            if last:
                login, at = last[-1]
                self.stamps.append(at)
                (self.reviewer_threads if login in self.logins else self.owner_threads).append(at)
            else:
                self.unread_threads += 1
        if not whole or self.unread_threads:
            self.gap("review threads", "not every review thread was read")

    def read_timeline(self, raw):
        moved, whole = rows(raw, "progress", lambda entry: (
            when(entry["createdAt"]), TIMELINE[entry["__typename"]]), paged=False)
        requests, requests_whole = rows(raw, "requested", lambda entry: when(entry["createdAt"]), paged=False)
        if not (whole and requests_whole):
            self.gap("progress", "not every event was read")
        self.events += moved
        self.asked_at = requests[-1] if requests else None
        self.stamps += [at for at, _ in self.events] + requests

    def read_checks(self, raw):
        self.runs, self.suites, self.statuses = [], [], []
        commits, _ = rows(raw, "commits", lambda entry: entry["commit"], paged=False)
        commit = commits[-1] if commits else None
        if not commit or commit.get("oid") != self.head:
            self.gap("checks", "results for the current head were not read")
            return
        if commit.get("committedDate"):
            self.events.append((when(commit["committedDate"]), "head commit was made"))
        else:
            self.gap("progress", "the date of the head commit was not read")
        status = commit.get("status", {})  # Null means that nobody reported one.
        contexts = status.get("contexts") if isinstance(status, dict) else None
        if status is None:
            contexts = []
        if not isinstance(contexts, list):
            self.gap("checks", "the commit statuses could not be read")
            contexts = []
        self.statuses, statuses_whole = each(contexts, lambda entry: (
            text(entry["context"]), text(entry["state"]), when(entry["createdAt"])))
        self.stamps += [at for _, _, at in self.statuses]
        suites, whole = rows(commit, "checkSuites", self.read_suite)
        for suite, runs, runs_whole in suites:
            whole = whole and runs_whole
            self.stamps.append(suite.created)
            self.runs += runs
            # Apps can leave unused suites queued. Once started, the suite itself is evidence.
            if runs or suite.group[2] or suite.status != "QUEUED" or suite.conclusion is not None:
                self.suites.append(suite)
        if not (whole and statuses_whole):
            self.gap("checks", "not every check on the current head was read")

    @staticmethod
    def read_suite(entry):
        app, workflow = inner(entry, "app", "slug"), entry["workflowRun"]
        name, group = app, (app, None, None)
        if workflow is not None:  # Two workflows can share a name, so only the number tells them apart.
            name = text(workflow["workflow"]["name"])
            group = (app, int(workflow["workflow"]["databaseId"]), text(workflow["event"]))
        created = when(entry["createdAt"])

        def read_run(run):
            return Run(int(run["databaseId"]), group, text(run["name"]), text(run["status"]), conclusion_of(run),
                       run["startedAt"] and when(run["startedAt"]), run["completedAt"] and when(run["completedAt"]), created)

        runs, whole = rows(entry, "checkRuns", read_run)
        unfinished = sum(run.status != "COMPLETED" for run in runs)
        ended = max((run.completed for run in runs if run.completed), default=created)
        suite = Suite(group, name, text(entry["status"]), conclusion_of(entry), created, len(runs), unfinished, ended)
        return suite, runs, whole


def read(paths, trunks=(), shared=()):
    """Return the open pull requests by key, and the repositories whose list is incomplete."""
    pulls, partial = {}, set()
    shared = {login.casefold() for login in shared}

    def pull_of(raw):
        return number_of(raw), Pull(raw, repository, default | set(trunks), shared) if state_of(raw) == "OPEN" else None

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
                found, readable = each(listing["nodes"], pull_of)
                more = listing["pageInfo"]["hasNextPage"]
                if not readable or type(more) is not bool:
                    partial.add(repository)
                whole, total = more is False, listing["totalCount"]
                for number, pull in found:
                    seen.add(number)
                    if pull:
                        pulls[pull.key] = pull
            if repository is None:
                raise ValueError("the export holds no pages")
            if total and not seen:
                raise ValueError("the export holds no readable pull request")
            if not whole or len(seen) < total:
                partial.add(repository)
        except (KeyError, TypeError, AttributeError, IndexError) as error:
            raise ValueError("not a usable export: a field that every entry needs is missing or refused (%s: %s)" % (
                type(error).__name__, error)) from error
    # An open parent can come from a later page. Check only after reading the full export.
    for pull in pulls.values():
        missing = sorted(parent for parent in pull.parents if parent not in pulls)
        if missing:
            partial.add(pull.repository)
            pull.gap("dependencies", "open parent missing from the export: " + ", ".join(missing))
    return pulls, partial
