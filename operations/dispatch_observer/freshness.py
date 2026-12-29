"""Say how current one observation's claim picture is. Reads supplied data only."""
import hashlib
import json
import re

from dispatcher import plan
from scheduling.refill import report as refill
from .roster import label

OUTCOMES = ("reachable", "unreachable", "inconclusive")
MEMORY = "freshness.json"


def probe_sample(probe, watermark, outage, now):
    """Use a recorded outcome only when fresh, for the pinned producer and not overtaken."""
    if probe is None:
        return dict(outcome=None, observed=None, age=None, problem="missing")
    plan.fields(probe, "probe", ("producer", "observed", "outcome"))
    label(probe["producer"])
    if not isinstance(probe["outcome"], str) or probe["outcome"] not in OUTCOMES:
        raise ValueError("invalid probe outcome")
    age = now - plan.integer(probe["observed"], "probe minute")
    problem = refill.problem(age)
    # Before any heartbeat, a remembered loss pins the producer it was recorded for.
    pinned = watermark or outage
    if problem is None and pinned is not None and probe["producer"] != pinned["producer"]:
        problem = "different_producer"
    if problem is None and watermark is not None and watermark["observed"] > probe["observed"]:
        # A later accepted pulse says more about the producer than this probe.
        # A tie keeps the probe: order within one minute is unknown.
        problem = "superseded"
    if problem is None and probe["outcome"] == "inconclusive":
        problem = "inconclusive"
    return dict(outcome=probe["outcome"], observed=probe["observed"], age=age, problem=problem)


def claims_of(state):
    return state["claims"] if state.get("version") == 2 else state


def digest(state):
    """Fingerprint the observer's claims so a restored or missed state file is noticed."""
    text = json.dumps(claims_of(state), sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate(memory):
    """Check the private sidecar before trusting any guard in it."""
    plan.fields(memory, "freshness memory",
                ("version", "digest", "stamp", "outage", "projects"))
    plan.integer(memory["stamp"], "stamp")
    if (plan.integer(memory["version"], "version") != 1 or not isinstance(memory["projects"], dict)
            or not isinstance(memory["digest"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", memory["digest"])):
        raise ValueError("invalid freshness memory")
    if memory["outage"] is not None:
        plan.fields(memory["outage"], "outage", ("producer", "observed", "restored"))
        label(memory["outage"]["producer"])
        plan.integer(memory["outage"]["observed"], "outage minute")
        if memory["outage"]["restored"] is not None:
            plan.integer(memory["outage"]["restored"], "restored minute")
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


def current(outage, watermark, now):
    """A remembered loss ends with a later accepted pulse or after three minutes."""
    if outage is None or refill.problem(now - outage["observed"]) == "stale":
        return None
    if watermark is not None and (watermark["producer"] != outage["producer"]
                                  or watermark["observed"] > outage["observed"]):
        return None
    return outage


def lost(outage, sample, producer):
    """Fold one usable outcome into the remembered loss, whatever order probes arrive in."""
    if sample["problem"] is not None:
        return outage
    minute = sample["observed"]
    if sample["outcome"] == "reachable":
        # Reachable again. Only a later publication can vouch for ownership.
        if outage is not None and minute > max(outage["observed"], outage["restored"] or 0):
            outage = dict(outage, restored=minute)
    elif outage is None:
        outage = dict(producer=producer, observed=minute, restored=None)
    elif minute > outage["observed"]:
        # A loss dated before the restoration only moves the start of the outage.
        # In a tie the loss wins: order within one minute is unknown.
        later = outage["restored"] is not None and outage["restored"] > minute
        outage = dict(outage, observed=minute, restored=outage["restored"] if later else None)
    return outage


def guard(memo, prior, row, source, now):
    """Remember what a reconciled inventory alone cannot prove released.

    The export dates claim evidence by its oldest source, so one source can
    regress while that minute advances. A claim that was seen and is not held
    therefore stays unverified until every source postdates its last sighting.
    """
    held = set(row["held"])
    floor, released, count = memo["floor"], dict(memo["released"]), memo["claims"]
    listed = (source["dispatcher"] or {}).get("claims")
    if listed is None:
        # Withheld or absent claim data may hide a claim another reader saw.
        floor = max(now, floor or 0)
    # The observer drops some holds and discards some old positive evidence.
    seen = set(prior["claims"] if prior else ()) | {claim["issue"] for claim in listed or ()}
    for issue in seen - held:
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


def condition(row, memo, prior, outage, outcome, published, now):
    """Name why the claim picture is or is not current. The first match wins."""
    if outcome == "unreachable":
        return "lost_connectivity"
    if outage is not None:
        # Reachable again, with nothing published after the reported loss.
        return "delayed_publication"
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


def remembered(before, memory, seen, now):
    """Load per-project memory. Raise a floor wherever continuity cannot be shown."""
    earlier = claims_of(before)["projects"]
    if memory is None:
        # Observations from before this memory existed may have dropped holds or
        # been unable to see claim data. Only a new state directory starts clean.
        memos, doubted = {}, set(earlier)
    else:
        validate(memory)
        memos = dict(memory["projects"])
        # The sidecar must describe exactly the claims file beside it. Its content
        # catches a restored or deleted claims file. Its stamp also catches a
        # restored sidecar and a write that failed between the two files, even
        # when the observation left the claims content unchanged.
        paired = memory["digest"] == digest(before) and memory["stamp"] == seen
        doubted = set() if paired else set(memos) | set(earlier)
    for repo in doubted:
        memo = memos.get(repo) or dict(reconciled=None, floor=None, released={})
        memos[repo] = dict(memo, claims=None, floor=max(now, memo["floor"] or 0))
    return memos, earlier


def summarize(export, report, probe, now, before, after, memory, seen, stamp):
    """Return the freshness section and the sidecar to save. The observer state is untouched.

    `seen` is the modification time of the claims file that was read, or None,
    and `stamp` the one its replacement will carry.
    """
    watermark = report["heartbeat_watermarks"]
    memos, earlier = remembered(before, memory, seen, now)
    outage = current(memory and memory["outage"], watermark, now)
    sample = probe_sample(probe, watermark, outage, now)
    outcome = None if sample["problem"] else sample["outcome"]
    outage = lost(outage, sample, probe and probe["producer"])
    if outage is not None:
        outcome = "unreachable" if outage["restored"] is None else "reachable"
    published = report["heartbeat_problem"] is None
    projects = {}
    for repo, row in report["projects"].items():
        prior = earlier.get(repo)
        source = export["projects"][repo]
        memo = memos[repo] = guard(memos.get(repo) or dict(
            reconciled=None, claims=None, floor=None, released={}), prior, row, source, now)
        held = set(row["held"])
        # The observer withholds its upper estimate exactly when the queue is unusable.
        queue = source["queue"] if row["ready"]["upper"] is not None else None
        # An inventory published no later than a reported loss cannot vouch for now.
        reconciled = row["ownership"] == "reconciled" and outage is None
        free = waiting = None
        if reconciled:
            unheld = set(queue) - held
            waiting = unheld if memo["floor"] is not None else unheld & memo["released"].keys()
            free = unheld - waiting
        projects[repo] = dict(
            condition=condition(row, memo, prior, outage, outcome, published, now),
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
    section = dict(probe=sample, last_heartbeat=heartbeat, projects=projects,
                   outage=outage and dict(observed=outage["observed"],
                                          age=now - outage["observed"],
                                          restored=outage["restored"]))
    return section, dict(version=1, digest=digest(after), stamp=stamp, outage=outage,
                         projects=memos)
