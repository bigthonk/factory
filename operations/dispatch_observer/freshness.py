"""Say how current one observation's claim picture is. Reads supplied data only."""
from dispatcher import plan
from scheduling.refill import report as refill
from .roster import label

OUTCOMES = ("reachable", "unreachable", "inconclusive")


def probe_sample(probe, watermark, now):
    """Use a recorded outcome only when fresh, for the pinned producer and not overtaken."""
    if probe is None:
        return dict(outcome=None, observed=None, age=None, problem="missing")
    plan.fields(probe, "probe", ("producer", "observed", "outcome"))
    label(probe["producer"])
    if not isinstance(probe["outcome"], str) or probe["outcome"] not in OUTCOMES:
        raise ValueError("invalid probe outcome")
    age = now - plan.integer(probe["observed"], "probe minute")
    problem = refill.problem(age)
    if problem is None and watermark is not None:
        if probe["producer"] != watermark["producer"]:
            problem = "different_producer"
        elif watermark["observed"] > probe["observed"]:
            # A later accepted pulse says more about the producer than this probe.
            # A tie keeps the probe: order within one minute is unknown.
            problem = "superseded"
    if problem is None and probe["outcome"] == "inconclusive":
        problem = "inconclusive"
    return dict(outcome=probe["outcome"], observed=probe["observed"], age=age, problem=problem)


def condition(row, outcome, published, now):
    """Name why the claim picture is or is not current. The first match wins."""
    if outcome == "unreachable":
        return "lost_connectivity"
    if row["ownership"] == "reconciled":
        return "healthy_claimed" if row["held"] else "healthy_empty"
    moment = row["observed"]["dispatcher"]
    # The exporter reports withheld claim data as missing, which can mask its age.
    behind = (moment is None or row["gaps"].get("dispatcher") in ("stale", "replay")
              or refill.problem(now - moment) == "stale")
    if not behind:
        return "unreconciled_evidence"
    if published or outcome == "reachable":
        return "delayed_publication"
    return "stale_cache" if row["last_reconciled"] is not None else "never_reconciled"


def summarize(export, report, probe, now):
    """Add probe-aware freshness to an observer report without changing it or any state."""
    watermark = report["heartbeat_watermarks"]
    sample = probe_sample(probe, watermark, now)
    outcome = None if sample["problem"] else sample["outcome"]
    published = report["heartbeat_problem"] is None
    projects = {}
    for repo, row in report["projects"].items():
        held = set(row["held"])
        # The observer withholds its upper estimate exactly when the queue is unusable.
        queue = export["projects"][repo]["queue"] if row["ready"]["upper"] is not None else None
        # A reconciled inventory from before a reported loss cannot vouch for now.
        reconciled = row["ownership"] == "reconciled" and outcome != "unreachable"
        free = sorted(set(queue) - held) if reconciled else None
        upper = None if queue is None else len(queue)
        # With no inventory and no positive evidence there is no count, not a zero.
        known = bool(held) or row["last_reconciled"] is not None
        projects[repo] = dict(
            condition=condition(row, outcome, published, now),
            queue=dict(observed=row["observed"]["queue"],
                       age=refill.age(now, row["observed"]["queue"]),
                       open=upper, problem=row["gaps"].get("queue")),
            last_known=dict(reconciled=row["last_reconciled"],
                            age=refill.age(now, row["last_reconciled"]),
                            claims=len(held) if known else None,
                            in_queue=len(held & queue.keys()) if known and queue is not None
                            else None),
            current=dict(ownership="reconciled" if reconciled else "unknown",
                         claims=len(held) if reconciled else None),
            unclaimed=dict(lower=len(free) if reconciled else 0,
                           upper=len(free) if reconciled else upper, confirmed=free))
    heartbeat = watermark and dict(observed=watermark["observed"],
                                   age=now - watermark["observed"])
    return dict(probe=sample, last_heartbeat=heartbeat, projects=projects)
