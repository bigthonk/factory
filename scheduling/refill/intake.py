"""Opt-in local refill of idle slots from a single authorized observation."""
from dataclasses import dataclass
from itertools import chain
from typing import NamedTuple, Optional

from dispatcher import plan
from integrations.queue_export.export import export
from scheduling.resume_gate.gate import Claim, Gate
from .report import preview


@dataclass(frozen=True)
class Snapshot:
    bundle: dict
    observed: Optional[int]
    resumes: Optional[tuple[Claim, ...]]
    backlog: Optional[tuple[Claim, ...]]
    build_slots: Optional[int]
    review_slots: Optional[int]


class _Prepared(NamedTuple):
    data: dict
    audit: dict
    projects: dict
    slots: dict
    gaps: dict


def _validate(snapshot, projects):
    leases = set()
    for project in projects.values():
        active = (row for records in project["claims"].values()
                  for row in records if row["source"] == "assignments")
        for row in chain(active, project["expired"] or ()):
            if row["id"] in leases:
                raise ValueError("duplicate lease ID")
            leases.add(row["id"])

    seen = set()
    attempts = set()
    for rows in (snapshot.resumes, snapshot.backlog):
        if rows is None:
            continue
        if not isinstance(rows, tuple):
            raise ValueError("expected an ordered tuple of claims")
        for claim in rows:
            if not isinstance(claim, Claim) or claim.work.repo not in projects:
                raise ValueError("expected a claim inside the export")
            if claim.work.identity in seen or claim.attempt_id in attempts:
                raise ValueError("duplicate issue or attempt")
            seen.add(claim.work.identity)
            attempts.add(claim.attempt_id)
    for claim in snapshot.backlog or ():
        if claim.work.kind != "build" or claim.attempt_id in leases:
            raise ValueError("backlog requires distinct new build proposals")


def _leases(audit, issue):
    # A dispatcher claim or open change alone cannot identify a lease.
    return [row["id"] for row in audit["claims"].get(issue, ())
            if row["source"] == "assignments"]


def _pause(claim, source, audit, stock, dispatcher, proposed):
    issue = claim.work.key
    if source == "resume":
        return None if _leases(audit, issue) == [claim.attempt_id] else "ownership_mismatch"

    if issue not in stock["ready_issues"]:
        exclusion = stock["excluded"].get(issue)
        if not exclusion or exclusion["category"] == "ambiguous":
            return "unknown"
        return exclusion["category"]

    # Re-plan just the tentative batch. A quota hold must not consume a
    # path or budget that would otherwise allow a later ready alternative.
    batch = proposed | {issue}
    tasks = [task for task in dispatcher["tasks"] if task["issue"] in batch]
    if len(plan.plan(dict(dispatcher, tasks=tasks))["assigned"]) != len(batch):
        return "does_not_fit"
    return None


def _prepare(snapshot, minute):
    """Validate the entire export and candidate list, including any skipped prefix."""
    data, audit = export(snapshot.bundle, minute)
    projects = preview(data, minute)["projects"]
    _validate(snapshot, audit["projects"])
    gaps = {repo: row["unknown"] for repo, row in projects.items() if row["unknown"]}
    slots = dict(build=snapshot.build_slots, review=snapshot.review_slots)
    for role, count in slots.items():
        if count is None:
            gaps[role] = "missing_slots"
        else:
            plan.integer(count, role)
    if snapshot.observed is None or plan.integer(snapshot.observed, "observed") != minute:
        gaps["observed"] = "missing_or_out_of_date"
    if snapshot.resumes is None or snapshot.backlog is None:
        gaps["candidates"] = "missing"
    return _Prepared(data, audit, projects, slots, gaps)


def refill(snapshot, minute, check, *, gate=None, recoveries=(), limit=None):
    """Try resumes then backlog in supplied order. None for gate means cold per row."""
    if limit is not None:
        plan.integer(limit, "scan limit")
    prepared = _prepare(snapshot, minute)
    if gate is not None:
        # Advance the clock and apply notices even when no lookup is needed.
        gate.scan(minute, (), check, recoveries=recoveries)
    return _scan(prepared, _candidates(snapshot), minute, check, gate, limit)


def _candidates(snapshot):
    for source, rows in (("resume", snapshot.resumes), ("backlog", snapshot.backlog)):
        for claim in rows or ():
            yield source, claim


def _scan(prepared, candidates, minute, check, gate, limit):
    data, audit, projects, slots, gaps = prepared
    if gaps:
        return dict(stop="unknown", gaps=gaps, decisions=[], checks=0, skipped_checks=0,
                    build=None, review=None)

    left = slots.copy()
    proposed = {repo: set() for repo in projects}
    decisions = []
    checks = skipped = 0
    stop = "end"
    for source, claim in candidates:
        if not any(left.values()):
            break
        if len(decisions) == limit:
            stop = "limit"
            break
        repo, issue = claim.work.identity
        role = claim.work.kind
        if role not in slots:
            reason = "unsupported_role"
        elif not left[role]:
            reason = "role_full"
        else:
            reason = _pause(claim, source, audit["projects"][repo],
                            projects[repo]["inventory"],
                            data["projects"][repo]["dispatcher"], proposed[repo])
        if reason is None:
            current = Gate() if gate is None else gate
            decision, = current.scan(minute, [claim], check)
            checks += decision.checked
            skipped += decision.saved
            reason = decision.reason
            if reason == "eligible":
                left[role] -= 1
                if source == "backlog":
                    proposed[repo].add(issue)
        decisions.append(dict(source=source, repo=repo, issue=issue, role=role,
                              attempt=claim.attempt_id, provider=claim.work.provider,
                              reason=reason))
    if not any(left.values()):
        stop = "filled"
    capacity = {role: dict(free=count, selected=count - left[role], left=left[role])
                for role, count in slots.items()}
    return dict(stop=stop, gaps={}, decisions=decisions, checks=checks,
                skipped_checks=skipped, **capacity)
