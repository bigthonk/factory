"""Pass a single verified disposition to the existing five-round router."""
from review import route
from review.disposition_state.policy import check_policy


def handoff(events, issue, assessment, humans, policy=None):
    """Use the exact canonical events already examined by the disposition report."""
    summary = assessment.summary()
    findings = summary["findings"]
    reviews = {event["id"] for event in assessment.reviews}
    # The router would otherwise apply raw fixes, including superseded or
    # unsupported retests. A single review can contain both good and bad fixes.
    fixes = {(judgment["event"], key)
             for key, row in findings.items() if row["status"] == "cleared"
             for judgment in row["judgments"] if judgment["event"] in reviews}
    pending = set(findings) - {key for _, key in fixes}
    result = dict(issue=issue, head=assessment.head, assessment=summary,
                  recommendation=None, unresolved=sorted(pending))

    def stop(reason, status="refused"):
        # No part of a refused disposition gets to remove a pending finding.
        return dict(result, status=status, reason=reason)

    if not events:
        return stop("missing case", "missing")
    if assessment.latest != assessment.head:
        return stop("stale head")
    if any(row["status"] == "ambiguous" for row in findings.values()):
        return stop("conflicting findings or decisions")
    if assessment.landed or any(e["kind"] == "verification" for e in events):
        return stop("expected a held change before repair or landing")
    if any(e.get("authenticated", True) is not True for e in events):
        return stop("unauthenticated event")
    if len(reviews) < 5 or assessment.gaps:
        return stop("incomplete history", "missing")
    if len(reviews) > 5:
        return stop("extra review")
    final = assessment.reviews[-1]
    if final.get("verdict") != "complete":
        return stop("missing complete fifth verdict", "missing")
    if final["id"] not in assessment.current_reviews:
        return stop("fifth review must be independent and on the pinned head")

    decisions = [e for e in events if e["kind"] == "adjudication"]
    if not decisions:
        return stop("missing held disposition", "missing")
    if len(decisions) != 1:
        return stop("multiple dispositions")
    decision, = decisions
    if decision["id"] not in assessment.adjudications:
        return stop("ineligible or stale disposition")
    if "disposition" not in decision:
        return stop("missing held disposition", "missing")
    human = route.identity(decision, "adjudicator") in {
        route.identity({"name": name}, "name") for name in humans}
    if policy is None:
        if not human:
            return stop("missing human confirmation or scoped policy", "missing")
    else:
        hold = check_policy(policy, events, final, decision, human)
        if hold:
            return stop(*hold)
        result["policy"] = {key: policy[key] for key in ("id", "decision_class", "human_only", "kind")}

    items = decision["decisions"]
    if {item["id"] for item in items} != pending:
        return stop("disposition must cover exactly the open findings")
    upheld = {item["id"] for item in items if item["decision"] == "uphold"}
    outcome = decision["disposition"]
    if (outcome == "clear" and upheld) or (outcome == "repair" and not upheld):
        return stop("disposition contradicts its decisions")

    replay = []
    for event in events:
        if event["kind"] == "review":
            event = dict(event,
                         findings=[f for f in event["findings"] if route.holds(f)],
                         fixed=[f for f in event.get("fixed", [])
                                if (event["id"], f["id"]) in fixes])
        elif event["kind"] in ("passed", "failed") and event["revision"] != assessment.head:
            continue
        replay.append(event)

    row = route.route(replay, held_head=assessment.head)["issues"][issue]
    unresolved = sorted(item["id"] for item in row["unresolved"])
    if row["rejected"] or not row["adjudications"] or set(unresolved) != upheld:
        return stop("router could not apply the verified disposition")
    # The raw router result includes actors, claims, paths and commands.
    return dict(result, status="routed", disposition=decision["id"], review=final["id"],
                recommendation=row["recommendation"], checks=row["checks"],
                escalation_owner=row["escalation_owner"], unresolved=unresolved,
                review_rounds_remaining=row["review_rounds_remaining"])
