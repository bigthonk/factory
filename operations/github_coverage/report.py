"""Replay scoped, retained GitHub pages without a transport or a live clock."""
import json
import re
import sys
from email.utils import parsedate_to_datetime

from integrations.github import outcomes, reader
from operations.github_coverage.rollup import import_rollup
from providers.contract import strict_json


ENDPOINTS = ("check_runs", "workflow_runs")
PENDING = {"requested", "queued", "waiting", "pending", "in_progress"}
HEADERS = {"retry-after", "x-ratelimit-remaining", "x-ratelimit-reset"}


def require(condition):
    if not condition:
        raise ValueError("invalid coverage export")


def number(value, minimum=0):
    require(type(value) is int and minimum <= value < 2**53)
    return value


def fields(obj, required, optional=()):
    require(isinstance(obj, dict) and set(required) <= obj.keys() <= set(required) | set(optional))


def retry_time(response, at):
    """Classify denials separately from bounds on the next read in this quota scope."""
    headers = response.headers
    fields(headers, (), HEADERS)
    bounds = []
    if "retry-after" in headers:
        value = headers["retry-after"]
        if re.fullmatch("[0-9]+", value):
            bounds.append(at + int(value))
        else:
            date = parsedate_to_datetime(value)
            require(date.tzinfo is not None)
            bounds.append(int(date.timestamp()))

    exhausted = False
    if "x-ratelimit-remaining" in headers:
        require(re.fullmatch("[0-9]+", headers["x-ratelimit-remaining"]))
        exhausted = int(headers["x-ratelimit-remaining"]) == 0
    rate_message = "rate limit" in response.body.get("message", "").lower()
    limited = response.status == 429 or (
        response.status == 403 and (bool(bounds) or exhausted or rate_message)
    )
    if (limited or exhausted) and "x-ratelimit-reset" in headers:
        reset = headers["x-ratelimit-reset"]
        require(re.fullmatch("[0-9]+", reset))
        bounds.append(int(reset))
    if (limited or exhausted) and not bounds:
        bounds.append(at + reader.DEFAULT_WAIT)
    return limited, number(max([at, *bounds]))


def project(row, endpoint, head):
    """Keep only fields needed for a queue count and the existing head verdict."""
    number(row["id"], 1)
    require(row["status"] in PENDING | {"completed"})
    if row["status"] == "completed":
        require(isinstance(row["conclusion"], str) and row["conclusion"])
    else:
        require(row.get("conclusion") is None)
    if endpoint == "check_runs":
        require(row["head_sha"] == head and isinstance(row["name"], str) and row["name"])
        if row.get("check_suite") is not None:
            number(row["check_suite"]["id"], 1)
        return reader._check(row, None)[1]
    return {key: row.get(key) for key in ("id", "status", "conclusion")}


def observe(read, endpoint, head, since, through):
    """Only a consistent traversal from page one can establish absence."""
    if read is None:
        unknown = (dict(verdict="unknown") if endpoint == "check_runs"
                   else dict(queued_ids=[], queued_runs=None))
        return {"coverage": "unobserved", "observed_at": None, "seen": 0,
                "expected": None, "missing": None, "failure_ids": [], **unknown}, 0
    fields(read, ("at", "pages"))
    at = number(read["at"])
    pages = read["pages"]
    require(since < at <= through and isinstance(pages, list) and pages)
    items = {}
    totals = set()
    state = "incomplete"
    consistent = True
    wait = 0
    for index, page in enumerate(pages, 1):
        fields(page, ("page", "status"), ("end", "headers", "body"))
        consistent &= number(page["page"], 1) == index
        response = reader.Response(number(page["status"]), page.get("headers", {}),
                                   page.get("body", {}))
        require(isinstance(response.body, dict) and
                (response.status == 0 or 100 <= response.status <= 599))
        limited, bound = retry_time(response, at)
        wait = max(wait, bound)
        if response.status != 200:
            require(index == len(pages))
            if limited:
                state = "rate_limited"
            elif response.status in (401, 403):
                state = "forbidden"
            elif 0 < response.status < 500:
                state = "unavailable"
            break

        end = page.get("end")
        require(end is None or type(end) is bool)
        if index < len(pages):
            consistent &= end is False
        body = response.body
        if "total_count" in body:
            totals.add(number(body["total_count"]))
        else:
            consistent = False
        if endpoint not in body:
            consistent = False
            continue
        require(isinstance(body[endpoint], list))
        if not body[endpoint] and len(pages) > 1:
            consistent = False
        for row in body[endpoint]:
            item = project(row, endpoint, head)
            if item["id"] in items:
                require(items[item["id"]] == item)
                consistent = False
            items[item["id"]] = item
        if index == len(pages) and end and consistent and totals == {len(items)}:
            state = "complete" if items else "confirmed_empty"

    expected = next(iter(totals)) if len(totals) == 1 else None
    missing = expected - len(items) if expected is not None and expected > len(items) else None
    complete = state in ("complete", "confirmed_empty")
    result = dict(coverage=state, observed_at=at, seen=len(items), expected=expected,
                  missing=0 if complete else missing)
    if endpoint == "check_runs":
        result["verdict"], _ = outcomes._verdict(dict(items=items, complete=complete), head)
    else:
        queued = sorted(i for i, row in items.items() if row["status"] == "queued")
        result.update(queued_ids=queued, queued_runs=len(queued) if complete else None)
    result["failure_ids"] = sorted(
        i for i, row in items.items()
        if row["status"] == "completed" and row["conclusion"] not in outcomes.ACCEPTABLE
    )
    return result, wait


def gap_history(row, previous, failures, through):
    """Date the first and latest sightings of each additional failed ID."""
    baseline = set()
    if previous:
        row["last_complete"] = dict(previous, age_s=through - previous["observed_at"])
        baseline = set(previous["failure_ids"])
    for item in set(row["failure_ids"]) - baseline:
        first, _ = failures.get(item, (row["observed_at"], None))
        failures[item] = first, row["observed_at"]
    row["failures_during_gap"] = [
        dict(id=i, first_seen=first, first_age_s=through - first,
             last_seen=last, last_age_s=through - last)
        for i, (first, last) in sorted(failures.items())
    ]


def replay(data):
    fields(data, ("repositories", "snapshots"))
    repos = data["repositories"]
    require(isinstance(repos, dict) and repos)
    for alias, scope in repos.items():
        require(re.fullmatch("p[1-9][0-9]{0,8}", alias))
        fields(scope, ("pr", "head"), ("name_with_owner",))
        if "name_with_owner" in scope:
            name = scope["name_with_owner"]
            require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", name)
                    and name.split("/")[1] not in (".", ".."))
        number(scope["pr"], 1)
        require(re.fullmatch("[0-9a-f]{40}", scope["head"]))

    require(isinstance(data["snapshots"], list) and data["snapshots"])
    since = -1
    resume = 0
    denied = set()
    last_complete = {}
    partial_failures = {}
    reports = []
    for snapshot in data["snapshots"]:
        fields(snapshot, ("through", "reads"))
        through = number(snapshot["through"])
        require(through > since)
        fields(snapshot["reads"], (), repos)
        output = {}
        gaps = 0
        candidate = None
        for alias, scope in sorted(repos.items()):
            reads = snapshot["reads"].get(alias, {})
            fields(reads, (), (*ENDPOINTS, "rollup"))
            output[alias] = dict(pr=scope["pr"], head=scope["head"])
            # A PR observation cannot fill either REST gap or authorize a retry.
            if reads.get("rollup") is not None:
                require("name_with_owner" in scope)
                read = reads["rollup"]
                fields(read, ("at", "pages"))
                at = number(read["at"])
                require(since < at <= through and isinstance(read["pages"], list) and read["pages"])
                output[alias]["rollup"] = dict(import_rollup(read["pages"], scope),
                                               observed_at=at, age_s=through - at)
            for endpoint in ENDPOINTS:
                key = (alias, endpoint)
                read = reads.get(endpoint)
                row, bound = observe(read, endpoint, scope["head"], since, through)
                resume = max(resume, bound)
                state = row["coverage"]
                output[alias][endpoint] = row
                if state in ("forbidden", "unavailable"):
                    denied.add(key)
                elif read and read["pages"][0]["page"] == 1 and read["pages"][0]["status"] == 200:
                    denied.discard(key)
                if state in ("complete", "confirmed_empty"):
                    last_complete[key] = row.copy()
                    partial_failures.pop(key, None)
                else:
                    gaps += 1
                    if candidate is None and key not in denied and state != "unobserved":
                        candidate = dict(repository=alias, endpoint=endpoint, page=1)
                    gap_history(row, last_complete.get(key), partial_failures.setdefault(key, {}),
                                through)
                at = row["observed_at"]
                row["age_s"] = None if at is None else through - at
        if candidate:
            candidate["not_before"] = max(through, resume)
        reports.append(dict(through=through, endpoints=len(repos) * len(ENDPOINTS),
                            gaps=gaps, repositories=output, recovery=candidate))
        since = through
    return reports


if __name__ == "__main__":
    try:
        result = replay(strict_json(sys.stdin.buffer.read().decode("utf-8")))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
        sys.exit("invalid coverage export")
    print(json.dumps(result, indent=2, sort_keys=True))
