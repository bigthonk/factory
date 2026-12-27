"""Supply the observer's pre-restart bindings to the existing reconciler."""
import argparse
import json
import sys

from dispatcher import plan
from operations.restart_reconciliation.__main__ import read
from operations.restart_reconciliation.reconcile import reconcile
from .roster import check_claim_ids, label, unpack


def recover(snapshot, evidence, now):
    claims, status, last = unpack(snapshot)
    check_claim_ids(claims)
    plan.fields(evidence, "restart evidence", ("generation", "projects"))
    projects = evidence["projects"]
    if not isinstance(projects, dict) or projects.keys() - claims["projects"].keys():
        raise ValueError("invalid projects")
    # Never substitute the last good generation for missing current evidence.
    bindings = last["projects"] if status in ("complete", "confirmed_empty") else {}
    paired = {}
    for repo in claims["projects"]:
        project = projects.get(repo, {})
        plan.fields(project, "restart observations", (), ("shards", "github"))
        for name, shard in project.get("shards", {}).items():
            label(name)
            if shard is not None:
                for row in shard.get("data") or []:
                    label(row["issue"])
                    label(row["attempt_id"])
        paired[repo] = {**project, **bindings.get(repo, {})}
    inputs = dict(previous=claims["heartbeat"], generation=evidence["generation"], projects=paired)
    return status, reconcile(claims, inputs, now)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", help="private observer claims.json")
    parser.add_argument("evidence", help="private new-generation observations")
    parser.add_argument("--minute", type=int, required=True)
    args = parser.parse_args()
    try:
        status, report = recover(read(args.snapshot), read(args.evidence), args.minute)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        parser.error("invalid or unavailable private input")
    print(f"roster_status={status}", file=sys.stderr)
    print(json.dumps(report, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
