"""Collect and annotate bigthonk/exograph#924 workflow runs for ci_usage --compare.

Defaults to offline saved exports. Network reads via ``gh api -X GET`` happen only
when ``--gh`` is explicitly passed. Routes are derived from observed jobs, skip
reasons and revision diffs under the frozen exograph#924 rules—never from PR titles.
"""

import argparse
from dataclasses import dataclass
from datetime import timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import quote

import ci_usage


WORKFLOW_VERSION = "exograph-924-v1"
RAW_FORMAT = "exograph-924-raw-v1"
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
COMMIT_FILE_CUTOFF = 300
GITHUB_RUN_SEARCH_CAP = 1000
WEB_PAIR_MARGIN_S = 300
MAX_PUSH_PARENT_WALK = 5

# Frozen path rules shipped in bigthonk/exograph#924 (scripts/ci-scope/scope.py).
PROSE_FILES = frozenset({
    "README.md", "CONTRIBUTING.md", "demo/README.md", "docs/ARCHITECTURE.md",
    "docs/BENCHMARKS.md", "docs/DEPENDENCIES.md", "docs/GUIDE.md", "docs/IDEAS.md",
    "docs/RATTLE.md", "docs/VISION.md", "docs/WHY.md",
})
EDITORIAL_FOLDERS = (
    "docs/archive/", "docs/contributing/", "docs/decisions/", "docs/launch/",
    "docs/proposals/", "docs/research/", "docs/stories/", "docs/support/", "docs/ui/",
)
UI_PREFIXES = ("ui/src/", "ui/e2e/", "ui/public/")
UI_FILES = frozenset({"ui/index.html"})

# Frozen job vocabulary for bigthonk/exograph#924.
CLASSIFIER_JOB = "CI scope"
AGGREGATE_JOB = "Required checks"
CONTENT_JOB = "site and README contracts"
EDITORIAL_CHECKS_JOB = "web (editorial checks)"
ROUTED_WEB_SKIPPED_JOB = "web"

RUST_JOB = "fmt, clippy, build, test"
REWRITE_JOB = "Rattle rewrite (fmt, clippy, build, test)"
PROPS_JOB = "property tests (audit P1 harness, 64 cases)"
DEMO_JOB = "demo (setup, tour --check, viz check)"

COMMON_JOBS = frozenset({
    "cargo-deny (licences, advisories, sources)",
    "install scripts (shellcheck)",
    "comparison results (token gate, scores)",
})
FULL_ONLY_JOBS = frozenset({RUST_JOB, REWRITE_JOB, PROPS_JOB, DEMO_JOB})
BASELINE_CI_JOBS = COMMON_JOBS | FULL_ONLY_JOBS
BASELINE_WEB_JOBS = frozenset({
    "web (checks)",
    "web (journeys --project=local --shard=1/2)",
    "web (journeys --project=local --shard=2/2)",
    "web (journeys --project=hosted --shard=1/2)",
    "web (journeys --project=hosted --shard=2/2)",
})
BASELINE_ALL_JOBS = BASELINE_CI_JOBS | BASELINE_WEB_JOBS
ROUTED_WEB_MATRIX_JOBS = frozenset(f"web / {name}" for name in BASELINE_WEB_JOBS)
ROUTED_ONLY_JOBS = (
    frozenset({CLASSIFIER_JOB, AGGREGATE_JOB, CONTENT_JOB, EDITORIAL_CHECKS_JOB,
               ROUTED_WEB_SKIPPED_JOB})
    | ROUTED_WEB_MATRIX_JOBS
)
ROUTED_KNOWN_JOBS = COMMON_JOBS | FULL_ONLY_JOBS | ROUTED_ONLY_JOBS


@dataclass(frozen=True)
class RouteSpec:
    selected: frozenset
    scoped_skipped: frozenset
    forbidden: frozenset


ROUTE_SPECS = {
    "editorial": RouteSpec(
        selected=COMMON_JOBS | frozenset({CONTENT_JOB, EDITORIAL_CHECKS_JOB}),
        scoped_skipped=FULL_ONLY_JOBS | frozenset({ROUTED_WEB_SKIPPED_JOB}),
        forbidden=ROUTED_WEB_MATRIX_JOBS,
    ),
    "ui": RouteSpec(
        selected=COMMON_JOBS | frozenset({CONTENT_JOB}) | ROUTED_WEB_MATRIX_JOBS,
        scoped_skipped=FULL_ONLY_JOBS | frozenset({EDITORIAL_CHECKS_JOB}),
        forbidden=frozenset({ROUTED_WEB_SKIPPED_JOB}),
    ),
    "full": RouteSpec(
        selected=COMMON_JOBS | FULL_ONLY_JOBS | ROUTED_WEB_MATRIX_JOBS,
        scoped_skipped=frozenset({CONTENT_JOB, EDITORIAL_CHECKS_JOB}),
        forbidden=frozenset({ROUTED_WEB_SKIPPED_JOB}),
    ),
}

PENDING_STATUSES = frozenset({"requested", "queued", "waiting", "pending", "in_progress"})


class CollectionError(ValueError):
    """Static diagnostic that never echoes credentials, tokens, or local paths."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def validate_repo(repo):
    if not isinstance(repo, str) or not REPO_PATTERN.fullmatch(repo):
        raise CollectionError("expected repository in owner/name format")
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or ".." in repo:
        raise CollectionError("expected repository in owner/name format")
    return repo


def parse_ts(value):
    try:
        return ci_usage.timestamp(value)
    except ValueError:
        return None


def format_utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_editorial_path(path):
    return (
        path in PROSE_FILES
        or path.startswith("site/")
        or (path.startswith(EDITORIAL_FOLDERS)
            and path.endswith(".md")
            and path != "docs/ui/DESIGN.md")
    )


def is_ui_path(path):
    return path.startswith(UI_PREFIXES) or path in UI_FILES


def classify_paths(paths):
    """Apply the frozen bigthonk/exograph#924 path rules to a complete path list."""
    if not paths:
        return "full"
    if all(is_editorial_path(path) for path in paths):
        return "editorial"
    if all(is_ui_path(path) for path in paths):
        return "ui"
    return "full"


def extract_paths(files):
    """Extract current and previous paths; reject incomplete rename records."""
    if not isinstance(files, list):
        raise CollectionError("expected list of revision files")
    paths = []
    for entry in files:
        if isinstance(entry, str):
            paths.append(ci_usage.label(entry))
        elif isinstance(entry, dict):
            paths.append(ci_usage.label(entry["filename"]))
            previous = entry.get("previous_filename")
            if entry.get("status") == "renamed":
                if not isinstance(previous, str) or not previous.strip():
                    return None, "incomplete_rename_evidence"
                paths.append(previous)
            elif previous is not None:
                paths.append(ci_usage.label(previous))
        else:
            raise CollectionError("invalid revision file entry")
    return paths, None


def classify_revision(run):
    """Derive revision class and fallback triggers without reading PR titles."""
    event = run.get("event")
    head_branch = run.get("head_branch")
    ref = run.get("ref")
    head_sha = run.get("head_sha")
    revision = run.get("revision")

    if not isinstance(event, str) or not event.strip():
        return dict(status="missing", path_route=None, fallback_trigger=None,
                    holdout="missing_event")

    fallback_trigger = None
    if event == "push":
        if ref is not None:
            if ref != "refs/heads/main":
                fallback_trigger = "non_main_push"
        elif head_branch != "main":
            fallback_trigger = "non_main_push"
    elif event == "pull_request":
        if ref is not None and not re.fullmatch(r"refs/pull/\d+/merge", ref):
            fallback_trigger = "unexpected_pr_ref"
    else:
        fallback_trigger = f"event:{event}"

    if not isinstance(revision, dict):
        return dict(status="missing", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="missing_or_partial_revision")

    # Bind revision metadata explicitly to the tested run's head_sha (and PR).
    rev_head_sha = revision.get("head_sha")
    if not isinstance(rev_head_sha, str) or rev_head_sha != head_sha:
        return dict(status="mismatched", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="mismatched_revision_head")

    if event == "pull_request":
        rev_pr = revision.get("pr")
        if rev_pr is not None and run.get("pr") is not None and rev_pr != run["pr"]:
            return dict(status="mismatched", path_route=None,
                        fallback_trigger=fallback_trigger,
                        holdout="mismatched_revision_pr")

    if revision.get("push_range_ambiguous") is True:
        return dict(status="partial", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="unverified_push_range")

    if event == "push" and fallback_trigger is None and revision.get("push_range_verified") is not True:
        return dict(status="partial", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="unverified_push_range")

    pr_head_sha = revision.get("pr_head_sha")
    if event == "pull_request" and pr_head_sha is not None and pr_head_sha != head_sha:
        return dict(status="stale", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="stale_pr_head")

    base_sha = revision.get("base_sha")
    if base_sha is not None:
        if not isinstance(base_sha, str) or not SHA_PATTERN.fullmatch(base_sha) or base_sha == "0" * 40:
            fallback_trigger = fallback_trigger or "invalid_base_sha"
    if isinstance(head_sha, str) and (not SHA_PATTERN.fullmatch(head_sha) or head_sha == "0" * 40):
        fallback_trigger = fallback_trigger or "invalid_head_sha"

    merge_parents = revision.get("merge_parents")
    if event == "pull_request" and merge_parents is not None:
        if not isinstance(merge_parents, list) or len(merge_parents) != 2 or merge_parents[1] != head_sha:
            return dict(status="mismatched", path_route=None,
                        fallback_trigger=fallback_trigger,
                        holdout="mismatched_merge_parent")
        if merge_parents[0] != base_sha:
            fallback_trigger = fallback_trigger or "stale_pr_base"

    if revision.get("files_complete") is not True:
        return dict(status="partial", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="missing_or_partial_revision")

    changed_files = revision.get("changed_files")
    files = revision.get("files")
    if not isinstance(files, list):
        return dict(status="partial", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="missing_or_partial_revision")
    if changed_files is not None and (type(changed_files) is not int or changed_files != len(files)):
        return dict(status="partial", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="truncated_revision_files")

    paths, rename_holdout = extract_paths(files)
    if rename_holdout is not None:
        return dict(status="partial", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout=rename_holdout)
    if not paths:
        return dict(status="complete", path_route="full",
                    fallback_trigger=fallback_trigger or "empty_diff",
                    holdout=None)

    return dict(status="complete", path_route=classify_paths(paths),
                fallback_trigger=fallback_trigger, holdout=None)


def normalize_job(job, requested_dt, expected_run_id, expected_run_attempt, expected_head_sha):
    """Validate job ownership and normalize raw Actions fields for ci_usage."""
    if not isinstance(job, dict):
        raise CollectionError("invalid job record")
    jid = ci_usage.number(job["id"])
    name = ci_usage.label(job["name"])

    # Enforce job ownership against the enclosing raw attempt before any merging.
    if job.get("run_id") is not None and ci_usage.number(job["run_id"]) != expected_run_id:
        raise CollectionError("job does not belong to attempt")
    if job.get("run_attempt") is not None and ci_usage.number(job["run_attempt"]) != expected_run_attempt:
        raise CollectionError("job does not belong to attempt")
    if job.get("head_sha") is not None and job["head_sha"] != expected_head_sha:
        raise CollectionError("job does not belong to attempt")

    status = job.get("status")
    conclusion = job.get("conclusion")
    created_at = job.get("created_at")
    started_at = job.get("started_at")
    completed_at = job.get("completed_at")
    has_steps = "steps" in job
    steps = job.get("steps")
    zero_steps = has_steps and isinstance(steps, list) and len(steps) == 0
    no_runner = "runner_id" in job and job["runner_id"] is None

    start_dt = parse_ts(started_at)
    end_dt = parse_ts(completed_at)
    never_started = job.get("never_started")

    # GitHub Actions often emits started_at == completed_at + 1s on skipped jobs
    # that were never assigned a runner. Only treat as unstarted when runner_id
    # is explicitly null and steps is an explicit empty list.
    if conclusion == "skipped" and no_runner and zero_steps:
        if started_at is None or (
            start_dt is not None and (
                (end_dt is not None and start_dt > end_dt)
                or (requested_dt is not None and start_dt < requested_dt)
            )
        ):
            started_at = None

    # A cancelled job with explicit runner_id == None and explicit empty steps
    # list has independent API proof that it never started executing on a runner.
    if conclusion == "cancelled" and no_runner and zero_steps:
        if started_at is None or (
            start_dt is not None and end_dt is not None and start_dt >= end_dt
        ):
            started_at = None
            never_started = True

    out = {
        "id": jid,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "created_at": created_at,
        "started_at": started_at,
        "completed_at": completed_at,
    }
    if never_started is True:
        out["never_started"] = True
    if job.get("superseded_by") is not None:
        out["superseded_by"] = ci_usage.number(job["superseded_by"])
    return out


def unpack_pages(pages, requested_dt, expected_run_id, expected_run_attempt, expected_head_sha):
    """Deduplicate raw job pages, validate ownership, and measure completeness."""
    if not isinstance(pages, list):
        raise CollectionError("expected list of job pages")
    jobs_by_id = {}
    counts = set()
    normalized_pages = []
    missing_total = False

    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get("jobs"), list):
            raise CollectionError("invalid job page")
        total = page.get("total_count")
        if total is not None:
            counts.add(ci_usage.number(total, 0))
        else:
            missing_total = True
        norm_jobs = []
        for raw_job in page["jobs"]:
            norm = normalize_job(
                raw_job, requested_dt,
                expected_run_id, expected_run_attempt, expected_head_sha,
            )
            jid = norm["id"]
            if jobs_by_id.setdefault(jid, norm) != norm:
                raise CollectionError("conflicting job record across pages")
            norm_jobs.append(norm)
        page_out = {"jobs": norm_jobs}
        if total is not None:
            page_out["total_count"] = total
        normalized_pages.append(page_out)

    inconsistent = len(counts) > 1 or (bool(counts) and len(jobs_by_id) > min(counts))
    expected_total = max(counts, default=0)
    missing = max(0, expected_total - len(jobs_by_id))
    complete = (
        bool(counts)
        and not missing_total
        and not inconsistent
        and missing == 0
        and len(jobs_by_id) > 0
    )

    by_name = {}
    duplicate_names = set()
    for job in jobs_by_id.values():
        name = job["name"]
        if name in by_name:
            duplicate_names.add(name)
        else:
            by_name[name] = job

    return dict(
        jobs_by_id=jobs_by_id,
        by_name=by_name,
        duplicate_names=sorted(duplicate_names),
        pages=normalized_pages,
        total_count=expected_total if len(counts) == 1 and not missing_total else None,
        missing_jobs=missing,
        inconsistent=inconsistent,
        complete=complete,
    )


def detect_run_regime(job_names):
    if not job_names:
        return "unknown"
    has_routed = bool(job_names & ROUTED_ONLY_JOBS) or any(
        name.startswith("web / ") for name in job_names
    )
    has_baseline_web = bool(job_names & BASELINE_WEB_JOBS)
    if has_routed and has_baseline_web:
        return "mixed"
    if has_routed:
        return "routed"
    if job_names & BASELINE_CI_JOBS:
        return "baseline"
    return "unknown"


def analyze_routed_jobs(unpacked):
    """Derive observed route, skip reasons, renamed jobs, and matrix cancellations."""
    by_name = unpacked["by_name"]
    names = set(by_name)
    holdouts = []
    skip_reasons = {}

    if unpacked["duplicate_names"]:
        holdouts.append("duplicate_job_names")

    unexpected_jobs = sorted(names - ROUTED_KNOWN_JOBS)
    if unexpected_jobs:
        holdouts.append("renamed_or_unknown_jobs")

    matrix_present = names & ROUTED_WEB_MATRIX_JOBS
    cancelled_shards = sorted(
        name for name in matrix_present if by_name[name].get("conclusion") == "cancelled"
    )
    succeeded_shards = sorted(
        name for name in matrix_present if by_name[name].get("conclusion") == "success"
    )
    cancelled_matrix = None
    if cancelled_shards:
        cancelled_matrix = dict(
            cancelled=len(cancelled_shards),
            succeeded=len(succeeded_shards),
            present=len(matrix_present),
            expected=len(ROUTED_WEB_MATRIX_JOBS),
        )
    if matrix_present and matrix_present != ROUTED_WEB_MATRIX_JOBS:
        holdouts.append("partial_web_matrix")

    classifier = by_name.get(CLASSIFIER_JOB)
    if classifier is None:
        holdouts.append("missing_classifier_job")
        for name, job in by_name.items():
            if job.get("conclusion") == "skipped":
                skip_reasons[name] = "classifier_not_successful"
        return dict(
            observed_route=None,
            skip_reasons=skip_reasons,
            unexpected_jobs=unexpected_jobs,
            missing_jobs=[CLASSIFIER_JOB],
            cancelled_matrix=cancelled_matrix,
            holdouts=sorted(set(holdouts)),
        )

    if classifier.get("conclusion") != "success":
        for name, job in by_name.items():
            if job.get("conclusion") == "skipped":
                skip_reasons[name] = "classifier_not_successful"
        holdouts.append("classifier_not_successful")
        return dict(
            observed_route=None,
            skip_reasons=skip_reasons,
            unexpected_jobs=unexpected_jobs,
            missing_jobs=[],
            cancelled_matrix=cancelled_matrix,
            holdouts=sorted(set(holdouts)),
        )

    rust_job = by_name.get(RUST_JOB)
    rust_stopped = rust_job is not None and rust_job.get("conclusion") in (
        "failure", "cancelled", "timed_out"
    )

    matches = []
    for candidate, spec in ROUTE_SPECS.items():
        if names & spec.forbidden:
            continue
        if not spec.scoped_skipped <= names:
            continue
        if any(by_name[name].get("conclusion") != "skipped" for name in spec.scoped_skipped):
            continue
        bad_skip = False
        for name in spec.selected:
            job = by_name.get(name)
            if job is None:
                continue
            if job.get("conclusion") == "skipped":
                if candidate == "full" and name == DEMO_JOB and rust_stopped:
                    continue
                bad_skip = True
                break
        if bad_skip:
            continue
        matches.append(candidate)

    if len(matches) != 1:
        for name, job in by_name.items():
            if job.get("conclusion") == "skipped":
                skip_reasons[name] = "unexpected_skip"
        holdouts.append("mixed_or_ambiguous_jobs")
        return dict(
            observed_route=None,
            skip_reasons=skip_reasons,
            unexpected_jobs=unexpected_jobs,
            missing_jobs=[],
            cancelled_matrix=cancelled_matrix,
            holdouts=sorted(set(holdouts)),
        )

    route = matches[0]
    spec = ROUTE_SPECS[route]
    expected_jobs = spec.selected | spec.scoped_skipped | {CLASSIFIER_JOB, AGGREGATE_JOB}
    missing_jobs = sorted(expected_jobs - names)
    if missing_jobs:
        holdouts.append("missing_expected_jobs")

    for name, job in by_name.items():
        if job.get("conclusion") != "skipped":
            continue
        if name in spec.scoped_skipped:
            skip_reasons[name] = "scoped_skip"
        elif route == "full" and name == DEMO_JOB and rust_stopped:
            skip_reasons[name] = "dependency_failed_or_cancelled"
        else:
            skip_reasons[name] = "unexpected_skip"
            holdouts.append("unexpected_skip")

    return dict(
        observed_route=route,
        skip_reasons=skip_reasons,
        unexpected_jobs=unexpected_jobs,
        missing_jobs=missing_jobs,
        cancelled_matrix=cancelled_matrix,
        holdouts=sorted(set(holdouts)),
    )


def pair_status(ci_run, web_run):
    statuses = (ci_run.get("status"), web_run.get("status"))
    conclusions = (ci_run.get("conclusion"), web_run.get("conclusion"))
    if any(status in PENDING_STATUSES for status in statuses):
        return ("in_progress" if "in_progress" in statuses else "queued"), None
    if all(status == "completed" for status in statuses):
        if all(conclusion == "success" for conclusion in conclusions):
            return "completed", "success"
        if "cancelled" in conclusions:
            return "completed", "cancelled"
        for conclusion in conclusions:
            if conclusion != "success":
                return "completed", conclusion
    for status in statuses:
        if status != "completed":
            return status, None
    return ci_run.get("status"), ci_run.get("conclusion")


def combine_baseline_pages(ci_unpacked, web_unpacked):
    all_jobs = list(ci_unpacked["jobs_by_id"].values()) + list(web_unpacked["jobs_by_id"].values())
    seen_ids = {}
    for job in all_jobs:
        if seen_ids.setdefault(job["id"], job) != job:
            raise CollectionError("conflicting job ID between paired CI and Web runs")
    if ci_unpacked["complete"] and web_unpacked["complete"]:
        return [{"total_count": len(seen_ids), "jobs": list(seen_ids.values())}]
    pages = list(ci_unpacked["pages"]) + list(web_unpacked["pages"])
    if ci_unpacked["total_count"] is not None and web_unpacked["total_count"] is not None:
        return [{"total_count": ci_unpacked["total_count"] + web_unpacked["total_count"],
                 "jobs": list(seen_ids.values())}]
    return pages


def annotate_export(raw, expected_regime=None):
    """Transform a raw exograph#924 export into the merged #180 comparison format."""
    if not isinstance(raw, dict):
        raise CollectionError("expected JSON object export")
    start, end = ci_usage.window(raw)
    repository = ci_usage.label(raw["repository"])
    ci_runs = raw.get("ci_runs")
    web_runs = raw.get("web_runs", [])
    if not isinstance(ci_runs, list) or not isinstance(web_runs, list):
        raise CollectionError("expected ci_runs and web_runs lists")

    pull_requests = raw.get("pull_requests", [])
    if not isinstance(pull_requests, list):
        raise CollectionError("expected pull_requests list")

    regime_arg = expected_regime or raw.get("regime") or "auto"
    if regime_arg not in ("auto", "baseline", "routed"):
        raise CollectionError("expected regime to be auto, baseline, or routed")

    default_workflow_id = None
    ci_wf = raw.get("ci_workflow")
    if isinstance(ci_wf, dict) and ci_wf.get("id") is not None:
        default_workflow_id = str(ci_usage.number(ci_wf["id"]))

    default_web_workflow_id = None
    web_wf = raw.get("web_workflow")
    if isinstance(web_wf, dict) and web_wf.get("id") is not None:
        default_web_workflow_id = str(ci_usage.number(web_wf["id"]))

    # Index in-window CI runs and determine per-run regime.
    in_window = []
    detected_regimes = set()
    ci_pair_counts = {}
    for run in ci_runs:
        requested = ci_usage.timestamp(run["requested_at"])
        if not start <= requested < end:
            continue
        rid = ci_usage.number(run["run_id"])
        ratt = ci_usage.number(run["run_attempt"])
        sha = ci_usage.label(run["head_sha"])
        unpacked = unpack_pages(run.get("pages", []), requested, rid, ratt, sha)
        run_regime = detect_run_regime(set(unpacked["by_name"]))
        if run_regime != "unknown":
            detected_regimes.add(run_regime)
        in_window.append((run, requested, unpacked, run_regime))
        if ratt == 1:
            key = (run.get("event"), run.get("head_branch"), sha)
            ci_pair_counts[key] = ci_pair_counts.get(key, 0) + 1

    mixed_window = False
    if regime_arg == "auto":
        if "mixed" in detected_regimes or {"baseline", "routed"} <= detected_regimes:
            mixed_window = True
            effective_regime = "mixed"
        elif detected_regimes == {"baseline"}:
            effective_regime = "baseline"
        elif detected_regimes == {"routed"}:
            effective_regime = "routed"
        else:
            effective_regime = "unknown"
    else:
        effective_regime = regime_arg

    # Validate and index companion Web runs by (event, head_branch, head_sha).
    parsed_web_runs = []
    web_first_by_key = {}
    web_any_by_key = {}
    for wrun in web_runs:
        wid = ci_usage.number(wrun["run_id"])
        watt = ci_usage.number(wrun["run_attempt"])
        wsha = ci_usage.label(wrun["head_sha"])
        wreq = ci_usage.timestamp(wrun["requested_at"])
        wunpacked = unpack_pages(wrun.get("pages", []), wreq, wid, watt, wsha)
        record = (wrun, wid, watt, wsha, wreq, wunpacked)
        parsed_web_runs.append(record)
        key = (wrun.get("event"), wrun.get("head_branch"), wsha)
        web_any_by_key.setdefault(key, []).append(record)
        if watt == 1:
            web_first_by_key.setdefault(key, []).append(record)

    attempts = []
    audit_runs = []
    merged_web_attempts = set()

    for run, requested, unpacked, run_regime in in_window:
        run_id = ci_usage.number(run["run_id"])
        run_attempt = ci_usage.number(run["run_attempt"])
        head_sha = ci_usage.label(run["head_sha"])
        wf_id = run.get("workflow_id")
        workflow = str(ci_usage.number(wf_id)) if wf_id is not None else default_workflow_id
        if workflow is None:
            workflow = ci_usage.label(run.get("workflow"))

        holdouts = []
        if mixed_window:
            holdouts.append("mixed_regime_window")
        elif run_regime == "mixed":
            holdouts.append("mixed_regime_in_window")
        elif effective_regime in ("baseline", "routed") and run_regime not in (effective_regime, "unknown"):
            holdouts.append("mixed_regime_in_window")

        if not unpacked["complete"]:
            holdouts.append("incomplete_job_pages")

        revision = classify_revision(run)
        if revision["holdout"]:
            holdouts.append(revision["holdout"])

        audit = {
            "run_id": run_id,
            "run_attempt": run_attempt,
            "detected_regime": run_regime,
            "observed_route": None,
            "revision_route": revision["path_route"],
            "classifier_fallback": False,
            "fallback_reason": None,
            "skip_reasons": {},
            "cancelled_matrix": None,
            "unexpected_jobs": [],
            "missing_jobs": [],
            "paired_web_run_id": None,
            "holdouts": [],
        }

        emit_pages = unpacked["pages"]
        emit_requested_at = run["requested_at"]
        emit_status = run.get("status")
        emit_conclusion = run.get("conclusion")
        emit_route = None
        emit_change_class = None
        emit_version = WORKFLOW_VERSION
        emit_required = []
        emit_classifiers = None

        if effective_regime == "routed" and run_regime == "routed":
            emit_classifiers = [CLASSIFIER_JOB]
            analysis = analyze_routed_jobs(unpacked)
            audit.update(
                observed_route=analysis["observed_route"],
                skip_reasons=analysis["skip_reasons"],
                cancelled_matrix=analysis["cancelled_matrix"],
                unexpected_jobs=analysis["unexpected_jobs"],
                missing_jobs=analysis["missing_jobs"],
            )
            holdouts.extend(analysis["holdouts"])
            observed_route = analysis["observed_route"]
            if observed_route is not None:
                emit_route = observed_route
                emit_required = sorted(ROUTE_SPECS[observed_route].selected | {AGGREGATE_JOB})
                trigger = revision["fallback_trigger"]
                if revision["status"] == "complete":
                    path_route = revision["path_route"]
                    if observed_route == "full" and (trigger is not None or path_route in ("editorial", "ui")):
                        audit["classifier_fallback"] = True
                        audit["fallback_reason"] = trigger or f"classifier_fell_back_from_{path_route}"
                        emit_change_class = f"{path_route}_fallback"
                    elif observed_route == path_route and trigger is None:
                        emit_change_class = path_route
                    else:
                        holdouts.append("observed_route_contradicts_revision")
                        emit_route = None
                        emit_change_class = None
                elif observed_route == "full" and trigger is not None:
                    # Preserve known event/base fallback visibility even when path diff is unavailable.
                    audit["classifier_fallback"] = True
                    audit["fallback_reason"] = trigger

        elif effective_regime == "baseline" and run_regime == "baseline":
            emit_classifiers = []
            key = (run.get("event"), run.get("head_branch"), head_sha)
            if run_attempt == 1:
                if ci_pair_counts.get(key, 0) > 1:
                    holdouts.append("ambiguous_ci_run_pairing")
                else:
                    candidates = web_first_by_key.get(key, [])
                    distinct_web_ids = {rec[1] for rec in candidates}
                    if not candidates:
                        if web_any_by_key.get(key):
                            holdouts.append("retried_or_missing_first_attempt_web_run")
                        else:
                            holdouts.append("missing_companion_web_run")
                    elif len(distinct_web_ids) > 1 or len(candidates) > 1:
                        holdouts.append("ambiguous_companion_web_run")
                    else:
                        web_run, web_id, web_att, _, web_requested, web_unpacked = candidates[0]
                        audit["paired_web_run_id"] = web_id
                        # Enforce both half-open window boundaries BEFORE merging Web execution.
                        if not (start <= web_requested < end):
                            holdouts.append("window_boundary_pair")
                        else:
                            merged_web_attempts.add((web_id, web_att))
                            if not web_unpacked["complete"]:
                                holdouts.append("incomplete_companion_web_jobs")
                            if web_unpacked["duplicate_names"] or unpacked["duplicate_names"]:
                                holdouts.append("duplicate_job_names")
                            ci_names = set(unpacked["by_name"])
                            web_names = set(web_unpacked["by_name"])
                            if ci_names & web_names:
                                holdouts.append("duplicate_job_names")
                            ci_unexpected = ci_names - BASELINE_CI_JOBS
                            web_unexpected = web_names - BASELINE_WEB_JOBS
                            ci_missing = BASELINE_CI_JOBS - ci_names
                            web_missing = BASELINE_WEB_JOBS - web_names
                            unexpected = sorted(ci_unexpected | web_unexpected)
                            missing = sorted(ci_missing | web_missing)
                            audit["unexpected_jobs"] = unexpected
                            audit["missing_jobs"] = missing
                            if unexpected:
                                holdouts.append("renamed_or_unknown_jobs")
                            if missing:
                                holdouts.append("missing_expected_jobs")

                            emit_pages = combine_baseline_pages(unpacked, web_unpacked)
                            emit_status, emit_conclusion = pair_status(run, web_run)
                            if web_requested < requested:
                                emit_requested_at = web_run["requested_at"]
                            emit_required = sorted(BASELINE_ALL_JOBS)
                            if revision["status"] == "complete":
                                path_route = revision["path_route"]
                                trigger = revision["fallback_trigger"]
                                if trigger is not None:
                                    audit["classifier_fallback"] = True
                                    audit["fallback_reason"] = trigger
                                    emit_route = "full"
                                    emit_change_class = f"{path_route}_fallback"
                                else:
                                    emit_route = path_route
                                    emit_change_class = path_route
                            elif revision["fallback_trigger"] is not None:
                                audit["classifier_fallback"] = True
                                audit["fallback_reason"] = revision["fallback_trigger"]
            else:
                holdouts.append("retry")
                emit_required = sorted(BASELINE_ALL_JOBS)
        else:
            if run_regime == "unknown" and unpacked["jobs_by_id"]:
                unexpected = sorted(set(unpacked["by_name"]) - (ROUTED_KNOWN_JOBS | BASELINE_ALL_JOBS))
                audit["unexpected_jobs"] = unexpected
                holdouts.append("renamed_or_unknown_jobs")
            if effective_regime == "routed":
                emit_classifiers = [CLASSIFIER_JOB]
            elif effective_regime == "baseline":
                emit_classifiers = []

        holdouts = sorted(set(holdouts))
        audit["holdouts"] = holdouts
        if holdouts:
            emit_version = None

        attempt = {
            "repository": repository,
            "workflow": workflow,
            "name": run.get("name", "CI"),
            "workflow_version": emit_version,
            "route": emit_route,
            "change_class": emit_change_class,
            "run_id": run_id,
            "run_attempt": run_attempt,
            "head_sha": head_sha,
            "pr": run.get("pr"),
            "requested_at": emit_requested_at,
            "status": emit_status,
            "conclusion": emit_conclusion,
            "required_checks": emit_required,
            "pages": emit_pages,
        }
        if emit_classifiers is not None:
            attempt["classifier_jobs"] = emit_classifiers
        attempts.append(attempt)
        audit_runs.append(audit)

    # Emit every unmerged in-window Web attempt (unpaired, ambiguous, or retry)
    # exactly once as an ineligible observation so observed runner and cancellation
    # totals never lose Web execution.
    unpaired_web_runs = set()
    standalone_web_attempts = []
    seen_standalone_audit = set()
    for wrun, wid, watt, wsha, wreq, wunpacked in parsed_web_runs:
        if not (start <= wreq < end):
            continue
        if (wid, watt) in merged_web_attempts:
            continue
        wf_id = wrun.get("workflow_id")
        w_workflow = str(ci_usage.number(wf_id)) if wf_id is not None else default_web_workflow_id
        if w_workflow is None:
            w_workflow = ci_usage.label(wrun.get("workflow", "web"))
        reason = "web_retry" if watt > 1 else "unpaired_web_run"
        if watt == 1:
            unpaired_web_runs.add(wid)
        if (wid, watt) not in seen_standalone_audit:
            seen_standalone_audit.add((wid, watt))
            standalone_web_attempts.append({"run_id": wid, "run_attempt": watt, "reason": reason})
        attempts.append({
            "repository": repository,
            "workflow": w_workflow,
            "name": wrun.get("name", "Web"),
            "workflow_version": None,
            "route": None,
            "change_class": None,
            "run_id": wid,
            "run_attempt": watt,
            "head_sha": wsha,
            "pr": wrun.get("pr"),
            "requested_at": wrun["requested_at"],
            "status": wrun.get("status"),
            "conclusion": wrun.get("conclusion"),
            "required_checks": [],
            "classifier_jobs": [],
            "pages": wunpacked["pages"],
        })

    annotated = {
        "start": raw["start"],
        "end": raw["end"],
        "complete": raw.get("complete") is True,
        "pull_requests": pull_requests,
        "attempts": attempts,
        "collector": {
            "format": RAW_FORMAT,
            "workflow_version": WORKFLOW_VERSION,
            "requested_regime": regime_arg,
            "effective_regime": effective_regime,
            "synthetic": bool(raw.get("synthetic", False)),
            "unpaired_web_runs": sorted(unpaired_web_runs),
            "standalone_web_attempts": standalone_web_attempts,
            "runs": audit_runs,
        },
    }
    return annotated


def gh_api_get(endpoint, runner=subprocess.run):
    """Execute one read-only ``gh api -X GET`` call with sanitized diagnostics."""
    if not endpoint.startswith("repos/"):
        raise CollectionError("endpoint outside repository scope")
    cmd = ["gh", "api", "-X", "GET", endpoint]
    try:
        proc = runner(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise CollectionError("gh CLI not found; cannot query GitHub API") from None
    except OSError:
        raise CollectionError("failed to launch gh CLI") from None
    if proc.returncode != 0:
        err = (proc.stderr or "").lower()
        if "401" in err or "authentication" in err or "not logged" in err:
            raise CollectionError("GitHub API access denied or unauthenticated (missing data)", code=401)
        if "403" in err and "rate limit" in err:
            raise CollectionError("GitHub API rate limit exceeded (missing data)", code=403)
        if "403" in err:
            raise CollectionError("GitHub API access forbidden (missing data)", code=403)
        if "404" in err:
            raise CollectionError("GitHub resource not found or inaccessible (missing data)", code=404)
        raise CollectionError("GitHub API request failed (missing data)")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise CollectionError("unexpected non-JSON response from gh CLI") from None


def paginate_list(base_endpoint, list_key, runner=subprocess.run, max_pages=20):
    """Fetch paginated REST collections and verify totals and distinct record counts."""
    sep = "&" if "?" in base_endpoint else "?"
    items = []
    pages = []
    reported_totals = set()
    distinct_ids = set()
    missing_total = False
    truncated = False

    for page_num in range(1, max_pages + 1):
        payload = gh_api_get(f"{base_endpoint}{sep}per_page=100&page={page_num}", runner=runner)
        if list_key is None:
            if not isinstance(payload, list):
                raise CollectionError("expected JSON list from GitHub API")
            batch = payload
            pages.append(batch)
            items.extend(batch)
            if len(batch) < 100:
                break
        else:
            if not isinstance(payload, dict) or not isinstance(payload.get(list_key), list):
                raise CollectionError("expected paginated object from GitHub API")
            batch = payload[list_key]
            total = payload.get("total_count")
            if type(total) is int and total >= 0:
                reported_totals.add(total)
            else:
                missing_total = True
            pages.append({"total_count": total if type(total) is int and total >= 0 else None,
                          list_key: batch})
            for entry in batch:
                if isinstance(entry, dict) and entry.get("id") is not None:
                    if entry["id"] in distinct_ids:
                        continue
                    distinct_ids.add(entry["id"])
                items.append(entry)
            expected = min(reported_totals) if len(reported_totals) == 1 and not missing_total else None
            if not batch or len(batch) < 100 or (expected is not None and len(items) >= expected):
                break
    else:
        truncated = True

    reported_total = None
    if list_key is not None:
        if missing_total or len(reported_totals) != 1:
            truncated = True
        else:
            reported_total = next(iter(reported_totals))
            observed_count = len(distinct_ids) if distinct_ids else len(items)
            if observed_count != reported_total or reported_total > GITHUB_RUN_SEARCH_CAP:
                truncated = True
    return items, pages, reported_total, truncated


def strip_raw_job(job):
    """Select only accounting fields; preserve absent vs null runner/steps evidence."""
    out = {
        "id": job["id"],
        "name": job["name"],
        "status": job.get("status"),
        "conclusion": job.get("conclusion"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"),
    }
    for key in ("run_id", "run_attempt", "head_sha"):
        if key in job:
            out[key] = job[key]
    if "runner_id" in job:
        out["runner_id"] = job["runner_id"]
    if "steps" in job:
        steps = job["steps"]
        if isinstance(steps, list):
            out["steps"] = [
                {"status": s.get("status"), "conclusion": s.get("conclusion")}
                for s in steps
            ]
        else:
            out["steps"] = None
    return out


def strip_file_entry(entry):
    return {
        key: entry[key]
        for key in ("filename", "previous_filename", "status")
        if entry.get(key) is not None
    }


def _fetch_commit_or_none(repo, sha, commit_cache, runner):
    if sha not in commit_cache:
        try:
            commit_cache[sha] = gh_api_get(f"repos/{repo}/commits/{sha}", runner=runner)
        except CollectionError as error:
            if error.code == 404:
                commit_cache[sha] = None
            else:
                raise
    return commit_cache[sha]


def _has_prior_main_push(repo, ci_workflow_id, sha, current_run_id, run_created_dt,
                         push_runs_by_sha, push_lookup_cache, runner):
    """Return True if sha had an earlier/matching push workflow run on main."""
    known = push_runs_by_sha.get(sha, [])
    if any(rid != current_run_id and created <= run_created_dt for rid, created in known):
        return True
    if sha not in push_lookup_cache:
        runs, _, _, _ = paginate_list(
            f"repos/{repo}/actions/workflows/{ci_workflow_id}/runs"
            f"?head_sha={quote(sha, safe='')}&event=push&branch=main",
            "workflow_runs", runner=runner, max_pages=2,
        )
        entries = []
        for item in runs:
            ts = parse_ts(item.get("created_at"))
            if ts is not None and isinstance(item.get("id"), int):
                entries.append((item["id"], ts))
        push_lookup_cache[sha] = entries
    return any(
        rid != current_run_id and created <= run_created_dt
        for rid, created in push_lookup_cache[sha]
    )


def fetch_revision_gh(repo, ci_workflow_id, run, commit_cache, pr_cache,
                      push_runs_by_sha, push_lookup_cache, runner=subprocess.run):
    """Fetch read-only changed-file metadata and verify push ranges before certifying."""
    event = run.get("event")
    head_sha = run.get("head_sha")
    head_branch = run.get("head_branch")
    run_id = run.get("id")
    run_created_dt = parse_ts(run.get("created_at"))

    if event == "push":
        commit = _fetch_commit_or_none(repo, head_sha, commit_cache, runner)
        if commit is None:
            return {
                "source": "commit", "head_sha": head_sha, "files": [],
                "files_complete": False, "push_range_verified": False,
            }
        parents = [p["sha"] for p in commit.get("parents", []) if isinstance(p, dict) and p.get("sha")]
        if not parents:
            return {
                "source": "commit", "base_sha": None, "head_sha": head_sha, "files": [],
                "files_complete": False, "push_range_verified": False,
            }
        first_parent = parents[0]
        if head_branch != "main" or run_created_dt is None:
            # Non-main pushes take the fallback path; do not fabricate a verified range.
            return {
                "source": "commit", "base_sha": first_parent, "head_sha": head_sha,
                "files": [], "files_complete": False, "push_range_verified": False,
            }

        # Verify whether first_parent was the previous main push tip (1-step push).
        if _has_prior_main_push(
            repo, ci_workflow_id, first_parent, run_id, run_created_dt,
            push_runs_by_sha, push_lookup_cache, runner,
        ):
            files = [strip_file_entry(f) for f in commit.get("files", [])]
            return {
                "source": "commit",
                "base_sha": first_parent,
                "head_sha": head_sha,
                "files": files,
                "files_complete": len(files) < COMMIT_FILE_CUTOFF,
                "push_range_verified": True,
            }

        # Multi-commit push check: walk back along first-parent history up to a small
        # bounded depth to locate the previous pushed tip and compare the full push range.
        cursor = first_parent
        prior_tip = None
        for _ in range(MAX_PUSH_PARENT_WALK):
            parent_commit = _fetch_commit_or_none(repo, cursor, commit_cache, runner)
            if parent_commit is None:
                break
            grandparents = [
                p["sha"] for p in parent_commit.get("parents", [])
                if isinstance(p, dict) and p.get("sha")
            ]
            if not grandparents:
                break
            candidate = grandparents[0]
            if _has_prior_main_push(
                repo, ci_workflow_id, candidate, run_id, run_created_dt,
                push_runs_by_sha, push_lookup_cache, runner,
            ):
                prior_tip = candidate
                break
            cursor = candidate

        if prior_tip is not None:
            try:
                comp = gh_api_get(
                    f"repos/{repo}/compare/{prior_tip}...{head_sha}", runner=runner
                )
            except CollectionError as error:
                if error.code == 404:
                    comp = None
                else:
                    raise
            if (isinstance(comp, dict)
                    and comp.get("status") == "ahead"
                    and (comp.get("merge_base_commit") or {}).get("sha") == prior_tip
                    and isinstance(comp.get("files"), list)):
                files = [strip_file_entry(f) for f in comp["files"]]
                return {
                    "source": "compare",
                    "base_sha": prior_tip,
                    "head_sha": head_sha,
                    "files": files,
                    "files_complete": len(files) < COMMIT_FILE_CUTOFF,
                    "push_range_verified": True,
                }

        return {
            "source": "commit",
            "base_sha": first_parent,
            "head_sha": head_sha,
            "files": [],
            "files_complete": False,
            "push_range_verified": False,
            "push_range_ambiguous": True,
        }

    if event == "pull_request":
        prs = [p["number"] for p in run.get("pull_requests", []) if isinstance(p, dict) and p.get("number")]
        if len(prs) != 1:
            return {"source": "pull_request", "head_sha": head_sha, "files": [], "files_complete": False}
        pr_num = prs[0]
        if pr_num not in pr_cache:
            try:
                pr_meta = gh_api_get(f"repos/{repo}/pulls/{pr_num}", runner=runner)
                pr_files, _, _, truncated = paginate_list(
                    f"repos/{repo}/pulls/{pr_num}/files", None, runner=runner, max_pages=30
                )
                pr_cache[pr_num] = (pr_meta, pr_files, truncated)
            except CollectionError as error:
                if error.code == 404:
                    pr_cache[pr_num] = None
                else:
                    raise
        if pr_cache[pr_num] is None:
            return {"source": "pull_request", "pr": pr_num, "head_sha": head_sha,
                    "files": [], "files_complete": False}
        pr_meta, pr_files, truncated = pr_cache[pr_num]
        pr_head_sha = (pr_meta.get("head") or {}).get("sha")
        pr_base_sha = (pr_meta.get("base") or {}).get("sha")
        changed_files = pr_meta.get("changed_files")
        files = [strip_file_entry(f) for f in pr_files]
        complete = (
            not truncated
            and pr_head_sha == head_sha
            and type(changed_files) is int
            and len(files) == changed_files
        )
        return {
            "source": "pull_request",
            "pr": pr_num,
            "base_sha": pr_base_sha,
            "head_sha": head_sha,
            "pr_head_sha": pr_head_sha,
            "changed_files": changed_files,
            "files": files,
            "files_complete": complete,
        }

    # For non-push, non-pull_request events (such as workflow_dispatch), do NOT
    # fabricate an empty complete diff; mark file evidence unavailable while
    # preserving the known event fallback trigger.
    return {
        "source": f"event:{event}",
        "head_sha": head_sha,
        "files": [],
        "files_complete": False,
    }


def is_confirmed_public_repo(repo_meta):
    if not isinstance(repo_meta, dict):
        return False
    visibility = repo_meta.get("visibility")
    vis_lower = visibility.lower() if isinstance(visibility, str) else ""
    private = repo_meta.get("private")
    if private is True:
        return False
    if vis_lower and vis_lower != "public":
        return False
    return private is False or vis_lower == "public"


def collect_gh(repo, start_str, end_str, regime="auto", ci_workflow="ci.yml",
               web_workflow="web.yml", event=None, branch=None,
               allow_private=False, runner=subprocess.run):
    """Opt-in read-only GitHub Actions collector for one bounded UTC window."""
    validate_repo(repo)
    start_dt, end_dt = ci_usage.window({"start": start_str, "end": end_str})
    if regime not in ("auto", "baseline", "routed"):
        raise CollectionError("expected regime to be auto, baseline, or routed")

    repo_meta = gh_api_get(f"repos/{repo}", runner=runner)
    if not is_confirmed_public_repo(repo_meta) and not allow_private:
        raise CollectionError(
            "repository visibility is not confirmed public; pass --allow-private only "
            "for authorized local exports kept outside version control"
        )

    ci_wf_meta = gh_api_get(f"repos/{repo}/actions/workflows/{quote(ci_workflow, safe='')}", runner=runner)
    query = f"created={quote(f'{start_str}..{end_str}', safe=':.-')}"
    if event:
        query += f"&event={quote(event, safe='')}"
    if branch:
        query += f"&branch={quote(branch, safe='')}"

    ci_list, _, _, ci_truncated = paginate_list(
        f"repos/{repo}/actions/workflows/{ci_wf_meta['id']}/runs?{query}",
        "workflow_runs", runner=runner, max_pages=10,
    )

    push_runs_by_sha = {}
    for run in ci_list:
        if run.get("event") == "push" and run.get("head_branch") == "main":
            ts = parse_ts(run.get("created_at"))
            if ts is not None and isinstance(run.get("id"), int) and isinstance(run.get("head_sha"), str):
                push_runs_by_sha.setdefault(run["head_sha"], []).append((run["id"], ts))

    commit_cache = {}
    pr_cache = {}
    push_lookup_cache = {}
    raw_ci_runs = []
    seen_prs = {}
    needed_keys = set()

    for run in ci_list:
        created = ci_usage.timestamp(run["created_at"])
        if not start_dt <= created < end_dt:
            continue
        rid = ci_usage.number(run["id"])
        max_attempt = ci_usage.number(run.get("run_attempt", 1))
        prs = [p["number"] for p in run.get("pull_requests", []) if isinstance(p, dict) and p.get("number")]
        pr_num = prs[0] if len(prs) == 1 else None
        revision = fetch_revision_gh(
            repo, ci_wf_meta["id"], run, commit_cache, pr_cache,
            push_runs_by_sha, push_lookup_cache, runner=runner,
        )
        if pr_num is not None and pr_cache.get(pr_num) is not None:
            pr_meta = pr_cache[pr_num][0]
            seen_prs[pr_num] = {
                "repository": repo,
                "number": pr_num,
                "state": pr_meta.get("state"),
                "merged_at": pr_meta.get("merged_at"),
            }
        needed_keys.add((run.get("event"), run.get("head_branch"), run.get("head_sha")))

        for attempt_num in range(1, max_attempt + 1):
            att_meta = gh_api_get(
                f"repos/{repo}/actions/runs/{rid}/attempts/{attempt_num}", runner=runner
            )
            _, job_pages, _, jobs_truncated = paginate_list(
                f"repos/{repo}/actions/runs/{rid}/attempts/{attempt_num}/jobs",
                "jobs", runner=runner, max_pages=10,
            )
            pages = [
                {"total_count": p["total_count"], "jobs": [strip_raw_job(j) for j in p["jobs"]]}
                for p in job_pages
            ]
            if jobs_truncated and pages:
                pages[-1]["total_count"] = None
            raw_ci_runs.append({
                "run_id": rid,
                "run_attempt": attempt_num,
                "workflow_id": ci_wf_meta["id"],
                "name": att_meta.get("name", ci_wf_meta.get("name", "CI")),
                "event": run.get("event"),
                "head_branch": run.get("head_branch"),
                "head_sha": run["head_sha"],
                "pr": pr_num,
                "requested_at": att_meta["created_at"],
                "status": att_meta.get("status"),
                "conclusion": att_meta.get("conclusion"),
                "pages": pages,
                "revision": revision,
            })

    web_wf_meta = None
    raw_web_runs = []
    web_truncated = False
    if regime in ("auto", "baseline") and web_workflow:
        try:
            web_wf_meta = gh_api_get(
                f"repos/{repo}/actions/workflows/{quote(web_workflow, safe='')}", runner=runner
            )
        except CollectionError as error:
            # Only treat an explicit 404 (absent workflow) as optional in auto mode;
            # propagate auth, forbidden, rate-limit, and transport failures.
            if regime == "auto" and error.code == 404:
                web_wf_meta = None
            else:
                raise

    if web_wf_meta is not None:
        w_start = format_utc(start_dt - timedelta(seconds=WEB_PAIR_MARGIN_S))
        w_end = format_utc(end_dt + timedelta(seconds=WEB_PAIR_MARGIN_S))
        w_query = f"created={quote(f'{w_start}..{w_end}', safe=':.-')}"
        if event:
            w_query += f"&event={quote(event, safe='')}"
        if branch:
            w_query += f"&branch={quote(branch, safe='')}"
        web_list, _, _, web_truncated = paginate_list(
            f"repos/{repo}/actions/workflows/{web_wf_meta['id']}/runs?{w_query}",
            "workflow_runs", runner=runner, max_pages=10,
        )
        for wrun in web_list:
            key = (wrun.get("event"), wrun.get("head_branch"), wrun.get("head_sha"))
            created = ci_usage.timestamp(wrun["created_at"])
            if key not in needed_keys and not (start_dt <= created < end_dt):
                continue
            wid = ci_usage.number(wrun["id"])
            w_max_attempt = ci_usage.number(wrun.get("run_attempt", 1))
            w_prs = [p["number"] for p in wrun.get("pull_requests", [])
                     if isinstance(p, dict) and p.get("number")]
            w_pr_num = w_prs[0] if len(w_prs) == 1 else None
            for attempt_num in range(1, w_max_attempt + 1):
                att_meta = gh_api_get(
                    f"repos/{repo}/actions/runs/{wid}/attempts/{attempt_num}", runner=runner
                )
                _, job_pages, _, jobs_truncated = paginate_list(
                    f"repos/{repo}/actions/runs/{wid}/attempts/{attempt_num}/jobs",
                    "jobs", runner=runner, max_pages=10,
                )
                pages = [
                    {"total_count": p["total_count"], "jobs": [strip_raw_job(j) for j in p["jobs"]]}
                    for p in job_pages
                ]
                if jobs_truncated and pages:
                    pages[-1]["total_count"] = None
                raw_web_runs.append({
                    "run_id": wid,
                    "run_attempt": attempt_num,
                    "workflow_id": web_wf_meta["id"],
                    "name": att_meta.get("name", web_wf_meta.get("name", "Web")),
                    "event": wrun.get("event"),
                    "head_branch": wrun.get("head_branch"),
                    "head_sha": wrun["head_sha"],
                    "pr": w_pr_num,
                    "requested_at": att_meta["created_at"],
                    "status": att_meta.get("status"),
                    "conclusion": att_meta.get("conclusion"),
                    "pages": pages,
                })

    return {
        "format": RAW_FORMAT,
        "repository": repo,
        "start": start_str,
        "end": end_str,
        "regime": regime,
        "complete": not (ci_truncated or web_truncated),
        "synthetic": False,
        "ci_workflow": {
            "id": ci_wf_meta["id"],
            "name": ci_wf_meta.get("name", "CI"),
            "path": ci_wf_meta.get("path", f".github/workflows/{ci_workflow}"),
        },
        "web_workflow": None if web_wf_meta is None else {
            "id": web_wf_meta["id"],
            "name": web_wf_meta.get("name", "Web"),
            "path": web_wf_meta.get("path", f".github/workflows/{web_workflow}"),
        },
        "pull_requests": [seen_prs[n] for n in sorted(seen_prs)],
        "ci_runs": raw_ci_runs,
        "web_runs": raw_web_runs,
    }


def print_collector_summary(label_name, annotated):
    info = annotated["collector"]
    source = "SYNTHETIC FIXTURE (not observed savings)" if info["synthetic"] else "collected window"
    print(f"{label_name} collector [{info['effective_regime']}, {source}]: "
          f"{len(info['runs'])} CI attempts in [{annotated['start']}, {annotated['end']})")
    for run in info["runs"]:
        parts = [f"run {run['run_id']}/{run['run_attempt']}",
                 f"regime={run['detected_regime']}"]
        if run["observed_route"]:
            parts.append(f"observed={run['observed_route']}")
        if run["revision_route"]:
            parts.append(f"revision={run['revision_route']}")
        if run["classifier_fallback"]:
            parts.append(f"fallback={run['fallback_reason']}")
        if run["paired_web_run_id"] is not None:
            parts.append(f"paired_web={run['paired_web_run_id']}")
        if run["cancelled_matrix"]:
            cm = run["cancelled_matrix"]
            parts.append(f"cancelled_matrix={cm['cancelled']}/{cm['expected']}")
        if run["skip_reasons"]:
            scoped = sum(1 for r in run["skip_reasons"].values() if r == "scoped_skip")
            other = len(run["skip_reasons"]) - scoped
            parts.append(f"skips={scoped}_scoped,{other}_other")
        if run["holdouts"]:
            parts.append("holdouts=" + ",".join(run["holdouts"]))
        print("  " + " | ".join(parts))
    if info.get("standalone_web_attempts"):
        extras = ", ".join(
            f"{item['run_id']}/{item['run_attempt']} ({item['reason']})"
            for item in info["standalone_web_attempts"]
        )
        print(f"  Standalone Web attempts preserved outside means: {extras}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--saved", type=Path, metavar="RAW_EXPORT",
                      help="annotate a saved raw export offline")
    mode.add_argument("--saved-compare", type=Path, nargs=2, metavar=("BEFORE_RAW", "AFTER_RAW"),
                      help="annotate two saved raw exports offline and run ci_usage comparison")
    mode.add_argument("--gh", action="store_true",
                      help="opt-in read-only GitHub Actions collection via gh api -X GET")

    parser.add_argument("--repo", help="owner/name for --gh collection")
    parser.add_argument("--start", help="inclusive UTC ISO start timestamp for --gh")
    parser.add_argument("--end", help="exclusive UTC ISO end timestamp for --gh")
    parser.add_argument("--regime", choices=("auto", "baseline", "routed"), default=None,
                        help="expected window regime (default: export value or auto)")
    parser.add_argument("--event", choices=("push", "pull_request"),
                        help="optional event filter for --gh")
    parser.add_argument("--branch", help="optional branch filter for --gh")
    parser.add_argument("--ci-workflow", default="ci.yml",
                        help="CI workflow filename for --gh (default: ci.yml)")
    parser.add_argument("--web-workflow", default="web.yml",
                        help="baseline companion Web workflow filename for --gh (default: web.yml)")
    parser.add_argument("--allow-private", action="store_true",
                        help="allow reading a non-public repo (keep local exports out of git)")
    parser.add_argument("--save-raw", type=Path,
                        help="write raw --gh export JSON to this path before annotating")
    parser.add_argument("-o", "--output", type=Path,
                        help="write annotated #180 export JSON to this path")
    parser.add_argument("--emit-dir", type=Path,
                        help="for --saved-compare, write before.json and after.json to this directory")
    parser.add_argument("--min-samples", type=int, default=1,
                        help="minimum eligible runs per side for --saved-compare (default: 1)")
    parser.add_argument("--json", action="store_true", help="emit JSON output")
    args = parser.parse_args()

    if args.min_samples < 1:
        parser.error("minimum samples must be at least 1")

    def load_json(path):
        return json.loads(path.read_text(encoding="utf-8"))

    try:
        if args.saved:
            annotated = annotate_export(load_json(args.saved), expected_regime=args.regime)
            payload = json.dumps(annotated, indent=2) + "\n"
            if args.output:
                args.output.write_text(payload, encoding="utf-8")
            else:
                sys.stdout.write(payload)
            return

        if args.saved_compare:
            if args.regime is not None:
                parser.error("--regime applies to --saved or --gh, not --saved-compare")
            before_raw, after_raw = map(load_json, args.saved_compare)
            before_ann = annotate_export(before_raw)
            after_ann = annotate_export(after_raw)
            if args.emit_dir:
                args.emit_dir.mkdir(parents=True, exist_ok=True)
                (args.emit_dir / "before.json").write_text(
                    json.dumps(before_ann, indent=2) + "\n", encoding="utf-8"
                )
                (args.emit_dir / "after.json").write_text(
                    json.dumps(after_ann, indent=2) + "\n", encoding="utf-8"
                )
            comparison = ci_usage.compare(before_ann, after_ann, min_samples=args.min_samples)
            if args.json:
                print(json.dumps({
                    "synthetic": before_ann["collector"]["synthetic"] or after_ann["collector"]["synthetic"],
                    "collector": {"before": before_ann["collector"], "after": after_ann["collector"]},
                    "comparison": comparison,
                }, indent=2))
            else:
                print_collector_summary("before", before_ann)
                print_collector_summary("after", after_ann)
                print()
                ci_usage.print_comparison(comparison)
            return

        if not (args.repo and args.start and args.end):
            parser.error("--gh requires --repo, --start, and --end")
        raw = collect_gh(
            repo=args.repo,
            start_str=args.start,
            end_str=args.end,
            regime=args.regime or "auto",
            ci_workflow=args.ci_workflow,
            web_workflow=args.web_workflow,
            event=args.event,
            branch=args.branch,
            allow_private=args.allow_private,
        )
        if args.save_raw:
            args.save_raw.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        annotated = annotate_export(raw, expected_regime=args.regime)
        payload = json.dumps(annotated, indent=2) + "\n"
        if args.output:
            args.output.write_text(payload, encoding="utf-8")
        else:
            sys.stdout.write(payload)
    except (CollectionError, ci_usage.ExportError) as error:
        parser.error(str(error))
    except (OSError, ValueError, KeyError, TypeError):
        parser.error("unreadable or malformed export, see README")


if __name__ == "__main__":
    main()
