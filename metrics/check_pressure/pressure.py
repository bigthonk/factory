"""Explain required-check waits in a frozen Actions export (offline)."""

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from heapq import heapreplace
from pathlib import Path
from typing import Optional

from metrics.ci_usage.ci_usage import (
    ExportError, active_seconds, collect_jobs, index_export, label, measure,
    number, timestamp,
)

PENDING = {"queued", "in_progress", "waiting", "pending", "requested"}


def optional_time(value):
    try:
        return timestamp(value)
    except ExportError:
        return None


def labels(values):
    if not isinstance(values, list):
        raise ExportError("expected a runner label array")
    return tuple(sorted(set(map(label, values))))


def required_checks(required):
    if required is None:
        return None
    if not isinstance(required, list):
        raise ExportError("expected a required check array")
    return {(label(c["workflow"]), label(c["name"])) for c in required}


def mapping(data):
    heads = {}
    for item in data["heads"]:
        key = label(item["repository"]), number(item["pr"])
        required = required_checks(item.get("required"))
        if key in heads:
            raise ExportError("multiple current heads for one PR")
        heads[key] = label(item["head_sha"]), required

    pools = {}
    for item in data.get("pools", []):
        pool = labels(item["labels"])
        if not pool or pool in pools:
            raise ExportError("empty or repeated runner pool")
        pools[pool] = number(item["slots"])
    return heads, pools


@dataclass
class Job:
    repository: str
    pr: Optional[int]
    head_sha: str
    run_id: int
    attempt: int
    check: tuple
    id: int
    pool: tuple
    role: str
    result: str
    created: Optional[datetime]
    start: Optional[datetime]
    end: Optional[datetime]
    queue_s: Optional[int]
    runner_s: Optional[int]
    never_started: bool
    duplicate_of: Optional[int] = None
    useful_overlap_s: Optional[int] = None

    @property
    def key(self):
        return self.repository, self.id

    @property
    def head(self):
        return self.repository, self.pr

    def row(self):
        return dict(repository=self.repository, pr=self.pr, head_sha=self.head_sha,
                    run_id=self.run_id, run_attempt=self.attempt, id=self.id,
                    workflow=self.check[0], name=self.check[1], labels=self.pool,
                    role=self.role, result=self.result, duplicate_of=self.duplicate_of,
                    never_started=self.never_started,
                    queue_s=self.queue_s, runner_s=self.runner_s,
                    useful_overlap_s=self.useful_overlap_s)


def read_jobs(data, heads, warnings):
    begin, end = timestamp(data["start"]), timestamp(data["end"])
    if begin >= end:
        raise ExportError("invalid export window")
    _, attempts = index_export(data)
    if data.get("complete") is not True:
        warnings.add("incomplete inventory")
    seen, jobs = {}, {}
    for key, (meta, pages) in sorted(attempts.items()):
        repo, run, attempt = key
        workflow, pr, sha, requested = meta
        if not begin <= requested < end:
            continue
        if attempt > 1:
            previous = attempts.get((repo, run, attempt - 1))
            if not previous or not begin <= previous[0][3] < end:
                warnings.add("missing previous attempt in window")

        def warn(reason):
            warnings.add(f"{repo} run {run} attempt {attempt}: {reason}")

        records, _ = collect_jobs(key, sha, pages, seen, warn)
        current, required = heads.get((repo, pr), (None, None))
        for jid, raw in sorted(records.items()):
            check = workflow, raw["name"]
            role = "unknown"
            if current and current != sha:
                role = "obsolete"
            elif required is not None:
                role = "required" if check in required else "optional"

            result = raw.get("conclusion")
            if not isinstance(result, str) or not result.strip():
                status = raw.get("status")
                result = status if isinstance(status, str) and status in PENDING else "unknown"
            queue, interval, never, finish = measure(raw, lambda _: None)
            # One missing endpoint must not hide a reversal in the other two.
            created = optional_time(raw.get("created_at"))
            start = optional_time(raw.get("started_at"))
            duration = 0 if never else None
            if interval:
                duration = int((finish - start).total_seconds())
            if finish and ((start and finish < start) or (created and finish < created)):
                finish = None
                if not never:
                    duration = None
            if result == "skipped":
                # A skipped check's lifecycle timestamps do not measure runner use.
                queue = duration = None
                start = created = None
            pool = raw.get("labels")
            job = Job(repo, pr, sha, run, attempt, check, jid,
                      labels([] if pool is None else pool), role, label(result),
                      created, start, finish, queue, duration, never)
            jobs[job.key] = job
    return jobs


def mark_duplicates(jobs, pairs, heads):
    """Require explicit equivalence evidence, never deduce it from a name."""
    retained = set()
    for pair in pairs:
        repo = label(pair["repository"])
        copy = jobs.get((repo, number(pair["defer"])))
        keep = jobs.get((repo, number(pair["keep"])))
        if (not copy or not keep or copy.head not in heads
                or heads[copy.head][0] != copy.head_sha
                or copy.head != keep.head or copy.head_sha != keep.head_sha
                or copy.check != keep.check or not copy.pool or copy.pool != keep.pool
                or copy.run_id == keep.run_id or copy.attempt != 1 or keep.attempt != 1
                or copy.result != "success" or keep.result != "success"
                or copy.created is None or keep.created is None or copy.created < keep.created
                or copy.duplicate_of or keep.duplicate_of or copy.key in retained):
            raise ExportError("invalid duplicate pair")
        for job in jobs.values():
            if (job.repository == repo and job.run_id in (copy.run_id, keep.run_id)
                    and job.check == keep.check and job not in (copy, keep)):
                raise ExportError("ambiguous duplicate or retry")
        copy.duplicate_of = keep.id
        retained.add(keep.key)


def group_delays(jobs):
    groups = defaultdict(list)
    for job in jobs:
        groups[job.pool, job.role].append(job)
    for (pool, role), rows in sorted(groups.items()):
        queues = [j.queue_s for j in rows if j.queue_s is not None]
        durations = [j.runner_s for j in rows if j.runner_s is not None]
        yield dict(labels=pool, role=role, jobs=len(rows),
                   queue_s=sum(queues) if queues else None,
                   runner_s=sum(durations) if durations else None,
                   unknown_queue=len(rows) - len(queues),
                   unknown_runner=len(rows) - len(durations))


def effective(matches):
    """A partial retry replaces only the matrix entries it contains."""
    if not matches:
        return None, "missing"
    if len({j.run_id for j in matches}) != 1:
        return None, "ambiguous"
    latest = max(j.attempt for j in matches)
    selected = [j for j in matches if j.attempt == latest]
    if len(selected) != 1:
        return None, "ambiguous"
    return selected[0], selected[0].result


def head_report(key, sha, required, jobs, complete):
    row = dict(repository=key[0], pr=key[1], head_sha=sha, checks=[], gates=None,
               critical_queue_s=None, status="unknown")
    if required is None:
        row["checks"] = None
        return row, []
    by_check = defaultdict(list)
    for job in jobs:
        if job.role == "required" and not job.duplicate_of:
            by_check[job.check].append(job)

    selected = []
    for check in sorted(required):
        job, result = effective(by_check[check])
        row["checks"].append(dict(workflow=check[0], name=check[1],
                                  id=job.id if job else None, result=result))
        if job:
            selected.append(job)

    if not complete:
        return row, []
    for job in jobs:
        if job.head_sha != sha or job.queue_s is None:
            continue
        if len(selected) < len(required):
            continue
        if any(j is not job and (j.result == "unknown" or j.result in PENDING)
               for j in selected):
            continue
        others = [j for j in selected if j is not job and j.result == "success"]
        if any(j.runner_s is None for j in others):
            continue
        until = job.created + timedelta(seconds=job.queue_s)
        job.useful_overlap_s = active_seconds(
            (max(job.created, j.start), min(until, j.end)) for j in others
            if j.start < until and j.end > job.created)

    if not required:
        row.update(status="none_required", gates=[], critical_queue_s=0)
        return row, []
    unresolved = [c for c in row["checks"]
                  if c["result"] not in ("success", "neutral", "skipped")]
    if unresolved:
        row.update(status="unresolved", gates=unresolved)
        return row, []
    if any(j.end is None for j in selected):
        return row, []
    last = max(j.end for j in selected)
    row.update(status="observed", gates=[c for c, j in zip(row["checks"], selected)
                                         if j.end == last],
               last_completion=last.isoformat())
    if all(j.result == "skipped" or (j.queue_s is not None and j.runner_s is not None)
           for j in selected):
        earliest = max(j.end - timedelta(seconds=j.queue_s or 0) for j in selected)
        row["critical_queue_s"] = int((last - earliest).total_seconds())
    return row, selected


def replay(ordered, slots, defer=False):
    """FIFO from job creation with fixed service times and initially idle slots."""
    free = [ordered[0].created] * min(slots, len(ordered))
    finishes = {}
    for job in ordered:
        if defer and job.duplicate_of:
            continue
        finish = max(job.created, free[0]) + timedelta(seconds=job.runner_s)
        heapreplace(free, finish)
        finishes[job.key] = finish
    return finishes


def estimate(pool, slots, jobs, ready, complete, duplicates_known):
    row = dict(labels=pool, slots=slots, savings=None)
    if not complete:
        return dict(row, reason="incomplete inventory or unknown pool")
    if not slots:
        return dict(row, reason="unknown capacity")
    if not jobs:
        return dict(row, reason="no execution sample")
    if any(j.queue_s is None or j.runner_s is None for j in jobs):
        return dict(row, reason="missing timing")
    ordered = sorted(jobs, key=lambda j: (j.created, j.start, j.key))
    if replay(ordered, slots) != {j.key: j.end for j in jobs}:
        return dict(row, reason="FIFO does not reproduce observed starts")

    extra = replay(ordered, slots + 1)
    deferred = replay(ordered, slots, defer=True) if duplicates_known else None
    savings = []
    for key, selected in sorted(ready.items()):
        if not any(j.pool == pool and j.result != "skipped" for j in selected):
            continue
        last = max(j.end for j in selected)

        def saved(finishes):
            new_last = max(finishes.get(j.key, j.end) for j in selected)
            return int((last - new_last).total_seconds())

        savings.append(dict(repository=key[0], pr=key[1], free_slot_s=saved(extra),
                            defer_duplicates_s=saved(deferred) if duplicates_known else None))
    removed = sum(j.runner_s for j in jobs if j.duplicate_of)
    return dict(row, savings=savings, deferred_runner_s=removed if duplicates_known else None)


def report(data, config):
    heads, pools = mapping(config)
    warnings = set()
    jobs = read_jobs(data, heads, warnings)
    duplicates = config.get("duplicates")
    if duplicates is not None:
        if not isinstance(duplicates, list):
            raise ExportError("expected a duplicate pair array")
        mark_duplicates(jobs, duplicates, heads)
    by_head, by_pool = defaultdict(list), defaultdict(list)
    for job in jobs.values():
        by_head[job.head].append(job)
        if not job.never_started and job.result != "skipped":
            by_pool[job.pool].append(job)
    rows, ready = [], {}
    for key, (sha, required) in sorted(heads.items()):
        row, selected = head_report(key, sha, required, by_head[key], not warnings)
        rows.append(row)
        if selected:
            ready[key] = selected
    scenarios = [estimate(pool, pools.get(pool), by_pool[pool], ready,
                          not warnings and () not in by_pool, duplicates is not None)
                 for pool in sorted(set(by_pool) | set(pools))]
    return dict(warnings=sorted(warnings), heads=rows, scenarios=scenarios,
                groups=list(group_delays(jobs.values())),
                jobs=[j.row() for j in jobs.values()])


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
