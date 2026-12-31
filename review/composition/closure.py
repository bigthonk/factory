"""Summarize why held cases remain open by joining #461 results with landing checks."""

import argparse
from collections import defaultdict
from copy import deepcopy
import json
import math
from pathlib import Path
import sys

from review.disposition_state import state
from review.finding_history import export
from review.landing_order import planner
from review.test_receipts import receipt


READINESS_STATES = (
    "ready_for_independent_consideration",
    "waiting_on_policy",
    "blocked",
    "unavailable_evidence",
)
RECONCILE_STATUSES = ("cleared", "rejected", "repair", "missing", "stale", "refused", "partial")
CANDIDATE_STATUSES = ("eligible", "refused", "missing", "unchecked")
FINDING_STATUSES = ("pending", "dismiss", "fixed", "uphold")
DECISION_ACTIONS = ("dismiss", "fixed", "uphold")
PARTIAL_MISSING_FIELDS = frozenset({
    "decision",
    "reason",
    "evidence",
    "evidence.command",
    "evidence.observed",
    "retest_of",
    "passed",
})
ACCESS_KEYS = {"authorized", "authenticated", "access_boundary"}

AUTHORITY_REFUSALS = frozenset({
    "candidate not eligible",
    "candidate involved in the change",
    "different adjudicator",
    "shared ownership",
    "policy outside held case",
    "different policy adjudicator",
    "verification failed",
    "unknown decision class",
    "conflicting policy",
    "conflicting adjudicator identity",
    "unknown adjudicator kind",
    "conflicting owner records",
    "ineligible or stale disposition",
})
OBJECTION_REFUSALS = frozenset({
    "disposition contradicts its decisions",
    "disposition must cover exactly the open findings",
    "unexpected finding",
    "unknown decision",
    "conflicting findings or decisions",
    "multiple dispositions",
    "decision ID already used",
    "unknown disposition",
    "outside held disposition workflow",
    "expected a held change before repair or landing",
    "extra review",
    "fifth review must be independent and on the pinned head",
    "router could not apply the verified disposition",
    "invalid referral",
    "unauthenticated event",
})
DISSENT_REASONS = frozenset({
    "conflicting findings or decisions",
    "multiple dispositions",
    "disposition contradicts its decisions",
})


def nonempty_text(value):
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def require(condition, message):
    if not condition:
        raise ValueError(message)


def reason_finding(reason, suffix):
    if reason and reason.endswith(suffix):
        name = reason[:-len(suffix)]
        if planner.label(name):
            return name
    return None


def validate_json_data(value):
    """Enforce JSON-only container/scalar types, finite numbers and recursive access."""
    if value is None or isinstance(value, (bool, int, str)):
        return
    if isinstance(value, float):
        require(math.isfinite(value), "non-finite numeric value")
        return
    if isinstance(value, dict):
        if value.get("authorized", True) is not True:
            raise state.AccessDenied("access unavailable")
        for key, child in value.items():
            require(isinstance(key, str), "expected string keys")
            validate_json_data(child)
        return
    if isinstance(value, list):
        for child in value:
            validate_json_data(child)
        return
    if isinstance(value, (tuple, set, frozenset)):
        for child in value:
            if isinstance(child, (dict, list, tuple, set, frozenset)):
                validate_json_data(child)
        raise ValueError("expected JSON-compatible containers only")
    raise ValueError("expected JSON-compatible values only")


def validate_finding(key, row, status, disposition):
    require(planner.label(key), "invalid finding ID")
    require(isinstance(row, dict), "expected finding record")
    allowed = {"status", "reports", "source", "missing"} | ACCESS_KEYS
    require(not (row.keys() - allowed), "unexpected finding keys")
    fstatus = row.get("status")
    require(fstatus in FINDING_STATUSES, "invalid finding status")
    reports = row.get("reports")
    require(isinstance(reports, list), "expected finding reports")
    seen_events = set()
    for rep in reports:
        require(isinstance(rep, dict), "expected report record")
        require(set(rep) - ACCESS_KEYS == {"event", "reported_as"}, "invalid report record")
        require(planner.label(rep["event"]) and planner.label(rep["reported_as"]),
                "invalid report identifiers")
        require(rep["event"] not in seen_events, "duplicate report event for finding")
        seen_events.add(rep["event"])
    if "source" in row:
        source = row["source"]
        require(isinstance(source, dict), "expected source record")
        require(set(source) - ACCESS_KEYS == {"event", "reported_as", "decision"},
                "invalid source record")
        require(planner.label(source["event"]) and planner.label(source["reported_as"]),
                "invalid source identifiers")
        require(source["decision"] in DECISION_ACTIONS, "invalid source decision")
    if "missing" in row:
        require(row["missing"] in PARTIAL_MISSING_FIELDS, "invalid missing field name")
    require(not ("source" in row and "missing" in row),
            "finding cannot have both source and missing evidence")

    if status == "cleared":
        require(bool(reports), "cleared finding requires report provenance")
        require(fstatus in ("dismiss", "fixed"), "cleared case cannot have open findings")
        require("missing" not in row and "source" in row, "cleared finding needs source")
        require(row["source"]["event"] == disposition
                and row["source"]["decision"] == fstatus,
                "cleared finding source mismatch")
    elif status in ("rejected", "repair"):
        require(bool(reports), "routed finding requires report provenance")
        require(fstatus in DECISION_ACTIONS, "routed case cannot have pending findings")
        require("missing" not in row and "source" in row, "routed finding needs source")
        require(row["source"]["event"] == disposition
                and row["source"]["decision"] == fstatus,
                "routed finding source mismatch")
    elif status in ("missing", "stale", "refused", "partial"):
        require(fstatus == "pending", "held reconciliation must keep findings pending")


def validate_reconciliation(record):
    require(isinstance(record, dict), "expected reconciliation object")
    required = {
        "issue", "case", "head", "review", "candidate_status",
        "disposition", "findings", "outstanding_ids", "status", "reason",
    }
    require(required <= record.keys() and not (record.keys() - required - ACCESS_KEYS),
            "unexpected reconciliation fields")
    for key in ("issue", "case", "head"):
        require(planner.label(record[key]), f"invalid {key}")
    if record["review"] is not None:
        require(planner.label(record["review"]), "invalid review ID")
    require(record["candidate_status"] in CANDIDATE_STATUSES, "invalid candidate_status")
    status = record["status"]
    require(status in RECONCILE_STATUSES, "invalid reconciliation status")
    disposition = record["disposition"]
    if disposition is not None:
        require(planner.label(disposition), "invalid disposition ID")
    reason = record["reason"]
    if reason is not None:
        require(nonempty_text(reason), "invalid reason")
    outstanding = record["outstanding_ids"]
    require(planner.names(outstanding), "invalid outstanding_ids")
    findings = record["findings"]
    require(isinstance(findings, dict), "expected findings map")
    case_id = record["case"]
    review_id = record["review"]
    if review_id is not None:
        require(review_id != case_id, "review ID cannot match case start event")
    if disposition is not None:
        require(disposition != case_id and disposition != review_id,
                "disposition ID cannot overlap case or review event")
    report_events = set()
    report_refs = set()
    source_events = set()
    source_refs = set()
    alias_owner = {key: key for key in findings}
    for key, row in findings.items():
        validate_finding(key, row, status, disposition)
        for rep in row["reports"]:
            require(rep["event"] != case_id, "finding report cannot reuse case start event")
            ref = (rep["event"], rep["reported_as"])
            require(ref not in report_refs, "duplicate finding report reference across findings")
            report_refs.add(ref)
            report_events.add(rep["event"])
            owner = alias_owner.setdefault(rep["reported_as"], key)
            require(owner == key, "contradictory finding alias across findings")
        if "source" in row:
            src_event = row["source"]["event"]
            src_as = row["source"]["reported_as"]
            require(src_event != case_id and src_event != review_id,
                    "finding source cannot overlap case or review event")
            owner = alias_owner.setdefault(src_as, key)
            require(owner == key, "contradictory finding alias across findings")
            src_ref = (src_event, src_as)
            require(src_ref not in source_refs, "duplicate finding source reference across findings")
            source_refs.add(src_ref)
            source_events.add(src_event)
    if disposition is not None:
        require(disposition not in report_events,
                "disposition ID cannot overlap finding report event")
    if source_events:
        require(len(source_events) == 1, "expected a single disposition event across findings")
        require(not (source_events & report_events),
                "finding source cannot overlap finding report event")

    # Report sequences across all findings must be consistent with one ordered history.
    order_edges = defaultdict(set)
    indegree = {}
    for row in findings.values():
        events_seq = [rep["event"] for rep in row["reports"]]
        for ev in events_seq:
            indegree.setdefault(ev, 0)
        # Diagnostic exports can retain reports from a refused extra round.
        if status in ("cleared", "rejected", "repair", "partial") and review_id in events_seq[:-1]:
            raise ValueError("finding report cannot follow fifth review")
        for left, right in zip(events_seq, events_seq[1:]):
            if right not in order_edges[left]:
                order_edges[left].add(right)
                indegree[right] = indegree.get(right, 0) + 1
    queue = [ev for ev, deg in indegree.items() if deg == 0]
    visited = 0
    while queue:
        node = queue.pop()
        visited += 1
        for nxt in order_edges[node]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    require(visited == len(indegree), "contradictory finding report event ordering")

    if status == "cleared":
        # An empty finding list never grants clearance without an explicit disposition.
        require(disposition is not None, "cleared status requires an explicit disposition")
        require(reason is None, "cleared status cannot carry a hold reason")
        require(record["candidate_status"] == "eligible", "cleared status requires eligible candidate")
        require(record["review"] is not None, "cleared status requires fifth review")
        require(not outstanding, "cleared status cannot have outstanding IDs")
    elif status == "rejected":
        require(disposition is not None and reason is not None, "rejected case needs disposition and reason")
        require(record["candidate_status"] == "eligible", "rejected case requires eligible candidate")
        require(record["review"] is not None, "rejected case requires fifth review")
        upheld = {key for key, row in findings.items() if row["status"] == "uphold"}
        require(set(outstanding) == upheld, "rejected outstanding IDs must match upheld findings")
    elif status == "repair":
        require(disposition is not None and reason is not None, "repair case needs disposition and reason")
        require(record["candidate_status"] == "eligible", "repair case requires eligible candidate")
        require(record["review"] is not None, "repair case requires fifth review")
        upheld = {key for key, row in findings.items() if row["status"] == "uphold"}
        require(bool(outstanding) and set(outstanding) == upheld,
                "repair outstanding IDs must match upheld findings")
    else:
        require(disposition is None, "non-routed reconciliation cannot report a disposition")
        require(reason is not None, "held reconciliation requires a reason")
        require(set(outstanding) == set(findings),
                "held reconciliation outstanding IDs must match pending findings")
        if status == "partial":
            require(record["candidate_status"] == "eligible",
                    "partial reconciliation requires eligible candidate")
            require(record["review"] is not None,
                    "partial reconciliation requires fifth review")
            require(all(("source" in row) != ("missing" in row) for row in findings.values()),
                    "partial reconciliation must record either source or missing for every finding")
            missing_reasons = {
                f'{key}.{row["missing"]}'
                for key, row in findings.items()
                if "missing" in row
            }
            require(bool(missing_reasons) and reason in missing_reasons,
                    "partial reason must match an exported missing finding field")


def classify_reconciliation(record):
    """Map a non-cleared #461 reconciliation to (readiness, stage, category, condition)."""
    status = record["status"]
    reason = record["reason"]
    if status == "rejected":
        return "blocked", "disposition", "unresolved_objection", "disposition_rejected"
    if status == "repair":
        return "blocked", "disposition", "unresolved_objection", "repair_required"
    if status == "stale":
        if reason.endswith(" (conflict)"):
            field = reason[:-len(" (conflict)")]
            if field == "head" or field.endswith(".revision"):
                return "blocked", "reconciliation", "stale_revision", "stale_reconciliation"
            if field.endswith(".author") or field.endswith(".reviewer"):
                return "blocked", "reconciliation", "authority", "identity_conflict"
            return "blocked", "reconciliation", "missing_validation", "metadata_conflict"
        return "blocked", "reconciliation", "stale_revision", "stale_reconciliation"
    if status == "partial":
        return "unavailable_evidence", "disposition", "missing_validation", "incomplete_disposition"
    if status == "missing":
        if reason in ("adjudication", "missing held disposition"):
            if record["outstanding_ids"]:
                return "blocked", "disposition", "unresolved_objection", "unresolved_findings_awaiting_disposition"
            return "waiting_on_policy", "disposition", "authority", "missing_disposition"
        if reason in ("missing human confirmation or scoped policy", "missing human confirmation"):
            return "waiting_on_policy", "authority", "authority", "missing_authority_confirmation"
        if reason in ("incomplete policy", "missing owner identity"):
            return "unavailable_evidence", "authority", "authority", "missing_policy_evidence"
        if reason_finding(reason, ": disputed_rating") is not None:
            return "blocked", "findings", "unresolved_objection", "disputed_rating"
        if reason_finding(reason, ": unacknowledged_nit") is not None:
            return "blocked", "findings", "unresolved_objection", "unacknowledged_nit"
        if reason == "current_revision":
            return "blocked", "reconciliation", "stale_revision", "stale_reconciliation"
        return "unavailable_evidence", "reconciliation", "missing_validation", "missing_reconciliation_evidence"
    if status == "refused":
        if reason == "human required":
            return "waiting_on_policy", "authority", "authority", "human_required"
        if reason in AUTHORITY_REFUSALS:
            return "blocked", "authority", "authority", "authority_refused"
        if reason == "stale head":
            return "blocked", "reconciliation", "stale_revision", "stale_reconciliation"
        if reason in OBJECTION_REFUSALS or reason.endswith(" (unsupported fix)"):
            return "blocked", "disposition", "unresolved_objection", "disposition_refused"
        return "blocked", "reconciliation", "missing_validation", "failed_reconciliation_evidence"
    raise ValueError(f"unexpected reconciliation status: {status}")


def build_prior_dissent(record):
    """Preserve dismissed, fixed, upheld, disputed and rejected objections."""
    if record is None:
        return None
    findings = {
        key: {k: deepcopy(v) for k, v in row.items() if k not in ACCESS_KEYS}
        for key, row in sorted(record["findings"].items())
    }
    reason = record["reason"]
    disputed_id = reason_finding(reason, ": disputed_rating")
    disputed = [disputed_id] if disputed_id is not None else []
    unack_id = reason_finding(reason, ": unacknowledged_nit")
    unacknowledged = [unack_id] if unack_id is not None else []
    dismissed = [k for k, row in findings.items() if row["status"] == "dismiss"]
    fixed = [k for k, row in findings.items() if row["status"] == "fixed"]
    upheld = [k for k, row in findings.items() if row["status"] == "uphold"]
    pending = [k for k, row in findings.items() if row["status"] == "pending"]
    rejected = record["status"] == "rejected"
    has_dissent = bool(
        findings or rejected or record["status"] == "repair"
        or disputed or unacknowledged or reason in DISSENT_REASONS
    )
    return dict(
        has_prior_dissent=has_dissent,
        dismissed=dismissed,
        fixed=fixed,
        upheld=upheld,
        pending=pending,
        disputed=disputed,
        unacknowledged=unacknowledged,
        rejected=rejected,
        findings=findings,
    )


def summarize_checks(head_row, current_head, current_base):
    """Inspect required checks separately from missing data and negative results."""
    if head_row is None:
        return dict(status="missing", required=None, passed=[], failed=[], flaky=[],
                    pending=[], missing=[], unknown=[], results=None)
    required = head_row.get("required_checks")
    checks = head_row.get("checks")
    if not planner.names(required) or "integration" not in required:
        return dict(status="missing", required=None, passed=[], failed=[], flaky=[],
                    pending=[], missing=[], unknown=[], results=None)
    if not isinstance(checks, dict):
        return dict(status="missing", required=list(required), passed=[], failed=[], flaky=[],
                    pending=[], missing=list(required), unknown=[], results=None)
    checks_base = checks.get("base") if planner.label(checks.get("base")) else None
    checks_rev = checks.get("revision") if planner.label(checks.get("revision")) else None
    stale = (
        (checks_rev is not None and current_head is not None and checks_rev != current_head)
        or (checks_base is not None and current_base is not None and checks_base != current_base)
    )
    missing_pin = checks_base is None or checks_rev is None
    results = checks.get("results")
    if not isinstance(results, dict):
        return dict(
            status="stale" if stale else "missing",
            required=list(required),
            passed=[],
            failed=[],
            flaky=[],
            pending=[],
            missing=list(required),
            unknown=[],
            results=None,
        )
    passed, failed, flaky, pending, missing, unknown = [], [], [], [], [], []
    observed = {}
    for name in required:
        value = results.get(name) if name in results else None
        observed[name] = deepcopy(value)
        if value == "passed":
            passed.append(name)
        elif value == "failed":
            failed.append(name)
        elif value == "flaky":
            flaky.append(name)
        elif value == "pending":
            pending.append(name)
        elif value is None:
            missing.append(name)
        else:
            unknown.append(name)

    if stale:
        status = "stale"
    elif failed or flaky or pending:
        status = "failed" if failed else "unmet"
    elif missing_pin or missing or unknown:
        status = "unknown" if unknown and not (missing_pin or missing) else "missing"
    else:
        status = "passed"
    return dict(
        status=status,
        required=list(required),
        passed=passed,
        failed=failed,
        flaky=flaky,
        pending=pending,
        missing=missing,
        unknown=unknown,
        results=observed,
    )


def build_tested_revision(record, head_row, current_head, current_base):
    reconciled_head = record["head"] if record else None
    review = head_row.get("review") if isinstance(head_row, dict) else None
    review_rev = (review.get("revision")
                  if isinstance(review, dict) and planner.label(review.get("revision")) else None)
    checks = head_row.get("checks") if isinstance(head_row, dict) else None
    checks_rev = (checks.get("revision")
                  if isinstance(checks, dict) and planner.label(checks.get("revision")) else None)
    checks_base = (checks.get("base")
                   if isinstance(checks, dict) and planner.label(checks.get("base")) else None)
    reconciled_matches_head = (
        reconciled_head == current_head
        if reconciled_head is not None and current_head is not None
        else None
    )
    review_matches_head = (
        review_rev == current_head
        if review_rev is not None and current_head is not None
        else None
    )
    checks_match_head = (
        checks_rev == current_head
        if checks_rev is not None and current_head is not None
        else None
    )
    checks_match_base = (
        checks_base == current_base
        if checks_base is not None and current_base is not None
        else None
    )
    return dict(
        reconciled_head=reconciled_head,
        current_head=current_head,
        review_revision=review_rev,
        checks_revision=checks_rev,
        checks_base=checks_base,
        current_base=current_base,
        reconciled_matches_head=reconciled_matches_head,
        review_matches_head=review_matches_head,
        checks_match_head=checks_match_head,
        checks_match_base=checks_match_base,
    )


def evaluate_landing_branch(branch, head_row, held_row, landing, current_head, current_base):
    """Return (readiness, unmet_condition) for a cleared case against landing checks."""
    pin = landing["current"]
    tips = pin["revisions"]
    base_name = pin["base"]

    if (held_row and held_row.get("state") == "blocked"
            and held_row.get("reason") in ("composition_failed", "composition_conflict")
            and "report" in held_row and "trial" in held_row):
        reason = held_row["reason"]
        category = "missing_validation" if reason == "composition_failed" else "unresolved_objection"
        return "blocked", dict(
            stage="composition",
            category=category,
            condition=reason,
            reason=reason,
            evidence=dict(report=held_row["report"], trial=held_row["trial"]),
        )

    mergeable = head_row.get("mergeable")
    if mergeable is False:
        return "blocked", dict(
            stage="landing",
            category="unresolved_objection",
            condition="unmergeable",
            reason="unmergeable",
            evidence=dict(mergeable=False),
        )
    if mergeable is not True:
        return "unavailable_evidence", dict(
            stage="landing",
            category="missing_validation",
            condition="missing_mergeability",
            reason="mergeability",
            evidence=dict(mergeable=deepcopy(mergeable)),
        )

    review = head_row.get("review")
    if not isinstance(review, dict) or not planner.label(review.get("revision")):
        return "unavailable_evidence", dict(
            stage="landing_review",
            category="missing_validation",
            condition="missing_review_status",
            reason="review",
            evidence=dict(review_revision=None),
        )
    if review["revision"] != current_head:
        return "blocked", dict(
            stage="landing_review",
            category="stale_revision",
            condition="stale_review_status",
            reason="stale/review",
            evidence=dict(review_revision=review["revision"], current_head=current_head),
        )
    req_met = review.get("requirements_met")
    if req_met is False:
        return "blocked", dict(
            stage="landing_review",
            category="unresolved_objection",
            condition="review_requirements_unmet",
            reason="review",
            evidence=dict(requirements_met=False, review_revision=review["revision"]),
        )
    if req_met is not True:
        return "unavailable_evidence", dict(
            stage="landing_review",
            category="missing_validation",
            condition="missing_review_requirements",
            reason="review_requirements",
            evidence=dict(requirements_met=deepcopy(req_met), review_revision=review["revision"]),
        )

    required = head_row.get("required_checks")
    if not planner.names(required) or "integration" not in required:
        return "unavailable_evidence", dict(
            stage="required_checks",
            category="missing_validation",
            condition="missing_required_checks",
            reason="required_checks",
            evidence=dict(required_checks=deepcopy(required)),
        )
    checks = head_row.get("checks")
    if not isinstance(checks, dict):
        return "unavailable_evidence", dict(
            stage="required_checks",
            category="missing_validation",
            condition="missing_checks",
            reason="checks",
            evidence=dict(checks_base=None, checks_revision=None, missing_pins=["base", "revision"]),
        )
    checks_base = checks.get("base") if planner.label(checks.get("base")) else None
    checks_rev = checks.get("revision") if planner.label(checks.get("revision")) else None
    missing_pins = [name for name, val in (("base", checks_base), ("revision", checks_rev))
                    if val is None]
    if ((checks_base is not None and current_base is not None and checks_base != current_base)
            or (checks_rev is not None and checks_rev != current_head)):
        ev = dict(
            checks_base=checks_base,
            current_base=current_base,
            checks_revision=checks_rev,
            current_head=current_head,
        )
        if missing_pins:
            ev["missing_pins"] = missing_pins
        return "blocked", dict(
            stage="required_checks",
            category="stale_revision",
            condition="stale_checks",
            reason="stale/checks",
            evidence=ev,
        )
    if missing_pins or current_base is None:
        return "unavailable_evidence", dict(
            stage="required_checks",
            category="missing_validation",
            condition="missing_checks",
            reason="checks",
            evidence=dict(
                checks_base=checks_base,
                checks_revision=checks_rev,
                missing_pins=missing_pins,
            ),
        )
    results = checks.get("results")
    if not isinstance(results, dict):
        return "unavailable_evidence", dict(
            stage="required_checks",
            category="missing_validation",
            condition="missing_check_results",
            reason="checks",
            evidence=dict(checks_revision=checks["revision"], checks_base=checks["base"]),
        )
    # Never let a missing sibling check mask a known negative check outcome.
    for name in required:
        observed = results.get(name)
        if observed in ("failed", "flaky", "pending"):
            cond = "failed_required_check" if observed == "failed" else "unmet_required_check"
            return "blocked", dict(
                stage="required_checks",
                category="missing_validation",
                condition=cond,
                reason=f"{name}/{observed}",
                evidence=dict(
                    check=name,
                    observed=observed,
                    checks_revision=checks["revision"],
                    checks_base=checks["base"],
                ),
            )
    for name in required:
        observed = results.get(name) if name in results else None
        if observed != "passed":
            cond = "missing_required_check" if observed is None else "unknown_required_check"
            return "unavailable_evidence", dict(
                stage="required_checks",
                category="missing_validation",
                condition=cond,
                reason=name,
                evidence=dict(
                    check=name,
                    observed=deepcopy(observed),
                    checks_revision=checks["revision"],
                    checks_base=checks["base"],
                ),
            )

    dependencies = head_row.get("depends_on")
    if not planner.names(dependencies):
        return "unavailable_evidence", dict(
            stage="dependencies",
            category="missing_validation",
            condition="missing_dependencies",
            reason="dependencies",
            evidence=dict(depends_on=deepcopy(dependencies)),
        )
    if dependencies:
        parent = dependencies[0]
        if parent not in tips or parent == base_name:
            return "unavailable_evidence", dict(
                stage="dependencies",
                category="missing_validation",
                condition="unknown_dependency",
                reason=f"dependency/{parent}",
                evidence=dict(dependency=parent),
            )
        return "blocked", dict(
            stage="dependencies",
            category="unresolved_objection",
            condition="unmet_dependency",
            reason=f"dependency/{parent}",
            evidence=dict(dependency=parent, dependency_revision=tips[parent]),
        )

    paths = head_row.get("paths")
    if not planner.names(paths) or not paths or not all(map(planner.valid_path, paths)):
        return "unavailable_evidence", dict(
            stage="paths",
            category="missing_validation",
            condition="missing_paths",
            reason="paths",
            evidence=dict(branch=branch),
        )

    if held_row is not None:
        # Fail closed if planner.plan held the branch for any unexpected reason.
        readiness = "unavailable_evidence" if held_row["state"] == "unknown" else "blocked"
        category = "stale_revision" if held_row["state"] == "stale" else "missing_validation"
        return readiness, dict(
            stage="landing",
            category=category,
            condition=held_row["state"],
            reason=held_row["reason"],
            evidence=dict(branch=branch),
        )

    return "ready_for_independent_consideration", None


def snapshot_scope_mismatch(snapshot_pin, current_pin):
    """Detect known repo or base conflicts even when either pin is incomplete."""
    if not isinstance(snapshot_pin, dict) or not isinstance(current_pin, dict):
        return False
    for key in ("repo", "base"):
        left, right = snapshot_pin.get(key), current_pin.get(key)
        if planner.label(left) and planner.label(right) and left != right:
            return True
    return False


def snapshot_scope_verified(snapshot_pin, current_pin):
    """Confirm both pins declare matching repo and base before reusing snapshot evidence."""
    if not isinstance(snapshot_pin, dict) or not isinstance(current_pin, dict):
        return False
    for key in ("repo", "base"):
        left, right = snapshot_pin.get(key), current_pin.get(key)
        if not (planner.label(left) and planner.label(right) and left == right):
            return False
    return True


def evaluate_case(entry, landing, landing_plan, heads_by_branch, held_by_branch, *,
                  scope_mismatch=False, scope_verified=False):
    branch = entry["branch"]
    record = entry.get("reconciliation")
    issue = record["issue"] if record else entry.get("issue")
    case_id = record["case"] if record else entry.get("case")

    current_pin = landing.get("current") if isinstance(landing, dict) else None
    snapshot_pin = landing.get("snapshot") if isinstance(landing, dict) else None
    # planner.plan validates supplied tips even when a missing generation or
    # base revision prevents a complete plan. Known tips can still prove drift.
    current_tips = {}
    current_base_name = None
    if (not scope_mismatch and current_pin is not None
            and current_pin.get("repo") and current_pin.get("base")):
        current_tips = current_pin.get("revisions") or {}
        current_base_name = current_pin["base"]
    current_base = current_tips.get(current_base_name)
    current_head = current_tips.get(branch) if branch != current_base_name else None
    head_row = heads_by_branch.get(branch)
    held_row = held_by_branch.get(branch)

    tested_revision = build_tested_revision(record, head_row, current_head, current_base)
    required_checks = summarize_checks(head_row, current_head, current_base)
    prior_dissent = build_prior_dissent(record)
    disposition = (
        dict(
            id=record["disposition"],
            status=record["status"],
            candidate_status=record["candidate_status"],
            review=record["review"],
            reason=record["reason"],
        )
        if record is not None else None
    )
    outstanding_ids = list(record["outstanding_ids"]) if record is not None else None

    if record is None:
        readiness = "unavailable_evidence"
        unmet = dict(
            stage="reconciliation",
            category="missing_validation",
            condition="missing_reconciliation",
            reason="missing held case reconciliation",
            evidence=dict(branch=branch, issue=issue, case=case_id),
        )
    elif current_head is not None and record["head"] != current_head:
        readiness = "blocked"
        unmet = dict(
            stage="revision",
            category="stale_revision",
            condition="stale_reconciled_revision",
            reason="reconciled revision differs from current head",
            evidence=dict(
                reconciled_head=record["head"],
                current_head=current_head,
                disposition=record["disposition"],
                reconciliation_status=record["status"],
            ),
        )
    elif record["status"] != "cleared":
        readiness, stage, category, condition = classify_reconciliation(record)
        ev = dict(
            reconciliation_status=record["status"],
            candidate_status=record["candidate_status"],
            reconciled_head=record["head"],
            review=record["review"],
            disposition=record["disposition"],
            outstanding_ids=list(record["outstanding_ids"]),
        )
        if record["status"] == "partial":
            ev["missing_fields"] = {
                key: row["missing"]
                for key, row in sorted(record["findings"].items())
                if "missing" in row
            }
        unmet = dict(
            stage=stage,
            category=category,
            condition=condition,
            reason=record["reason"],
            evidence=ev,
        )
    elif landing is None:
        readiness = "unavailable_evidence"
        unmet = dict(
            stage="landing",
            category="missing_validation",
            condition="missing_landing_checks",
            reason="landing checks unavailable",
            evidence=dict(branch=branch, reconciled_head=record["head"]),
        )
    elif landing_plan["status"] == "stale_snapshot":
        snap_tips = snapshot_pin["revisions"]
        differing_revisions = {
            name: dict(snapshot=snap_tips.get(name), current=current_tips.get(name))
            for name in sorted(set(snap_tips) | set(current_tips))
            if snap_tips.get(name) != current_tips.get(name)
        }
        readiness = "blocked"
        unmet = dict(
            stage="landing",
            category="stale_revision",
            condition="stale_landing_snapshot",
            reason="stale_snapshot",
            evidence=dict(
                snapshot_generation=snapshot_pin["generation"],
                current_generation=current_pin["generation"],
                snapshot_base=snap_tips.get(current_base_name),
                current_base=current_base,
                snapshot_head=snap_tips.get(branch),
                current_head=current_tips.get(branch),
                reconciled_head=record["head"],
                differing_revisions=differing_revisions,
            ),
        )
    elif scope_mismatch or landing_plan["status"] == "scope_mismatch":
        readiness = "blocked"
        unmet = dict(
            stage="landing",
            category="stale_revision",
            condition="landing_scope_mismatch",
            reason="scope_mismatch",
            evidence=dict(
                snapshot_repo=snapshot_pin.get("repo") if isinstance(snapshot_pin, dict) else None,
                current_repo=current_pin.get("repo") if isinstance(current_pin, dict) else None,
                snapshot_base=snapshot_pin.get("base") if isinstance(snapshot_pin, dict) else None,
                current_base=current_pin.get("base") if isinstance(current_pin, dict) else None,
            ),
        )
    elif landing_plan["status"] != "ok":
        if (scope_verified and held_row and held_row.get("state") == "blocked"
                and held_row.get("reason") in ("composition_failed", "composition_conflict")
                and "report" in held_row and "trial" in held_row):
            reason = held_row["reason"]
            category = "missing_validation" if reason == "composition_failed" else "unresolved_objection"
            readiness = "blocked"
            unmet = dict(
                stage="composition",
                category=category,
                condition=reason,
                reason=reason,
                evidence=dict(report=held_row["report"], trial=held_row["trial"]),
            )
        elif scope_verified and current_head is not None and head_row is not None:
            head_readiness, head_unmet = evaluate_landing_branch(
                branch, head_row, held_row, landing, current_head, current_base
            )
            if head_readiness == "blocked":
                readiness, unmet = head_readiness, head_unmet
            else:
                readiness = "unavailable_evidence"
                unmet = dict(
                    stage="landing",
                    category="missing_validation",
                    condition=landing_plan["status"],
                    reason=landing_plan["status"],
                    evidence=dict(branch=branch, landing_status=landing_plan["status"]),
                )
        else:
            readiness = "unavailable_evidence"
            unmet = dict(
                stage="landing",
                category="missing_validation",
                condition=landing_plan["status"],
                reason=landing_plan["status"],
                evidence=dict(branch=branch, landing_status=landing_plan["status"]),
            )
    elif head_row is None:
        readiness = "unavailable_evidence"
        unmet = dict(
            stage="landing",
            category="missing_validation",
            condition="missing_landing_head",
            reason="branch absent from landing checks",
            evidence=dict(branch=branch, reconciled_head=record["head"]),
        )
    else:
        readiness, unmet = evaluate_landing_branch(
            branch, head_row, held_row, landing, current_head, current_base
        )

    return dict(
        branch=branch,
        issue=issue,
        case=case_id,
        readiness=readiness,
        tested_revision=tested_revision,
        disposition=disposition,
        required_checks=required_checks,
        outstanding_ids=outstanding_ids,
        prior_dissent=prior_dissent,
        unmet_condition=unmet,
    )


def summarize(data, *, landing=None):
    """Join #461 reconciliation outputs and landing checks for an exported set of cases."""
    require(isinstance(data, dict), "expected export object")
    validate_json_data(data)
    if landing is not None:
        validate_json_data(landing)
    state.check_access(data)
    if landing is not None:
        state.check_access(landing)
    allowed_top = {"access_boundary", "cases", "landing"} | ACCESS_KEYS
    require(not (data.keys() - allowed_top), "unexpected export fields")
    require("access_boundary" in data, "missing access_boundary")
    if landing is not None and "landing" in data:
        raise ValueError("supply landing in export or separately, not both")
    landing_data = landing if landing is not None else data.get("landing")
    export.boundary({"access_boundary": data["access_boundary"]}, [data, landing_data])

    cases = data.get("cases")
    require(isinstance(cases, list), "expected cases list")
    seen_branches = set()
    seen_cases = set()
    for entry in cases:
        require(isinstance(entry, dict), "expected case object")
        allowed_case = {"branch", "reconciliation", "issue", "case"} | ACCESS_KEYS
        require(not (entry.keys() - allowed_case), "unexpected case fields")
        branch = entry.get("branch")
        require(planner.label(branch), "invalid branch name")
        require(branch not in seen_branches, "duplicate branch in export")
        seen_branches.add(branch)
        record = entry.get("reconciliation")
        if record is not None:
            validate_reconciliation(record)
            if "issue" in entry and entry["issue"] is not None:
                require(entry["issue"] == record["issue"], "case issue mismatch")
            if "case" in entry and entry["case"] is not None:
                require(entry["case"] == record["case"], "case ID mismatch")
            issue, case_id = record["issue"], record["case"]
        else:
            for key in ("issue", "case"):
                if entry.get(key) is not None:
                    require(planner.label(entry[key]), f"invalid {key}")
            issue, case_id = entry.get("issue"), entry.get("case")
        if issue is not None and case_id is not None:
            pair = (issue, case_id)
            require(pair not in seen_cases, "duplicate held case in export")
            seen_cases.add(pair)

    landing_plan = None
    heads_by_branch = {}
    held_by_branch = {}
    scope_mismatch = False
    scope_verified = False
    if landing_data is not None:
        require(isinstance(landing_data, dict), "expected landing object")
        landing_plan = planner.plan(landing_data)
        snapshot_pin = landing_data.get("snapshot")
        current_pin = landing_data.get("current")
        scope_mismatch = (
            landing_plan["status"] == "scope_mismatch"
            or snapshot_scope_mismatch(snapshot_pin, current_pin)
        )
        scope_verified = not scope_mismatch and snapshot_scope_verified(snapshot_pin, current_pin)
        raw_heads = landing_data.get("heads")
        if raw_heads is not None:
            require(isinstance(raw_heads, list), "expected landing heads list")
            branches = [h.get("branch") for h in raw_heads if isinstance(h, dict)]
            require(len(raw_heads) == len(branches) and planner.names(branches),
                    "invalid landing head entries")
            if scope_verified:
                heads_by_branch = {row["branch"]: row for row in raw_heads}
        if landing_plan["status"] == "ok":
            held_by_branch = {row["branch"]: row for row in landing_plan["held"]}
        elif (scope_verified
              and planner.complete_pin(current_pin)
              and landing_data.get("reports") is not None):
            raw_reports = landing_data["reports"]
            require(isinstance(raw_reports, list), "expected composition reports list")
            _, comp_failures = planner.composition(
                raw_reports,
                current_pin,
                dict(heads=0, trials=0, stale=0, inconclusive=0),
            )
            held_by_branch = {
                name: dict(branch=name, state="blocked", reason="composition_" + status,
                           report=report_idx, trial=trial_idx)
                for name, (status, report_idx, trial_idx) in comp_failures.items()
            }

    rows = [
        evaluate_case(entry, landing_data, landing_plan, heads_by_branch, held_by_branch,
                      scope_mismatch=scope_mismatch, scope_verified=scope_verified)
        for entry in cases
    ]
    groups = {name: [] for name in READINESS_STATES}
    for row in rows:
        groups[row["readiness"]].append(row["branch"])
    counts = {name: len(groups[name]) for name in READINESS_STATES}
    if landing_plan is None:
        landing_status = "missing"
    elif scope_mismatch:
        landing_status = "scope_mismatch"
    else:
        landing_status = landing_plan["status"]
    return dict(
        mode="read_only_summary",
        landing_status=landing_status,
        base=landing_plan.get("base") if landing_plan and landing_plan["status"] == "ok" else None,
        counts=counts,
        groups=groups,
        cases=rows,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("export", type=Path, help="authorized closure export JSON")
    parser.add_argument("--landing", type=Path, action="append",
                        help="optional separate landing_order JSON export")
    args = parser.parse_args(argv)
    if args.landing and len(args.landing) != 1:
        parser.error("supply at most one --landing file")
    try:
        data = receipt.read_object(args.export)
        landing = receipt.read_object(args.landing[0]) if args.landing else None
        report = summarize(data, landing=landing)
        output = json.dumps(report, indent=2, allow_nan=False)
    except state.AccessDenied:
        print("Access unavailable", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        print("Invalid or unreadable closure export. Keep the hold.", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
