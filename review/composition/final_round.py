"""Separate fifth-round finding triage from the required held disposition."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys

from metrics.review_yield.report import label
from review import route
from review.composition import evidence
from review.disposition_state import state
from review.test_receipts import receipt


def classify_finding(reports, blocking, pending, current_reviews, disposition):
    """Use the held handoff's pending set even when the raw assessment says cleared."""
    last, item = reports[-1]
    ratings = {(row["severity"], row["scope"]) for _, row in reports}
    disputed = len(ratings) > 1 or any(
        row.get("severity_disputed", False) is not False for _, row in reports)
    result = dict(severity=blocking["severity"] if blocking else item["severity"],
                  scope="in" if blocking else item["scope"],
                  reports=[event["id"] for event, _ in reports])

    # The disposition reader tracks blocking reports, so a later nit can
    # conflict with a fix even when the underlying handoff has no pending IDs.
    if disputed:
        return dict(result, category="independent_review", reason="disputed_rating")
    if blocking and not pending:
        # An accepted review fix can coexist with a later refused disposition.
        judgments = [j for j in blocking["judgments"]
                     if j["event"] in current_reviews or j["event"] == disposition]
        if not judgments:
            return dict(result, category="held", reason="missing_resolution_evidence")
        reason = "dismissed" if judgments[-1]["decision"] == "dismiss" else "verified_fix"
        return dict(result, category="resolved", reason=reason, judgments=judgments)
    if blocking:
        if blocking["status"] == "ambiguous":
            reason = "conflicting_decisions"
        elif any(e["kind"] == "verification" and route.holds(f) for e, f in reports):
            reason = "verification_regression"
        else:
            reason = "unresolved_" + blocking["severity"]
        return dict(result, category="independent_review", reason=reason)

    if last["id"] not in current_reviews:
        return dict(result, category="held", reason="unconfirmed_report")
    if item["scope"] == "out":
        return dict(result, category="follow_up", reason="out_of_scope")
    if item.get("acknowledged") is True:
        return dict(result, category="follow_up", reason="acknowledged_nit")
    return dict(result, category="held", reason="unacknowledged_nit")


def classify(events, inventory, receipts, *, issue, head, eligible=(), humans=(), policy=None):
    """Inspect one authorized export and one pinned case run. Never apply a decision."""
    events, receipts = list(events), list(receipts)
    for source in (events, inventory, receipts, policy):
        state.check_access(source)
    label({"issue": issue}, "issue")
    label({"head": head}, "head")
    history = state.history(events, issue)
    problems = []
    result = dict(issue=issue, head=head, classification="held", problems=problems,
                  findings=None, composition=None, disposition=None)

    # The disposition reader rejects unknown ratings. Hold the entire export
    # before invoking it, without dropping or rewriting a report.
    reports = defaultdict(list)
    for event in history:
        for item in event.get("findings", []):
            key = item["id"]
            if item.get("severity") not in route.SEVERITIES:
                problems.append(f"{key}: unknown_severity")
            if item.get("scope") not in ("in", "out"):
                problems.append(f"{key}: unknown_scope")
            if not isinstance(item.get("claim"), str) or not item["claim"].strip():
                problems.append(f"{key}: missing_claim")
            if not problems and (event["revision"] == head or route.holds(item)):
                reports[key].append((event, item))
    if problems:
        return result

    gate = state.assess(events, issue=issue, head=head, eligible=eligible,
                        route_held=True, humans=humans, policy=policy)
    assessment = gate.pop("assessment")
    result["disposition"] = gate
    comparison = evidence.compare(events, inventory, receipts, issue=issue, head=head)
    result["composition"] = comparison
    if comparison["status"] != "matched":
        problems.append("check_citations_and_receipts")
    reviews = [event for event in history if event["kind"] == "review"]
    if len(reviews) != 5:
        problems.append("expected_five_reviews")
    elif (reviews[-1].get("verdict") != "complete"
          or reviews[-1]["id"] not in assessment["current_reviews"]):
        problems.append("missing_independent_current_fifth_verdict")
    problems.extend(assessment["missing"])
    if any(event.get("authenticated", True) is not True for event in history):
        problems.append("unauthenticated_event")
    if any(event["kind"] in ("verification", "landed") for event in history):
        problems.append("outside_pre_repair_workflow")
    if gate["status"] != "routed" and any(e["kind"] == "adjudication" for e in history):
        problems.append("unaccepted_disposition")

    pending = set(gate["unresolved"])
    findings = result["findings"] = {
        key: classify_finding(rows, assessment["findings"].get(key), key in pending,
                              assessment["current_reviews"], gate.get("disposition"))
        for key, rows in reports.items()
    }
    categories = {row["category"] for row in findings.values()}
    if problems or "held" in categories:
        return result
    if "independent_review" in categories:
        result["classification"] = "independent_review"
    else:
        result["classification"] = "advisory_only" if "follow_up" in categories else "no_open_findings"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("history", type=Path)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("receipts", type=Path, nargs="*")
    parser.add_argument("--issue", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--eligible", action="append", default=[])
    parser.add_argument("--human", action="append", default=[])
    parser.add_argument("--policy", type=Path, action="append")
    args = parser.parse_args()
    if args.policy and len(args.policy) != 1:
        parser.error("supply one policy")
    try:
        with args.history.open(encoding="utf-8") as stream:
            events = [json.loads(line, object_pairs_hook=receipt.unique_object)
                      for line in stream if line.strip()]
        result = classify(events, receipt.read_object(args.inventory),
                          [receipt.read_object(path) for path in args.receipts],
                          issue=args.issue, head=args.head, eligible=args.eligible,
                          humans=args.human,
                          policy=receipt.read_object(args.policy[0]) if args.policy else None)
    except state.AccessDenied:
        print("Access unavailable", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        print("Invalid or unreadable review evidence", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    # Producing an observation is never a workflow decision.
    return 0


if __name__ == "__main__":
    sys.exit(main())
