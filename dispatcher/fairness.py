"""Simulate successive passes over synthetic work. No external actions.

A broad P2 task writes all of service/. Every pass a new P0 fix arrives inside
that directory, and each fix runs for two passes, so one is always active.
"""
import argparse
from plan import PATIENCE, plan

BROAD = {"issue": "restructure", "priority": 2, "requires": [], "reads": [],
         "writes": ["service"], "estimate": 1}


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def simulate(patience=PATIENCE, passes=20):
    """Return one (assigned issues, waited count of the broad task) row per pass."""
    queue, running, completed, rows = {"restructure": dict(BROAD)}, {}, [], []
    for number in range(1, passes + 1):
        completed += sorted(i for i, (_, end) in running.items() if end <= number)
        running = {i: r for i, r in running.items() if r[1] > number}
        fix = f"fix-{number:03}"
        queue[fix] = dict(BROAD, issue=fix, priority=0, writes=[f"service/part-{number:03}"])
        result = plan({
            "capacity": 3, "budget_remaining": None, "patience": patience,
            "completed": completed,
            "claims": [{k: t[k] for k in ("issue", "reads", "writes")} for t, _ in running.values()],
            "tasks": list(queue.values()),
        })
        waited = queue.get("restructure", {}).get("waited", 0)
        for row in result["deferred"]:
            queue[row["issue"]]["waited"] = row["next_waited"]
        assigned = [row["issue"] for row in result["assigned"]]
        for issue in assigned:
            running[issue] = (queue.pop(issue), number + 2)
        rows.append((assigned, waited))
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--patience", type=positive, default=PATIENCE)
    parser.add_argument("--passes", type=positive, default=20)
    args = parser.parse_args()
    for number, (assigned, waited) in enumerate(simulate(args.patience, args.passes), 1):
        print(f"pass {number:2}  restructure waited {waited:2}  assigned {', '.join(assigned) or 'none'}")
