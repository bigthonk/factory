"""Replay superseded main work against frozen runner occupancy, offline."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime
from graphlib import TopologicalSorter
from heapq import heappop, heappush
from pathlib import Path
from typing import NamedTuple, Optional

from metrics.check_pressure.pressure import head_report, mapping, mark_duplicates, read_jobs
from metrics.ci_usage.ci_usage import ExportError, label, number, timestamp


class Attempt(NamedTuple):
    requested: datetime
    event: Optional[str]
    ref: Optional[str]
    conclusion: Optional[str]
    cancellable: Optional[bool]


def evidence(data):
    """Read local annotations after read_jobs has checked identities and pages."""
    begin, end = timestamp(data["start"]), timestamp(data["end"])
    attempts, needs = {}, {}
    for item in data["attempts"]:
        requested = timestamp(item["requested_at"])
        if not begin <= requested < end:
            continue
        repo = item["repository"]
        key = repo, item["run_id"], item["run_attempt"]
        eligible = item.get("cancellable")
        if eligible is not None and type(eligible) is not bool:
            raise ExportError("expected boolean cancellation policy")
        facts = Attempt(requested, item.get("event"), item.get("ref"),
                        item.get("conclusion"), eligible)
        if attempts.setdefault(key, facts) != facts:
            raise ExportError("conflicting attempt annotations")
        for page in item.get("pages", []):
            for job in page["jobs"]:
                needs[repo, job["id"]] = job.get("needs")
    return attempts, needs


def attempt(job):
    return job.repository, job.run_id, job.attempt


def cutoffs(attempts, jobs, exclude):
    """Only a distinct, later push can truncate an explicitly disposable run."""
    groups = defaultdict(list)
    for job in jobs:
        groups[attempt(job)].append(job)
    pushes = defaultdict(list)
    for key, rows in groups.items():
        first = rows[0]
        run = attempts[key]
        if first.pr is not None or first.attempt != 1:
            continue
        if not run.event or (run.event == "push" and not run.ref):
            for job in rows:
                exclude(job, "unknown trigger or ref")
        elif label(run.event) == "push" and label(run.ref) == "refs/heads/main":
            pushes[first.repository, first.check[0]].append((run.requested, first.head_sha, key))

    result = {}
    for stream in pushes.values():
        stream.sort()
        for requested, sha, key in stream:
            cutoff = next((when for when, revision, _ in stream
                           if when > requested and revision != sha), None)
            if cutoff is None or (*key[:2], 2) in attempts:
                continue
            rows = groups[key]
            run = attempts[key]
            if (run.cancellable is False or run.conclusion == "cancelled"
                    or any(j.result == "cancelled" for j in rows)):
                continue
            if (run.cancellable is None or run.conclusion not in ("success", "failure")
                    or any(j.result not in ("success", "failure", "neutral", "skipped")
                           for j in rows)):
                for job in rows:
                    exclude(job, "unknown cancellation policy or outcome")
                continue
            result[key] = cutoff
    return result


def reserve(events, left, right, count):
    """Signed changes to slot counts over a half-open interval."""
    events[left] += count
    events[right] -= count


def earliest(job, ready, released):
    """Find a contiguous free prefix. The original slot covers any tail."""
    duration = job.end - job.start
    free = 0
    candidate = ready
    for when, change in sorted(released.items()):
        if when >= job.start:
            break
        if free > 0 and duration <= when - candidate:
            return candidate
        if free == 0:
            candidate = max(ready, when)
        free += change
    return candidate if free > 0 else job.start


def dependencies(job, needs, jobs):
    ids = needs[job.key]
    if ids is None:
        return None
    if not isinstance(ids, list):
        raise ExportError("expected a job dependency array")
    parents = set()
    for jid in ids:
        parent = jobs.get((job.repository, number(jid)))
        if (not parent or parent is job or attempt(parent) != attempt(job)
                or parent.end is None or parent.end > job.start):
            return None
        parents.add(parent.key)
    return parents


def observed_seconds(jobs, attempts, pools, warnings, exclude):
    occupancy = defaultdict(Counter)
    durations = []
    for job in jobs:
        if job.never_started or job.result == "skipped":
            durations.append(0)
            continue
        if job.runner_s is not None:
            durations.append(job.runner_s)
        if job.pool not in pools:
            exclude(job, "unknown pool or capacity")
        elif (job.runner_s is None or job.queue_s is None
              or job.created < attempts[attempt(job)].requested):
            exclude(job, "missing or inconsistent timing")
        else:
            reserve(occupancy[job.pool], job.start, job.end, 1)
    for pool, changes in occupancy.items():
        busy = 0
        for when in sorted(changes):
            busy += changes[when]
            if busy > pools[pool]:
                warnings.add("observed concurrency exceeds configured capacity")
                break

    return sum(durations) if durations else None


def advance_queue(jobs, needs, released, fixed, exclude):
    """Competing work gets the same access to released capacity as PRs."""
    unknown = set()
    parents = {}
    downstream = defaultdict(set)
    for job in jobs.values():
        if (job.pool not in released or not job.runner_s or not job.queue_s
                or job.result == "cancelled" or attempt(job) in fixed):
            continue
        prerequisites = dependencies(job, needs, jobs)
        if prerequisites is None:
            exclude(job, "missing or inconsistent dependencies")
            unknown.add(job.pool)
        else:
            parents[job.key] = prerequisites
            for key in prerequisites:
                downstream[jobs[key].pool].add(job.pool)

    # A missing schedule in one pool can change readiness in another.
    pending = list(unknown)
    while pending:
        for pool in downstream[pending.pop()] - unknown:
            unknown.add(pool)
            pending.append(pool)

    # Positive durations and validated observed order rule out dependency cycles.
    # Only enqueue a child when its parents' replay finishes are known.
    order = TopologicalSorter({key: deps & parents.keys() for key, deps in parents.items()})
    order.prepare()
    queue = []

    # Each move returns the original reservation and consumes the new one.
    # Nonnegative released capacity keeps replay concurrency <= observed at all times.
    finishes = {key: job.end for key, job in jobs.items()}
    advances = []
    while order.is_active():
        for key in order.get_ready():
            ready = max([jobs[key].created] + [finishes[p] for p in parents[key]])
            heappush(queue, (ready, jobs[key].start, key))
        ready, _, key = heappop(queue)
        order.done(key)
        job = jobs[key]
        if job.pool in unknown:
            continue
        slots = released[job.pool]
        start = earliest(job, ready, slots)
        if start < job.start:
            finish = start + (job.end - job.start)
            reserve(slots, job.start, job.end, 1)
            reserve(slots, start, finish, -1)
            finishes[key] = finish
            advances.append(dict(repository=job.repository, id=job.id,
                                 observed_start=job.start.isoformat(), replay_start=start.isoformat(),
                                 observed_end=job.end.isoformat(), replay_end=finish.isoformat()))
    return finishes, unknown, advances


def replay_heads(heads, jobs, finishes, unknown, complete):
    by_head = defaultdict(list)
    for job in jobs.values():
        by_head[job.head].append(job)
    summaries = []
    for key, (sha, required) in sorted(heads.items()):
        row, selected = head_report(key, sha, required, by_head[key], complete)
        head = dict(repository=key[0], pr=key[1], head_sha=sha, status=row["status"],
                    observed_last=row.get("last_completion"), replay_last=None,
                    wait_saved_s=None, checks=row["checks"])
        summaries.append(head)
        if any(j.pool in unknown and j.queue_s for j in selected):
            head["status"] = "unknown"
        if head["status"] != "observed":
            continue
        for check in head["checks"]:
            key = head["repository"], check["id"]
            job = jobs[key]
            saved = int((job.end - finishes[key]).total_seconds())
            check.update(observed_queue_s=job.queue_s,
                         replay_queue_s=None if job.queue_s is None else job.queue_s - saved)
        last = max(finishes[head["repository"], c["id"]] for c in head["checks"])
        head.update(replay_last=last.isoformat(),
                    wait_saved_s=int((timestamp(head["observed_last"]) - last).total_seconds()))
    return summaries


def report(data, config):
    heads, pools = mapping(config)
    warnings = set()
    jobs = read_jobs(data, heads, warnings)
    if config.get("duplicates") is not None:
        mark_duplicates(jobs, config["duplicates"], heads)
    attempts, needs = evidence(data)
    unmodelled = []

    def exclude(job, reason):
        unmodelled.append(dict(repository=job.repository, id=job.id, reason=reason))

    observed = observed_seconds(jobs.values(), attempts, pools, warnings, exclude)
    cuts = cutoffs(attempts, jobs.values(), exclude)
    if not jobs:
        warnings.add("no jobs observed")
    if unmodelled:
        warnings.add("incomplete replay evidence")
    released = defaultdict(Counter)
    reductions = []
    if not warnings:
        for job in jobs.values():
            cutoff = cuts.get(attempt(job))
            if cutoff and job.runner_s and job.end > cutoff:
                left = max(job.start, cutoff)
                reserve(released[job.pool], left, job.end, 1)
                seconds = int((job.end - left).total_seconds())
                reductions.append(dict(repository=job.repository, id=job.id,
                                       cutoff=cutoff.isoformat(), freed_s=seconds))
    freed = sum(r["freed_s"] for r in reductions)
    fixed = set(cuts) | {key for key, run in attempts.items() if run.conclusion == "cancelled"}
    finishes, unknown, advances = advance_queue(jobs, needs, released, fixed, exclude)
    complete = not warnings
    summaries = replay_heads(heads, jobs, finishes, unknown, complete)
    if unknown:
        warnings.add("incomplete dependencies in replay pools")
    return dict(warnings=sorted(warnings), unmodelled=unmodelled,
                observed_known_runner_minutes=None if observed is None else observed / 60,
                replay_runner_minutes=(observed - freed) / 60 if complete else None,
                potentially_freed_runner_minutes=freed / 60 if complete else None,
                reductions=reductions, advances=advances, heads=summaries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("mapping", type=Path)
    args = parser.parse_args()
    try:
        result = report(*(json.loads(path.read_text(encoding="utf-8"))
                          for path in (args.export, args.mapping)))
    except ExportError as error:
        parser.error(str(error))
    except (OSError, ValueError, OverflowError, KeyError, AttributeError, TypeError):
        parser.error("unreadable or malformed input, see README")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
