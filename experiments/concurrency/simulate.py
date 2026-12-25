"""Predict how worker capacity affects review queues. Synthetic, offline, no external actions."""
import argparse
import copy
import hashlib
import heapq
import json
import statistics
import sys
from collections import Counter, deque
from pathlib import Path

HERE = Path(__file__).parent
SAMPLE = HERE / "sample-result.json"
CHECKSUM = HERE / "sample-result.json.sha256"

# Every value is invented. None was fitted to a real installation.
ASSUMPTIONS = {
    "horizon_minutes": 2400,
    "tasks": 600,
    "reviewers": 2,
    "conflict_prone_percent": 40,
    "areas": 12,
    "check_failure_percent": 20,
    "consecutive_check_failure_limit": 3,
    "changes_requested_percent": 35,
    "review_limit": 5,
    # Inclusive ranges, drawn uniformly in whole minutes.
    "minutes": {
        "first": [30, 90],
        "retry": [10, 50],
        "revision": [10, 50],
        "rebase": [5, 25],
        "review": [10, 30],
    },
    # Invented units per busy minute, not a currency.
    "cost_units_per_worker_minute": 1,
    "cost_units_per_review_minute": 3,
}
REWORK = ("retry", "revision", "rebase")


def draw(seed, task, purpose, occurrence, size):
    """Return an integer below size that depends only on its key, never on worker count."""
    key = f"{seed}/{task}/{purpose}/{occurrence}".encode()
    return int.from_bytes(hashlib.sha256(key).digest()[:8], "big") % size


def make_workload(seed, assumptions):
    """Assign each task a shared area, or None when it is independent of every other task."""
    return [
        draw(seed, task, "area", 0, assumptions["areas"])
        if draw(seed, task, "conflict-prone", 0, 100) < assumptions["conflict_prone_percent"]
        else None
        for task in range(assumptions["tasks"])
    ]


def percentile(values, percent):
    """Nearest rank, or None without observations."""
    ordered = sorted(values)
    return ordered[max(0, -(-len(ordered) * percent // 100) - 1)] if ordered else None


def simulate(workers, seed, assumptions=ASSUMPTIONS):
    """Run one worker count against one seeded workload and return its metrics."""
    reviewers, horizon = assumptions["reviewers"], assumptions["horizon_minutes"]
    if min(workers, reviewers, horizon) < 1:
        raise ValueError("workers, reviewers and horizon must be positive")
    areas = make_workload(seed, assumptions)
    landings = Counter()  # area -> changes landed there
    base = {}  # task -> landings its current attempt was built on
    counts = Counter()  # (task, kind) -> occurrences started
    failures = Counter()  # task -> consecutive failed checks
    busy = Counter()  # kind -> minutes spent before the horizon
    outcomes = Counter()
    review_queue, rework_queue = deque(), deque()
    queued_at, waits, running = {}, [], []
    free_workers, free_reviewers = workers, reviewers
    minute = peak = next_task = wasted_reviews = 0

    def start(task, *kinds):
        """Run the kinds back to back. The last one decides what happens at the end."""
        end = minute
        for kind in kinds:
            begin, (low, high) = end, assumptions["minutes"][kind]
            end += low + draw(seed, task, kind, counts[task, kind], high - low + 1)
            busy[kind] += min(end, horizon) - min(begin, horizon)
            counts[task, kind] += 1
        heapq.heappush(running, (end, task, kinds[-1]))

    def stale(task):
        return areas[task] is not None and landings[areas[task]] != base[task]

    def chance(task, purpose, occurrence, percent):
        return draw(seed, task, purpose, occurrence, 100) < percent

    while True:
        while free_reviewers and review_queue:
            task = review_queue.popleft()
            waits.append(minute - queued_at.pop(task))
            if stale(task):
                rework_queue.append((task, "rebase"))
                continue
            free_reviewers -= 1
            start(task, "review")
        while free_workers and (rework_queue or next_task < len(areas)):
            if rework_queue:
                task, kind = rework_queue.popleft()
            else:
                task, kind = next_task, "first"
                next_task += 1
            # A retry or revision of a stale change pays for its rebase first.
            rebase_first = kind in ("retry", "revision") and stale(task)
            base[task] = landings[areas[task]]
            free_workers -= 1
            start(task, *(["rebase"] if rebase_first else []), kind)
        peak = max(peak, len(review_queue))
        if not running or running[0][0] > horizon:
            break
        minute = running[0][0]
        while running and running[0][0] == minute:
            _, task, kind = heapq.heappop(running)
            occurrence = counts[task, kind] - 1
            if kind == "review":
                free_reviewers += 1
                rejected = chance(task, "changes", occurrence, assumptions["changes_requested_percent"])
                if not rejected and not stale(task):
                    outcomes["accepted"] += 1
                    landings[areas[task]] += 1
                    continue
                wasted_reviews += not rejected
                if counts[task, "review"] >= assumptions["review_limit"]:
                    outcomes["awaiting_adjudication"] += 1
                else:
                    rework_queue.append((task, "revision" if rejected else "rebase"))
                continue
            free_workers += 1
            if chance(task, kind + "-check", occurrence, assumptions["check_failure_percent"]):
                failures[task] += 1
                if failures[task] >= assumptions["consecutive_check_failure_limit"]:
                    outcomes["abandoned"] += 1
                else:
                    rework_queue.append((task, "retry"))
            else:
                failures[task] = 0
                queued_at[task] = minute
                review_queue.append(task)
        if minute == horizon:
            peak = max(peak, len(review_queue))
            break

    # A change still waiting at the horizon counts at its age so far, a lower bound.
    waits += [horizon - since for since in queued_at.values()]
    worker_minutes = sum(busy.values()) - busy["review"]
    cost = (
        worker_minutes * assumptions["cost_units_per_worker_minute"]
        + busy["review"] * assumptions["cost_units_per_review_minute"]
    )
    accepted = outcomes["accepted"]
    return {
        "accepted_issues": accepted,
        "awaiting_adjudication": outcomes["awaiting_adjudication"],
        "abandoned": outcomes["abandoned"],
        "unfinished": len(running) + len(review_queue) + len(rework_queue),
        "not_started": len(areas) - next_task,
        "queue_wait_p50_minutes": percentile(waits, 50),
        "queue_wait_p90_minutes": percentile(waits, 90),
        "queue_wait_p95_minutes": percentile(waits, 95),
        "review_backlog_mean": sum(waits) / horizon,
        "review_backlog_peak": peak,
        "review_backlog_end": len(review_queue),
        "worker_utilization_percent": 100 * worker_minutes / (workers * horizon),
        "reviewer_utilization_percent": 100 * busy["review"] / (reviewers * horizon),
        "rework_percent_of_worker_minutes": 100 * sum(busy[kind] for kind in REWORK) / worker_minutes
        if worker_minutes else None,
        "retry_minutes": busy["retry"],
        "revision_minutes": busy["revision"],
        "rebase_minutes": busy["rebase"],
        "approved_reviews_lost_to_conflicts": wasted_reviews,
        "cost_units": cost,
        "cost_units_per_accepted_issue": cost / accepted if accepted else None,
    }


def spread(values):
    """Summarize one metric across seeds. Seeds without a value stay visible in the count."""
    known = [value for value in values if value is not None]
    return {
        "seeds": len(known),
        "mean": round(statistics.mean(known), 2) if known else None,
        "sd": round(statistics.stdev(known), 2) if len(known) > 1 else None,
        "min": round(min(known), 2) if known else None,
        "max": round(max(known), 2) if known else None,
    }


def experiment(worker_counts=(4, 8, 16), seeds=range(1, 21), assumptions=ASSUMPTIONS):
    """Compare worker counts on the same seeds and pair the differences by seed."""
    worker_counts, seeds = sorted(set(worker_counts)), list(seeds)
    if not worker_counts or not seeds:
        raise ValueError("expected at least one worker count and one seed")
    runs = {count: [simulate(count, seed, assumptions) for seed in seeds] for count in worker_counts}
    steps = []
    for fewer, more in zip(worker_counts, worker_counts[1:]):
        gains = [b["accepted_issues"] - a["accepted_issues"] for a, b in zip(runs[fewer], runs[more])]
        steps.append({
            "from_workers": fewer,
            "to_workers": more,
            "accepted_issue_gain": spread(gains),
            "mean_gain_per_added_worker": round(statistics.mean(gains) / (more - fewer), 2),
            "seeds_improved": sum(gain > 0 for gain in gains),
            "seeds_worse": sum(gain < 0 for gain in gains),
        })
    return {
        "result_type": "simulated prediction",
        "observed_performance": None,
        "assumptions": copy.deepcopy(assumptions),
        "seeds": seeds,
        "by_workers": {
            str(count): {name: spread([row[name] for row in rows]) for name in rows[0]}
            for count, rows in runs.items()
        },
        "steps": steps,
        "accepted_issues_by_seed": {
            str(count): [row["accepted_issues"] for row in rows] for count, rows in runs.items()
        },
    }


def encode(result):
    return (json.dumps(result, indent=2) + "\n").encode()


def table(result):
    """Render Markdown: mean ± standard deviation across seeds."""
    def cell(value):
        if value["mean"] is None:
            return "unknown"
        text = f"{value['mean']:.1f}" + ("" if value["sd"] is None else f" ± {value['sd']:.1f}")
        missing = len(result["seeds"]) - value["seeds"]
        return text + (f" (unknown for {missing} seeds)" if missing else "")

    columns = result["by_workers"]
    lines = [
        "| Simulated metric | " + " | ".join(f"{count} workers" for count in columns) + " |",
        "| --- |" + " ---: |" * len(columns),
    ]
    for name in next(iter(columns.values())):
        label = name.replace("_", " ").capitalize()
        lines.append(f"| {label} | " + " | ".join(cell(row[name]) for row in columns.values()) + " |")
    lines += ["", "| Step | Paired gain in accepted issues | Gain per added worker | Seeds better / worse |",
              "| --- | ---: | ---: | ---: |"]
    for step in result["steps"]:
        lines.append(
            f"| {step['from_workers']} to {step['to_workers']} workers | {cell(step['accepted_issue_gain'])} "
            f"| {step['mean_gain_per_added_worker']:.2f} | {step['seeds_improved']} / {step['seeds_worse']} |"
        )
    return "\n".join(lines)


def check(result):
    """Return problems found comparing a fresh result with the committed sample and checksum."""
    sample = SAMPLE.read_bytes()
    problems = []
    if CHECKSUM.read_text(encoding="utf-8").split() != [hashlib.sha256(sample).hexdigest(), SAMPLE.name]:
        problems.append("sample does not match its checksum")
    if encode(result) != sample:
        problems.append("this run does not reproduce the sample")
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, nargs="+", default=[4, 8, 16])
    parser.add_argument("--reviewers", type=int, default=ASSUMPTIONS["reviewers"])
    parser.add_argument("--seeds", type=int, default=20, help="number of seeds, counted from 1")
    # Exclusive, so a check can never overwrite the files it is checking.
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--output", type=Path, help="write the full JSON result here")
    action.add_argument("--check", action="store_true", help="compare with the checksummed sample")
    args = parser.parse_args(argv)
    if min(args.workers + [args.reviewers, args.seeds]) < 1:
        parser.error("workers, reviewers and seeds must be positive")
    result = experiment(args.workers, range(1, args.seeds + 1), dict(ASSUMPTIONS, reviewers=args.reviewers))
    print("SIMULATED PREDICTION from invented assumptions. Not observed performance.\n")
    print(table(result))
    if args.output:
        args.output.write_bytes(encode(result))
    if args.check:
        problems = check(result)
        print("\n" + ("; ".join(problems) or "Reproduced the sample. Its checksum matches."))
        return 1 if problems else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
