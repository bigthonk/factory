"""Attribute observed required-check waits and runner time to historical PR heads."""

import argparse
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from integrations.github.failure_clusters.clusters import unique_fields
from integrations.github.failure_origin.origin import valid_sha
from metrics.check_pressure.pressure import optional_time, read_jobs, required_checks
from metrics.ci_usage.ci_usage import ExportError, active_seconds, label, number, timestamp


@dataclass
class Revision:
    sha: str
    submitted: Optional[datetime]
    cutoff: Optional[datetime]
    current: bool
    required: Optional[set]
    jobs: list = field(default_factory=list)
    intervals: list = field(default_factory=list)
    gaps: set = field(default_factory=set)

    @property
    def timed(self):
        return self.submitted is not None and (self.cutoff is not None or self.current)

    def summary(self, inventory_complete, history_complete):
        covered = inventory_complete and not self.gaps
        runner = total(self.jobs, "runner_s") if covered else None
        late = wait = None
        if covered and history_complete and self.timed:
            late = total(self.jobs, "post_supersession_s")
        reasons = self.gaps.copy()
        if not self.timed:
            reasons.add("missing revision timing")
        if self.required is None:
            reasons.add("unknown policy")
        elif self.required - {(j["workflow"], j["name"]) for j in self.jobs}:
            reasons.add("missing required jobs")
        elif any(j["role"] == "required" and j["required_wait_s"] is None for j in self.jobs):
            reasons.add("unknown wait")
        if inventory_complete and history_complete and not reasons:
            wait = active_seconds(self.intervals)
        if any(j["runner_s"] is None for j in self.jobs):
            reasons.add("unknown execution")
        return dict(head_sha=self.sha, gaps=sorted(reasons),
                    submitted_at=self.submitted.isoformat() if self.submitted else None,
                    superseded_at=self.cutoff.isoformat() if self.cutoff else None,
                    required_wait_s=wait, runner_s=runner, post_supersession_s=late)


def timeline(config):
    """One PR, in submission order. A missing transition is not an open end."""
    revisions = {}
    previous = None
    for item in config["revisions"]:
        sha = item["head_sha"]
        if not valid_sha(sha) or sha == "0" * 40 or sha in revisions:
            raise ExportError("invalid or repeated head")
        submitted = optional_time(item.get("submitted_at"))
        cutoff = optional_time(item.get("superseded_at"))
        current = "superseded_at" in item and item["superseded_at"] is None
        if submitted and cutoff and cutoff < submitted:
            raise ExportError("reversed revision")
        if previous and (previous.current or
                         (submitted and previous.cutoff and submitted < previous.cutoff)):
            raise ExportError("overlapping revisions")
        previous = Revision(sha, submitted, cutoff, current, required_checks(item.get("required")))
        revisions[sha] = previous
    if not revisions:
        raise ExportError("missing revision history")
    return revisions


def checkout(run, config, revisions):
    """Require the actual checkout, even if the run already names a PR head."""
    head, tested = run["head_sha"], run.get("tested_revision")
    if run.get("event") == "push" and run.get("ref") == "refs/heads/main":
        return "main"
    if run.get("event") != "pull_request" or run.get("pr") != config["pr"]:
        return "unknown_target"
    if head not in revisions:
        return "unknown_head"
    if tested == head:
        return "head"
    if not valid_sha(tested) or tested == "0" * 40:
        return "unknown_checkout"
    parents = (config.get("parents") or {}).get(tested)
    if (not isinstance(parents, list) or len(parents) != 2
            or not valid_sha(parents[0]) or parents[0] == "0" * 40 or parents[1] != head
            or len({tested, head, parents[0]}) != 3):
        return "unknown_parentage"
    return "merge"


def attempts(data, config, revisions):
    # read_jobs already checked the underlying run, attempt and job identities.
    begin, end = timestamp(data["start"]), timestamp(data["end"])
    rows = {}
    for run in data["attempts"]:
        if not begin <= timestamp(run["requested_at"]) < end:
            continue
        if run["repository"] != config["repository"] or run.get("pr") not in (None, config["pr"]):
            raise ExportError("use one repository and PR per replay")
        key = run["run_id"], run["run_attempt"]
        row = {k: run.get(k) for k in ("run_id", "run_attempt", "head_sha", "pr",
                                      "event", "ref", "tested_revision", "conclusion")}
        row.update(requested_at=timestamp(run["requested_at"]).isoformat(),
                   match=checkout(run, config, revisions), jobs=[])
        if rows.setdefault(key, row) != row:
            raise ExportError("conflicting attempt evidence")
    return dict(sorted(rows.items()))


def measure_job(job, run, revision, history_complete):
    requested = timestamp(run["requested_at"])
    role = "unknown"
    if revision and revision.required is not None:
        role = "required" if job.check in revision.required else "optional"
    row = dict(id=job.id, workflow=job.check[0], name=job.check[1], result=job.result,
               started_at=job.start.isoformat() if job.start else None,
               completed_at=job.end.isoformat() if job.end else None,
               never_started=job.never_started, role=role, runner_s=job.runner_s,
               required_wait_s=None, post_supersession_s=None)
    if job.result == "skipped":
        row["runner_s"] = 0
    elif job.start and job.start < requested:
        row["runner_s"] = None
    if revision:
        revision.jobs.append(row)
    if revision and history_complete and revision.timed:
        cutoff = revision.cutoff
        if row["runner_s"] is not None:
            late = 0
            if cutoff and row["runner_s"] and job.end > cutoff:
                late = int((job.end - max(job.start, cutoff)).total_seconds())
            row["post_supersession_s"] = late
        if role == "required" and job.end and job.end >= requested:
            left = max(revision.submitted, requested)
            right = min(cutoff, job.end) if cutoff else job.end
            revision.intervals.append((left, max(left, right)))
            row["required_wait_s"] = max(0, int((right - left).total_seconds()))
    return row


def total(rows, field):
    values = [row[field] for row in rows]
    return sum(values) if None not in values else None


def report(data, config):
    repo, pr = label(config["repository"]), number(config["pr"])
    revisions = timeline(config)
    warnings = set()
    jobs = read_jobs(data, {}, warnings)
    runs = attempts(data, config, revisions)
    if (repo, pr) not in {(p["repository"], p["number"]) for p in data["pull_requests"]}:
        warnings.add("PR missing from inventory")
    if not jobs:
        warnings.add("no jobs observed")
    inventory_complete = not warnings
    history_complete = config.get("complete") is True
    if not history_complete:
        warnings.add("incomplete revision history")
    for run in runs.values():
        if run["match"] in ("head", "merge", "main"):
            continue
        # Never attach an uncertain checkout to a different revision by time.
        head = run["head_sha"]
        for sha in [head] if head in revisions else revisions:
            revisions[sha].gaps.add(run["match"])

    all_jobs = []
    for job in jobs.values():
        run = runs[job.run_id, job.attempt]
        revision = revisions[job.head_sha] if run["match"] in ("head", "merge") else None
        row = measure_job(job, run, revision, history_complete)
        run["jobs"].append(row)
        all_jobs.append(row)
    summaries = [r.summary(inventory_complete, history_complete) for r in revisions.values()]
    return dict(repository=repo, pr=pr, warnings=sorted(warnings), revisions=summaries,
                attempts=list(runs.values()), required_wait_s=total(summaries, "required_wait_s"),
                runner_s=total(all_jobs, "runner_s") if inventory_complete else None,
                post_supersession_s=total(summaries, "post_supersession_s"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("history", type=Path)
    args = parser.parse_args()
    try:
        result = report(*(json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
                          for path in (args.export, args.history)))
    except (OSError, ValueError, OverflowError, KeyError, AttributeError, TypeError, RecursionError):
        parser.error("unreadable or malformed input, see README")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
