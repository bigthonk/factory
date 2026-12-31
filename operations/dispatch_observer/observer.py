"""Compare a queue_export snapshot with one producer's heartbeat and local holds."""
import re

from dispatcher import plan
from scheduling.refill import report as refill


def stamp(row):
    if not isinstance(row["producer"], str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,64}", row["producer"]):
        raise ValueError("invalid producer label")
    plan.integer(row["generation"], "generation")
    plan.integer(row["observed"], "observed")
    return {key: row[key] for key in ("producer", "generation", "observed")}


def heartbeat(sample, last, now):
    """Advance the producer fence independently of queue and claim coverage."""
    expired = last and refill.problem(now - last["observed"]) == "stale"
    fallback = "stale_producer" if expired else "missing_telemetry"
    if sample is None:
        return last, fallback, "missing"
    plan.fields(sample, "heartbeat", ("producer", "generation", "observed",
                                      "status", "reconciled"))
    current = stamp(sample)
    if sample["status"] not in ("active", "paused", "idle") or type(sample["reconciled"]) is not bool:
        raise ValueError("invalid heartbeat")
    problem = refill.problem(now - current["observed"])
    if problem == "future":
        return last, fallback, problem
    if last:
        if current["producer"] != last["producer"]:
            return last, fallback, "different_producer"
        if current["generation"] < last["generation"]:
            return last, fallback, "old_generation"
        if current["observed"] <= last["observed"]:
            # A restart can share a minute with the previous generation.
            # Fence it immediately but require a later pulse for authority.
            fence = dict(last, generation=current["generation"])
            return fence, fallback, "replay"
    if problem:
        return current, "stale_producer", problem
    return current, sample["status"], None


def validate_state(state):
    plan.fields(state, "state", ("version", "heartbeat", "projects"))
    if plan.integer(state["version"], "version") != 1 or not isinstance(state["projects"], dict):
        raise ValueError("invalid state")
    if state["heartbeat"] is not None:
        plan.fields(state["heartbeat"], "stamp", ("producer", "generation", "observed"))
        stamp(state["heartbeat"])
    for repo, row in state["projects"].items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", repo):
            raise ValueError("invalid project")
        plan.fields(row, "project", ("claims", "queue", "dispatcher", "reconciled"))
        plan.names(row["claims"], "claims")
        for key in ("queue", "dispatcher", "reconciled"):
            if row[key] is not None:
                plan.integer(row[key], key)
        if row["reconciled"] is not None and (
                row["dispatcher"] is None or row["reconciled"] > row["dispatcher"]):
            raise ValueError("invalid reconciliation time")


def compare(source, preview, previous, pulse, heartbeat_problem, now):
    times = source["observed"]
    queue, dispatcher = times["queue"], times["dispatcher"]
    gaps = dict(preview["unknown"])
    if heartbeat_problem:
        gaps["heartbeat"] = heartbeat_problem
    elif not pulse["reconciled"]:
        gaps["heartbeat"] = "partial"
    elif dispatcher is not None and dispatcher > pulse["observed"]:
        gaps["heartbeat"] = "before_snapshot"

    # The two feeds can advance independently. Never let a newer queue
    # or heartbeat turn a replay of old dispatcher data into a release.
    saved = previous.copy()
    queue_ok = source["queue"] is not None and not refill.problem(refill.age(now, queue))
    if queue_ok:
        if previous["queue"] is not None and queue < previous["queue"]:
            gaps["queue"] = "out_of_order"
            queue_ok = False
        else:
            saved["queue"] = queue
    if dispatcher is not None and dispatcher <= now:
        if previous["dispatcher"] is not None and dispatcher <= previous["dispatcher"]:
            gaps.setdefault("dispatcher", "replay")
        else:
            saved["dispatcher"] = dispatcher

    claims = (source["dispatcher"] or {}).get("claims") or []
    incoming = {claim["issue"] for claim in claims}
    if not gaps:
        held = incoming
        saved["reconciled"] = dispatcher
        lower = upper = preview["inventory"]["ready"]
    else:
        held = set(previous["claims"])
        # Even incomplete evidence can add holds. Ignore evidence already
        # superseded by a later authoritative inventory.
        reconciled = previous["reconciled"]
        if incoming and (dispatcher is None or dispatcher > now):
            # Undated positives require evidence newer than this observation.
            saved["dispatcher"] = max(now, saved["dispatcher"] or 0)
        if (reconciled is None or dispatcher is None or dispatcher >= reconciled
                or pulse is None or pulse["observed"] >= reconciled):
            held.update(incoming)
        lower = 0
        upper = None
        if queue_ok:
            upper = sum(disposition == "approved" and issue not in held
                        for issue, disposition in source["queue"].items())

    saved["claims"] = sorted(held)
    return saved, dict(observed=times, dispatcher_watermark=saved["dispatcher"],
                       last_reconciled=saved["reconciled"], held=saved["claims"],
                       ownership="unknown" if gaps else "reconciled", gaps=gaps,
                       ready=dict(lower=lower, upper=upper))


def observe(export, pulse, state, now):
    validate_state(state)
    previews = refill.preview(export, now)["projects"]
    last, status, problem = heartbeat(pulse, state["heartbeat"], now)
    projects = state["projects"].copy()
    results = {}
    for repo, preview in previews.items():
        previous = projects.get(repo, dict(claims=[], queue=None, dispatcher=None, reconciled=None))
        projects[repo], results[repo] = compare(
            export["projects"][repo], preview, previous, pulse, problem, now)
    updated = dict(version=1, heartbeat=last, projects=projects)
    report = dict(minute=now, status=status, heartbeat_problem=problem,
                  observed_heartbeat=stamp(pulse) if pulse else None,
                  heartbeat_watermarks=last, projects=results)
    return updated, report
