"""Join read-only observations by (project, issue). Never dispatch or approve work."""
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Optional

from dispatcher.plan import fields, integer, plan
from metrics.usage import quota, usage
from review import route
from workers.leases import MAX_RETRIES

LANES = ("Runnable", "Claimed", "Blocked", "Awaiting review")
REASONS = {
    "already_claimed": "Already claimed",
    "cycle": "Dependency cycle",
    "missing_prerequisite": "Missing prerequisite",
    "waiting_on_prerequisite": "Waiting on prerequisite",
    "conflicts_with_claim": "Scope overlaps a claim",
    "conflicts_with_assignment": "Scope overlaps a proposed assignment",
    "held_for_waiting_task": "Scope reserved for waiting work",
    "no_capacity": "No slot left in this pass",
    "over_budget": "Over budget",
    "unknown_estimate": "Missing estimate",
}


@dataclass
class Feed:
    items: dict
    detail: str
    observed: Optional[int]
    complete: bool = True
    # Terminal attempts can veto a preview, but alone are not open work.
    refusals: dict = field(default_factory=dict)


@dataclass
class Work:
    issue: str
    reasons: list
    age: Optional[int]


def require(valid):
    if not valid:
        raise ValueError("invalid observation")


def label(value):
    require(isinstance(value, str) and value.strip() and "\0" not in value)
    value.encode("utf-8")
    return value


def dispatch(path, observed):
    data = usage.parse_json(path.read_bytes())
    items = {}
    snapshot = "dry_run" not in data
    if snapshot:
        result = plan(data)
        for claim in data["claims"]:
            items[label(claim["issue"])] = ("Claimed", "Dispatcher holds a claim.")
        slots = data["capacity"]
        detail = f"{len(items)} of {slots} slots claimed"
    else:
        result = data
        require(result["dry_run"] is True)
        detail = "Plan only · claims outside the queue omitted"
    require(isinstance(result["assigned"], list) and isinstance(result["deferred"], list))
    seen = set()
    for group in ("assigned", "deferred"):
        for row in result[group]:
            issue = label(row["issue"])
            require(issue not in seen)
            seen.add(issue)
            if group == "assigned":
                items[issue] = ("Runnable", "Selected in the dispatcher dry run.")
                continue
            reasons = row["reasons"]
            require(isinstance(reasons, list) and reasons)
            explanations, lane = [], "Blocked"
            for reason in reasons:
                code = reason["code"]
                if code == "already_claimed":
                    lane = "Claimed"
                require(isinstance(reason["issues"], list))
                related = ", ".join(map(label, reason["issues"]))
                explanations.append(REASONS[code] + (f" ({related})" if related else ""))
            items[issue] = (lane, "Dispatcher · " + " / ".join(explanations))
    left = integer(result["slots_left"], "slots")
    if not seen:
        detail += " · empty queue"
    return Feed(items, f"{detail} · {left} slots left after preview", observed, snapshot)


def leases(path, as_of):
    # An immutable, self-contained offline copy. Opening a Leases client would write.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1",
                                 uri=True)) as db:
        db.execute("PRAGMA trusted_schema = OFF")
        (minute,), = db.execute("SELECT minute FROM clock").fetchall()
        require(integer(minute, "clock") <= as_of)
        items, refusals, elapsed = {}, {}, 0
        latest = """SELECT issue, expires, state, retry FROM attempts AS a
                    WHERE retry = (SELECT MAX(retry) FROM attempts WHERE issue = a.issue)"""
        for issue, expires, state, retry in db.execute(latest):
            label(issue)
            require(integer(retry, "retry") <= MAX_RETRIES)
            integer(expires, "expiry")
            if state in ("completed", "cancelled"):
                refusals[issue] = f"Last attempt {state}."
                continue
            if state == "expired":
                require(expires <= minute)
                if retry == MAX_RETRIES:
                    refusals[issue] = "Lease expired with no retries left."
                continue
            require(state == "active" and expires > minute)
            if expires <= as_of:
                elapsed += 1
                items[issue] = ("Blocked", f"Lease deadline passed at minute {expires}. "
                                "Ownership unknown. Refresh leases before dispatch.")
            else:
                items[issue] = ("Claimed", f"Active lease at observation · expires at minute {expires}.")
    detail = f"{len(items) - elapsed} unexpired"
    if elapsed:
        detail += f" · {elapsed} deadlines passed since read, refresh leases"
    return Feed(items, detail, minute, not elapsed, refusals)


def reviews(path, observed, as_of):
    if path.suffix == ".jsonl":
        # Match the router's blank-line handling while still rejecting duplicate keys.
        with path.open("rb") as stream:
            events = [usage.parse_json(line) for line in stream if line.strip()]
        data = route.route(events)
        latest = max(event["minute"] for event in events)
        if observed is None:
            observed = latest
        require(latest <= observed <= as_of)
    else:
        data = usage.parse_json(path.read_bytes())
    require(data["mode"] == "recommendation only" and isinstance(data["issues"], dict))
    items = {}
    for issue, row in data["issues"].items():
        action = row["recommendation"]
        rounds = integer(row["review_rounds"], "rounds")
        require(isinstance(row["unresolved"], list))
        text = (f"Review · {action} · {rounds} rounds · {len(row['unresolved'])} unresolved. "
                + route.REASONS[action].capitalize() + ".")
        if action == "none":
            lane = None
        elif action in ("fix", "check"):
            lane = "Blocked"
        else:
            lane = "Awaiting review"
        items[label(issue)] = (lane, text)
    return Feed(items, f"{len(items)} issues reported", observed)


def capacity(path, now):
    rows = (usage.parse_json(path.read_bytes()) if path.suffix == ".json"
            else usage.read_rows(path))
    require(isinstance(rows, list))
    readings = []
    for row in rows:
        signal = quota.assess(row, now)
        if signal["funding"] is None:
            readings.append(f"{signal['provider']} · capacity unknown (missing funding)")
            continue
        if signal["funding"] != "allowance":
            continue
        observed = usage.instant(signal, "observed_at", False)
        status = signal["status"]
        if signal["reasons"]:
            status += " (" + ", ".join(signal["reasons"]) + ")"
        when = observed.strftime("%Y-%m-%d %H:%M:%S UTC") if observed else "time unknown"
        readings.append(f"{signal['provider']} · {signal['pool'] or 'unknown pool'} · {status} · {when}")
    return readings or ["No included allowance observations · capacity unknown"]


def read(path, loader):
    """Keep missing sources local to one panel. Never emit parser data or paths."""
    if path is None:
        return None, "Missing source"
    try:
        with path.open("rb") as stream:
            if not any(chunk.strip() for chunk in iter(lambda: stream.read(4096), b"")):
                return None, "Empty feed"
        return loader(path), None
    except FileNotFoundError:
        return None, "Missing source"
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, RecursionError):
        return None, "Unreadable or invalid source"


def project(folder, config, minute):
    fields(config, "project", (), ("dispatcher", "leases", "reviews", "observed", "since"))
    observed = config.get("observed", {})
    fields(observed, "observed", (), ("dispatcher", "reviews"))
    for value in observed.values():
        require(integer(value, "observed") <= minute)
    feeds, notes = {}, {}
    readers = {
        "dispatcher": lambda p: dispatch(p, observed.get("dispatcher")),
        "leases": lambda p: leases(p, minute),
        "reviews": lambda p: reviews(p, observed.get("reviews"), minute),
    }
    for name, loader in readers.items():
        path = folder / label(config[name]) if config.get(name) is not None else None
        feed, error = read(path, loader)
        if error:
            notes[name] = error + " · unknown"
            continue
        feeds[name] = feed
        freshness = "freshness unknown"
        if feed.observed is not None:
            age = minute - feed.observed
            freshness = f"{'stale' if age > 15 else 'fresh'} · {age} min old"
        notes[name] = f"{freshness} · {feed.detail}"

    lanes = {lane: [] for lane in LANES}
    since = config.get("since", {})
    fields(since, "since", (), LANES)
    for starts in since.values():
        require(isinstance(starts, dict))
        for start in starts.values():
            require(integer(start, "since") <= minute)
    refusals = feeds["leases"].refusals if "leases" in feeds else {}
    issues = sorted(set().union(*(feed.items for feed in feeds.values())))
    for issue in issues:
        lane, reasons = None, []
        for name in ("dispatcher", "leases", "reviews"):
            if name not in feeds or issue not in feeds[name].items:
                continue
            state, reason = feeds[name].items[issue]
            reasons.append(reason)
            # A lease cannot cancel a dispatcher claim. Review always sets the next action.
            if name != "leases" or lane != "Claimed":
                lane = state
        if lane == "Runnable" and issue in refusals:
            lane = "Blocked"
            reasons.append(refusals[issue] + " Worker cannot claim this issue. Reconcile the queue.")
        if lane is None:
            if len(reasons) == 1:
                continue
            lane = "Blocked"
            reasons.append("Landing conflicts with open work. Reconcile the exports.")
        start = since.get(lane, {}).get(issue)
        age = None if start is None else minute - start
        lanes[lane].append(Work(issue, reasons, age))
    for rows in lanes.values():
        rows.sort(key=lambda row: (row.age is None, -(row.age or 0), row.issue))
    unknown = set()
    if "dispatcher" not in feeds:
        unknown.update(("Runnable", "Blocked"))
    if "reviews" not in feeds:
        unknown.update(("Awaiting review", "Blocked"))
        if config.get("reviews") is not None:
            # Missing review actions may supersede any observed assignment or claim.
            unknown.update(lane for lane in ("Runnable", "Claimed") if lanes[lane])
    owners = {name for name in ("dispatcher", "leases") if config.get(name) is not None}
    incomplete = {name for name in owners if name not in feeds or not feeds[name].complete}
    if not owners or incomplete:
        unknown.add("Claimed")
    if "leases" in incomplete:
        if lanes["Runnable"]:
            unknown.add("Runnable")
        if "leases" not in feeds:
            unknown.add("Blocked")
    return dict(lanes=lanes, notes=notes, unknown=unknown, has_data=bool(feeds),
                total=sum(map(len, lanes.values())))


def build(settings):
    from . import readiness

    config = usage.parse_json(settings.read_bytes())
    fields(config, "settings", ("as_of", "minute_zero", "projects"), ("quota",))
    minute = integer(config["as_of"], "as_of")
    now = usage.instant(config, "minute_zero") + timedelta(minutes=minute)
    projects = config["projects"]
    require(isinstance(projects, dict) and projects)
    folder = settings.parent
    path = folder / label(config["quota"]) if config.get("quota") is not None else None
    readings, error = read(path, lambda p: capacity(p, now))
    views = {}
    for name, data in projects.items():
        label(name)
        require(isinstance(data, dict))
        if "bundle" in data or "eligibility" in data:
            views[name] = readiness.project(folder, data, minute, name)
        else:
            views[name] = project(folder, data, minute)
    return dict(minute=minute, now=now, capacity=readings or [error + " · capacity unknown"],
                projects=views)
