"""Report who can take one held case, without recording a disposition."""

import argparse
import json
from pathlib import Path
import sys

from metrics.review_yield.report import label, unique_events
from review import route
from review.composition import final_round
from review.disposition_state import state
from review.disposition_state.policy import check_policy
from review.finding_history import export
from review.test_receipts.receipt import read_object, unique_object


def enrich(replay, events, issue, eligible):
    """Restore only the final-round annotations the router projection omits."""
    originals = {e["id"]: e for e in state.history(events, issue)}
    reviewers = set()
    for event in replay:
        if event["kind"] != "review":
            continue
        source = originals[event["id"]]
        # Local exports mask actors. Translate eligibility within this export
        # without putting the actor map or original prose in the report.
        if route.identity(source, "reviewer") in eligible:
            reviewers.add(event["reviewer"])
        if "test_refs" in source:
            event["test_refs"] = source["test_refs"]
        # A negative repeat may have been filtered out by the ledger. Never
        # join by position or restore a fix that the exporter rejected.
        annotations = {row["id"]: row for row in route.entries(source, "findings")}
        for row in event.get("findings", []):
            original = annotations[row["id"]]
            for field in ("acknowledged", "severity_disputed"):
                if field in original:
                    row[field] = original[field]
    return reviewers


def permission(events, final, head, decision_id, candidate, eligible, humans, policy):
    """Check the proposed binding only. Never add it to the event stream."""
    binding = dict(issue=final["issue"], revision=head, id=decision_id, adjudicator=candidate)
    label(binding, "id")
    actor = route.identity(binding, "adjudicator")
    human = actor in {route.identity({"name": name}, "name") for name in humans}
    if any(event["id"] == decision_id for event in events):
        return "decision ID already used", "refused"
    if policy is not None:
        hold = check_policy(policy, events, final, binding, human)
        if hold:
            return hold
    elif not human:
        return "missing human confirmation or scoped policy", "missing"
    if actor not in eligible:
        return "candidate not eligible", "refused"
    if actor not in state.Assessment(events, head, eligible).adjudicators:
        return "candidate involved in the change", "refused"
    return None, "eligible"


def check(events, metadata, inventory, receipts, *, decision_id, candidate,
          eligible=(), humans=(), policy=None):
    events, receipts = list(events), list(receipts)
    if isinstance(eligible, str) or isinstance(humans, str):
        raise ValueError("expected lists of trusted actors")
    # Check even ignored fields, duplicate deliveries and stale receipts before
    # producing any output, including when the export itself has gaps.
    export.boundary(metadata, [events, inventory, receipts, policy])
    events = list(unique_events(events))
    if any(e["kind"] in ("adjudication", "verification", "landed") for e in events):
        raise ValueError("expected a case awaiting its first disposition")
    facts, replay = export.prepare(events, metadata)
    issue, head = facts["issue"], facts["head"]
    known = {row["id"] for row in facts["held"]["unresolved"]}
    result = dict(issue=issue, case=events[0]["id"], head=head, review=facts["final_review"],
                  review_rounds_remaining=facts["review_rounds_remaining"],
                  next_reviewer_class=None, candidate_status="unchecked",
                  outstanding_ids=sorted(known), classification=None,
                  export_problems=facts["missing_or_conflicting"])
    if not replay:
        return result

    # The ledger requires explicit verdicts. The router projection omits
    # nulls and the disposition reader treats omitted verdicts as complete.
    incomplete = [e["id"] + "." + field for e in events if e["kind"] == "review"
                  for field in ("verdict", "findings") if e.get(field) is None]
    if incomplete:
        result["export_problems"] = incomplete
        return result

    router = route.route(replay, held_head=head)["issues"][issue]
    eligible = {route.identity({"name": name}, "name") for name in eligible}
    reviewers = enrich(replay, events, issue, eligible)
    triage = final_round.classify(replay, inventory, receipts, issue=issue,
                                  head=head, eligible=reviewers)
    gate = triage["disposition"]
    known.update(gate["unresolved"])
    known.update(key for key, row in triage["findings"].items()
                 if row["category"] in ("independent_review", "held"))
    result.update(classification=triage["classification"], outstanding_ids=sorted(known),
                  findings=triage["findings"], problems=triage["problems"],
                  evidence=triage["composition"], disposition=gate,
                  router=router["recommendation"], checks=router["checks"])
    if (router["recommendation"] != "adjudicate" or triage["classification"] == "held"
            or gate.get("reason") != "missing held disposition"):
        return result

    final = next(e for e in events if e["id"] == facts["final_review"])
    reason, status = permission(events, final, head, decision_id, candidate,
                                eligible, humans, policy)
    result.update(candidate_status=status, reason=reason, decision_id=decision_id)
    if status == "eligible":
        kind = policy["kind"] if policy is not None else "human"
        result["next_reviewer_class"] = "independent_" + kind
    elif reason == "human required":
        # A class restriction identifies no eligible person.
        result["next_reviewer_class"] = "independent_human"
    return result


def read_history(path):
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line, object_pairs_hook=unique_object)
                for line in stream if line.strip()]


def main(reconcile=None):
    parser = argparse.ArgumentParser(description=reconcile.__doc__ if reconcile else __doc__,
                                     allow_abbrev=False)
    parser.add_argument("history", type=Path)
    parser.add_argument("metadata", type=Path)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("receipts", type=Path, nargs="*")
    parser.add_argument("--candidate", required=True, action="append")
    parser.add_argument("--decision-id", required=True, action="append")
    parser.add_argument("--eligible", action="append", default=[])
    parser.add_argument("--human", action="append", default=[])
    parser.add_argument("--policy", type=Path, action="append")
    if reconcile:
        parser.add_argument("--follow-up", type=Path, action="append")
    args = parser.parse_args()
    if (len(args.candidate) != 1 or len(args.decision_id) != 1
            or (args.policy and len(args.policy) != 1)):
        parser.error("supply one candidate, decision ID and at most one policy")
    try:
        options = dict(candidate=args.candidate[0], decision_id=args.decision_id[0],
                       eligible=args.eligible, humans=args.human,
                       policy=read_object(args.policy[0]) if args.policy else None)
        if reconcile:
            if args.follow_up and len(args.follow_up) != 1:
                parser.error("supply at most one follow-up")
            options["follow_up"] = read_history(args.follow_up[0]) if args.follow_up else []
        result = (reconcile or check)(read_history(args.history), read_object(args.metadata),
                                      read_object(args.inventory),
                                      [read_object(path) for path in args.receipts], **options)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, StopIteration):
        print("Invalid or unavailable case inputs. Keep the hold.", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    if reconcile:
        return 0 if result["status"] == "cleared" else 1
    return 0 if result["candidate_status"] == "eligible" else 1


if __name__ == "__main__":
    sys.exit(main())
