"""Measure observed review queues and base-sensitive validation offline."""
from collections import defaultdict

from dispatcher.plan import fields, integer
from metrics.ci_usage.ci_usage import label, number
from providers.contract import PROVIDERS
from scheduling.reviewer_reserve.snapshot import rows


class ReceiptConflict(ValueError):
    """The same repository and job ID have incompatible bindings."""


def _minute(value, low, high):
    if integer(value, "minute", low) > high:
        raise ValueError("outside observation window")
    return value


def _service(build, trace, through):
    """Track a contiguous prefix only. Never carry a wait across a hole."""
    done = _minute(build["completed"], 0, through)
    builder, reviewer = build["builder"], build["reviewer"]
    if builder not in PROVIDERS or (reviewer is not None and reviewer not in PROVIDERS):
        raise ValueError("unknown provider")
    if reviewer is None:
        if build["route"] is not None:
            raise ValueError("route without selected reviewer")
    else:
        label(build["route"])
        if reviewer == builder:
            raise ValueError("author cannot be the selected independent reviewer")

    result = dict(completed=done, ready=None, observed_through=None,
                  first_refusal=None, refusal_reason=None, first_start=None, from_completion=None,
                  wait_minutes=None, waiting_at_horizon=None)
    if trace is None:
        return result
    fields(trace, "observation", ("ready", "events"), ("observed_through",))
    ready = _minute(trace["ready"], done, through)
    end = _minute(trace.get("observed_through", through), ready, through)
    result.update(ready=ready, observed_through=end)
    previous = ready
    for event in rows(trace["events"]):
        fields(event, "event", ("minute", "kind", "provider"), ("reason",))
        previous = _minute(event["minute"], previous, end)
        kind = event["kind"]
        if event["provider"] not in PROVIDERS or kind not in ("refused", "started", "completed"):
            raise ValueError("invalid review event")
        if kind != "refused" and "reason" in event:
            raise ValueError("unexpected refusal reason")
        if kind == "refused" and event.get("reason") not in ("quota", "provider", "independence"):
            raise ValueError("invalid refusal")
        if event["provider"] != reviewer or result["first_start"] is not None:
            continue
        if kind == "refused" and result["first_refusal"] is None:
            result.update(first_refusal=previous, refusal_reason=event["reason"])
        if kind == "started":
            result.update(first_start=previous, from_completion=previous - done,
                          wait_minutes=previous - ready, waiting_at_horizon=False)
        if kind == "completed":
            raise ValueError("missing review start")
    if reviewer is not None and result["first_start"] is None:
        if end > ready or end == through:
            result["wait_minutes"] = end - ready
        if end == through:
            result["waiting_at_horizon"] = True
    return result


def _changes(build, service, through):
    """Only new base tips reached while this build was waiting qualify."""
    original = label(build["base"])
    changes = build["changes"]
    if changes is None:
        return None, False
    history = []
    for change in rows(changes):
        fields(change, "change", ("minute", "base"))
        history.append((_minute(change["minute"], 0, through), label(change["base"])))

    ready = service["ready"]
    if ready is None or build["reviewer"] is None:
        return None, False
    start = service["first_start"]
    tips = {}
    uncertain = set()
    for minute, base in history:
        if minute <= ready or base == original or (start is not None and minute >= start):
            continue
        if minute > service["observed_through"]:
            uncertain.add(base)
        else:
            tips[base] = min(minute, tips.get(base, minute))
    # A missing service tail matters only if a new tip could fall within it.
    return tips, uncertain.issubset(tips)


def _jobs(build, issue, seen, through):
    """Deduplicate receipts by repository and job ID, even across attempts."""
    checks = build["checks"]
    if checks is None:
        return [], False
    fields(checks, "checks", ("complete", "jobs"))
    if type(checks["complete"]) is not bool:
        raise ValueError("unknown inventory coverage")
    repo = issue.split("#")[0]
    complete = checks["complete"]
    jobs = {}
    for job in rows(checks["jobs"]):
        fields(job, "receipt", ("id", "head_sha", "base", "workflow", "name",
                                "started", "completed"))
        key = repo, number(job["id"])
        for name in ("head_sha", "base", "workflow", "name"):
            label(job[name])
        started = job["started"]
        if started is not None:
            _minute(started, 0, through)
        if job["completed"] is not None:
            _minute(job["completed"], started or 0, through)
        if seen.setdefault(key, (issue, job)) != (issue, job):
            raise ReceiptConflict("conflicting receipt")
        if job["head_sha"] != build["head_sha"] or started is None:
            complete = False
        else:
            jobs[key] = job
    return sorted(jobs.values(), key=lambda j: (j["started"], j["id"])), complete


def _validation(build, service, jobs, complete, through):
    tips, all_tips_known = _changes(build, service, through)
    exposed = bool(tips) if tips or all_tips_known else None
    result = dict(exposed=exposed, observed_changes=tips, reruns=None, reruns_complete=False)
    if tips is None or build["checks"] is None:
        return result

    # Pair each check on the initial base with its first execution per new
    # base. A second retry on that same tip is not another invalidation.
    original = {}
    counted = set()
    repeats = []
    for job in jobs:
        check = job["workflow"], job["name"]
        base = job["base"]
        if base == build["base"]:
            if job["completed"] is not None and job["completed"] <= service["ready"]:
                original[check] = job["id"]
            elif job["completed"] is None and job["started"] <= service["ready"]:
                complete = False
        elif (base in tips and job["started"] >= tips[base] and check in original
              and (base, check) not in counted):
            counted.add((base, check))
            repeats.append(dict(original=original[check], repeated=job["id"], base=base))
    result.update(reruns=repeats, reruns_complete=complete and all_tips_known)
    return result


def _union(intervals):
    total = right = 0
    for start, end in sorted(intervals):
        total += max(0, end - max(start, right))
        right = max(right, end)
    return total


def _sum(values):
    known = [value for value in values if value is not None]
    return dict(observed=len(known), minutes=sum(known) if known else None)


def _count(values):
    known = [value for value in values if value is not None]
    return dict(observed=len(known), builds=sum(known) if known else None)


def report(data):
    """Join one authorized cohort of completed builds to Reserve observations."""
    fields(data, "export", ("through", "builds", "observations"))
    through = integer(data["through"], "through")
    builds, observations = data["builds"], data["observations"]
    if (not isinstance(builds, dict) or not isinstance(observations, dict)
            or not observations.keys() <= builds.keys()):
        raise ValueError("expected observations by build")
    results, seen = {}, {}
    waits = defaultdict(list)
    refused = defaultdict(list)
    for issue, build in builds.items():
        repo, key = label(issue).split("#")
        label(repo)
        label(key)
        fields(build, "build", ("completed", "builder", "reviewer", "route", "head_sha",
                                "base", "changes", "checks"))
        label(build["head_sha"])
        service = _service(build, observations.get(issue), through)
        jobs, complete = _jobs(build, issue, seen, through)
        validation = _validation(build, service, jobs, complete, through)
        results[issue] = dict(service, **validation)
        if service["wait_minutes"] is not None:
            reviewer = build["reviewer"], build["route"]
            end = service["ready"] + service["wait_minutes"]
            waits[reviewer].append((service["ready"], end))
            if service["first_refusal"] is not None:
                refused[reviewer].append((service["first_refusal"], end))

    cohort = results.values()
    measured = [r for r in cohort if r["reruns_complete"]]
    partial = [r for r in cohort if r["reruns"] is not None and not r["reruns_complete"]]
    summary = dict(
        completed=len(builds),
        waiting_at_horizon=_count(r["waiting_at_horizon"] for r in cohort),
        waited=_count(r["wait_minutes"] > 0 for r in cohort if r["wait_minutes"] is not None),
        first_review_from_completion=_sum(r["from_completion"] for r in cohort),
        first_review_from_ready=_sum(r["wait_minutes"] for r in cohort if r["first_start"] is not None),
        observed_build_wait=_sum(r["wait_minutes"] for r in cohort),
        reviewer_minutes=sum(map(_union, waits.values())) if waits else None,
        after_refusal_minutes=sum(map(_union, refused.values())) if waits else None,
        predicted_exposure=_count(r["exposed"] for r in cohort),
        measured=dict(complete_builds=len(measured),
                      builds_with_reruns=sum(bool(r["reruns"]) for r in measured) if measured else None,
                      reruns=sum(len(r["reruns"]) for r in measured) if measured else None,
                      partial_builds=len(partial),
                      partial_reruns=sum(len(r["reruns"]) for r in partial) if partial else None),
    )
    return dict(through=through, summary=summary, builds=results)
