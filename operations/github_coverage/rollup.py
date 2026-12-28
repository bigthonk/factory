"""Project a single saved GraphQL traversal onto the frozen PR scope."""
import re

from integrations.github.outcomes import ACCEPTABLE


STATES = {"SUCCESS", "PENDING", "EXPECTED", "FAILURE", "ERROR"}
ACTIVE = {"QUEUED", "PENDING", "IN_PROGRESS", "WAITING", "REQUESTED"}
FAILED = {"ACTION_REQUIRED", "CANCELLED", "FAILURE", "STALE", "STARTUP_FAILURE", "TIMED_OUT"}
PASSED = {value.upper() for value in ACCEPTABLE}


def positive(value):
    return value if type(value) is int and 0 < value < 2**63 else None


def position(point):
    if not isinstance(point, dict):
        point = {}
    return dict(line=positive(point.get("line")), column=positive(point.get("column")))


def source_path(path):
    """Keep printable relative Git paths including package and language punctuation."""
    if (isinstance(path, str) and path.isprintable() and ":" not in path
            and "\\" not in path and not {"", ".", "..", "~"}.intersection(path.split("/"))):
        return path
    return None


def annotations(connection):
    """Only retain source coordinates. A hidden annotation is not a zero."""
    if not isinstance(connection, dict) or not connection:
        return dict(coverage="unknown", locations=[])
    nodes = connection.get("nodes")
    if not isinstance(nodes, list):
        return dict(coverage="incomplete", locations=[])
    count = connection.get("totalCount")
    info = connection.get("pageInfo")
    complete = (type(count) is int and count == len(nodes)
                and isinstance(info, dict) and info.get("hasNextPage") is False)
    locations = []
    for node in nodes:
        if not isinstance(node, dict):
            complete = False
            continue
        path = source_path(node.get("path"))
        span = node.get("location")
        if not isinstance(span, dict):
            span = {}
        start, end = position(span.get("start")), position(span.get("end"))
        if not path or not start["line"] or not end["line"]:
            complete = False
        if path or start["line"] or end["line"]:
            locations.append(dict(path=path, start=start, end=end))
    return dict(coverage="complete" if complete else "incomplete", locations=locations)


def attempt(url, repository):
    # Do not relay external targets, query parameters, fragments or other repos.
    prefix = "https://github.com/" + repository + "/actions/runs/"
    match = re.fullmatch(re.escape(prefix) + r"[1-9][0-9]*(?:/attempts/[1-9][0-9]*)?"
                         r"(?:/job/([1-9][0-9]*))?", url or "")
    if not match:
        return dict(attempt_url=None, job_id=None)
    return dict(attempt_url=url, job_id=int(match[1]) if match[1] else None)


def context(node, repository):
    kind = node.get("__typename")
    if kind == "StatusContext":
        name = node.get("context")
        state = node.get("state")
        result = state if state in STATES else None
        extra = {}
    elif kind == "CheckRun":
        name = node.get("name")
        status, conclusion = node.get("status"), node.get("conclusion")
        result = None
        if status == "COMPLETED" and conclusion in FAILED | PASSED:
            result = conclusion
        elif status in ACTIVE and conclusion is None:
            result = status
        extra = dict(check_id=positive(node.get("databaseId")),
                     annotations=annotations(node.get("annotations")),
                     **attempt(node.get("detailsUrl"), repository))
    else:
        return None

    if not isinstance(name, str) or not name.strip() or not name.isprintable() or "://" in name:
        name = None
    failed = None
    if result in FAILED | {"ERROR"}:
        failed = True
    elif result in PASSED:
        failed = False
    return dict(kind=kind, name=name, result=result, failed=failed, **extra)


def scoped_rollup(page, scope, gaps):
    repository = (page.get("data") or {}).get("repository") or {}
    pull = repository.get("pullRequest") or {}
    commits = (pull.get("commits") or {}).get("nodes") or []
    if (repository.get("nameWithOwner") != scope["name_with_owner"]
            or type(pull.get("number")) is not int or pull["number"] != scope["pr"]):
        gaps.add("missing_or_foreign_pr")
        return None
    commit = (commits[0] or {}).get("commit") if len(commits) == 1 else None
    if not commit or pull.get("headRefOid") != scope["head"] or commit.get("oid") != scope["head"]:
        gaps.add("missing_or_stale_head")
        return None
    rollup = commit.get("statusCheckRollup")
    if not rollup:
        gaps.add("missing_rollup")
    return rollup


def import_rollup(pages, scope):
    repository = scope["name_with_owner"]
    gaps, totals, states, cursors = set(), set(), set(), set()
    items = {}
    after = None
    for index, page in enumerate(pages):
        if page.get("errors"):
            gaps.add("graphql_errors")
        if "after" not in page or page["after"] != after:
            gaps.add("cursor_gap")
        rollup = scoped_rollup(page, scope, gaps)
        if not rollup:
            continue
        state = rollup.get("state")
        if state in STATES:
            states.add(state)
        else:
            gaps.add("missing_state")

        connection = rollup.get("contexts") or {}
        count = connection.get("totalCount")
        if type(count) is int and count >= 0:
            totals.add(count)
        else:
            gaps.add("missing_total")
        info = connection.get("pageInfo") or {}
        after = info.get("endCursor")
        if after is not None and after in cursors:
            gaps.add("cursor_gap")
        if index == len(pages) - 1:
            if info.get("hasNextPage") is not False:
                gaps.add("truncated")
        elif (info.get("hasNextPage") is not True or not isinstance(after, str)
              or not after):
            gaps.add("cursor_gap")
        cursors.add(after)

        nodes = connection.get("nodes")
        if not isinstance(nodes, list) or (not nodes and len(pages) > 1):
            gaps.add("missing_contexts")
            continue
        for node in nodes:
            item = context(node or {}, repository)
            identity = (node or {}).get("id")
            if not item:
                gaps.add("missing_context")
                continue
            if not isinstance(identity, str) or not identity:
                gaps.add("missing_identity")
                identity = ("unidentified", len(items))
            if item["name"] is None or item["result"] is None:
                gaps.add("missing_context")
            if identity in items:
                gaps.add("duplicate_context")
                if items[identity] != item:
                    raise ValueError("conflicting contexts")
            items[identity] = item

    seen = len(items)
    expected = next(iter(totals)) if len(totals) == 1 else None
    if expected != seen:
        gaps.add("count_mismatch")
    if len(states) > 1:
        gaps.add("changing_state")
    complete = not gaps
    missing = expected - seen if expected is not None and expected > seen else None
    return dict(coverage=("confirmed_empty" if not seen else "complete") if complete else "incomplete",
                seen=seen, expected=expected, missing=0 if complete else missing,
                gaps=sorted(gaps), reported_states=sorted(states), contexts=list(items.values()))
