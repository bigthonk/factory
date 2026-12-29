"""Say how current one observation's claim picture is. Reads supplied data only."""
import re

from dispatcher import plan
from scheduling.refill import report as refill
from .roster import label

OUTCOMES = ("reachable", "unreachable", "inconclusive")
MEMORY = "freshness.json"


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


def validate(memory):
    """Check the private sidecar before trusting any guard in it."""
    plan.fields(memory, "freshness memory", ("version", "projects"))
    if plan.integer(memory["version"], "version") != 1 or not isinstance(memory["projects"], dict):
        raise ValueError("invalid freshness memory")
    for repo, row in memory["projects"].items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", repo):
            raise ValueError("invalid project")
        plan.fields(row, "memory", ("reconciled", "claims", "floor", "released"))
        for key in ("reconciled", "claims", "floor"):
            if row[key] is not None:
                plan.integer(row[key], key)
        if not isinstance(row["released"], dict):
            raise ValueError("invalid released holds")
        plan.names(list(row["released"]), "released issues")
        for minute in row["released"].values():
            plan.integer(minute, "release minute")
    return memory["projects"]


def guard(memo, prior, row, now):
    """Remember what a reconciled inventory alone cannot prove released.

    The export dates claim evidence by its oldest source, so one source can
    regress while that minute advances. A dropped hold therefore stays
    unverified until every source postdates the minute it was dropped.
    """
    held = set(row["held"])
    floor, released, count = memo["floor"], dict(memo["released"]), memo["claims"]
    if (prior["reconciled"] if prior else None) != memo["reconciled"]:
        # An observation without this report, or a restored state file, may have
        # dropped holds unseen. Nothing is confirmed until evidence postdates now.
        floor, count = max(now, floor or 0), None
    for issue in set(prior["claims"] if prior else ()) - held:
        released[issue] = max(now, released.get(issue, 0))
    for issue in held:
        released.pop(issue, None)
    if row["ownership"] == "reconciled":
        moment = row["observed"]["dispatcher"]
        if floor is not None and moment > floor:
            floor = None
        released = {issue: minute for issue, minute in released.items() if minute >= moment}
        count = len(held)
    return dict(reconciled=row["last_reconciled"], claims=count, floor=floor, released=released)


def condition(row, memo, prior, outcome, published, now):
    """Name why the claim picture is or is not current. The first match wins."""
    if outcome == "unreachable":
        return "lost_connectivity"
    if row["ownership"] == "reconciled":
        if row["held"]:
            return "healthy_claimed"
        waiting = memo["floor"] is not None or memo["released"]
        return "unconfirmed_empty" if waiting else "healthy_empty"
    moment = row["observed"]["dispatcher"]
    # Compare with the saved watermark directly. The observer reports withheld
    # claim data as missing, which hides both its age and a replay.
    seen = prior["dispatcher"] if prior else None
    behind = (moment is None or refill.problem(now - moment) == "stale"
              or (seen is not None and moment <= seen))
    if not behind:
        return "unreconciled_evidence"
    if published or outcome == "reachable":
        return "delayed_publication"
    return "stale_cache" if row["last_reconciled"] is not None else "never_reconciled"


def summarize(export, report, probe, now, before, memory):
    """Return the freshness section and the sidecar to save. The observer state is untouched."""
    watermark = report["heartbeat_watermarks"]
    sample = probe_sample(probe, watermark, now)
    outcome = None if sample["problem"] else sample["outcome"]
    published = report["heartbeat_problem"] is None
    earlier = (before["claims"] if before.get("version") == 2 else before)["projects"]
    memos = dict(validate(memory)) if memory is not None else {}
    projects = {}
    for repo, row in report["projects"].items():
        prior = earlier.get(repo)
        memo = memos[repo] = guard(memos.get(repo) or dict(
            reconciled=None, claims=None, floor=None, released={}), prior, row, now)
        held = set(row["held"])
        # The observer withholds its upper estimate exactly when the queue is unusable.
        queue = export["projects"][repo]["queue"] if row["ready"]["upper"] is not None else None
        # A reconciled inventory from before a reported loss cannot vouch for now.
        reconciled = row["ownership"] == "reconciled" and outcome != "unreachable"
        free = waiting = None
        if reconciled:
            unheld = set(queue) - held
            waiting = unheld if memo["floor"] is not None else unheld & memo["released"].keys()
            free = unheld - waiting
        projects[repo] = dict(
            condition=condition(row, memo, prior, outcome, published, now),
            queue=dict(observed=row["observed"]["queue"],
                       age=refill.age(now, row["observed"]["queue"]),
                       open=None if queue is None else len(queue),
                       problem=row["gaps"].get("queue")),
            last_known=dict(reconciled=memo["reconciled"], claims=memo["claims"],
                            age=refill.age(now, memo["reconciled"])),
            holds=dict(count=len(held),
                       in_queue=None if queue is None else len(held & queue.keys())),
            current=dict(ownership="reconciled" if reconciled else "unknown",
                         claims=len(held) if reconciled else None),
            unclaimed=dict(lower=len(free) if reconciled else 0,
                           upper=len(free | waiting) if reconciled
                           else None if queue is None else len(queue),
                           confirmed=sorted(free) if reconciled else None,
                           unverified=sorted(waiting) if reconciled else None),
            pending=dict(floor=memo["floor"], released=memo["released"]))
    heartbeat = watermark and dict(observed=watermark["observed"],
                                   age=now - watermark["observed"])
    section = dict(probe=sample, last_heartbeat=heartbeat, projects=projects)
    return section, dict(version=1, projects=memos)
