"""Join an existing refill pass to the ownership evidence behind it, read only."""
from collections import Counter, defaultdict
from typing import NamedTuple

from dispatcher.plan import fields, names
from integrations.queue_export.export import export
from scheduling.refill.intake import refill
from scheduling.refill.report import preview


OUTCOMES = ("unclaimed_quota_hold", "executable_now", "reserved_for_resume",
            "unknown", "blocked")
BLOCKS = {"denied", "inactive", "not_independent", "provider_mismatch", "included_only",
          "invalid_demand", "unsupported_role", "role_full", "does_not_fit", "claimed",
          "decision_only", "blocked", "ownership_mismatch"}


class Evidence(NamedTuple):
    source: str
    attempt: str
    role: str
    provider: str
    reason: str

    def matches(self, source, claim):
        return (claim is not None and self.source == source and self.attempt == claim.attempt_id
                and self.provider == claim.work.provider and self.role == claim.work.kind)


def _decisions(scan, projects):
    grouped = defaultdict(set)
    if scan is None:
        return grouped
    if (not isinstance(scan, dict) or scan.get("stop") not in ("end", "limit", "filled", "unknown")
            or not isinstance(scan.get("gaps"), dict)
            or not isinstance(scan.get("decisions"), list)):
        raise ValueError("expected a refill result")
    for row in scan["decisions"]:
        fields(row, "decision", ("repo", "issue", *Evidence._fields))
        names(list(row.values()), "decision fields")
        if row["repo"] not in projects or row["source"] not in ("resume", "backlog"):
            raise ValueError("decision outside the snapshot")
        if row["reason"] not in BLOCKS | {"eligible", "unknown", "held"}:
            raise ValueError("unexpected refill reason")
        key = row["repo"], row["issue"]
        grouped[key].add(Evidence(*(row[k] for k in Evidence._fields)))
    return grouped


def _scope_conflicts(candidates, decisions):
    """A single fixed reading cannot both confirm and deny the same allowance."""
    readings = defaultdict(set)
    for key, (source, claim) in candidates.items():
        for d in decisions.get(key, ()):
            if d.matches(source, claim):
                readings[claim.scope].add(d.reason)
    return {scope for scope, reasons in readings.items() if {"eligible", "held"} <= reasons}


def _issue(claims, candidate, evidence, ready, exclusion, current, scope_conflicts,
           ownership_known):
    sources = {row["source"] for row in claims}
    leases = {row["id"] for row in claims if row["source"] == "assignments"}
    resumes = {d.attempt for d in evidence if d.source == "resume"}
    conflicts = set()
    if len(evidence) > 1:
        conflicts.add("conflicting_decisions")
    if len(leases) > 1:
        conflicts.add("multiple_assignments")

    source, claim = candidate or (None, None)
    if claim and claim.scope in scope_conflicts and any(
            d.reason in ("eligible", "held") for d in evidence):
        conflicts.add("conflicting_quota")
    if source == "resume":
        # Even a candidate beyond the scan limit is an unfinished workspace.
        resumes.add(claim.attempt_id)
    if resumes and (resumes != leases or len(resumes) != 1):
        conflicts.add("resume_lease_mismatch")
    if (claims or resumes) and (source == "backlog" or
                                any(d.source == "backlog" for d in evidence)):
        conflicts.add("backlog_with_owner")
    for d in evidence:
        if not d.matches(source, claim):
            conflicts.add("candidate_mismatch")
        elif d.reason in ("eligible", "held") and claim.pause() is not None:
            conflicts.add("control_mismatch")
        if d.reason == "claimed" and not claims:
            conflicts.add("claim_missing")
        if d.reason == "ownership_mismatch":
            conflicts.add("ownership_mismatch")

    if ready is False and any(d.source == "backlog" and d.reason in
                              ("eligible", "held") for d in evidence):
        conflicts.add("not_ready")
    reasons = {d.reason for d in evidence}
    if leases or resumes:
        outcome = "reserved_for_resume"
    elif claims:
        outcome = "blocked"
    elif not ready:
        outcome = ("blocked" if exclusion and exclusion["category"] in
                   ("blocked", "decision_only") else "unknown")
    elif not current or conflicts or not evidence or reasons == {"unknown"}:
        outcome = "unknown"
    elif reasons == {"eligible"}:
        outcome = "executable_now"
    elif reasons == {"held"}:
        outcome = "unclaimed_quota_hold"
    else:
        outcome = "blocked"

    if claims:
        ownership = "claimed"
    elif not ownership_known or resumes or "claim_missing" in conflicts:
        ownership = "unknown"
    else:
        ownership = "unclaimed"
    return dict(outcome=outcome, ownership=ownership, sources=sorted(sources),
                attempts=sorted(resumes | leases), decisions=sorted(reasons),
                conflicts=sorted(conflicts),
                structural=exclusion["reasons"] if exclusion and not ready else None)


def report(snapshot, scan, minute):
    """Use the exact Snapshot paired with refill's result, or None for a missing scan."""
    # Reuse intake validation (including lease/proposal uniqueness) and coverage
    # rules. A zero-length probe makes no choices and performs no quota lookups.
    gaps = refill(snapshot, minute, {}.get, limit=0)["gaps"]
    data, audit = export(snapshot.bundle, minute)
    projects = preview(data, minute)["projects"]
    decisions = _decisions(scan, projects)
    candidates = {}
    for source, group in (("resume", snapshot.resumes), ("backlog", snapshot.backlog)):
        for claim in group or ():
            candidates[claim.work.identity] = source, claim

    scope_conflicts = _scope_conflicts(candidates, decisions)
    current = scan is not None and not gaps and not scan["gaps"] and scan["stop"] != "unknown"
    # Shared slots belong to the pass. Never accept a selection above the
    # observed limit, even when each issue looks eligible in isolation.
    selected = Counter(d.role for rows in decisions.values() for d in rows
                       if d.reason == "eligible")
    if current and (selected["build"] > snapshot.build_slots
                    or selected["review"] > snapshot.review_slots):
        gaps["slots"] = "over_selected"
        current = False
    results = {}
    for repo, project in projects.items():
        records = audit["projects"][repo]
        stock = project["inventory"]
        ready = set(stock["ready_issues"]) if stock else None
        ownership_known = (stock is not None and snapshot.resumes is not None
                           and snapshot.observed == minute)
        queue = (snapshot.bundle["projects"][repo].get("queue") or {}).get("data")
        issues = set(queue or {})
        # Show external holds without counting them as open issues.
        observed = issues | set(records["claims"])
        observed.update(i for r, i in candidates.keys() | decisions.keys() if r == repo)
        rows, external = {}, {}
        for issue in sorted(observed):
            key = repo, issue
            row = _issue(records["claims"].get(issue, []), candidates.get(key),
                         decisions.get(key, set()), issue in ready if stock else None,
                         stock and stock["excluded"].get(issue), current,
                         scope_conflicts, ownership_known)
            (rows if issue in issues else external)[issue] = row

        counts = Counter(row["outcome"] for row in rows.values())
        ownership = Counter(row["ownership"] for row in rows.values())
        totals = None
        if "queue" not in records["problems"]:
            totals = dict(open=len(rows), outcomes={k: counts[k] for k in OUTCOMES},
                          ownership={k: ownership[k] for k in ("claimed", "unclaimed", "unknown")})
        results[repo] = dict(totals=totals, issues=rows, outside_queue=external,
                             inventory_gaps=records["unknown"], problems=records["problems"])
    return dict(minute=minute, observed=snapshot.observed, gaps=gaps,
                scan_has_gaps=scan is None or bool(scan["gaps"]),
                scan=None if scan is None else scan["stop"], current=current, projects=results)
