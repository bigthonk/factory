"""Describe first starts and independent review for observed eligible build offers."""
from collections import defaultdict
from datetime import datetime

from dispatcher.plan import fields, integer
from metrics.ci_usage.ci_usage import number
from metrics.verified.report import STAMP, is_time
from providers.contract import PROVIDERS
from review.disposition_state.state import check_access
from scheduling.reviewer_reserve.snapshot import label, rows
from .compare import _outcomes
from .report import _minute, _service, _sum


def _admissions(data, through):
    """One initial offer per issue. Repeated receipts and resumes retain its clock."""
    offers, issues = {}, set()
    for offer in rows(data["offers"]):
        fields(offer, "offer", ("attempt", "issue", "task_class", "minute", "provider", "fallback"))
        attempt = label(offer["attempt"])
        issue = number(offer["issue"])
        label(offer["task_class"])
        _minute(offer["minute"], 0, through)
        if type(offer["fallback"]) is not bool or offer["provider"] not in PROVIDERS:
            raise ValueError("invalid eligibility")
        if attempt in offers:
            if offers[attempt] != offer:
                raise ValueError("conflicting offer")
        elif issue in issues:
            raise ValueError("ambiguous initial offer")
        offers[attempt] = offer
        issues.add(issue)

    end = data["starts_through"]
    if end is not None:
        _minute(end, 0, through)
    starts, receipts = {}, {}
    for event in rows(data["starts"]):
        fields(event, "start", ("id", "kind", "attempt", "issue", "minute", "provider"))
        attempt = label(event["attempt"])
        offer = offers.get(attempt)
        if (end is None or offer is None or event["kind"] != "started"
                or number(event["issue"]) != offer["issue"]
                or event["provider"] != offer["provider"]):
            raise ValueError("unbound start")
        minute = _minute(event["minute"], offer["minute"], end)
        if receipts.setdefault(label(event["id"]), event) != event:
            raise ValueError("conflicting start receipt")
        starts[attempt] = min(starts.get(attempt, minute), minute)
    return offers, starts


def _wait(pools, ready, first, observed):
    """Partition only elapsed review-ready time, retaining every gap."""
    stop = first if first is not None else observed
    intervals = []

    def add(left, right, kind):
        if left < min(right, stop):
            intervals.append(dict(start=left, end=min(right, stop), kind=kind))

    cursor = ready
    for pool in rows(pools):
        fields(pool, "pool", ("start", "end", "distinct"))
        start = _minute(pool["start"], cursor, observed)
        end = _minute(pool["end"], start + 1, observed)
        distinct = integer(pool["distinct"], "distinct reviewers")
        if not distinct and first is not None and start <= first < end:
            raise ValueError("review started without an eligible reviewer")
        add(cursor, start, "unknown")
        add(start, end, "queue" if distinct else "shortage")
        cursor = end
    add(cursor, stop, "unknown")
    return intervals


def _review(trace, offer, started, through):
    if trace is None:
        return dict(status="missing", unobserved=[started, through])
    fields(trace, "review", ("reviewer", "route", "ready", "events", "pools"),
           ("observed_through",))
    end = _minute(trace.get("observed_through", through), started, through)
    gap = [end + 1, through] if end < through else None
    if trace["ready"] is None:
        if (trace["reviewer"] is not None or trace["route"] is not None
                or rows(trace["events"]) or rows(trace["pools"])):
            raise ValueError("unexpected service before readiness")
        return dict(status="partial" if gap else "not_ready", ready=None,
                    censored_after=end - started, observed_through=end, unobserved=gap)
    # The admission minute is a lower bound on readiness. Completion is
    # unavailable here, so never publish the service reader's from_completion.
    build = dict(completed=started, builder=offer["provider"],
                 reviewer=trace["reviewer"], route=trace["route"])
    observation = {k: trace[k] for k in ("ready", "events", "observed_through") if k in trace}
    if trace["reviewer"] is None and trace["events"]:
        raise ValueError("cannot bind events without a reviewer")
    service = _service(build, observation, through)
    first, ready = service["first_start"], service["ready"]
    status = "partial" if gap else "waiting"
    if first is not None:
        status = "reviewed"
    return dict(status=status, ready=ready, first=first, observed_through=end,
                from_start=first - started if first is not None else None,
                from_ready=first - ready if first is not None else None,
                censored_after=end - started if first is None else None,
                unobserved=gap, wait=_wait(trace["pools"], ready, first, end))


def _count(values):
    known = [v for v in values if v is not None]
    return dict(observed=len(known), count=sum(known) if known else None)


def _summary(group):
    admitted = [r for r in group if r["started"]]
    reviews = [r["review"] for r in admitted]
    intervals = [i for r in reviews for i in r.get("wait", [])]
    # A gap is neither evidence of shortage nor evidence against one.
    known = any(i["kind"] != "unknown" for i in intervals)
    zero_wait = any(r.get("from_ready") == 0 or
                    (r["status"] == "waiting" and r["ready"] == r["observed_through"])
                    for r in reviews)
    minutes = {}
    for kind in ("queue", "shortage", "unknown"):
        total = sum(i["end"] - i["start"] for i in intervals if i["kind"] == kind)
        minutes[kind] = total if known or zero_wait or (kind == "unknown" and intervals) else None
    return dict(offers=len(group), starts=_count(r["started"] for r in group),
                first_review_from_start=_sum(r.get("from_start") for r in reviews),
                first_review_from_ready=_sum(r.get("from_ready") for r in reviews),
                review_status={s: sum(r["status"] == s for r in reviews)
                               for s in ("reviewed", "waiting", "not_ready", "partial", "missing")},
                wait_minutes=minutes,
                unresolved_holds=_count(r["held"] for r in admitted),
                verified_delivery=_count(r["delivered"] for r in admitted))


def fallback(data):
    """Join a single authorized repository's frozen feeds without dispatching."""
    check_access(data)
    fields(data, "fallback", ("authorized", "repository", "epoch", "through", "offers",
                              "starts_through", "starts", "observations", "holds",
                              "verified", "acceptance_complete"))
    repo = label(data["repository"])
    if (data["authorized"] is not True or not is_time(data["epoch"])
            or type(data["acceptance_complete"]) is not bool):
        raise ValueError("missing authority or coverage")
    through = integer(data["through"], "through")
    offers, starts = _admissions(data, through)
    for feed in (data["observations"], data["holds"]):
        if not isinstance(feed, dict) or not feed.keys() <= starts.keys():
            raise ValueError("unbound review or hold")
    verified = data["verified"]
    coverage, outcomes = _outcomes(verified, datetime.strptime(data["epoch"], STAMP))
    if verified and (set(verified["repositories"]) - {repo} or any(k[0] != repo for k in outcomes)):
        raise ValueError("mixed repositories")
    complete = data["acceptance_complete"] and coverage.get(repo, -1) >= through * 60

    groups = defaultdict(lambda: {"ordinary": [], "fallback": []})
    details = {}
    for attempt, offer in sorted(offers.items()):
        arm = "fallback" if offer["fallback"] else "ordinary"
        start = starts.get(attempt)
        started = start is not None
        if not started and data["starts_through"] != through:
            started = None
        row = dict(issue=offer["issue"], task_class=offer["task_class"], cohort=arm,
                   offered=offer["minute"], started=started, first_start=start)
        state, at = outcomes.get((repo, offer["issue"]), (None, None))
        if at is not None and (at < offer["minute"] * 60 or
                               (start is not None and at < start * 60) or
                               (started is False and at <= through * 60)):
            raise ValueError("acceptance precedes admission")
        if started:
            held = data["holds"].get(attempt)
            if held is not None and type(held) is not bool:
                raise ValueError("expected hold snapshot")
            delivered = None
            if complete and state not in (None, "unclear"):
                delivered = at is not None and at <= through * 60
            review = _review(data["observations"].get(attempt), offer, start, through)
            row.update(review=review, held=held, delivered=delivered)
        details[attempt] = row
        groups[offer["task_class"]][arm].append(row)

    end = data["starts_through"]
    return dict(repository=repo, epoch=data["epoch"], through=through,
                starts_unobserved=None if end == through else [0 if end is None else end + 1, through],
                verified_as_of=verified["as_of"] if verified else None,
                acceptance_covered=complete, attempts=details,
                by_task_class={task: {arm: _summary(group) for arm, group in arms.items()}
                               for task, arms in groups.items()})
