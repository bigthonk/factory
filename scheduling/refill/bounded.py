"""Opt-in, single-reader continuation over fresh, local refill snapshots."""
from dataclasses import asdict
from hashlib import sha256
import json
import re

from dispatcher import plan
from providers.contract import strict_json
from scheduling.resume_gate.gate import Gate
from .intake import _candidates, _leases, _prepare, _scan, refill


def _digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(payload.encode()).hexdigest()


def _restore(cursor, queue, minute):
    if not isinstance(cursor, str):
        raise ValueError("expected cursor JSON")
    state = strict_json(cursor)
    plan.fields(state, "cursor", ("version", "queue", "order", "minute", "next",
                                  "build", "review", "evidence"))
    for key in ("version", "minute", "next", "build", "review"):
        plan.integer(state[key], key)
    for key in ("queue", "order", "evidence"):
        if not isinstance(state[key], str) or not re.fullmatch("[0-9a-f]{64}", state[key]):
            raise ValueError("invalid cursor digest")
    if state["version"] != 1 or state["queue"] != queue or state["minute"] > minute:
        raise ValueError("incompatible cursor version, queue or clock")
    return state


def _evidence(rows, end, prepared, states):
    # Observation timestamps and lease renewals alone must not rewind a scan.
    # Export has already removed expired leases and checked inventory freshness.
    prefix, projects = [], {}
    for source, claim in rows[:end]:
        repo, issue = claim.work.identity
        leases = []
        if source == "resume":
            leases = _leases(prepared.audit["projects"][repo], issue)
        elif repo not in projects:
            project = prepared.data["projects"][repo]
            projects[repo] = (project["queue"], project["dispatcher"])
        prefix.append((asdict(claim), leases, states.get(claim.scope)))
    return _digest((end, prefix, projects))


def poll(snapshot, minute, readings, *, queue_id, limit, cursor=None):
    """Preview one bounded page. Readings are a fixed local dict, never a callback."""
    plan.integer(limit, "scan limit")
    plan.names([queue_id], "queue ID")
    queue = _digest(queue_id)
    prepared = _prepare(snapshot, minute)
    prior = _restore(cursor, queue, minute) if cursor is not None else None
    if prepared.gaps:
        result = _scan(prepared, (), minute, readings.get, Gate(), limit)
        return dict(result, position="unknown", start=None, cursor=None)

    rows = list(_candidates(snapshot))
    order = _digest((sorted(prepared.projects), [
        (source, claim.work.identity, claim.work.kind, claim.attempt_id)
        for source, claim in rows]))
    # Index a preloaded export once. No gate probes or per-row checks here.
    states = {scope: reading.state for scope, reading in readings.items()
              if reading is not None and reading.scope == scope
              and reading.valid_at(minute) and reading.observed == minute}

    start, position = 0, "initial"
    if prior is not None:
        offset = prior["next"]
        if order != prior["order"]:
            position = "queue_changed"
        elif offset >= len(rows):
            raise ValueError("cursor outside candidate list")
        elif (any(count > prior[role] for role, count in prepared.slots.items())
              or _evidence(rows, offset, prepared, states) != prior["evidence"]):
            position = "eligibility_changed"
        else:
            start, position = offset, "resumed"

    # Fresh evidence wins over any prior hold, even before its expected reset.
    result = _scan(prepared, rows[start:], minute, readings.get, Gate(), limit)
    following = None
    if result["stop"] == "limit":
        end = start + len(result["decisions"])
        evidence = _evidence(rows, end, prepared, states)
        following = json.dumps(dict(version=1, queue=queue, order=order, minute=minute,
                                    next=end, evidence=evidence, **prepared.slots))
    return dict(result, position=position, start=start, cursor=following)


def compare_poll(snapshot, minute, readings, **options):
    """Charge an optional, independent unlimited cold replay only to the audit."""
    result = poll(snapshot, minute, readings, **options)
    reference = refill(snapshot, minute, readings.get)

    def selected(run):
        return {row["attempt"] for row in run["decisions"] if row["reason"] == "eligible"}

    missed = sorted(selected(reference) - selected(result))
    unknown = any(run["gaps"] or any(row["reason"] == "unknown" for row in run["decisions"])
                  for run in (reference, result))
    return dict(result, audit_checks=reference["checks"], confirmed_missed=missed,
                eligible_missed=None if unknown else len(missed))
