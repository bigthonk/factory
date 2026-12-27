"""Keep an optional, generation-bound roster in the observer's atomic snapshot."""
import re

from dispatcher import plan
from . import observer


def label(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("expected an opaque ID")
    return value


def labels(values):
    names = plan.names(values, "IDs")
    if not names or len(names) != len(values):
        raise ValueError("expected distinct IDs")
    return [label(name) for name in names]


def check_claim_ids(claims):
    for project in claims["projects"].values():
        for issue in project["claims"]:
            label(issue)


def project_roster(source, previous):
    """Require the independently expected shards, even those with no attempts."""
    if source is None:
        return None
    plan.fields(source, "inventory", (), ("expected", "shards"))
    shards = source.get("shards")
    if not source.get("expected") or shards is None:
        return None
    expected = labels(source["expected"])
    if not isinstance(shards, dict) or set(shards) != set(expected):
        return None
    attempts = {}
    seen = set()
    for name in expected:
        shard = shards[name]
        if shard is None:
            return None
        plan.fields(shard, "shard", ("producer", "generation", "observed", "complete", "data"))
        rows = shard["data"]
        if (shard["complete"] is not True or observer.stamp(shard) != previous
                or rows is None):
            return None
        if not isinstance(rows, list):
            raise ValueError("expected attempt list")
        for row in rows:
            plan.fields(row, "active attempt", ("issue", "attempt_id"))
            attempt = label(row["attempt_id"])
            if attempt in seen:
                return None
            seen.add(attempt)
            attempts.setdefault(label(row["issue"]), []).append(attempt)
    return dict(expected=expected, attempts={k: sorted(v) for k, v in attempts.items()})


def capture(source, claims, report):
    plan.fields(source, "source", ("projects",))
    projects = source["projects"]
    if (not isinstance(projects, dict) or projects.keys() != claims["projects"].keys()
            or projects.keys() != report["projects"].keys()):
        return None
    previous = claims["heartbeat"]
    bindings = {}
    for repo, project in projects.items():
        if report["projects"][repo]["ownership"] != "reconciled":
            return None
        binding = project_roster(project, previous)
        if binding is None or set(binding["attempts"]) != set(claims["projects"][repo]["claims"]):
            return None
        bindings[repo] = binding
    return dict(previous=previous, projects=bindings)


def complete_status(roster):
    if any(project["attempts"] for project in roster["projects"].values()):
        return "complete"
    return "confirmed_empty"


def unpack(state):
    """Validate the local envelope before reusing any bindings."""
    if isinstance(state, dict) and state.get("version") == 1:
        observer.validate_state(state)
        return state, "missing", None
    plan.fields(state, "snapshot", ("version", "claims", "roster_status", "last_complete"))
    if plan.integer(state["version"], "version") != 2:
        raise ValueError("unknown snapshot version")
    claims, status, roster = state["claims"], state["roster_status"], state["last_complete"]
    observer.validate_state(claims)
    check_claim_ids(claims)
    current = status not in ("missing", "incomplete_generation")
    if roster is None and not current:
        return claims, status, None
    plan.fields(roster, "roster", ("previous", "projects"))
    previous = roster["previous"]
    plan.fields(previous, "previous", ("producer", "generation", "observed"))
    observer.stamp(previous)
    projects = roster["projects"]
    if not isinstance(projects, dict) or not projects or projects.keys() - claims["projects"].keys():
        raise ValueError("invalid roster projects")
    for repo, binding in projects.items():
        plan.fields(binding, "binding", ("expected", "attempts"))
        labels(binding["expected"])
        attempts = binding["attempts"]
        if not isinstance(attempts, dict):
            raise ValueError("invalid attempt map")
        seen = set()
        for issue, ids in attempts.items():
            label(issue)
            if seen.intersection(labels(ids)):
                raise ValueError("duplicate attempt")
            seen.update(ids)
        saved = claims["projects"][repo]
        if current and (set(attempts) != set(saved["claims"]) or saved["dispatcher"] is None
                        or saved["reconciled"] != saved["dispatcher"]):
            raise ValueError("unpaired claims")
    if current and (previous != claims["heartbeat"] or projects.keys() != claims["projects"].keys()
                    or status != complete_status(roster)):
        raise ValueError("unpaired roster")
    return claims, status, roster


def refresh(export, pulse, state, now, source):
    prior, _, last = unpack(state)
    claims, report = observer.observe(export, pulse, prior, now)
    roster = capture(source, claims, report) if source is not None else None
    if roster is None:
        status = "missing" if source is None else "incomplete_generation"
        # Even a positive heartbeat cannot clear old holds in a partial handoff.
        if pulse and pulse["reconciled"]:
            claims, report = observer.observe(export, dict(pulse, reconciled=False), prior, now)
    else:
        status = complete_status(roster)
        last = roster
    check_claim_ids(claims)
    report["roster_status"] = status
    return dict(version=2, claims=claims, roster_status=status, last_complete=last), report
