"""Preview held reviewer slots from an authorized review and test snapshot."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

from metrics.review_yield.report import label, unique_events
from providers.contract import is_count, strict_json
from review.composition import evidence
from review.disposition_state import state
from review.test_receipts.receipt import identifier

from . import held
from .explain import explain_batch
from .snapshot import fields, rows


ROLES = {"started": "author", "revised": "author", "review": "reviewer",
         "verification": "verifier", "adjudication": "adjudicator"}


def _cases(data):
    """Reject divergent deliveries before filtering anything out of the queue."""
    seen, issues, runs = {}, {}, {}
    for item in rows(data["cases"]):
        fields(item, "snapshot case issue revision human_only eligible excluded resolvers "
                     "events inventory receipts")
        if item["snapshot"] != data["snapshot"]:
            raise ValueError("case snapshot mismatch")
        case = label(item, "case")
        repo, key = item["issue"].split("#")
        identifier(repo)
        label({"issue": key}, "issue")
        issue = item["issue"].casefold()
        if issues.setdefault(issue, case) != case:
            raise ValueError("multiple cases for one issue")
        # Python equality alone would conflate true with 1.
        encoded = json.dumps(item, sort_keys=True, allow_nan=False)
        if case in seen:
            if seen[case] != encoded:
                raise ValueError("conflicting case")
            continue
        seen[case] = encoded
        if item["inventory"] is not None:
            run = evidence.run_key(item["inventory"])
            if runs.setdefault(run, case) != case:
                raise ValueError("run belongs to multiple cases")
        yield item


def _project(item, observed, humans):
    issue = item["issue"].split("#")[1]
    head = label(item, "revision")
    policy = item["human_only"]
    if policy is not None and type(policy) is not bool:
        raise ValueError("invalid human restriction")
    for key in ("eligible", "excluded", "resolvers"):
        if item[key] is not None:
            for actor in rows(item[key]):
                identifier(actor)

    events = list(unique_events(rows(item["events"])))
    if events and events[0]["id"] != item["case"]:
        raise ValueError("wrong case history")
    roles = defaultdict(set)
    for actor in item["excluded"] or []:
        roles[actor.casefold()].add("excluded")
    for event in events:
        if event["issue"] != issue or (is_count(observed) and event["minute"] > observed):
            raise ValueError("history outside snapshot")
        role = ROLES.get(event["kind"])
        if role:
            identifier(event[role])
            roles[event[role].casefold()].add(role)

    # The held handoff retains all pending IDs on a refused disposition,
    # even when its nested assessment would accept an ordinary decision.
    result = state.assess(events, issue=issue, head=head, route_held=True,
                          eligible=item["resolvers"] or [], humans=humans)
    record = dict(case=item["case"], issue=item["issue"], revision=head,
                  unresolved=result["unresolved"])
    assessment = result["assessment"]
    if result["status"] == "routed":
        return dict(record, reason=result["recommendation"],
                    closed=assessment["requires_adjudication"] is False), None
    if not events:
        record["unresolved"] = None
    reviews = [e for e in events if e["kind"] == "review"]
    if (result["status"] != "missing" or assessment["missing"] or len(reviews) != 5
            or reviews[-1]["id"] not in assessment["current_reviews"]
            or reviews[-1].get("verdict") != "complete"
            or any(e["kind"] == "adjudication" for e in events)):
        return dict(record, reason=result["reason"]), None
    if not result["unresolved"]:
        return dict(record, reason="no_open_findings"), None
    if item["inventory"] is None:
        return dict(record, reason="missing_inventory"), None
    comparison = evidence.compare(events, item["inventory"], rows(item["receipts"]),
                                  issue=issue, head=head)
    if comparison["status"] != "matched":
        return dict(record, reason="test_evidence", evidence=comparison), None
    check = next((e["kind"] for e in reversed(events)
                  if e["kind"] in ("passed", "failed") and e["revision"] == head), None)
    if check == "failed":
        return dict(record, reason="failed_checks"), None

    hold = dict(issue=item["issue"], revision=head, ready=reviews[-1]["minute"],
                owners=None if item["excluded"] is None else sorted(roles),
                human_only=policy, eligible=item["eligible"], verified=True)
    record["roles"] = roles
    return record, hold


def preview(data, *, explain=False):
    """Run one planner batch. Never dispatch, modify inputs or execute evidence."""
    state.check_access(data)
    fields(data, "snapshot minute observed limit windows review_reserve roster cases")
    snapshot = label(data, "snapshot")
    fields(data["roster"], "snapshot reviewers")
    if data["roster"]["snapshot"] != snapshot:
        raise ValueError("roster snapshot mismatch")
    roster = data["roster"]["reviewers"]
    reviewers = held._roster(roster)
    for actor in roster or {}:
        identifier(actor)
    humans = [actor for actor, entry in reviewers.items() if entry["provider"] == "human"]

    holds = None if data["cases"] is None else []
    deferred, closed, selected = [], [], {}
    if holds is not None:
        for item in _cases(data):
            record, hold = _project(item, data["observed"], humans)
            if hold is not None:
                holds.append(hold)
                selected[hold["issue"].casefold()] = record
            elif record.get("closed"):
                closed.append(record)
            else:
                deferred.append(record)

    batch = dict(minute=data["minute"], observed=data["observed"], limit=data["limit"],
                 windows=data["windows"], review_reserve=data["review_reserve"],
                 roster=reviewers, holds=holds)
    plan = held.select(batch)
    if explain:
        plan["capacity"] = explain_batch(batch, plan, selected)
    if plan["cases"] is None:
        return dict(plan, snapshot=snapshot, deferred=None, closed=None)
    for row in plan["cases"]:
        source = selected[row["issue"]]
        row.update(case=source["case"], unresolved=source["unresolved"])
    return dict(plan, snapshot=snapshot, deferred=deferred, closed=closed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--explain", action="store_true",
                        help="explain waits and replay single capacity changes")
    args = parser.parse_args()
    try:
        report = preview(strict_json(args.snapshot.read_text(encoding="utf-8")),
                         explain=args.explain)
    except state.AccessDenied:
        parser.error("access unavailable")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        parser.error("invalid or unreadable snapshot")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
