"""Replay paired Reserve and Unlock audits with point-in-time refusal evidence."""
from copy import deepcopy

from dispatcher.plan import integer, names
from providers.contract import PROVIDERS
from scheduling.reviewer_reserve.audit import audit
from scheduling.reviewer_reserve.snapshot import capacity, fields, label, rows


WINDOW = 5


def _history(events, now):
    """Latest occurrence per scope among reports received by assignment."""
    latest = {}
    for event in rows(events):
        fields(event, "minute known provider reviewer issue kind")
        minute = integer(event["minute"], "minute")
        known = integer(event["known"], "known", minute)
        provider = event["provider"]
        reviewer, = names([event["reviewer"]], "reviewer")
        issue, kind = event["issue"], event["kind"]
        if provider not in PROVIDERS:
            raise ValueError("unknown provider")
        if issue is not None:
            if not isinstance(issue, str) or issue.count("#") != 1:
                raise ValueError("expected repository#key")
            for part in issue.split("#"):
                label(part)
        allowed = ("quota", "provider") if issue is None else ("task", "independence")
        if kind != "recovered" and kind not in allowed:
            raise ValueError("invalid refusal scope")
        key = provider, reviewer, issue
        if known <= now and (key not in latest or latest[key]["minute"] <= minute):
            latest[key] = event

    states = []
    for event in latest.values():
        if event["kind"] == "recovered":
            states.append(dict(event, status="recovered", until=None))
        else:
            until = event["minute"] + WINDOW
            states.append(dict(event, status="blocked" if now < until else "expired",
                               until=until))
    return states


def _project(snapshot, states):
    """Narrow already validated selections. Preserve queue aging and path holds."""
    blocked = {(s["provider"], s["reviewer"], s["issue"])
               for s in states if s["status"] == "blocked"}
    projected = deepcopy(snapshot)
    evidence = projected["evidence"]
    free, _ = capacity(snapshot["minute"], snapshot["windows"])
    withheld = []

    def refused(issue, offer, author):
        if not offer or not offer["eligible"] or not author:
            return False
        route = offer["eligible"][0]
        provider, reviewer = route["provider"], route["route"]
        if provider == author or route["access"] != "subscription":
            return False
        if (provider, reviewer, None) in blocked or (provider, reviewer, issue) in blocked:
            withheld.append(dict(issue=issue, provider=provider, reviewer=reviewer))
            return True
        return False

    for issue, build in evidence["builds"].items():
        if not build or not build["eligible"]:
            continue
        route = build["eligible"][0]
        if route["access"] == "subscription" and refused(
                issue, evidence["reviews"].get(issue), route["provider"]):
            # Reserve ignores future review denials. Pause the build proposal
            # itself in both passes, without removing the task from ranking.
            evidence["builds"][issue] = dict(
                build, eligible=[], pause_reasons=["review_refusal_window"])

    for job in projected["waiting"]:
        if job["offers"] is None:
            continue
        issue = job["repo"] + "#" + job["key"]
        # Missing windows already prevent placement and may hold all builds.
        # Never turn that unknown into a known absence by dropping the route.
        job["offers"] = [
            offer for offer in job["offers"]
            if not offer["eligible"] or offer["eligible"][0]["provider"] not in free
            or not refused(issue, offer, job["author"])
        ]
    return projected, withheld


def _summary(reports):
    summary = {}
    for policy in ("reserve", "unlock"):
        jobs = [job for report in reports for job in report[policy]["admitted"].values()]
        waits = [job["wait"] for job in jobs if job["wait"] is not None]
        summary[policy] = dict(
            admitted=len(jobs),
            completed=sum(job["completed"] is True for job in jobs),
            unreviewed=sum(job["completed"] is False for job in jobs),
            unknown_completion=sum(job["completed"] is None for job in jobs),
            waits_observed=len(waits), oldest_wait=max(waits, default=None),
            total_wait=sum(waits) if waits else None,
        )
    return summary


def replay(data):
    """Compare separate exported assignment batches on identical service traces."""
    fields(data, "history passes")
    history = data["history"]
    passes = []
    if not rows(data["passes"]):
        raise ValueError("expected at least one audit")
    for batch in data["passes"]:
        # The original audit validates every handoff before any filtering.
        unchanged = audit(batch)
        now = unchanged["minute"]
        if passes and now <= passes[-1]["minute"]:
            raise ValueError("expected increasing assignment minutes")
        states = adjusted = withheld = None
        if history is not None:
            states = _history(history, now)
            snapshot, withheld = _project(batch["snapshot"], states)
            adjusted = audit(dict(batch, snapshot=snapshot))
            paused = {row["issue"] for row in withheld}
            for policy in ("reserve", "unlock"):
                for job in adjusted[policy]["waiting"]:
                    if job["job"] in paused and job["action"] == "manual_independent_review":
                        job["action"] = "wait_for_refusal_window"
        passes.append(dict(minute=now, windows=states, withheld=withheld,
                           unchanged=unchanged, adjusted=adjusted))
    return dict(window_minutes=WINDOW, passes=passes,
                unchanged=_summary([p["unchanged"] for p in passes]),
                adjusted=None if history is None else _summary([p["adjusted"] for p in passes]))
