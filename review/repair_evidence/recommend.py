"""Derive held-router scope evidence from a local Git comparison and patch review."""

import argparse
import json
from pathlib import Path
import sys

from review import route
from review.repair_scope import verify


def validate(record):
    if isinstance(record, dict):
        if "scope_only" in record or "coverage" in record:
            raise ValueError("scope is derived locally")
        if record.get("authorized", True) is not True or record.get("authenticated", True) is not True:
            raise ValueError("untrusted record")
        for child in record.values():
            validate(child)
    elif isinstance(record, list):
        for child in record:
            validate(child)


def changes(record):
    return {item["id"]: route.paths(item) for item in route.entries(record, "changes")}


def review_binding(review, events, row, plan):
    """Tie the whole-patch reference to the actual repair and its non-author verifier."""
    if review is None:
        return None
    repair, verification = row["repair"], row["verification"]
    pins = dict(issue=repair["issue"], held=repair["base"], repaired=repair["revision"],
                decision=row["disposition"]["id"], repair=repair["id"])
    if not isinstance(review, dict) or review.keys() - pins.keys() - {
            "reviewed", "reviewer", "verification", "changes", "authorized", "authenticated"}:
        raise ValueError("unexpected patch review fields")
    if row["extra_events"]:
        return False
    if verification:
        pins["verification"] = verification["id"]
        if (verification.get("repair") != repair["id"]
                or verification["revision"] != repair["revision"]):
            return False
    if any(review[key] != value for key, value in pins.items() if key in review):
        return False
    if "changes" in review and changes(review) != plan:
        return False
    authors = {route.identity(e, "author") for e in events if e["kind"] in ("started", "revised")}
    reviewer = route.identity(review, "reviewer") if "reviewer" in review else None
    verifier = (route.identity(verification, "verifier")
                if verification and "verifier" in verification else None)
    if reviewer in authors or verifier in authors or (reviewer and verifier and reviewer != verifier):
        return False
    if (not reviewer or not verifier or not review.get("reviewed")
            or pins.keys() - review.keys() or "changes" not in review):
        return None
    return True


def recommend(repo, held, repaired, events, review=None):
    events = list(events)
    validate([events, review])

    # Replay without scope first. Use the router's validated plan and event selection
    # (including its handling of redeliveries), never a separately supplied plan.
    row, = route.route(events, held_head=repaired)["issues"].values()
    repair = row["repair"]
    required = row["required_verification"]["repair"]
    if (not required or not repair or repair.get("base") != held
            or row["disposition"]["revision"] != held or repair["revision"] != repaired
            or repair.get("decision") != row["disposition"]["id"] or row["revision"] != repaired):
        raise ValueError("expected a repair against the pinned disposition")
    plan = {key: item["paths"] for key, item in required.items()}
    binding = review_binding(review, events, row, plan)
    reviewed = review.get("reviewed") if review is not None else None
    if reviewed is not None and not isinstance(reviewed, str):
        raise ValueError("expected a reviewed commit ID")
    diff = verify.inspect(repo, held, repaired, reviewed, plan, changes(repair))
    scope = diff["scope_only"]
    if binding is False:
        scope = False
    elif binding is None and scope is True:
        scope = None

    # Never synthesize a verification, change results, or persist the derived flag.
    replay = [dict(e, scope_only=scope) if e["kind"] == "verification" else e for e in events]
    result = route.route(replay, held_head=repaired)
    final, = result["issues"].values()
    return dict(mode=result["mode"], recommendation=final["recommendation"], reason=final["reason"],
                escalation_owner=final["escalation_owner"],
                review_rounds_remaining=final["review_rounds_remaining"],
                unresolved=[item["id"] for item in final["unresolved"]],
                diff_scope=diff["scope_only"], review_binding=binding, scope_only=scope)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--held", required=True)
    parser.add_argument("--repaired", required=True)
    parser.add_argument("--review", type=Path, help="independent patch review JSON")
    parser.add_argument("history", type=Path)
    args = parser.parse_args()
    try:
        with args.history.open(encoding="utf-8") as stream:
            events = [json.loads(line, object_pairs_hook=verify.unique)
                      for line in stream if line.strip()]
        review = None
        if args.review:
            review = json.loads(args.review.read_text(encoding="utf-8"),
                                object_pairs_hook=verify.unique)
        report = recommend(args.repo, args.held, args.repaired, events, review)
    except (OSError, ValueError, RecursionError):
        print("Invalid or unavailable repair inputs. Keep the hold.", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 1 if report["recommendation"] == "escalate" else 0


if __name__ == "__main__":
    sys.exit(main())
