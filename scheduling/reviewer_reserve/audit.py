"""Compare two offline previews against the same later review observations."""
from dispatcher import plan as dispatch
from providers.contract import PROVIDERS
from scheduling.unlock import planner as unlock
from scheduling.unlock.coverage import Evidence

from .planner import plan
from .snapshot import capacity, fields, label, rows


class _BuildOnly(Evidence):
    """Use Unlock's ownership, aging and placement rules before Reserve."""

    def refusal(self, issue):
        reason = super().refusal(issue)
        if reason and reason["code"] in (
            "review_unknown", "review_denied", "author_excluded", "review_busy"
        ):
            return None
        return reason

    def proposals(self, queue, tasks, claims, ranking):
        # Encode Unlock's full order for the dispatcher, including blocked
        # descendants and potential path holders without build handoffs.
        patience = queue.get("patience", dispatch.PATIENCE)
        positions = {i: n for n, i in enumerate(ranking)}
        promotions = {i: t["waited"] // patience for i, t in tasks.items()}
        ranked = self.with_ownership(queue)
        ranked["tasks"] = [
            dict(t, priority=positions[t["issue"]] + promotions[t["issue"]])
            for t in queue["tasks"]
        ]
        # place() debits a review counter for every proposal. This pass
        # limits only builds, even for a missing reviewer. Discard these
        # counters and check actual windows separately after the gate.
        self.free = dict.fromkeys((*PROVIDERS, None), len(tasks))
        slots = max(0, queue["capacity"] - len(claims))
        result = self.place(ranked, tasks, patience, slots)
        for row in result["deferred"]:
            issue = row["issue"]
            priority = tasks[issue]["priority"]
            row.update(priority=priority, effective_priority=max(0, priority - promotions[issue]))
        return result


def _remaining(free, preview):
    """Deduct one turn and worker per admitted start, including existing reviews."""
    left = free.copy()
    for row in preview["builds"] + preview["reviews"]:
        if row["provider"]:
            left[row["provider"]] -= 1
    return left


def _proposals(snapshot):
    fields(snapshot, "minute dispatcher evidence policy pressure windows waiting")
    now = dispatch.integer(snapshot["minute"], "minute")
    queue = snapshot["dispatcher"]
    tasks, claims, _ = dispatch.load(queue)
    for issue in tasks:
        if issue.count("#") != 1:
            raise ValueError("expected repository#key")
        repo, key = issue.split("#")
        label(repo)
        label(key)
    source = snapshot["evidence"]
    fields(source, "observed queue prs builds reviews")
    base = dict(minute=now, policy=snapshot["policy"], pressure=snapshot["pressure"],
                windows=snapshot["windows"], reviews=snapshot["waiting"])
    free, _ = capacity(now, base["windows"])
    current = plan(dict(base, builds=[]))
    if any(row["job"] in tasks for row in current["reviews"]):
        raise ValueError("waiting reviews need distinct attempt IDs")

    # Unlock assumes capacity is net of other commitments. Do not give it
    # workers already needed by the reserve planner's existing queue.
    review = dict(source, free=_remaining(free, current))
    aware = unlock.plan(queue, minute=now, review=review)
    baseline = _BuildOnly(review, now, tasks).proposals(queue, tasks, claims, aware["ranking"])

    def preview(assigned):
        builds = []
        for row in assigned:
            issue = row["issue"]
            repo, key = issue.split("#")
            # Evidence already checked the role-bound request before projection.
            offer = dict(source["builds"][issue], request=issue)
            builds.append(dict(repo=repo, key=key, ready=now, offers=[offer]))
        result = plan(dict(base, builds=builds))
        # Recheck projected coverage after actual build and waiting-review
        # commitments. Reserve itself only protects the existing queue.
        remaining = _remaining(free, result)
        projected = Evidence(dict(review, free=remaining), now, tasks)
        admitted = {}
        for row in result["builds"]:
            if not row["provider"]:
                continue
            issue = row["job"]
            reviewer, error = projected.reviews[issue]
            refusal = projected.refusal(issue)
            reason = refusal["code"] if refusal else None
            if not reason:
                projected.free[reviewer] -= 1
            elif reason == "author_excluded":
                reviewer = None
            elif reason == "review_busy" and base["windows"][reviewer]["remaining"] == 0:
                reason = "quota_exhausted"
            elif error == "quota_exhausted":
                reason = "quota_exhausted"
            admitted[issue] = dict(builder=row["provider"], reviewer=reviewer,
                                   coverage=reason or "reserved")
        return dict(admitted=admitted, builds=result["builds"], waiting=result["reviews"])

    reserve = preview(baseline["assigned"])
    reserve["deferred"] = baseline["deferred"]
    checked = preview(aware["assigned"])
    checked.update(recommended=aware["assigned"], deferred=aware["deferred"])
    return reserve, checked, tasks


def _trace(trace, now, end, waiting=None):
    """A present trace covers one review attempt through the horizon."""
    if trace is None:
        return None
    fields(trace, "ready events")
    ready = dispatch.integer(trace["ready"], "ready", 0 if waiting else now)
    if waiting and ready != waiting["ready"]:
        raise ValueError("waiting review ready minute changed")
    if ready > end:
        raise ValueError("review ready after observation horizon")
    last = max(now, ready)
    start = complete = actual = None
    refusals = []
    for event in rows(trace["events"]):
        if not isinstance(event, dict):
            raise ValueError("expected a review event")
        kind = event.get("kind")
        fields(event, "minute kind provider" + (" reason" if kind == "refused" else ""))
        last = dispatch.integer(event["minute"], "event minute", last)
        provider = event["provider"]
        if last > end or provider not in PROVIDERS:
            raise ValueError("invalid event time or provider")
        if kind == "refused" and start is None:
            reason = event["reason"]
            if reason not in ("quota", "independence", "provider"):
                raise ValueError("invalid refusal")
            refusals.append(dict(minute=last, provider=provider, reason=reason))
        elif kind == "started" and start is None:
            start, actual = last, provider
        elif kind == "completed" and start is not None and complete is None and actual == provider:
            complete = last
        else:
            raise ValueError("invalid review event sequence")

    return dict(ready=ready, start=start, complete=complete, actual=actual, refusals=refusals)


def _outcome(trace, pair, end, limit):
    if trace is None:
        return dict(ready=None, start=None, complete=None, actual=None, completed=None,
                    wait=None, on_time=None, invalidations=[])
    ready, start, actual = trace["ready"], trace["start"], trace["actual"]
    invalid = [r for r in trace["refusals"] if r["provider"] == pair["reviewer"]]
    # A missing quota reading at assignment does not erase later service
    # by a known authorized reviewer. Missing authorization still cannot qualify.
    unknown = pair["coverage"] == "review_unknown" and pair["reviewer"] is None
    independent = actual != pair["builder"]
    matched = actual is not None and actual == pair["reviewer"] and independent
    if not independent:
        invalid.append(dict(minute=start, provider=actual, reason="independence"))
    elif actual and not matched and not unknown:
        reason = "different_reviewer" if pair["reviewer"] else "no_authorized_reviewer"
        invalid.append(dict(minute=start, provider=actual, reason=reason))

    # A later return is useful evidence even when the deadline was missed.
    wait = (start if matched else end) - ready
    on_time = None
    if not unknown:
        if matched:
            on_time = wait <= limit
        elif end >= ready + limit or actual:
            on_time = False
        if pair["reviewer"] and (wait > limit or (not matched and end >= ready + limit)):
            invalid.append(dict(minute=ready + limit, provider=pair["reviewer"], reason="delay"))
    return dict(ready=ready, start=start, complete=trace["complete"], actual=actual,
                completed=None if unknown else matched and trace["complete"] is not None,
                wait=None if unknown else wait, on_time=on_time, invalidations=invalid)


def _measure(policy, observed, end, limit):
    admitted = policy["admitted"]
    for issue, pair in admitted.items():
        pair.update(_outcome(observed.get(issue), pair, end, limit))
    waits = [r["wait"] for r in admitted.values() if r["wait"] is not None]
    return dict(admitted=len(admitted),
                without_coverage=sum(r["coverage"] not in ("reserved", "review_unknown")
                                     for r in admitted.values()),
                unknown_coverage=sum(r["coverage"] == "review_unknown" for r in admitted.values()),
                missed_start=sum(r["on_time"] is False for r in admitted.values()),
                unknown_start=sum(r["on_time"] is None for r in admitted.values()),
                completed=sum(r["completed"] is True for r in admitted.values()),
                unknown_completion=sum(r["completed"] is None for r in admitted.values()),
                oldest_wait=max(waits, default=None), waits_observed=len(waits))


def _stranded(admitted, idle, now, end):
    """Observed unused review seats, capped by eligible waiting demand."""
    if idle is None:
        return None
    if not isinstance(idle, dict) or not idle.keys() <= set(PROVIDERS):
        raise ValueError("expected idle readings by provider")
    for counts in idle.values():
        if len(rows(counts)) != end - now:
            raise ValueError("expected one idle reading per minute")
        for count in counts:
            dispatch.integer(count, "idle")
    if any(row["wait"] is None for row in admitted.values()):
        return None
    unused = {p: counts.copy() for p, counts in idle.items()}
    total = 0
    for row in admitted.values():
        provider = row["reviewer"]
        if not provider or provider == row["builder"] or not row["wait"]:
            continue
        if provider not in unused:
            return None
        offset = row["ready"] - now
        for minute in range(offset, offset + row["wait"]):
            if unused[provider][minute]:
                unused[provider][minute] -= 1
                total += 1
    return total


def audit(data):
    fields(data, "snapshot through max_wait observations idle")
    snapshot = data["snapshot"]
    reserve, aware, tasks = _proposals(snapshot)
    now = snapshot["minute"]
    end = dispatch.integer(data["through"], "through", now)
    limit = dispatch.integer(data["max_wait"], "max_wait")
    observed = data["observations"]
    waiting = {r["repo"] + "#" + r["key"]: r for r in snapshot["waiting"]}
    if not isinstance(observed, dict) or not observed.keys() <= (tasks.keys() | waiting.keys()):
        raise ValueError("observations must map queued issues or waiting reviews")
    traces = {i: _trace(trace, now, end, waiting.get(i)) for i, trace in observed.items()}
    for policy in (reserve, aware):
        for row in policy["waiting"]:
            if row["provider"]:
                issue = row["job"]
                pair = dict(builder=waiting[issue]["author"], reviewer=row["provider"],
                            coverage="reserved")
                row["outcome"] = _outcome(traces.get(issue), pair, end, limit)
        policy["metrics"] = _measure(policy, traces, end, limit)
        policy["metrics"]["stranded_minutes"] = _stranded(policy["admitted"], data["idle"], now, end)
    left, right = reserve["admitted"], aware["admitted"]
    return dict(minute=now, through=end, max_wait=limit,
                both=sorted(left.keys() & right.keys()), reserve_only=sorted(left.keys() - right.keys()),
                unlock_only=sorted(right.keys() - left.keys()), reserve=reserve, unlock=aware)
