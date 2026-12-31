"""Diagnose pinned refill routes at each observed vacancy, without dispatch."""
from collections import Counter
from dataclasses import replace

from dispatcher import plan
from integrations.queue_export.export import export
from scheduling.refill.intake import refill
from scheduling.resume_gate.gate import Gate
from . import stall


def _stop(row, role, snapshot):
    # Stall probes builds. A reserved review does not need a free build
    # or a second reviewer, and may use the protected review allowance.
    reason = row["reason"]
    if reason == "refresh":
        return "unknown"
    if reason in ("spend_denied", "unavailable"):
        return "hard_provider_block"
    if role == "build":
        if reason == "reviewers_busy":
            return "missing_independent_reviewer"
        if reason in ("global_cap", "review_pressure", "ci_pressure", "host_pressure"):
            return reason
    if not (snapshot.build_slots if role == "build" else snapshot.review_slots):
        return "role_full"
    return None


def _routes(slot, role, capacity):
    """Check the uniform project routes against the slot's physical pool."""
    provider = slot["provider"]
    pool = capacity["pools"][capacity["permitted"][provider]]
    floor = pool["review_reserve"] if role == "build" else 0
    routes = {}
    for repo in [slot["home"], *slot["borrowers"]]:
        route = capacity["routes"][repo]
        if (provider in route["providers"] and pool["workers"]
                and pool["remaining"] - route["turns"] >= floor):
            routes[repo] = route["turns"]
    return routes


def _outcome(counts, witness, limit):
    if counts["unknown"]:
        return dict(reason="unknown", exhausted=None)
    if witness:
        reason = "scan_cutoff" if witness["position"] > limit else "eligible_in_window"
        return dict(reason=reason, exhausted=False, first_eligible=witness)
    if counts["not_independent"]:
        reason = "missing_independent_reviewer"
    elif counts["held"] or counts["incompatible_provider"]:
        reason = "hard_provider_block"
    elif counts.keys() & {"inactive", "denied", "included_only", "provider_mismatch",
                          "invalid_demand"}:
        reason = "claim_blocked"
    else:
        reason = "queue_exhausted"
    return dict(reason=reason, exhausted=True)


def _probe(snapshot, minute, readings, limit, slot, role, capacity, busy):
    routes = _routes(slot, role, capacity)
    if not routes:
        return dict(reason="hard_provider_block", exhausted=None)

    # Project onto this slot without reordering refill's candidates. All
    # rows still count toward the original prefix, including other roles.
    projects = {slot["home"], *slot["borrowers"]}
    positions = {}
    resumes, backlog, incompatible = [], [], []
    conflict = False
    candidates = snapshot.resumes + snapshot.backlog
    for index, claim in enumerate(candidates, 1):
        work = claim.work
        if work.repo not in projects or work.kind != role or work.identity in busy:
            continue
        if work.provider != slot["provider"] or work.repo not in routes:
            incompatible.append(index)
            continue
        offer = claim.offer
        if (claim.pause() is None
                and (offer.unit != "turns" or offer.amount != routes[work.repo])):
            # A conflicting observation makes the order uncertain from here.
            conflict = True
            break
        positions[claim.attempt_id] = index
        (resumes if index <= len(snapshot.resumes) else backlog).append(claim)

    # Refill keeps its lease, proposal, budget, independence and gate checks.
    probe = replace(snapshot, resumes=tuple(resumes), backlog=tuple(backlog),
                    build_slots=int(role == "build"), review_slots=int(role == "review"))
    result = refill(probe, minute, readings.get, gate=Gate())
    counts, holds = Counter(), {}
    witness = None
    for decision in result["decisions"]:
        index = positions[decision["attempt"]]
        why = decision["reason"]
        counts[why] += 1
        if why == "held":
            scope = candidates[index - 1].scope
            group = holds.setdefault(scope, dict(first_position=index, rows=0))
            group["rows"] += 1
        elif why == "eligible":
            witness = dict(position=index, project=decision["repo"],
                           issue=decision["issue"], source=decision["source"])
    for index in incompatible:
        if not witness or index < witness["position"]:
            counts["incompatible_provider"] += 1
    if conflict and not witness:
        counts["unknown"] += 1

    return dict(_outcome(counts, witness, limit),
                decisions=dict(counts), held_by_scope=list(holds.values()),
                local_checks=result["checks"], skipped_checks=result["skipped_checks"])


def diagnose(snapshot, observations, minute, readings, *, limit, roles):
    """Compare a prefix of the original refill order with a full local probe."""
    plan.integer(limit, "scan limit")
    data, _ = export(snapshot.bundle, minute)
    status = stall.explain(data, observations, minute)
    # Validate the entire, unfiltered candidate set, including duplicate
    # identities and gaps that would disappear in a single-slot projection.
    gaps = refill(snapshot, minute, {}.get, limit=0)["gaps"]
    roster = status["slots"]
    report = dict(minute=minute, limit=limit, dry_run=True, model_calls=0,
                  stall_status=status["status"], stall_gaps=status["unknowns"],
                  refill_gaps=gaps, slots=None)
    if roster is None:
        return report
    busy = {(row["project"], row["issue"]) for row in roster.values()
            if row["role"] != "idle"}
    report["slots"] = {}
    for name, row in roster.items():
        if row["role"] != "idle":
            continue
        role = roles.get(name) if roles is not None else None
        if role not in (None, "build", "review"):
            raise ValueError("expected build or review")
        if status["status"] == "blocked_intake":
            reason = "blocked_intake"
        elif role is None or gaps or "reason" not in row:
            reason = "unknown"
        else:
            reason = _stop(row, role, snapshot)
        detail = dict(reason=reason, exhausted=None, first_eligible=None,
                      decisions={}, held_by_scope=[], local_checks=0, skipped_checks=0)
        if not reason:
            capacity = observations["capacity"]["data"]
            detail.update(_probe(snapshot, minute, readings if readings is not None else {},
                                 limit, capacity["slots"][name], role, capacity, busy))
        report["slots"][name] = dict(role=role, provider=row["provider"],
                                     stall_reason=row.get("reason"), **detail)
    return report
