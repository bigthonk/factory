"""Reconcile one authorized, point-in-time roster with outstanding resumes."""
from collections import defaultdict
from dataclasses import dataclass, field

from dispatcher.plan import fields, integer, names
from operations.worker_progress.progress import identifier
from scheduling.refill.report import age, problem

KEY = ("repository", "issue", "attempt_id", "generation")
EXTRA = {"progress": (), "leases": ("state", "expires"), "resumes": ("queued_at",)}
GROUPS = ("running", "queued_only", "active_with_pending_resume", "ambiguous")
LIVE = ("active_check", "unknown_progress", "awaiting_evidence", "recent_progress",
        "unknown_check", "unknown_replies", "quiet_stage", "repeated_ownership")


def batch_lines(batch, size):
    """Invert #357's ranking. Roster order, never rank, carries identity."""
    if batch is None:
        return {}
    fields(batch, "batch", ("ranked", "empty", "missing", "shared_ci",
                            "unidentified_ci", "keep_all_holds"))
    if batch["keep_all_holds"] is not True:
        raise ValueError("unexpected batch")
    lines = {}
    for section in ("ranked", "empty", "missing"):
        if not isinstance(batch[section], list):
            raise ValueError("invalid batch section")
        for report in batch[section]:
            if not isinstance(report, dict):
                raise ValueError("invalid report")
            line = integer(report.get("line"), "line", 1)
            if line > size or line in lines:
                raise ValueError("unbound or repeated line")
            lines[line] = report
    return lines


@dataclass
class Attempt:
    generations: set = field(default_factory=set)
    progress: list = field(default_factory=list)
    leases: list = field(default_factory=list)
    resumes: list = field(default_factory=list)
    gaps: set = field(default_factory=set)
    lease_values: set = field(default_factory=set)
    waits: list = field(default_factory=list)

    def worker(self, line, report):
        self.progress.append(line)
        if report.get("snapshot") in ("stale", "future"):
            self.gaps.add(report["snapshot"] + "_snapshot")
        if (report.get("status") not in LIVE or report.get("snapshot") != "current"
                or report.get("worker") != "live" or report.get("lease") != "active"):
            self.gaps.add("unverified_worker")

    def lease(self, line, row, now):
        self.leases.append(line)
        state, expires = row["state"], integer(row["expires"], "expires")
        if state not in ("active", "expired", "completed", "cancelled"):
            raise ValueError("unknown lease state")
        self.lease_values.add((state, expires))
        if len(self.lease_values) > 1:
            self.gaps.add("conflicting_leases")
        if state != "active" or expires <= now:
            self.gaps.add("inactive_lease")
            return False
        return True

    def resume(self, line, start, observed, now):
        self.resumes.append(line)
        if start is not None:
            integer(start, "queue entry")
            if observed == now and start <= observed:
                self.waits.append(now - start)

    def classify(self, sources_ok):
        if not sources_ok:
            self.gaps.add("coverage_gap")
        if None in self.generations or len(self.generations) != 1:
            self.gaps.add("uncertain_generation")
        if not self.leases:
            self.gaps.add("missing_lease")
        if len(self.progress) > 1:
            self.gaps.add("multiple_workers")
        if not self.progress and not self.resumes:
            self.gaps.add("lease_without_worker_or_resume")
        if self.gaps:
            return "ambiguous"
        if not self.progress:
            return "queued_only"
        return "active_with_pending_resume" if self.resumes else "running"


def coverage(source, name, now):
    if source is None:
        return dict(observed=None, rows=None, gaps=["missing"])
    fields(source, name, ("observed", "complete", "rows") +
           (("batch",) if name == "progress" else ()))
    rows = source["rows"]
    if type(source["complete"]) is not bool or not isinstance(rows, list):
        raise ValueError("invalid inventory")
    observed = source["observed"]
    gap = problem(age(now, observed))
    gaps = [gap] if gap else []
    if not source["complete"]:
        gaps.append("partial")
    # A cached batch cannot recheck the age of a heartbeat at a later minute.
    if name == "progress" and not gap and observed != now:
        gaps.append("refresh_batch")
    return dict(observed=observed, rows=len(rows), gaps=gaps)


def reconcile(snapshot, now):
    integer(now, "minute")
    fields(snapshot, "snapshot", EXTRA)
    sources = {name: coverage(snapshot[name], name, now) for name in EXTRA}
    stamps = {source["observed"] for source in sources.values()} - {None}
    attempts = defaultdict(Attempt)
    owners = defaultdict(set)
    for name, extra in EXTRA.items():
        source = snapshot[name]
        if source is None:
            continue
        rows = source["rows"]
        if name == "progress":
            reports = batch_lines(source["batch"], len(rows))
            if len(reports) != len(rows):
                sources[name]["gaps"].append("missing_lines")

        for line, row in enumerate(rows, 1):
            fields(row, name, KEY + extra)
            repo, issue, attempt, generation = (row[k] for k in KEY)
            names([repo, issue], "repository and issue")
            identifier(attempt)
            if generation is not None:
                integer(generation, "generation")
            key = (repo, issue, attempt)
            entry = attempts[key]
            entry.generations.add(generation)
            if name == "progress":
                entry.worker(line, reports.get(line, {}))
                owners[repo, issue].add(key)
            elif name == "leases":
                if entry.lease(line, row, now):
                    owners[repo, issue].add(key)
            else:
                entry.resume(line, row["queued_at"], source["observed"], now)

    for keys in owners.values():
        if len(keys) > 1:
            for key in keys:
                attempts[key].gaps.add("multiple_owners")

    mixed = len(stamps) > 1
    complete = not mixed and not any(s["gaps"] for s in sources.values())
    groups = {name: dict(count=0, oldest_wait_minutes=None, unknown_waits=0, members=[])
              for name in GROUPS}
    for entry in attempts.values():
        group = groups[entry.classify(complete)]
        group["count"] += 1
        wait = None if "uncertain_generation" in entry.gaps else max(entry.waits, default=None)
        if wait is not None:
            group["oldest_wait_minutes"] = max(group["oldest_wait_minutes"] or 0, wait)
        if entry.resumes and (wait is None or len(entry.waits) < len(entry.resumes)):
            group["unknown_waits"] += 1
        group["members"].append(dict(progress=entry.progress, leases=entry.leases,
                                     resumes=entry.resumes, wait_minutes=wait,
                                     gaps=sorted(entry.gaps)))

    return dict(minute=now, sources=sources, mixed_minutes=mixed, inventory_complete=complete,
                observed_attempts=len(attempts), unique_attempts=len(attempts) if complete else None,
                groups=groups, keep_all_holds=True)
