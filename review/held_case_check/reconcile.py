"""Trace a held referral to its recorded disposition without changing the case."""

import sys

from metrics.review_yield.report import canonical, label, unique_events
from review import route
from review.disposition_state import state
from review.finding_history import export
from review.held_case_check.check import check, main


def referral_gap(case, events):
    """Check prerequisites in workflow order, before looking for a decision."""
    problems = case["export_problems"]
    if problems:
        return ("stale" if "(conflict)" in problems[0] else "missing", problems[0])
    final = next((event for event in events if event["id"] == case["review"]), None)
    if not final:
        raise ValueError("inconsistent final review pointer")
    if final["revision"] != case["head"]:
        return "stale", "fifth review on another revision"
    evidence = case["evidence"]
    if evidence["status"] != "matched":
        if evidence["problems"]:
            reason = evidence["problems"][0]
            # Indexed receipt and citation diagnostics have a prefix. A suite
            # name containing "missing" or "stale" is not a problem code.
            code = reason.partition(": ")[2] or reason
            if code in ("stale_inventory", "stale_verdict", "stale_receipt", "stale_reference"):
                return "stale", reason
            if code in ("missing_verdict", "missing_references", "missing_current_receipt"):
                return "missing", reason
            return "refused", reason
        row = next((row for row in evidence["cases"] if row["problems"]), None)
        if not row:
            raise ValueError("inconsistent receipt comparison")
        if "failed" in row["observed"]:
            detail = "uncited, failed" if not row["cited"] else "failed"
            return "refused", f'{row["suite"]}/{row["case"]}: {detail}'
        status = "missing" if not row["cited"] or row["observed"] in ([], ["absent"]) else "refused"
        problem = "absent" if row["observed"] == ["absent"] else row["problems"][0]
        return status, f'{row["suite"]}/{row["case"]}: {problem}'
    if case["problems"]:
        return "missing", case["problems"][0]
    for key, row in case["findings"].items():
        # Only an open blocker or should-fix can receive a held decision.
        disputed = (row["reason"] == "disputed_rating"
                    and key not in case["disposition"]["unresolved"])
        if row["category"] == "held" or disputed:
            return "missing", f'{key}: {row["reason"]}'
    if case["candidate_status"] == "unchecked":
        return "refused", case["disposition"].get("reason") or "invalid referral"
    if case["candidate_status"] != "eligible":
        return case["candidate_status"], case["reason"]
    return None


def validate_tail(events, follow_up):
    """Validate deliveries independently of the referral's completeness."""
    originals = {event["id"]: event for event in events}
    aliases = {}
    for event in events:
        canonical(event, aliases)
    tail = []
    for event in unique_events(follow_up):
        if event["id"] in originals:
            # Use the exporter's exact redelivery rule across the file boundary.
            list(unique_events([originals[event["id"]], event]))
            continue
        label(event, "issue")
        kind = route.text(event, "kind")
        if kind not in ("adjudication", "landed") or event.get("revision") is not None:
            label(event, "revision")
        if kind == "adjudication" and event.get("decisions") is not None:
            for item in route.entries(canonical(event, aliases), "decisions"):
                if item.get("reason") is not None:
                    route.text(item, "reason")
                proof = item.get("evidence")
                if proof is not None:
                    if not isinstance(proof, dict):
                        raise ValueError("expected evidence object")
                    for field in ("command", "observed"):
                        if proof.get(field) is not None:
                            route.text(proof, field)
        tail.append(event)
    return tail


def match_items(decision, findings):
    """Locate individual source rows. A partial match has no clearing effect."""
    items = route.entries(decision, "decisions")
    if any(item["id"] not in findings for item in items):
        return "refused", "unexpected finding"
    by_id = {item["id"]: item for item in items}
    gaps = []
    for key, row in findings.items():
        item = by_id.get(key)
        if item is None or item.get("decision") is None:
            row["missing"] = "decision"
        elif item["decision"] not in ("dismiss", "fixed", "uphold"):
            return "refused", "unknown decision"
        elif item.get("reason") is None:
            row["missing"] = "reason"
        elif item.get("evidence") is None:
            row["missing"] = "evidence"
        elif item["evidence"].get("command") is None:
            row["missing"] = "evidence.command"
        elif item["evidence"].get("observed") is None:
            row["missing"] = "evidence.observed"
        elif item["decision"] == "fixed" and item.get("retest_of") is None:
            row["missing"] = "retest_of"
        elif item["decision"] == "fixed" and item.get("passed") is None:
            row["missing"] = "passed"
        else:
            row["source"] = dict(event=decision["id"], reported_as=item["reported_as"],
                                 decision=item["decision"])
        if "missing" in row:
            gaps.append(f'{key}.{row["missing"]}')
    if gaps:
        return "partial", gaps[0]
    return None


def reconcile(events, metadata, inventory, receipts, *, follow_up=(), candidate,
              decision_id, eligible=(), humans=(), policy=None):
    """Match one five-round referral to a subsequent held disposition."""
    events, follow_up, receipts = list(events), list(follow_up), list(receipts)
    export.boundary(metadata, [events, follow_up, inventory, receipts, policy])
    if isinstance(eligible, str) or isinstance(humans, str):
        raise ValueError("expected trusted actor lists")
    eligible, humans = list(eligible), list(humans)
    events = list(unique_events(events))
    tail = validate_tail(events, follow_up)
    case = check(events, metadata, inventory, receipts, candidate=candidate,
                 decision_id=decision_id, eligible=eligible, humans=humans, policy=policy)
    findings = {key: dict(status="pending", reports=[]) for key in case["outstanding_ids"]}
    for event in state.history(events, case["issue"]):
        for item in event.get("findings", []):
            if item["id"] in findings:
                findings[item["id"]]["reports"].append(
                    dict(event=event["id"], reported_as=item["reported_as"]))
    result = dict(issue=case["issue"], case=case["case"], head=case["head"], review=case["review"],
                  candidate_status=case["candidate_status"], disposition=None, findings=findings,
                  outstanding_ids=case["outstanding_ids"])

    def stop(status, reason):
        return dict(result, status=status, reason=reason)

    gap = referral_gap(case, events)
    if gap:
        return stop(*gap)

    # A changed head or an extra round invalidates even an earlier clearance.
    # Identical redeliveries do not create another adjudication.
    if any(e["issue"] != case["issue"] or e.get("case", case["case"]) != case["case"]
           for e in tail):
        return stop("refused", "different issue or case")
    if any(e["minute"] < events[-1]["minute"] for e in tail):
        return stop("stale", "follow-up predates referral")
    combined = events + tail
    if any(e["kind"] in ("revised", "review") for e in tail):
        return stop("stale", "revision or review changed after referral")
    if any(e["kind"] not in ("adjudication", "passed", "failed") for e in tail):
        return stop("refused", "outside held disposition workflow")
    decisions = [e for e in tail if e["kind"] == "adjudication"]
    if not decisions:
        return stop("missing", "adjudication")
    if len(decisions) != 1:
        return stop("refused", "multiple dispositions")
    decision, = decisions
    if decision["id"] != decision_id:
        return stop("refused", "different disposition ID")
    for field, expected in (("revision", case["head"]), ("review", case["review"])):
        if decision.get(field) is None:
            return stop("missing", "adjudication." + field)
        if decision[field] != expected:
            return stop("stale", "adjudication." + field)
    if decision.get("adjudicator") is None:
        return stop("missing", "adjudication.adjudicator")
    if route.identity(decision, "adjudicator") != route.identity({"name": candidate}, "name"):
        return stop("refused", "different adjudicator")
    outcome = decision.get("disposition")
    if outcome is None:
        return stop("missing", "adjudication.disposition")
    if outcome not in ("clear", "repair", "reject"):
        return stop("refused", "unknown disposition")
    if decision.get("decisions") is None:
        return stop("missing", "adjudication.decisions")

    by_id = {e["id"]: e for e in state.history(combined, case["issue"])}
    gap = match_items(by_id[decision_id], findings)
    if gap:
        return stop(*gap)

    # Use the ledger's retest filtering and the existing all-or-nothing held
    # handoff. Restore original role labels only in memory for policy checks
    # because the local projection masks actors, including the adjudicator.
    facts, replay = export.prepare(combined, metadata)
    if not replay:
        return stop("refused", facts["missing_or_conflicting"][0])
    roles = {"started": "author", "revised": "author", "review": "reviewer",
             "adjudication": "adjudicator"}
    originals = {e["id"]: e for e in combined}
    for projected in replay:
        role = roles.get(projected["kind"])
        if role:
            projected[role] = originals[projected["id"]][role]
    gate = state.assess(replay, issue=case["issue"], head=case["head"], route_held=True,
                        eligible=eligible, humans=humans, policy=policy)
    if gate["status"] != "routed":
        return stop(gate["status"], gate["reason"])

    result["disposition"] = decision_id
    result["outstanding_ids"] = gate["unresolved"]
    for row in findings.values():
        row["status"] = row["source"]["decision"]
    if outcome == "reject":
        return stop("rejected", "independent disposition rejects the change")
    if outcome == "repair":
        return stop("repair", "upheld findings require repair")
    return dict(result, status="cleared", reason=None)


if __name__ == "__main__":
    sys.exit(main(reconcile))
