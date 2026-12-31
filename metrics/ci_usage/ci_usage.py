"""Attribute observed runner time from a local GitHub Actions export."""

import argparse
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean


class ExportError(ValueError):
    """A static diagnostic that can be displayed without echoing input."""


def timestamp(value):
    if not isinstance(value, str):
        raise ExportError("expected timestamp")
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise ExportError("expected ISO timestamp") from None
    if dt.tzinfo is None or dt.microsecond:
        raise ExportError("expected whole seconds and timezone")
    return dt.astimezone(timezone.utc)


def number(value, minimum=1):
    if type(value) is not int or value < minimum:
        raise ExportError("invalid count or identifier")
    return value


def label(value):
    if not isinstance(value, str) or not value.strip():
        raise ExportError("expected nonempty label")
    return value


def index_export(data):
    """Join overlapping pages, rejecting ambiguous identities."""
    pulls = {}
    for pr in data["pull_requests"]:
        key = label(pr["repository"]), number(pr["number"])
        if pr.get("merged_at") is not None:
            pr = dict(pr, merged_at=timestamp(pr["merged_at"]))
        if pulls.setdefault(key, pr) != pr:
            raise ExportError("conflicting pull request")

    attempts = {}
    identities = {}
    for item in data["attempts"]:
        repo, run = label(item["repository"]), number(item["run_id"])
        attempt = number(item["run_attempt"])
        pr = item.get("pr")
        if pr is not None:
            number(pr)
        identity = label(item["workflow"]), pr, label(item["head_sha"])
        if identities.setdefault((repo, run), identity) != identity:
            raise ExportError("conflicting run metadata")
        meta = identity + (timestamp(item["requested_at"]),)
        saved, pages = attempts.setdefault((repo, run, attempt), (meta, []))
        if saved != meta:
            raise ExportError("conflicting attempt")
        pages.extend(item.get("pages", []))
    return pulls, attempts


def collect_jobs(key, sha, pages, seen, warn):
    repo, run, attempt = key
    jobs = {}
    counts = set()
    for page in pages:
        if page.get("total_count") is not None:
            counts.add(number(page["total_count"], 0))
        else:
            warn("missing page total")
        for job in page["jobs"]:
            jid = number(job["id"])
            label(job["name"])
            if (number(job.get("run_id", run)) != run
                    or number(job.get("run_attempt", attempt)) != attempt
                    or job.get("head_sha", sha) != sha):
                raise ExportError("job does not belong to attempt")
            entry = key, job
            if seen.setdefault((repo, jid), entry) != entry:
                raise ExportError("conflicting job")
            jobs[jid] = job
    if not counts:
        warn("unknown job count")
    if len(counts) > 1 or (counts and len(jobs) > min(counts)):
        warn("inconsistent page totals")
    missing = max(0, max(counts, default=0) - len(jobs))
    if missing:
        warn(f"missing jobs: {missing}")
    if not jobs:
        warn("no jobs observed")
    return jobs, missing


def measure(job, warn):
    """Measure each interval independently. Never infer a start from a finish."""
    def read(name):
        try:
            return timestamp(job.get(name))
        except ValueError:
            return None

    created, start, end = map(read, ("created_at", "started_at", "completed_at"))
    never = job.get("never_started", False)
    if type(never) is not bool or (never and (
            job.get("started_at") is not None or job.get("conclusion") != "cancelled")):
        raise ExportError("invalid never_started evidence")
    queued_until = end if never else start
    queue = None
    if created and queued_until and created <= queued_until:
        queue = int((queued_until - created).total_seconds())
    else:
        warn("unknown queue delay")
    interval = None
    if start and end and start <= end:
        interval = (start, end)
    elif not never:
        warn("unknown execution")
    return queue, interval, never, end


def active_seconds(intervals):
    """Union length, including gaps only when another job covers them."""
    active = 0
    right = None
    for start, end in sorted(intervals):
        if right is None or start > right:
            right = start
        if end > right:
            active += int((end - right).total_seconds())
            right = end
    return active


@dataclass
class Usage:
    jobs: int = 0
    missing_jobs: int = 0
    unknown_execution: int = 0
    unknown_queue: int = 0
    queue_s: int = 0
    runner_s: int = 0
    retry_s: int = 0
    superseded_s: int = 0
    repeated_s: int = 0
    cancelled_unknown_s: int = 0
    superseded_jobs: int = 0
    cancelled_unknown_jobs: int = 0
    never_started: int = 0
    intervals: list = field(default_factory=list)

    def add(self, queue, interval, never, retry, cancelled, replaced):
        self.jobs += 1
        self.unknown_queue += queue is None
        self.queue_s += queue or 0
        self.never_started += never
        self.unknown_execution += interval is None and not never
        duration = 0
        if interval:
            self.intervals.append(interval)
            duration = int((interval[1] - interval[0]).total_seconds())
        self.runner_s += duration
        if retry:
            self.retry_s += duration
        if replaced:
            self.superseded_jobs += 1
            self.superseded_s += duration
        elif cancelled:
            self.cancelled_unknown_jobs += 1
            self.cancelled_unknown_s += duration
        if retry or replaced:
            self.repeated_s += duration

    def summary(self):
        fields = vars(self).copy()
        active = active_seconds(fields.pop("intervals"))
        return dict(fields, active_s=active, overlap_s=self.runner_s - active)


def window(data):
    start, end = map(timestamp, (data["start"], data["end"]))
    if start >= end:
        raise ExportError("empty or reversed window")
    return start, end


def report(data):
    start, end = window(data)
    pulls, attempts = index_export(data)
    warnings = set()
    if data.get("complete") is not True:
        warnings.add("incomplete attempt or PR inventory")

    total = Usage()
    repos, workflows, by_pr, commits, names = (defaultdict(Usage) for _ in range(5))
    states = {}
    for key, pr in pulls.items():
        state = pr.get("state")
        merged = pr.get("merged_at")
        if merged is not None:
            if state != "closed":
                warnings.add(f"{key[0]} PR {key[1]}: merge time without closed state")
            state = "landed" if start <= merged < end else "merged_outside"
        elif state not in ("open", "closed") or "merged_at" not in pr:
            state = "unknown"
            warnings.add(f"{key[0]} PR {key[1]}: unknown merge status")
        states[key] = state
        by_pr[key] = Usage()

    rows = []
    seen = {}
    for key, (meta, pages) in sorted(attempts.items()):
        repo, run, attempt = key
        workflow, pr, sha, requested = meta
        if not start <= requested < end:
            continue
        prefix = f"{repo} run {run} attempt {attempt}"

        def warn(message):
            warnings.add(f"{prefix}: {message}")

        if attempt > 1 and (repo, run, attempt - 1) not in attempts:
            warn("previous attempt absent from export")
        if (repo, pr) not in states:
            warn("unmatched PR")
        jobs, missing = collect_jobs(key, sha, pages, seen, warn)
        usage = Usage()
        groups = (total, repos[repo], workflows[repo, workflow], by_pr[repo, pr],
                  commits[repo, sha], usage)
        for group in groups:
            group.missing_jobs += missing

        for jid, job in jobs.items():
            def job_warn(message):
                warn(f"job {jid}: {message}")

            queue, interval, never, completed = measure(job, job_warn)
            conclusion = job.get("conclusion")
            if not isinstance(conclusion, str) or not conclusion.strip():
                job_warn("unknown conclusion")
            cancelled = conclusion == "cancelled"
            replaced = False
            if job.get("superseded_by") is not None:
                target = attempts.get((repo, number(job["superseded_by"]), 1))
                if target and cancelled and pr is not None:
                    new_workflow, new_pr, new_sha, new_time = target[0]
                    replaced = (new_workflow == workflow and pr == new_pr
                                and sha != new_sha and requested < new_time
                                and (completed is None or new_time <= completed))
                if not replaced:
                    job_warn("unverified supersession")
            for group in (*groups, names[repo, workflow, job["name"]]):
                group.add(queue, interval, never, attempt > 1, cancelled, replaced)
        rows.append(dict(repository=repo, workflow=workflow, pr=pr, head_sha=sha,
                         run_id=run, run_attempt=attempt, **usage.summary()))

    prs = []
    landed = 0
    attributed = 0
    for (repo, pr), usage in sorted(by_pr.items(), key=lambda item: (
            item[0][0], item[0][1] or 0)):
        state = states.get((repo, pr), "unmatched")
        if state == "landed":
            landed += 1
            attributed += usage.runner_s
            if not usage.jobs:
                warnings.add(f"{repo} PR {pr}: landed without observed jobs")
        prs.append(dict(repository=repo, pr=pr, state=state,
                        runner_minutes=usage.runner_s / 60, **usage.summary()))

    def rank(groups, columns):
        ordered = sorted(groups.items(), key=lambda item: (-item[1].repeated_s, item[0]))
        return [dict(zip(columns, key), **usage.summary()) for key, usage in ordered]

    return {
        "start": data["start"], "end": data["end"], "warnings": sorted(warnings),
        "total": total.summary(), "landed_prs": landed,
        "runner_minutes_per_landed_pr": total.runner_s / 60 / landed if landed else None,
        "attributed_minutes_per_landed_pr": attributed / 60 / landed if landed else None,
        "repositories": [dict(repository=r, **u.summary()) for r, u in sorted(repos.items())],
        "workflows": rank(workflows, ("repository", "workflow")),
        "job_names": rank(names, ("repository", "workflow", "name")),
        "pull_requests": prs,
        "commits": rank(commits, ("repository", "head_sha")),
        "attempts": rows,
    }


MATCH = ("repository", "workflow", "workflow_version", "route", "change_class")


def comparison_metadata(item):
    """Check and classifier lists are unordered, including across page replays."""
    fields = MATCH + ("run_id", "run_attempt", "status", "conclusion")
    result = {key: item.get(key) for key in fields}
    for key in ("required_checks", "classifier_jobs"):
        names = item.get(key)
        if names is not None:
            if not isinstance(names, list):
                raise ExportError("expected list of job names")
            result[key] = {label(name) for name in names}
    return result


def observe(item, requested, jobs, reasons):
    """Keep partial execution visible, even for attempts excluded from the means."""
    status, conclusion = item.get("status"), item.get("conclusion")
    for value in (status, conclusion):
        if value is not None:
            label(value)
    pending = status in ("requested", "queued", "waiting", "pending", "in_progress")
    if status != "completed" or conclusion != "success":
        reasons.add("pending" if pending else "no successful run conclusion")
    if item["run_attempt"] != 1:
        reasons.add("retry")
    required = item.get("required_checks", set())
    classifiers = item.get("classifier_jobs", set())
    known_classifiers = "classifier_jobs" in item
    if not required or not known_classifiers:
        reasons.add("missing check or classifier inventory")

    runner = classifier = cancelled = cancelled_jobs = 0
    expected = required | classifiers
    successful = set()
    finishes = []
    for job in jobs.values():
        name = job["name"]
        result = job.get("conclusion")
        if (job.get("status", "completed") != "completed"
                or result not in ("success", "cancelled", "skipped", "neutral", "failure")):
            reasons.add("unfinished or unknown job")
        _, interval, never, _ = measure(job, lambda message: None)
        duration = 0
        if interval:
            start, end = interval
            duration = int((end - start).total_seconds())
            if start < requested:
                reasons.add("job predates request")
        elif not never and not (result == "skipped" and job.get("started_at") is None):
            reasons.add("unknown execution")
        runner += duration
        if result == "cancelled":
            cancelled_jobs += 1
            cancelled += duration
        if name in classifiers:
            classifier += duration
        if name in expected:
            if result != "success" or not interval:
                reasons.add("unsuccessful or incomplete check or classifier")
            else:
                successful.add(name)
                if name in required:
                    finishes.append(interval[1])
    if required - successful:
        reasons.add("missing successful required check")
    if classifiers - successful:
        reasons.add("missing successful classifier")
    return dict(run_id=item["run_id"], run_attempt=item["run_attempt"],
                status=status, conclusion=conclusion, pending=pending,
                runner_s=runner, classifier_s=classifier if known_classifiers else None,
                cancelled_jobs=cancelled_jobs, cancelled_s=cancelled,
                required_s=None if reasons else int((max(finishes) - requested).total_seconds()),
                excluded=sorted(reasons))


def cohorts(data, bounds, seen_jobs, seen_attempts):
    _, attempts = index_export(data)
    items = {}
    for item in data["attempts"]:
        key = item["repository"], item["run_id"], item["run_attempt"]
        metadata = comparison_metadata(item)
        if items.setdefault(key, metadata) != metadata:
            raise ExportError("conflicting comparison metadata")

    groups = defaultdict(list)
    for key, (meta, pages) in sorted(attempts.items()):
        _, _, sha, requested = meta
        if not bounds[0] <= requested < bounds[1]:
            continue
        if key in seen_attempts:
            raise ExportError("attempt present in both windows")
        seen_attempts.add(key)
        item = items[key]
        group = tuple(label(item[k]) if item.get(k) is not None else None for k in MATCH)
        reasons = set()
        if None in group:
            reasons.add("missing match data")
        if data.get("complete") is not True:
            reasons.add("incomplete inventory")
        jobs, _ = collect_jobs(key, sha, pages, seen_jobs, reasons.add)
        groups[group].append(observe(item, requested, jobs, reasons))
    return groups


def observed(rows):
    sample = [row for row in rows if not row["excluded"]]
    means = {key: mean(row[key] for row in sample) if sample else None
             for key in ("runner_s", "classifier_s", "required_s")}
    return dict(attempts=rows, eligible=len(sample), means=means,
                pending=sum(row["pending"] for row in rows),
                cancelled_jobs=sum(row["cancelled_jobs"] for row in rows),
                cancelled_s=sum(row["cancelled_s"] for row in rows),
                runner_s=sum(row["runner_s"] for row in rows))


def compare(before, after, min_samples=1):
    min_samples = number(min_samples)
    first, second = window(before), window(after)
    if first[1] > second[0]:
        raise ExportError("expected ordered, non-overlapping windows")
    seen_jobs, seen_attempts = {}, set()
    left = cohorts(before, first, seen_jobs, seen_attempts)
    right = cohorts(after, second, seen_jobs, seen_attempts)
    groups = []
    for key in dict.fromkeys([*left, *right]):
        old, new = observed(left[key]), observed(right[key])
        model = None
        if old["eligible"] >= min_samples and new["eligible"] >= min_samples:
            a, b = old["means"], new["means"]
            net = a["runner_s"] - b["runner_s"]
            overhead = b["classifier_s"] - a["classifier_s"]
            model = dict(gross_per_run_s=net + overhead, classifier_delta_s=overhead,
                         net_per_run_s=net, net_total_s=net * new["eligible"],
                         required_saved_per_run_s=a["required_s"] - b["required_s"])
        groups.append(dict(zip(MATCH, key), before=old, after=new, modeled=model))
    result = {"before": [before["start"], before["end"]],
              "after": [after["start"], after["end"]], "groups": groups}
    if min_samples != 1:
        result["min_samples"] = min_samples
    synthetic = bool(
        before.get("synthetic")
        or after.get("synthetic")
        or (isinstance(before.get("collector"), dict) and before["collector"].get("synthetic"))
        or (isinstance(after.get("collector"), dict) and after["collector"].get("synthetic"))
    )
    if synthetic:
        result["synthetic"] = True
    return result


def print_comparison(result):
    min_samples = result.get("min_samples", 1)
    if result.get("synthetic"):
        print("NOTE: Synthetic fixture data — do NOT present these numbers as observed savings.")
    for side in ("before", "after"):
        start, end = result[side]
        print(f"{side} requests in [{start}, {end})")
    if not result["groups"]:
        print("No attempts in either window. Savings unavailable (missing data).")
    for row in result["groups"]:
        print(" / ".join(row[key] or "?" for key in MATCH))
        for side in ("before", "after"):
            data = row[side]
            print(f"  {side}: {data['eligible']}/{len(data['attempts'])} eligible, "
                  f"{data['pending']} pending, {data['runner_s']} observed runner s "
                  f"({data['cancelled_jobs']} cancelled jobs, {data['cancelled_s']} s)")
            if data["eligible"]:
                print("    Eligible means (s): runner {runner_s:.2f}, classifier "
                      "{classifier_s:.2f}, end-to-end wait to required checks "
                      "{required_s:.2f}".format(**data["means"]))
            for attempt in data["attempts"]:
                if attempt["excluded"]:
                    print(f"    Excluded {attempt['run_id']}/{attempt['run_attempt']}: "
                          + ", ".join(attempt["excluded"]))
        if row["modeled"] is None:
            before_n = row["before"]["eligible"]
            after_n = row["after"]["eligible"]
            if before_n and after_n:
                print(f"  Savings unavailable: insufficient comparable samples "
                      f"(before {before_n}, after {after_n}, minimum {min_samples}).")
            else:
                print("  Savings unavailable: no comparable completed runs.")
        else:
            print("  Modeled runner savings per run (s): gross runner "
                  "{gross_per_run_s:.2f}, classifier delta {classifier_delta_s:.2f}, "
                  "net {net_per_run_s:.2f}".format(**row["modeled"]))
            print("  Modeled end-to-end wait savings to required checks per run (s): "
                  "{required_saved_per_run_s:.2f}".format(**row["modeled"]))
            print("  Modeled net total (s): {net_total_s:.2f}".format(**row["modeled"]))


def print_summary(result):
    print(f"Attempts requested in [{result['start']}, {result['end']})")
    total = result["total"]
    print(f"Jobs observed: {total['jobs']}, known missing: {total['missing_jobs']}, "
          f"unknown durations: {total['unknown_execution']}")
    print(f"Observed seconds: {total['runner_s']} runner, {total['active_s']} active, "
          f"{total['overlap_s']} overlap, {total['queue_s']} queue")
    print(f"Landed PRs: {result['landed_prs']}")
    if result["landed_prs"]:
        print(f"Runner minutes per landing: {result['runner_minutes_per_landed_pr']:.2f} "
              f"overall, {result['attributed_minutes_per_landed_pr']:.2f} linked")
    print("\nWorkflow seconds by repeated work")
    print("repeat   retry  superseded  unknown-cause-cancel  runner  workflow")
    for row in result["workflows"]:
        print(f"{row['repeated_s']:6} {row['retry_s']:7} {row['superseded_s']:11} "
              f"{row['cancelled_unknown_s']:21} {row['runner_s']:7}  "
              f"{row['repository']} / {row['workflow']}")
    print("\nObserved runner minutes by PR")
    for row in result["pull_requests"]:
        print(f"{row['runner_minutes']:7.2f}  {row['repository']} "
              f"#{row['pr'] or '?'} {row['state']}")
    for message in result["warnings"]:
        print(f"Warning: {message}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path, nargs="?")
    parser.add_argument("--compare", type=Path, nargs=2, metavar=("BEFORE", "AFTER"),
                        help="compare two annotated Actions exports")
    parser.add_argument("--min-samples", type=int, default=1,
                        help="minimum eligible runs per side for modeled savings (default: 1)")
    parser.add_argument("--json", action="store_true", help="include all breakdowns")
    args = parser.parse_args()
    if args.compare and args.export:
        parser.error("use a single export or --compare")
    if args.min_samples < 1:
        parser.error("minimum samples must be at least 1")

    def load(path):
        return json.loads(path.read_text(encoding="utf-8"))

    try:
        if args.compare:
            result = compare(*map(load, args.compare), min_samples=args.min_samples)
        else:
            result = report(load(args.export or Path(__file__).with_name("sample.json")))
    except ExportError as error:
        parser.error(str(error))
    except (OSError, ValueError, OverflowError, KeyError, AttributeError, TypeError):
        parser.error("unreadable or malformed export, see README")
    if args.json:
        print(json.dumps(result, indent=2))
    elif args.compare:
        print_comparison(result)
    else:
        print_summary(result)


if __name__ == "__main__":
    main()
