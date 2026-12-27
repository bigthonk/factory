"""Collect and annotate bigthonk/exograph#924 workflow runs for ci_usage --compare.

Defaults to offline saved exports. Network reads via ``gh api -X GET`` happen only
when ``--gh`` is explicitly passed. Routes are derived from observed jobs, skip
reasons and verified revision diffs under the frozen exograph#924 rules—never
from PR titles.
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
PR_REF_PATTERN = re.compile(r"^refs/pull/(\d+)/merge$")
HTTP_STATUS_PATTERN = re.compile(r"\bhttp\s+(\d{3})\b", re.IGNORECASE)
COMMIT_FILE_CUTOFF = 300
GITHUB_RUN_SEARCH_CAP = 1000
WEB_PAIR_MARGIN_S = 300
PAIR_TRIGGER_WINDOW_S = 60
PUSH_EVENT_MATCH_WINDOW_S = 120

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


def is_valid_sha(value):
    return isinstance(value, str) and bool(SHA_PATTERN.fullmatch(value)) and value != "0" * 40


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
    run_pr = run.get("pr")
    revision = run.get("revision")

    if not isinstance(event, str) or not event.strip():
        return dict(status="missing", path_route=None, fallback_trigger=None,
                    holdout="missing_event")

    fallback_trigger = None
    ref_pr = None
    if event == "push":
        if ref is not None and head_branch is not None and ref != f"refs/heads/{head_branch}":
            return dict(status="mismatched", path_route=None, fallback_trigger=None,
                        holdout="mismatched_push_ref")
        if ref is not None:
            if ref != "refs/heads/main":
                fallback_trigger = "non_main_push"
        elif head_branch != "main":
            fallback_trigger = "non_main_push"
    elif event == "pull_request":
        if ref is not None:
            match = PR_REF_PATTERN.fullmatch(ref) if isinstance(ref, str) else None
            if match is None:
                return dict(status="mismatched", path_route=None,
                            fallback_trigger=fallback_trigger,
                            holdout="invalid_pr_ref")
            ref_pr = int(match.group(1))
    else:
        fallback_trigger = f"event:{event}"

    if not isinstance(revision, dict):
        return dict(status="missing", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="missing_or_partial_revision")

    # Bind revision metadata explicitly to the tested run's head_sha.
    rev_head_sha = revision.get("head_sha")
    if not isinstance(rev_head_sha, str) or rev_head_sha != head_sha:
        return dict(status="mismatched", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="mismatched_revision_head")

    # Bind all available PR identifiers against each other and require explicit revision.pr.
    if event == "pull_request":
        rev_pr = revision.get("pr")
        if run_pr is None:
            holdout = "mismatched_revision_pr" if (rev_pr is not None or ref_pr is not None) else "missing_pr_identity"
            return dict(status="mismatched", path_route=None,
                        fallback_trigger=fallback_trigger,
                        holdout=holdout)
        if type(run_pr) is not int or run_pr < 1:
            return dict(status="mismatched", path_route=None,
                        fallback_trigger=fallback_trigger,
                        holdout="mismatched_revision_pr")
        if type(rev_pr) is not int or rev_pr != run_pr:
            return dict(status="mismatched", path_route=None,
                        fallback_trigger=fallback_trigger,
                        holdout="mismatched_revision_pr")
        if ref_pr is not None and ref_pr != run_pr:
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
    if not is_valid_sha(head_sha):
        return dict(status="partial", path_route=None, fallback_trigger=fallback_trigger,
                    holdout="invalid_head_sha")

    if event == "pull_request":
        merge_parents = revision.get("merge_parents")
        if merge_parents is None:
            return dict(status="partial", path_route=None,
                        fallback_trigger=fallback_trigger,
                        holdout="unverified_pr_merge_snapshot")
        if ref is None:
            return dict(status="partial", path_route=None,
                        fallback_trigger=fallback_trigger,
                        holdout="missing_pr_ref")
        if not is_valid_sha(base_sha):
            return dict(status="partial", path_route=None,
                        fallback_trigger=fallback_trigger,
                        holdout="missing_or_invalid_pr_base")
        if (not isinstance(merge_parents, list)
                or len(merge_parents) != 2
                or not is_valid_sha(merge_parents[0])
                or not is_valid_sha(merge_parents[1])
                or merge_parents[1] != head_sha):
            return dict(status="mismatched", path_route=None,
                        fallback_trigger=fallback_trigger,
                        holdout="mismatched_merge_parent")
        if merge_parents[0] != base_sha:
            fallback_trigger = fallback_trigger or "stale_pr_base"
    elif event == "push" and fallback_trigger is None:
        if not is_valid_sha(base_sha):
            return dict(status="partial", path_route=None,
                        fallback_trigger=fallback_trigger,
                        holdout="missing_or_invalid_push_base")
    elif base_sha is not None and not is_valid_sha(base_sha):
        fallback_trigger = fallback_trigger or "invalid_base_sha"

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
    if event == "push" and fallback_trigger is None and base_sha == head_sha and paths:
        return dict(status="mismatched", path_route=None,
                    fallback_trigger=fallback_trigger,
                    holdout="contradictory_push_range")
    if not paths:
        return dict(status="complete", path_route="full",
                    fallback_trigger=fallback_trigger or "empty_diff",
                    holdout=None)

    return dict(status="complete", path_route=classify_paths(paths),
                fallback_trigger=fallback_trigger, holdout=None)


def normalize_job(job, requested_dt, expected_run_id, expected_run_attempt, expected_head_sha):
    """Validate job ownership (including explicit nulls) and normalize for ci_usage."""
    if not isinstance(job, dict):
        raise CollectionError("invalid job record")
    jid = ci_usage.number(job["id"])
    name = ci_usage.label(job["name"])

    if "run_id" in job:
        try:
            actual_run = ci_usage.number(job["run_id"])
        except ci_usage.ExportError:
            raise CollectionError("job does not belong to attempt") from None
        if actual_run != expected_run_id:
            raise CollectionError("job does not belong to attempt")
    if "run_attempt" in job:
        try:
            actual_attempt = ci_usage.number(job["run_attempt"])
        except ci_usage.ExportError:
            raise CollectionError("job does not belong to attempt") from None
        if actual_attempt != expected_run_attempt:
            raise CollectionError("job does not belong to attempt")
    if "head_sha" in job:
        if not isinstance(job["head_sha"], str) or job["head_sha"] != expected_head_sha:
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
    predates_request = False
    for job in jobs_by_id.values():
        name = job["name"]
        if name in by_name:
            duplicate_names.add(name)
        else:
            by_name[name] = job
        start_dt = parse_ts(job.get("started_at"))
        if start_dt is not None and requested_dt is not None and start_dt < requested_dt:
            predates_request = True

    return dict(
        jobs_by_id=jobs_by_id,
        by_name=by_name,
        duplicate_names=sorted(duplicate_names),
        pages=normalized_pages,
        total_count=expected_total if len(counts) == 1 and not missing_total else None,
        missing_jobs=missing,
        inconsistent=inconsistent,
        complete=complete,
        predates_request=predates_request,
    )


def detect_run_regime(job_names, run_attempt=1, first_attempt_regime=None):
    """Detect regime from strong workflow evidence without mislabeling partial retries."""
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
    if has_baseline_web:
        return "baseline"
    # On retries, shared jobs (COMMON_JOBS / FULL_ONLY_JOBS) can be rerun individually
    # in either workflow; inherit attempt 1's verified regime if available, else unknown.
    if run_attempt > 1:
        if first_attempt_regime in ("routed", "baseline"):
            return first_attempt_regime
        return "unknown"
    # In exograph#924, FULL_ONLY_JOBS depend on CI scope, so seeing them on attempt 1
    # without CI scope is genuine baseline evidence; seeing only COMMON_JOBS is ambiguous.
    if job_names & FULL_ONLY_JOBS:
        return "baseline"
    return "unknown"


def out_of_order(by_name, prerequisite, dependent):
    """Only compare executed jobs. Missing intervals are excluded by ci_usage."""
    first, second = by_name.get(prerequisite), by_name.get(dependent)
    if not first or not second or "skipped" in (first["conclusion"], second["conclusion"]):
        return False
    end = parse_ts(first.get("completed_at"))
    start = parse_ts(second.get("started_at"))
    return end is not None and start is not None and end > start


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
        started, finished = parse_ts(job.get("started_at")), parse_ts(job.get("completed_at"))
        if started and finished and started < finished:
            skip_reasons[name] = "unexpected_skip"
            holdouts.append("execution_on_skipped_job")
            continue
        if name in spec.scoped_skipped:
            skip_reasons[name] = "scoped_skip"
        elif route == "full" and name == DEMO_JOB and rust_stopped:
            skip_reasons[name] = "dependency_failed_or_cancelled"
        else:
            skip_reasons[name] = "unexpected_skip"
            holdouts.append("unexpected_skip")

    scope_dependents = ((FULL_ONLY_JOBS - {DEMO_JOB}) | {CONTENT_JOB, EDITORIAL_CHECKS_JOB}
                        | ROUTED_WEB_MATRIX_JOBS)
    if (any(out_of_order(by_name, CLASSIFIER_JOB, name) for name in scope_dependents)
            or out_of_order(by_name, RUST_JOB, DEMO_JOB)
            or any(out_of_order(by_name, name, AGGREGATE_JOB) for name in names - {AGGREGATE_JOB})):
        holdouts.append("impossible_job_timeline")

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


def baseline_pair_key(run, head_sha):
    """Return a pairing key only for co-triggered push or pull_request events."""
    event = run.get("event")
    branch = run.get("head_branch")
    if event == "push" and branch == "main":
        return ("push", None, branch, head_sha)
    if event == "pull_request":
        pr_num = run.get("pr")
        if type(pr_num) is int and pr_num >= 1:
            return ("pull_request", pr_num, branch, head_sha)
    return None


def deduplicate_raw_runs(runs, expected_workflow_id, label_kind):
    """Globally validate workflow/run/attempt identity and deduplicate replays before pairing."""
    run_identities = {}
    attempts = {}
    order = []
    for run in runs:
        if not isinstance(run, dict):
            raise CollectionError(f"invalid {label_kind} run record")
        rid = ci_usage.number(run["run_id"])
        ratt = ci_usage.number(run["run_attempt"])
        sha = ci_usage.label(run["head_sha"])
        req_dt = ci_usage.timestamp(run["requested_at"])
        wf_id = run.get("workflow_id")
        if "workflow_id" in run:
            workflow = str(ci_usage.number(wf_id))
        elif run.get("workflow") is not None:
            workflow = ci_usage.label(run["workflow"])
        elif expected_workflow_id is not None:
            workflow = expected_workflow_id
        else:
            workflow = ci_usage.label(label_kind)
        if expected_workflow_id is not None and workflow != expected_workflow_id:
            raise CollectionError(f"{label_kind} run workflow_id does not match declared workflow")
        pr_val = run.get("pr")
        if pr_val is not None:
            ci_usage.number(pr_val)
        run_identity = (workflow, sha, run.get("event"), run.get("head_branch"), pr_val)
        if run_identities.setdefault(rid, run_identity) != run_identity:
            raise CollectionError(f"conflicting {label_kind} run metadata")

        attempt_meta = (
            run_identity, req_dt, run.get("status"), run.get("conclusion"),
            run.get("ref"), run.get("revision"),
        )
        key = (rid, ratt)
        pages = run.get("pages", [])
        if not isinstance(pages, list):
            raise CollectionError("expected list of job pages")
        if key not in attempts:
            attempts[key] = (run, workflow, rid, ratt, sha, req_dt, attempt_meta, list(pages))
            order.append(key)
        else:
            prev_run, prev_wf, _, _, _, _, prev_meta, prev_pages = attempts[key]
            if prev_meta != attempt_meta:
                raise CollectionError(f"conflicting {label_kind} attempt")
            prev_pages.extend(pages)

    result = []
    for key in order:
        run, workflow, rid, ratt, sha, req_dt, _, combined_pages = attempts[key]
        unpacked = unpack_pages(combined_pages, req_dt, rid, ratt, sha)
        result.append((run, workflow, rid, ratt, sha, req_dt, unpacked))
    return result


def annotate_export(raw, expected_regime=None):
    """Transform a raw exograph#924 export into the merged #180 comparison format."""
    if not isinstance(raw, dict):
        raise CollectionError("expected JSON object export")
    if raw.get("format", RAW_FORMAT) != RAW_FORMAT:
        raise CollectionError("unsupported raw export format")
    start, end = ci_usage.window(raw)
    repository = ci_usage.label(raw["repository"])
    ci_runs = raw.get("ci_runs")
    web_runs_present = "web_runs" in raw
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

    if (default_workflow_id is not None
            and default_web_workflow_id is not None
            and default_workflow_id == default_web_workflow_id):
        raise CollectionError("conflicting CI and Web workflow IDs")

    # Globally validate & deduplicate CI and Web attempts BEFORE pairing indexes.
    parsed_ci_runs = deduplicate_raw_runs(ci_runs, default_workflow_id, "CI")
    parsed_web_runs = deduplicate_raw_runs(web_runs, default_web_workflow_id, "Web")
    if {rec[2] for rec in parsed_ci_runs} & {rec[2] for rec in parsed_web_runs}:
        raise CollectionError("conflicting run_id across CI and Web runs")
    ci_ids = {rec[1] for rec in parsed_ci_runs}
    web_ids = {rec[1] for rec in parsed_web_runs}
    if (ci_ids & web_ids or default_workflow_id in web_ids or default_web_workflow_id in ci_ids):
        raise CollectionError("conflicting CI and Web workflow IDs")

    # Determine first-attempt regimes first so partial retries can inherit them cleanly.
    first_attempt_regimes = {}
    for _, _, rid, ratt, _, _, unpacked in parsed_ci_runs:
        if ratt == 1:
            first_attempt_regimes[rid] = detect_run_regime(set(unpacked["by_name"]), run_attempt=1)

    in_window = []
    detected_regimes = set()
    ci_pair_counts = {}
    for run, workflow, rid, ratt, sha, requested, unpacked in parsed_ci_runs:
        if not start <= requested < end:
            continue
        run_regime = detect_run_regime(
            set(unpacked["by_name"]),
            run_attempt=ratt,
            first_attempt_regime=first_attempt_regimes.get(rid),
        )
        if run_regime != "unknown":
            detected_regimes.add(run_regime)
        in_window.append((run, workflow, rid, ratt, sha, requested, unpacked, run_regime))
        if ratt == 1:
            pkey = baseline_pair_key(run, sha)
            if pkey is not None:
                ci_pair_counts[pkey] = ci_pair_counts.get(pkey, 0) + 1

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

    # Index deduplicated companion Web runs by co-triggered pairing key.
    web_first_by_key = {}
    web_any_by_key = {}
    for record in parsed_web_runs:
        wrun, _, _, watt, wsha, _, _ = record
        pkey = baseline_pair_key(wrun, wsha)
        if pkey is not None:
            web_any_by_key.setdefault(pkey, []).append(record)
            if watt == 1:
                web_first_by_key.setdefault(pkey, []).append(record)

    attempts = []
    audit_runs = []
    merged_web_attempts = set()

    for run, workflow, run_id, run_attempt, head_sha, requested, unpacked, run_regime in in_window:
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
        emit_classifiers = [CLASSIFIER_JOB] if CLASSIFIER_JOB in unpacked["by_name"] else None

        if run_regime == "routed":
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
                    audit["classifier_fallback"] = True
                    audit["fallback_reason"] = trigger

        elif run_regime == "baseline":
            emit_classifiers = []
            if effective_regime == "baseline" and run_attempt == 1:
                pkey = baseline_pair_key(run, head_sha)
                if pkey is None:
                    if run.get("event") == "pull_request":
                        holdouts.append("missing_pr_identity")
                    else:
                        holdouts.append("unpairable_event")
                elif ci_pair_counts.get(pkey, 0) > 1:
                    holdouts.append("ambiguous_ci_run_pairing")
                else:
                    candidates = web_first_by_key.get(pkey, [])
                    distinct_web_ids = {rec[2] for rec in candidates}
                    if not candidates:
                        if web_any_by_key.get(pkey):
                            holdouts.append("retried_or_missing_first_attempt_web_run")
                        else:
                            holdouts.append("missing_companion_web_run")
                    elif len(distinct_web_ids) > 1 or len(candidates) > 1:
                        holdouts.append("ambiguous_companion_web_run")
                    else:
                        web_run, _, web_id, web_att, _, web_requested, web_unpacked = candidates[0]
                        if (web_id, web_att) in merged_web_attempts:
                            holdouts.append("ambiguous_companion_web_run")
                        else:
                            audit["paired_web_run_id"] = web_id
                            if not (start <= web_requested < end):
                                holdouts.append("window_boundary_pair")
                            elif abs((requested - web_requested).total_seconds()) > PAIR_TRIGGER_WINDOW_S:
                                holdouts.append("unrelated_trigger_time")
                            else:
                                merged_web_attempts.add((web_id, web_att))
                                if unpacked["predates_request"] or web_unpacked["predates_request"]:
                                    holdouts.append("job_predates_source_request")
                                if out_of_order(unpacked["by_name"], RUST_JOB, DEMO_JOB):
                                    holdouts.append("impossible_job_timeline")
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
            elif run_attempt != 1:
                holdouts.append("retry")
                emit_required = sorted(BASELINE_ALL_JOBS)
        else:
            if run_regime == "unknown" and unpacked["jobs_by_id"]:
                unexpected = sorted(set(unpacked["by_name"]) - (ROUTED_KNOWN_JOBS | BASELINE_ALL_JOBS))
                audit["unexpected_jobs"] = unexpected
                if unexpected:
                    holdouts.append("renamed_or_unknown_jobs")
            if emit_classifiers is None:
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

    # Emit every unmerged in-window Web attempt exactly once outside means.
    unpaired_web_runs = set()
    standalone_web_attempts = []
    for wrun, w_workflow, wid, watt, wsha, wreq, wunpacked in parsed_web_runs:
        if not (start <= wreq < end):
            continue
        if (wid, watt) in merged_web_attempts:
            continue
        reason = "web_retry" if watt > 1 else (
            "standalone_routed_web_run" if effective_regime == "routed" else "unpaired_web_run"
        )
        if watt == 1:
            unpaired_web_runs.add(wid)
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

    web_status = raw.get("web_inventory_status")
    effective_complete = raw.get("complete") is True
    if not web_runs_present and web_status in (None, "resolved"):
        web_status = "missing"
    if not web_runs_present or ("web_inventory_status" in raw and web_status != "resolved"):
        effective_complete = False

    collector_info = {
        "format": RAW_FORMAT,
        "workflow_version": WORKFLOW_VERSION,
        "requested_regime": regime_arg,
        "effective_regime": effective_regime,
        "synthetic": bool(raw.get("synthetic", False)),
        "unpaired_web_runs": sorted(unpaired_web_runs),
        "standalone_web_attempts": standalone_web_attempts,
        "runs": audit_runs,
    }
    for key in ("inventory_scope", "retry_lookback_hours"):
        if key in raw:
            collector_info[key] = raw[key]
    if web_status is not None:
        collector_info["web_inventory_status"] = web_status

    return {
        "start": raw["start"],
        "end": raw["end"],
        "complete": effective_complete,
        "pull_requests": pull_requests,
        "attempts": attempts,
        "collector": collector_info,
    }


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
        err = proc.stderr or ""
        err_lower = err.lower()
        match = HTTP_STATUS_PATTERN.search(err)
        status_code = int(match.group(1)) if match else None
        if status_code == 401 or "authentication" in err_lower or "not logged" in err_lower:
            raise CollectionError("GitHub API access denied or unauthenticated (missing data)", code=401)
        if status_code == 403 and "rate limit" in err_lower:
            raise CollectionError("GitHub API rate limit exceeded (missing data)", code=403)
        if status_code == 403:
            raise CollectionError("GitHub API access forbidden (missing data)", code=403)
        if status_code == 404:
            raise CollectionError("GitHub resource not found or inaccessible (missing data)", code=404)
        raise CollectionError("GitHub API request failed (missing data)", code=status_code)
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
    seen_by_id = {}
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
                    eid = entry["id"]
                    if eid in seen_by_id:
                        if seen_by_id[eid] != entry:
                            raise CollectionError("conflicting paginated record")
                        continue
                    seen_by_id[eid] = entry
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
            observed_count = len(seen_by_id) if seen_by_id else len(items)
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


def attempt_max_job_dt(pages):
    latest = None
    for page in pages:
        for job in page.get("jobs", []):
            for field in ("created_at", "started_at", "completed_at"):
                dt = parse_ts(job.get(field))
                if dt is not None and (latest is None or dt > latest):
                    latest = dt
    return latest


def resolve_attempt_requested_at(attempt_num, att_meta, prev_state, pages, listed_at):
    """Resolve retry request timestamp strictly after prior attempt; flag uncertain bounds."""
    created_str = att_meta.get("created_at")
    created_dt = parse_ts(created_str)
    run_started_str = att_meta.get("run_started_at")
    run_started_dt = parse_ts(run_started_str)

    if attempt_num == 1:
        # Use the same clock as the created= filter and PushEvent matching.
        return listed_at, False

    prev_created_dt, prev_started_dt, prev_max_dt = prev_state
    job_created = []
    job_started = []
    for page in pages:
        for job in page.get("jobs", []):
            c_str = job.get("created_at")
            c_dt = parse_ts(c_str)
            if c_dt is not None:
                job_created.append((c_dt, c_str))
            s_str = job.get("started_at")
            s_dt = parse_ts(s_str)
            if s_dt is not None:
                job_started.append((s_dt, s_str))
    job_created.sort(key=lambda pair: pair[0])
    job_started.sort(key=lambda pair: pair[0])
    min_created_dt, min_created_str = job_created[0] if job_created else (None, None)
    min_started_dt, min_started_str = job_started[0] if job_started else (None, None)
    all_job_dts = [dt for dt in (min_created_dt, min_started_dt) if dt is not None]
    min_any_job_dt = min(all_job_dts) if all_job_dts else None

    def after_prev(dt):
        if dt is None or prev_created_dt is None or dt <= prev_created_dt:
            return False
        if prev_started_dt is not None and dt <= prev_started_dt:
            return False
        if prev_max_dt is not None and dt <= prev_max_dt:
            return False
        return True

    # Case 1: attempt-specific workflow created_at strictly advanced past prior attempt.
    if after_prev(created_dt):
        if ((min_any_job_dt is not None and min_any_job_dt < created_dt)
                or (after_prev(run_started_dt) and run_started_dt < created_dt)):
            return created_str, True
        return created_str, False

    # Case 2: workflow created_at was retained from attempt 1.
    # Job creation timestamps are request-side evidence; execution starts are not.
    if after_prev(min_created_dt):
        if min_started_dt is not None and min_started_dt < min_created_dt:
            return min_created_str, True
        if after_prev(run_started_dt) and run_started_dt < min_created_dt:
            return run_started_str, True
        return min_created_str, False

    # Only execution-start evidence (run_started_at or job started_at) exists; a queued
    # retry could have been requested before a window boundary, so mark uncertain.
    exec_candidates = []
    if after_prev(run_started_dt):
        exec_candidates.append((run_started_dt, run_started_str))
    if after_prev(min_started_dt):
        exec_candidates.append((min_started_dt, min_started_str))
    if exec_candidates:
        exec_candidates.sort(key=lambda pair: pair[0])
        return exec_candidates[0][1], True

    return created_str, True


def fetch_push_events_gh(repo, runner=subprocess.run):
    """Fetch recent public PushEvents on refs/heads/main for direct before/head evidence."""
    events, _, _, _ = paginate_list(f"repos/{repo}/events", None, runner=runner, max_pages=3)
    records = []
    seen_event_ids = {}
    for idx, item in enumerate(events):
        if not isinstance(item, dict) or item.get("type") != "PushEvent":
            continue
        ev_id = item.get("id")
        if ev_id is not None:
            if ev_id in seen_event_ids:
                if seen_event_ids[ev_id] != item:
                    raise CollectionError("conflicting paginated event")
                continue
            seen_event_ids[ev_id] = item
        else:
            ev_id = f"idx-{idx}"
        payload = item.get("payload")
        if not isinstance(payload, dict) or payload.get("ref") != "refs/heads/main":
            continue
        head = payload.get("head")
        before = payload.get("before")
        created_dt = parse_ts(item.get("created_at"))
        if (isinstance(head, str) and isinstance(before, str)
                and SHA_PATTERN.fullmatch(head) and SHA_PATTERN.fullmatch(before)
                and created_dt is not None):
            records.append((ev_id, head, before, created_dt))
    return records


def match_push_events_bidirectional(main_push_runs, push_events):
    """Establish 1:1 uniqueness in both directions between main push runs and PushEvents."""
    run_to_events = {}
    event_to_runs = {}
    for rid, head_sha, created_dt in main_push_runs:
        matched = []
        for ev_id, ev_head, ev_before, ev_dt in push_events:
            if ev_head == head_sha and abs((created_dt - ev_dt).total_seconds()) <= PUSH_EVENT_MATCH_WINDOW_S:
                matched.append((ev_id, ev_before))
                event_to_runs.setdefault(ev_id, set()).add(rid)
        run_to_events[rid] = matched

    unique_before_by_run = {}
    for rid, matched in run_to_events.items():
        if len(matched) == 1:
            ev_id, ev_before = matched[0]
            if len(event_to_runs.get(ev_id, set())) == 1:
                unique_before_by_run[rid] = ev_before
    return unique_before_by_run


def fetch_revision_gh(repo, run, unique_push_befores, pr_cache, runner=subprocess.run):
    """Fetch revision evidence without fabricating unverified push ranges or PR snapshots."""
    event = run.get("event")
    head_sha = run.get("head_sha")
    head_branch = run.get("head_branch")
    run_id = run.get("id")

    if event == "push":
        if head_branch != "main":
            return {
                "source": "push_event", "head_sha": head_sha,
                "files": [], "files_complete": False, "push_range_verified": False,
            }
        before_sha = unique_push_befores.get(run_id)
        if before_sha is None:
            return {
                "source": "push_event", "head_sha": head_sha,
                "files": [], "files_complete": False,
                "push_range_verified": False, "push_range_ambiguous": True,
            }
        if before_sha == "0" * 40:
            return {
                "source": "push_event", "base_sha": before_sha, "head_sha": head_sha,
                "files": [], "files_complete": False, "push_range_verified": False,
            }
        try:
            comp = gh_api_get(f"repos/{repo}/compare/{before_sha}...{head_sha}", runner=runner)
        except CollectionError as error:
            if error.code == 404:
                comp = None
            else:
                raise
        if (isinstance(comp, dict)
                and comp.get("status") == "ahead"
                and (comp.get("merge_base_commit") or {}).get("sha") == before_sha
                and isinstance(comp.get("files"), list)):
            files = [strip_file_entry(f) for f in comp["files"]]
            return {
                "source": "push_event_compare",
                "base_sha": before_sha,
                "head_sha": head_sha,
                "files": files,
                "files_complete": len(files) < COMMIT_FILE_CUTOFF,
                "push_range_verified": True,
            }
        return {
            "source": "push_event_compare",
            "base_sha": before_sha,
            "head_sha": head_sha,
            "files": [],
            "files_complete": False,
            "push_range_verified": False,
            "push_range_ambiguous": True,
        }

    if event == "pull_request":
        prs = [p["number"] for p in run.get("pull_requests", [])
               if isinstance(p, dict) and isinstance(p.get("number"), int)]
        pr_num = prs[0] if len(prs) == 1 else None
        if pr_num is not None and pr_num not in pr_cache:
            try:
                pr_cache[pr_num] = gh_api_get(f"repos/{repo}/pulls/{pr_num}", runner=runner)
            except CollectionError as error:
                if error.code == 404:
                    pr_cache[pr_num] = None
                else:
                    raise
        pr_meta = pr_cache.get(pr_num) if pr_num is not None else None
        out = {
            "source": "pull_request",
            "head_sha": head_sha,
            "files": [],
            "files_complete": False,
        }
        if pr_num is not None:
            out["pr"] = pr_num
        if isinstance(pr_meta, dict):
            pr_head = (pr_meta.get("head") or {}).get("sha")
            if isinstance(pr_head, str):
                out["pr_head_sha"] = pr_head
        return out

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


def resolve_web_workflow_gh(repo, web_workflow, runner):
    """Resolve companion/standalone Web workflow, including renamed/historical lookup."""
    if not web_workflow or not str(web_workflow).strip():
        return None, "unavailable"
    try:
        wf = gh_api_get(f"repos/{repo}/actions/workflows/{quote(web_workflow, safe='')}", runner=runner)
        return wf, "resolved"
    except CollectionError as error:
        if error.code != 404:
            raise
    # Fallback: inspect repository workflow inventory for a historical/renamed Web workflow.
    workflows, _, _, truncated = paginate_list(
        f"repos/{repo}/actions/workflows", "workflows", runner=runner, max_pages=5
    )
    if truncated:
        return None, "unavailable"
    matches = [
        wf for wf in workflows
        if isinstance(wf, dict) and (
            wf.get("path") == f".github/workflows/{web_workflow}"
            or wf.get("name") == "Web"
        )
    ]
    if len(matches) == 1:
        return matches[0], "resolved"
    return None, "unavailable"


def validate_attempt(run, attempt, attempt_num, workflow_id):
    """Reject identity conflicts before reducing API responses to accounting fields."""
    if run.get("workflow_id", workflow_id) != workflow_id:
        raise CollectionError("unexpected workflow in run listing")
    expected = {"id": run["id"], "run_attempt": attempt_num,
                "workflow_id": workflow_id, "head_sha": run["head_sha"]}
    if any(key in attempt and attempt[key] != value for key, value in expected.items()):
        raise CollectionError("attempt does not match listed run")


def collect_gh(repo, start_str, end_str, regime="auto", ci_workflow="ci.yml",
               web_workflow="web.yml", event=None, branch=None,
               retry_lookback_hours=0, allow_private=False, runner=subprocess.run):
    """Opt-in read-only GitHub Actions collector for one bounded UTC window."""
    validate_repo(repo)
    for name in (ci_workflow, web_workflow):
        if name in (".", "..") or "/" in name or "\\" in name:
            raise CollectionError("expected a workflow filename or ID")
    start_dt, end_dt = ci_usage.window({"start": start_str, "end": end_str})
    if regime not in ("auto", "baseline", "routed"):
        raise CollectionError("expected regime to be auto, baseline, or routed")
    if type(retry_lookback_hours) is not int or retry_lookback_hours < 0:
        raise CollectionError("retry lookback hours must be a non-negative integer")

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

    # Optional lookback query to discover in-window retries of recently created prior runs.
    lookback_runs = []
    lookback_truncated = False
    if retry_lookback_hours > 0:
        lb_start = format_utc(start_dt - timedelta(hours=retry_lookback_hours))
        lb_query = f"created={quote(f'{lb_start}..{start_str}', safe=':.-')}"
        if event:
            lb_query += f"&event={quote(event, safe='')}"
        if branch:
            lb_query += f"&branch={quote(branch, safe='')}"
        lb_list, _, _, lookback_truncated = paginate_list(
            f"repos/{repo}/actions/workflows/{ci_wf_meta['id']}/runs?{lb_query}",
            "workflow_runs", runner=runner, max_pages=10,
        )
        seen_ids = {r.get("id") for r in ci_list}
        for r in lb_list:
            if r.get("id") in seen_ids:
                continue
            created = parse_ts(r.get("created_at"))
            updated = parse_ts(r.get("updated_at"))
            if (created is not None and created < start_dt
                    and ci_usage.number(r.get("run_attempt", 1)) > 1
                    and (updated is None or updated >= start_dt)):
                lookback_runs.append(r)

    main_push_runs = {}
    for run in ci_list:
        created = ci_usage.timestamp(run["created_at"])
        if start_dt <= created < end_dt and run.get("event") == "push" and run.get("head_branch") == "main":
            rid = ci_usage.number(run["id"])
            main_push_runs[rid] = (rid, run["head_sha"], created)

    push_ctx_truncated = False
    if main_push_runs:
        # A matching event can be 120s outside the window. A competing run can
        # be another 120s beyond the event, on either side of the window.
        margin = timedelta(seconds=2 * PUSH_EVENT_MATCH_WINDOW_S)
        m_start = format_utc(start_dt - margin)
        m_end = format_utc(end_dt + margin)
        boundary_runs, _, _, push_ctx_truncated = paginate_list(
            f"repos/{repo}/actions/workflows/{ci_wf_meta['id']}/runs"
            f"?created={quote(f'{m_start}..{m_end}', safe=':.-')}&event=push&branch=main",
            "workflow_runs", runner=runner, max_pages=10,
        )
        context = {}
        for run in boundary_runs:
            rid = ci_usage.number(run["id"])
            context[rid] = (rid, ci_usage.label(run["head_sha"]), ci_usage.timestamp(run["created_at"]))
        if any(context.get(rid) != record for rid, record in main_push_runs.items()):
            push_ctx_truncated = True
        if push_ctx_truncated:
            unique_push_befores = {}
        else:
            push_events = fetch_push_events_gh(repo, runner=runner)
            unique_push_befores = match_push_events_bidirectional(
                list(context.values()), push_events
            )
    else:
        unique_push_befores = {}

    pr_cache = {}
    raw_ci_runs = []
    seen_prs = {}
    needed_keys = set()
    uncertain_retry = False

    for run in [*ci_list, *lookback_runs]:
        created = ci_usage.timestamp(run["created_at"])
        is_lookback = created < start_dt
        if not is_lookback and not (start_dt <= created < end_dt):
            continue
        rid = ci_usage.number(run["id"])
        max_attempt = ci_usage.number(run.get("run_attempt", 1))
        prs = [p["number"] for p in run.get("pull_requests", [])
               if isinstance(p, dict) and isinstance(p.get("number"), int)]
        pr_num = prs[0] if len(prs) == 1 else None
        revision = None if is_lookback else fetch_revision_gh(
            repo, run, unique_push_befores, pr_cache, runner=runner
        )
        if not is_lookback and pr_num is not None and isinstance(pr_cache.get(pr_num), dict):
            pr_meta = pr_cache[pr_num]
            seen_prs[pr_num] = {
                "repository": repo,
                "number": pr_num,
                "state": pr_meta.get("state"),
                "merged_at": pr_meta.get("merged_at"),
            }
        if not is_lookback:
            pkey = baseline_pair_key(
                {"event": run.get("event"), "head_branch": run.get("head_branch"), "pr": pr_num},
                run["head_sha"],
            )
            if pkey is not None:
                needed_keys.add(pkey)

        prev_state = None
        for attempt_num in range(1, max_attempt + 1):
            att_meta = gh_api_get(
                f"repos/{repo}/actions/runs/{rid}/attempts/{attempt_num}", runner=runner
            )
            validate_attempt(run, att_meta, attempt_num, ci_wf_meta["id"])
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
            att_req, retry_uncertain = resolve_attempt_requested_at(
                attempt_num, att_meta, prev_state, pages, run["created_at"]
            )
            if retry_uncertain:
                uncertain_retry = True
            prev_state = (
                parse_ts(att_req) or parse_ts(att_meta.get("created_at")),
                parse_ts(att_meta.get("run_started_at")),
                attempt_max_job_dt(pages),
            )
            if is_lookback and attempt_num == 1:
                continue
            raw_ci_runs.append({
                "run_id": rid,
                "run_attempt": attempt_num,
                "workflow_id": ci_wf_meta["id"],
                "name": att_meta.get("name", ci_wf_meta.get("name", "CI")),
                "event": run.get("event"),
                "head_branch": run.get("head_branch"),
                "head_sha": run["head_sha"],
                "pr": pr_num,
                "requested_at": att_req,
                "status": att_meta.get("status"),
                "conclusion": att_meta.get("conclusion"),
                "pages": pages,
                "revision": revision,
            })

    web_wf_meta, web_inventory_status = resolve_web_workflow_gh(repo, web_workflow, runner=runner)
    raw_web_runs = []
    web_truncated = False

    if web_wf_meta is not None:
        lookback_s = max(
            WEB_PAIR_MARGIN_S if regime in ("auto", "baseline") else 0,
            retry_lookback_hours * 3600,
        )
        w_start = format_utc(start_dt - timedelta(seconds=lookback_s)) if lookback_s else start_str
        w_end = (
            format_utc(end_dt + timedelta(seconds=WEB_PAIR_MARGIN_S))
            if regime in ("auto", "baseline")
            else end_str
        )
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
            if wrun.get("event") == "workflow_call":
                continue
            w_prs = [p["number"] for p in wrun.get("pull_requests", [])
                     if isinstance(p, dict) and isinstance(p.get("number"), int)]
            w_pr_num = w_prs[0] if len(w_prs) == 1 else None
            wkey = baseline_pair_key(
                {"event": wrun.get("event"), "head_branch": wrun.get("head_branch"), "pr": w_pr_num},
                wrun["head_sha"],
            )
            created = ci_usage.timestamp(wrun["created_at"])
            updated = parse_ts(wrun.get("updated_at"))
            w_max_attempt = ci_usage.number(wrun.get("run_attempt", 1))
            is_web_lookback = (
                retry_lookback_hours > 0
                and created < start_dt
                and w_max_attempt > 1
                and (updated is None or updated >= start_dt)
            )
            if wkey not in needed_keys and not (start_dt <= created < end_dt) and not is_web_lookback:
                continue
            wid = ci_usage.number(wrun["id"])
            w_prev_state = None
            for attempt_num in range(1, w_max_attempt + 1):
                att_meta = gh_api_get(
                    f"repos/{repo}/actions/runs/{wid}/attempts/{attempt_num}", runner=runner
                )
                validate_attempt(wrun, att_meta, attempt_num, web_wf_meta["id"])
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
                att_req, retry_uncertain = resolve_attempt_requested_at(
                    attempt_num, att_meta, w_prev_state, pages, wrun["created_at"]
                )
                if retry_uncertain:
                    uncertain_retry = True
                w_prev_state = (
                    parse_ts(att_req) or parse_ts(att_meta.get("created_at")),
                    parse_ts(att_meta.get("run_started_at")),
                    attempt_max_job_dt(pages),
                )
                if is_web_lookback and attempt_num == 1 and wkey not in needed_keys:
                    continue
                raw_web_runs.append({
                    "run_id": wid,
                    "run_attempt": attempt_num,
                    "workflow_id": web_wf_meta["id"],
                    "name": att_meta.get("name", web_wf_meta.get("name", "Web")),
                    "event": wrun.get("event"),
                    "head_branch": wrun.get("head_branch"),
                    "head_sha": wrun["head_sha"],
                    "pr": w_pr_num,
                    "requested_at": att_req,
                    "status": att_meta.get("status"),
                    "conclusion": att_meta.get("conclusion"),
                    "pages": pages,
                })

    inventory_scope = (
        f"created_in_window_plus_{retry_lookback_hours}h_retry_lookback"
        if retry_lookback_hours > 0
        else "created_in_window_only"
    )
    complete = not (
        ci_truncated
        or push_ctx_truncated
        or lookback_truncated
        or web_truncated
        or uncertain_retry
        or web_inventory_status != "resolved"
    )

    return {
        "format": RAW_FORMAT,
        "repository": repo,
        "start": start_str,
        "end": end_str,
        "regime": regime,
        "complete": complete,
        "inventory_scope": inventory_scope,
        "retry_lookback_hours": retry_lookback_hours,
        "web_inventory_status": web_inventory_status,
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
    if not annotated["complete"]:
        print("  Incomplete inventory. All attempts excluded from modeled savings.")
    if info.get("inventory_scope"):
        print(f"  Inventory scope: {info['inventory_scope']} "
              f"(web_inventory={info.get('web_inventory_status', 'unknown')}; "
              "retries of runs created before the lookback boundary are outside GitHub's created= filter)")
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
                        help="companion/standalone Web workflow filename for --gh (default: web.yml)")
    parser.add_argument("--retry-lookback-hours", type=int, default=0,
                        help="hours before --start to scan for in-window retries of older runs (default: 0)")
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
    if args.retry_lookback_hours < 0:
        parser.error("retry lookback hours must be at least 0")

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
            retry_lookback_hours=args.retry_lookback_hours,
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
