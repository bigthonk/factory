"""Compare cited findings across revisions in one authorized ledger export."""
import argparse
import json
from pathlib import Path

from metrics.review_yield.report import label
from review import route
from review.disposition_state.state import check_access
from review.finding_history.ledger import distinct_fields, validated

SAMPLE = Path(__file__).with_name("fixtures") / "recurrence.jsonl"
CATEGORIES = ("never_resolved", "reopened", "repeated", "resolved", "single", "uncertain")


def check_attribution(value):
    if isinstance(value, dict):
        if value.get("authenticated", True) is not True:
            raise ValueError("untrusted history")
        for child in value.values():
            check_attribution(child)
    elif isinstance(value, list):
        for child in value:
            check_attribution(child)


def references(events):
    """Index original citations, including attempts filtered out by the ledger."""
    items = {}
    for event in events:
        for field in ("findings", "fixed", "decisions"):
            for item in route.entries(event, field):
                requirement = (label(item, "requirement")
                               if item.get("requirement") is not None else None)
                items[event["id"], item["id"]] = requirement, bool(route.proof(item))
    return items


def trace(history, items):
    for record in history:
        if record["kind"] == "claimed":
            continue
        requirement, evidence = items[record["event"], record["reported_as"]]
        # Only ledger audit fields and opaque references, never the source text.
        ref = dict(record, requirement=requirement, evidence=evidence)
        # Router state belongs to the ID alone and may span different citations.
        if "status" in ref:
            ref["ledger_status"] = ref.pop("status")
        if "reopened" in ref:
            ref["ledger_reopened"] = ref.pop("reopened")
        if record["kind"] == "retest":
            ref["ledger_closed"] = ref.pop("closed")
        yield ref


def classify(refs, positions, claims):
    """Count a cited identity once, retaining each verified reopening."""
    confirmed = set()
    reports = 0
    closure = None
    last_decision = -1
    transitions = []
    gaps = []
    for ref in refs:
        kind = ref["kind"]
        event = ref["event"]
        revision = ref["revision"]
        position = positions[revision]
        if kind == "retest":
            if ref["ledger_closed"]:
                closure = ref
            elif not (ref["passed"] is False and ref["independent"] and ref["linked"]):
                gaps.append(event)
                continue
            last_decision = max(last_decision, position)
            continue
        if kind in ("dismiss", "uphold"):
            if not (ref["applied"] and ref["evidence"]):
                gaps.append(event)
                if ref.get("ledger_reopened"):
                    closure = None
                continue
            last_decision = position
            if kind == "dismiss":
                closure = ref
                continue
        else:
            if ref["reproducible"] is False:
                continue
            reports += 1
            if not (ref["independent"] and ref["reproducible"]):
                if ref["ledger_reopened"]:
                    gaps.append(event)
                    closure = None
                continue
            confirmed.add(revision)

        # A reproduction can be a nit or out of scope. Only the ledger can
        # establish that the corresponding disposition actually changed.
        if closure and ref["ledger_reopened"]:
            if position > positions[closure["revision"]]:
                transitions.append(dict(closure=closure["event"], recurrence=event))
            else:
                gaps.append(event)
            closure = None

    # A repair claim needs a disposition on that revision or a later one.
    gaps.extend(c["event"] for c in claims if positions[c["revision"]] > last_decision)
    if transitions:
        category = "reopened"
    elif gaps or not reports:
        category = "uncertain"
    elif closure:
        category = "resolved"
    elif len(confirmed) > 1:
        category = "never_resolved"
    else:
        category = "repeated" if reports > 1 else "single"
    return dict(category=category, reopenings=transitions, uncertain_events=gaps)


def analyze_issue(state, items):
    positions = {rev: index for index, rev in enumerate(state.change.revisions)}
    counts = dict.fromkeys(CATEGORIES, 0)
    findings = []
    unlinked = []
    for key, history in state.history.items():
        refs = list(trace(history, items))
        claims = [r for r in history if r["kind"] == "claimed"]
        requirements = {r["requirement"] for r in refs if r["kind"] == "report"}
        # A ledger disposition binds one canonical ID. A missing or conflicting
        # citation makes that disposition unsafe to project onto any one pair.
        ambiguous = len(requirements) != 1 or any(
            r["requirement"] is None or r["requirement"] not in requirements for r in refs)
        for ref in refs:
            if ref["requirement"] is None or ref["requirement"] not in requirements:
                unlinked.append(dict(id=key, **ref))
        for requirement in sorted(requirements - {None}):
            if ambiguous:
                result = dict(category="uncertain", reopenings=[],
                              uncertain_events=[r["event"] for r in refs])
            else:
                result = classify(refs, positions, claims)
            counts[result["category"]] += 1
            findings.append(dict(id=key, requirement=requirement, **result, claims=claims,
                                 history=[r for r in refs if r["requirement"] == requirement]))

    incomplete = [r["event"] for r in state.rounds if not r["complete"]]
    observed = any(r["findings"] is not None for r in state.rounds)
    complete = state.summary(True)["last_review_complete"]
    missing = bool(incomplete or not complete or unlinked or counts["uncertain"]
                   or any(f["uncertain_events"] for f in findings))
    return dict(head=state.change.head, incomplete_reviews=incomplete,
                head_review_complete=complete, missing_data=missing,
                counts=counts if observed and (findings or not unlinked) else None,
                findings=findings, unlinked=unlinked)


def analyze(events):
    events = list(events)
    check_access(events)
    check_attribution(events)
    issues = {event["issue"]: state for state, event in validated(events)}
    items = references(events)
    return {"issues": {issue: analyze_issue(state, items) for issue, state in issues.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", nargs="?", default=SAMPLE)
    args = parser.parse_args()
    try:
        with Path(args.history).open(encoding="utf-8") as stream:
            result = analyze(json.loads(line, object_pairs_hook=distinct_fields)
                             for line in stream if line.strip())
    except (OSError, ValueError, RecursionError):
        parser.error("cannot read or trust history, or invalid ledger input")
    print(json.dumps(result, indent=2))
