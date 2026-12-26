"""Local snapshot adapters. Nothing here persists between previews."""
import re

from dispatcher import plan as dispatch
from scheduling.pressure import gate
from scheduling.quota import planner as quota
from scheduling.unlock import planner as unlock


def identifier(value, issue=False):
    name = r"[a-z0-9][a-z0-9._-]*"
    pattern = rf"{name}/{name}#[1-9][0-9]*" if issue else name
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("expected owner/repo#number" if issue else "invalid name")
    return value


def mapping(value):
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    for key in value:
        identifier(key)
    return value


def flag(value):
    if type(value) is not bool:
        raise ValueError("expected a boolean")
    return value


def scoped(row):
    """Validate relative paths before putting each repo in its own namespace."""
    repo = identifier(row["issue"], issue=True).split("#")[0]
    result = dict(row)
    for field in ("reads", "writes"):
        paths = dispatch.scope(row[field], field)
        result[field] = ["/".join((repo, *parts)) for parts in paths]
    return result


def ranked(data):
    """Ask for zero starts so every issue appears in the same ranked list."""
    owners = {}
    for source in ("claims", "prs"):
        rows = data[source]
        dispatch.by_issue(rows, source, ("issue", "reads", "writes"))
        for row in rows:
            claim = scoped(row)
            previous = owners.setdefault(row["issue"], claim)
            if previous is not claim:
                for field in ("reads", "writes"):
                    previous[field].extend(claim[field])

    tasks = []
    for row in data["queue"]:
        dispatch.fields(row, "queue", ("issue", "reads", "writes", "requires", "priority",
                                       "providers", "approved", "turns"), ("waited",))
        for dep in dispatch.names(row["requires"], "requires"):
            identifier(dep, issue=True)
        for provider in dispatch.names(row["providers"], "providers"):
            identifier(provider)
        flag(row["approved"])
        dispatch.integer(row["turns"], "turns", 1)
        task = scoped(row)
        for key in ("providers", "approved", "turns"):
            del task[key]
        tasks.append(dict(task, estimate=None))

    snapshot = dict(capacity=0, budget_remaining=None, claims=list(owners.values()),
                    tasks=tasks, completed=data["completed"])
    result = unlock.plan(snapshot)
    normalized, _, _ = dispatch.load(snapshot)
    active_prs = {row["issue"] for row in data["prs"]}
    claims = {row["issue"] for row in data["claims"]}
    for row in result["deferred"]:
        issue = row["issue"]
        row["waited"] = normalized[issue]["waited"]
        row["score"] = result["scores"].get(issue)
        del row["next_waited"]
        # A zero-capacity probe creates artificial waiting reservations. Only
        # real ownership and prerequisite checks carry over to this preview.
        row["reasons"] = [r for r in row["reasons"]
                          if r["code"] not in ("no_capacity", "held_for_waiting_task")]
        if issue in active_prs:
            if issue not in claims:
                row["reasons"] = []
            row["reasons"].insert(0, dispatch.reason("active_pr", "open change", issue))
    return result["deferred"], normalized


class Snapshot:
    def __init__(self, data):
        dispatch.fields(data, "snapshot", ("version", "minute", "observed", "queue", "completed",
                                          "claims", "prs", "slots", "pressure", "permitted",
                                          "pools", "history"))
        if dispatch.integer(data["version"], "version") != 1:
            raise ValueError("unsupported snapshot version")
        self.now = dispatch.integer(data["minute"], "minute")
        self.ages, self.unknowns = {}, {}
        sources = ("queue", "claims", "prs", "slots", "pressure")
        dispatch.fields(data["observed"], "observed", sources)
        for source in sources:
            self.observe(source, data["observed"][source], 3)
        self.refresh = list(self.unknowns)
        if not isinstance(data["queue"], list):
            raise ValueError("expected a queue list")
        for issue in dispatch.names(data["completed"], "completed"):
            identifier(issue, issue=True)
        self.order, self.tasks = ranked(data)
        self.queue = {row["issue"]: row for row in data["queue"]}
        self.slots = mapping(data["slots"])
        for slot in self.slots.values():
            dispatch.fields(slot, "slot", ("online", "provider"))
            flag(slot["online"])
            identifier(slot["provider"])

        pressure = data["pressure"]
        dispatch.fields(pressure, "pressure", ("host_percent", "ci_wait", "pending_reviews",
                                                "build_slots", "reviewers_free"))
        self.reviewers = dispatch.integer(pressure["reviewers_free"], "reviewers_free")
        self.policy = gate.Policy(pressure["build_slots"], review_slots=0, recovery_slots=0)
        self.sample = gate.Snapshot(data["observed"]["pressure"] or 0, pressure["host_percent"],
                                    pressure["ci_wait"], pressure["pending_reviews"], (), (), ())
        self.permitted = mapping(data["permitted"])
        self.pools, self.signals = {}, []
        for name, pool in mapping(data["pools"]).items():
            dispatch.fields(pool, "pool", ("remaining", "observed", "workers", "review_reserve"))
            self.observe("quota." + name, pool["observed"], 5)
            self.pools[name] = quota.Pool("turns", pool["workers"], pool["review_reserve"], 0)
            if pool["remaining"] is None:
                self.unknowns["quota." + name] = "missing balance"
            else:
                dispatch.integer(pool["remaining"], "remaining")
            self.signals.append(quota.Signal(name, "turns", pool["remaining"], pool["observed"]))
        for pool in self.permitted.values():
            if identifier(pool) not in self.pools:
                raise ValueError("unknown permitted pool")
        self.history = self.completions(data["history"], data["completed"])

    def observe(self, name, minute, limit):
        age = None if minute is None else self.now - dispatch.integer(minute, name)
        self.ages[name] = age
        if age is None or age < 0 or age > limit:
            self.unknowns[name] = "missing" if age is None else "future" if age < 0 else "stale"

    def completions(self, history, completed):
        dispatch.fields(history, "history", ("observed", "start", "events"))
        end = history["observed"]
        self.observe("history", end, 3)
        start = dispatch.integer(history["start"], "history start")
        if not isinstance(history["events"], list):
            raise ValueError("expected completion events")
        if end is None or end <= start:
            self.unknowns["history"] = "no observation window"
            return None
        seen = {}
        for event in history["events"]:
            dispatch.fields(event, "event", ("issue", "minute"))
            key = identifier(event["issue"], issue=True)
            minute = dispatch.integer(event["minute"], "completion minute")
            if (key not in completed or not start < minute <= end
                    or seen.setdefault(key, minute) != minute):
                raise ValueError("inconsistent completion event")
        return dict(completions=len(seen), minutes=end - start)
