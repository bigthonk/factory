"""Strict validation, freshness checks and access-boundary guards for pre-PR exports."""
import json
import re

from dispatcher import plan as dispatch
from metrics.scorecard import scorecard
from workers import leases as worker_leases

SOURCES = ("assignments", "leases", "progress", "checks", "prs")
STAGES = ("intake", "investigating", "implementing", "building", "testing", "preparing_pr")
DEFAULT_MAX_SOURCE_AGE = 5
DEFAULT_LEASE_TTL = worker_leases.LEASE_MINUTES
DEFAULT_BASELINES = {
    "intake": {"warn_minutes": 10, "stall_minutes": 20},
    "investigating": {"warn_minutes": 25, "stall_minutes": 45},
    "implementing": {"warn_minutes": 30, "stall_minutes": 60},
    "building": {"warn_minutes": 40, "stall_minutes": 75},
    "testing": {"warn_minutes": 30, "stall_minutes": 60},
    "preparing_pr": {"warn_minutes": 15, "stall_minutes": 30},
}

REPO_RE = re.compile(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*")
ISSUE_RE = re.compile(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*#[1-9][0-9]*")

ASSIGNMENT_KINDS = {
    "queued": ((), ()),
    "reopened": ((), ()),
    "assigned": (("attempt", "worker"), ("slot", "reason")),
    "reassigned": (("attempt", "worker"), ("from_attempt", "slot", "reason")),
    "released": (("attempt",), ("reason",)),
    "completed": ((), ("attempt",)),
}
RELEASE_REASONS = ("completed", "reclaimed", "cancelled", "abandoned", "pr_opened", "reassigned")
LEASE_KINDS = ("claimed", "heartbeat", "expired", "released", "completed", "cancelled")
PROGRESS_KINDS = (
    "stage_entered", "edit", "commit", "build_started", "build_finished",
    "branch_pushed", "status_ping",
)
BUILD_OUTCOMES = ("passed", "failed")
CHECK_KINDS = ("started", "passed", "failed", "cancelled")
PR_KINDS = ("opened", "updated", "closed", "merged", "unidentified_link")
LINK_STRENGTHS = ("confirmed", "stated", "uncertain", "missing")


class PrePrError(ValueError):
    """Controlled validation error that avoids echoing sensitive payloads or repository names."""


def _reject_constant(name):
    raise PrePrError("invalid JSON constant")


def parse_json(text):
    try:
        return json.loads(text, object_pairs_hook=dispatch.unique, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise PrePrError("malformed JSON export") from exc


def require_fields(row, where, required, optional=()):
    if not isinstance(row, dict):
        raise PrePrError(f"{where}: expected an object")
    missing = sorted(set(required) - set(row))
    unknown = sorted(set(row) - set(required) - set(optional))
    if missing or unknown:
        raise PrePrError(f"{where}: missing or unexpected fields")


def require_int(value, where, minimum=0):
    try:
        return dispatch.integer(value, where, minimum)
    except ValueError as exc:
        raise PrePrError(str(exc)) from exc


def require_bool(value, where):
    if type(value) is not bool:
        raise PrePrError(f"{where}: expected a boolean")
    return value


def require_name(value, where):
    if not scorecard.is_name(value):
        raise PrePrError(f"{where}: expected a plain identifier")
    return value


def require_repo(value, where):
    if not isinstance(value, str) or REPO_RE.fullmatch(value) is None:
        raise PrePrError(f"{where}: expected lowercase owner/repo")
    return value


def require_issue(value, where, repos):
    if not isinstance(value, str) or ISSUE_RE.fullmatch(value) is None:
        raise PrePrError(f"{where}: expected canonical owner/repo#number")
    repo = value.split("#", 1)[0]
    if repo not in repos:
        raise PrePrError(f"{where}: issue outside authorized repositories")
    return value, repo


def _validate_baselines(raw):
    baselines = {stage: dict(limits) for stage, limits in DEFAULT_BASELINES.items()}
    if raw is None:
        return baselines
    if not isinstance(raw, dict):
        raise PrePrError("baselines: expected an object")
    unknown = sorted(set(raw) - set(STAGES))
    if unknown:
        raise PrePrError("baselines: unknown stage name")
    for stage, row in raw.items():
        require_fields(row, f"baselines.{stage}", ("warn_minutes", "stall_minutes"))
        warn = require_int(row["warn_minutes"], f"baselines.{stage}.warn_minutes", 1)
        stall = require_int(row["stall_minutes"], f"baselines.{stage}.stall_minutes", warn)
        baselines[stage] = {"warn_minutes": warn, "stall_minutes": stall}
    return baselines


def _validate_observed(raw, repos, streams, now, max_age):
    require_fields(raw, "observed", SOURCES)
    health = {repo: {} for repo in repos}
    obs_minutes = {repo: {} for repo in repos}

    for source in SOURCES:
        entry = raw[source]
        stream_is_null = streams[source] is None
        if isinstance(entry, dict):
            if set(entry) != set(repos):
                raise PrePrError(f"observed.{source}: must match authorized repositories exactly")
            per_repo = entry
        elif entry is None or entry == "denied" or type(entry) is int:
            per_repo = {repo: entry for repo in repos}
        else:
            raise PrePrError(f"observed.{source}: expected integer minute, null, 'denied', or per-repo map")

        for repo in repos:
            value = per_repo[repo]
            if value == "denied":
                obs_minutes[repo][source] = "denied"
                health[repo][source] = {"status": "denied", "observed_minute": None, "age_minutes": None}
            elif value is None:
                obs_minutes[repo][source] = None
                health[repo][source] = {"status": "missing", "observed_minute": None, "age_minutes": None}
            elif type(value) is int and value >= 0:
                if stream_is_null:
                    raise PrePrError(f"observed.{source}: stream is null but timestamp was supplied")
                age = now - value
                if age < 0:
                    status = "future"
                elif age > max_age:
                    status = "stale"
                else:
                    status = "fresh"
                obs_minutes[repo][source] = value
                health[repo][source] = {"status": status, "observed_minute": value, "age_minutes": age}
            else:
                # Never interpolate repo names into error messages (preserves --repo boundary).
                raise PrePrError(f"observed.{source}: invalid observation marker")
    return health, obs_minutes


def _signature(value):
    """Type-preserving structural signature so 1 and True never compare equal."""
    if isinstance(value, dict):
        return ("dict", tuple((k, _signature(v)) for k, v in sorted(value.items())))
    if isinstance(value, list):
        return ("list", tuple(_signature(v) for v in value))
    return (type(value).__name__, value)


def _dedupe_stream(rows, source, repos):
    if rows is None:
        return [], {repo: 0 for repo in repos}
    if not isinstance(rows, list):
        raise PrePrError(f"{source}: expected a list or null")
    seen = {}
    unique_rows = []
    dup_by_repo = {repo: 0 for repo in repos}
    repo_set = set(repos)
    for idx, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise PrePrError(f"{source}[{idx}]: expected an object")
        event_id = require_name(row.get("id"), f"{source}[{idx}].id")
        if event_id in seen:
            if seen[event_id] != row or _signature(seen[event_id]) != _signature(row):
                raise PrePrError(f"{source}[{idx}]: conflicting event ID")
            if source == "prs":
                repo = require_repo(row.get("repo"), f"{source}[{idx}].repo")
            else:
                _, repo = require_issue(row.get("issue"), f"{source}[{idx}].issue", repo_set)
            if repo not in dup_by_repo:
                raise PrePrError(f"{source}[{idx}]: repository outside authorized repositories")
            dup_by_repo[repo] += 1
            continue
        seen[event_id] = row
        unique_rows.append((idx, row))
    return unique_rows, dup_by_repo


def _check_boundary_and_window(source, idx, repo, minute, obs_minutes):
    marker = obs_minutes[repo][source]
    if marker == "denied":
        raise PrePrError(f"{source}[{idx}]: event supplied for access-denied repository")
    if type(marker) is int and minute > marker:
        raise PrePrError(f"{source}[{idx}]: event minute exceeds observed minute")


def _validate_assignments(rows, repos, obs_minutes):
    out = []
    for idx, row in rows:
        kind = row.get("kind")
        if not isinstance(kind, str) or kind not in ASSIGNMENT_KINDS:
            raise PrePrError(f"assignments[{idx}]: invalid kind")
        req, opt = ASSIGNMENT_KINDS[kind]
        require_fields(row, f"assignments[{idx}]", ("id", "issue", "minute", "kind", *req), opt)
        require_name(row["id"], f"assignments[{idx}].id")
        issue, repo = require_issue(row["issue"], f"assignments[{idx}].issue", repos)
        minute = require_int(row["minute"], f"assignments[{idx}].minute")
        _check_boundary_and_window("assignments", idx, repo, minute, obs_minutes)
        clean = {"id": row["id"], "issue": issue, "repo": repo, "minute": minute, "kind": kind}
        for field in ("attempt", "worker", "slot", "from_attempt"):
            if field in row:
                clean[field] = require_name(row[field], f"assignments[{idx}].{field}")
        if "reason" in row:
            if kind == "released":
                if not isinstance(row["reason"], str) or row["reason"] not in RELEASE_REASONS:
                    raise PrePrError(f"assignments[{idx}].reason: invalid release reason")
                clean["reason"] = row["reason"]
            else:
                clean["reason"] = require_name(row["reason"], f"assignments[{idx}].reason")
        if kind in ("assigned", "reassigned") and "slot" not in clean:
            clean["slot"] = clean["worker"]
        out.append((minute, idx, clean))
    out.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in out]


def _validate_leases(rows, repos, obs_minutes, lease_ttl):
    out = []
    for idx, row in rows:
        kind = row.get("kind")
        if not isinstance(kind, str) or kind not in LEASE_KINDS:
            raise PrePrError(f"leases[{idx}]: invalid kind")
        opt = ("expires_minute", "time_known") if kind in ("claimed", "heartbeat") else ("time_known",)
        require_fields(row, f"leases[{idx}]", ("id", "issue", "minute", "kind", "attempt", "worker"), opt)
        require_name(row["id"], f"leases[{idx}].id")
        issue, repo = require_issue(row["issue"], f"leases[{idx}].issue", repos)
        minute = require_int(row["minute"], f"leases[{idx}].minute")
        _check_boundary_and_window("leases", idx, repo, minute, obs_minutes)
        attempt = require_name(row["attempt"], f"leases[{idx}].attempt")
        worker = require_name(row["worker"], f"leases[{idx}].worker")
        time_known = require_bool(row.get("time_known", True), f"leases[{idx}].time_known")
        clean = {
            "id": row["id"], "issue": issue, "repo": repo, "minute": minute,
            "kind": kind, "attempt": attempt, "worker": worker, "time_known": time_known,
        }
        if kind in ("claimed", "heartbeat"):
            if "expires_minute" in row:
                expires = require_int(row["expires_minute"], f"leases[{idx}].expires_minute", minute)
            else:
                expires = minute + lease_ttl
            clean["expires_minute"] = expires
        out.append((minute, idx, clean))
    out.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in out]


def _validate_progress(rows, repos, obs_minutes):
    out = []
    for idx, row in rows:
        kind = row.get("kind")
        if not isinstance(kind, str) or kind not in PROGRESS_KINDS:
            raise PrePrError(f"progress[{idx}]: invalid kind")
        opt = ()
        if kind == "commit":
            opt = ("revision",)
        elif kind == "build_finished":
            opt = ("outcome",)
        require_fields(row, f"progress[{idx}]", ("id", "issue", "minute", "attempt", "stage", "kind"), opt)
        require_name(row["id"], f"progress[{idx}].id")
        issue, repo = require_issue(row["issue"], f"progress[{idx}].issue", repos)
        minute = require_int(row["minute"], f"progress[{idx}].minute")
        _check_boundary_and_window("progress", idx, repo, minute, obs_minutes)
        attempt = require_name(row["attempt"], f"progress[{idx}].attempt")
        stage = row["stage"]
        if not isinstance(stage, str) or stage not in STAGES:
            raise PrePrError(f"progress[{idx}].stage: invalid stage")
        clean = {
            "id": row["id"], "issue": issue, "repo": repo, "minute": minute,
            "attempt": attempt, "stage": stage, "kind": kind,
        }
        if "revision" in row:
            clean["revision"] = require_name(row["revision"], f"progress[{idx}].revision")
        if "outcome" in row:
            if not isinstance(row["outcome"], str) or row["outcome"] not in BUILD_OUTCOMES:
                raise PrePrError(f"progress[{idx}].outcome: invalid build outcome")
            clean["outcome"] = row["outcome"]
        out.append((minute, idx, clean))
    out.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in out]


def _validate_checks(rows, repos, obs_minutes):
    out = []
    for idx, row in rows:
        kind = row.get("kind")
        if not isinstance(kind, str) or kind not in CHECK_KINDS:
            raise PrePrError(f"checks[{idx}]: invalid kind")
        require_fields(row, f"checks[{idx}]", ("id", "issue", "minute", "kind"),
                       ("attempt", "name", "revision", "time_known"))
        require_name(row["id"], f"checks[{idx}].id")
        issue, repo = require_issue(row["issue"], f"checks[{idx}].issue", repos)
        minute = require_int(row["minute"], f"checks[{idx}].minute")
        _check_boundary_and_window("checks", idx, repo, minute, obs_minutes)
        time_known = require_bool(row.get("time_known", True), f"checks[{idx}].time_known")
        clean = {
            "id": row["id"], "issue": issue, "repo": repo, "minute": minute, "kind": kind,
            "name": require_name(row.get("name", "default"), f"checks[{idx}].name"),
            "time_known": time_known,
        }
        for field in ("attempt", "revision"):
            if field in row:
                clean[field] = require_name(row[field], f"checks[{idx}].{field}")
        out.append((minute, idx, clean))
    out.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in out]


def _validate_prs(rows, repos, obs_minutes):
    out = []
    for idx, row in rows:
        kind = row.get("kind")
        if not isinstance(kind, str) or kind not in PR_KINDS:
            raise PrePrError(f"prs[{idx}]: invalid kind")
        require_fields(
            row, f"prs[{idx}]", ("id", "repo", "pr", "minute", "kind"),
            ("issue", "link_strength", "attempt", "worker", "mentions", "time_known"),
        )
        require_name(row["id"], f"prs[{idx}].id")
        repo = require_repo(row["repo"], f"prs[{idx}].repo")
        if repo not in repos:
            raise PrePrError(f"prs[{idx}]: repository outside authorized repositories")
        if kind == "unidentified_link":
            if row["pr"] is not None:
                raise PrePrError(f"prs[{idx}].pr: unidentified_link must set pr to null")
            pr_num = None
        else:
            pr_num = require_int(row["pr"], f"prs[{idx}].pr", 1)
        minute = require_int(row["minute"], f"prs[{idx}].minute")
        _check_boundary_and_window("prs", idx, repo, minute, obs_minutes)
        time_known = require_bool(row.get("time_known", True), f"prs[{idx}].time_known")

        issue = row.get("issue")
        if kind == "unidentified_link" and issue is None:
            raise PrePrError(f"prs[{idx}].issue: unidentified_link requires issue")
        if issue is not None:
            issue, issue_repo = require_issue(issue, f"prs[{idx}].issue", repos)
            if issue_repo != repo:
                raise PrePrError(f"prs[{idx}]: cross-repository PR issue reference rejected")

        if "link_strength" in row:
            strength = row["link_strength"]
            if not isinstance(strength, str) or strength not in LINK_STRENGTHS:
                raise PrePrError(f"prs[{idx}].link_strength: invalid link strength")
            if issue is None and strength != "missing":
                raise PrePrError(f"prs[{idx}]: non-missing link_strength requires issue")
            if issue is not None and strength == "missing":
                raise PrePrError(f"prs[{idx}]: missing link_strength cannot name an issue")
            if kind == "unidentified_link" and strength != "uncertain":
                raise PrePrError(f"prs[{idx}]: unidentified_link requires link_strength 'uncertain'")
        else:
            strength = "uncertain" if kind == "unidentified_link" else ("missing" if issue is None else "stated")

        mentions = []
        if "mentions" in row:
            raw_mentions = row["mentions"]
            if not isinstance(raw_mentions, list):
                raise PrePrError(f"prs[{idx}].mentions: expected a list")
            for m in raw_mentions:
                m_issue, m_repo = require_issue(m, f"prs[{idx}].mentions", repos)
                if m_repo != repo:
                    raise PrePrError(f"prs[{idx}].mentions: cross-repository mention rejected")
                if m_issue not in mentions:
                    mentions.append(m_issue)

        clean = {
            "id": row["id"], "repo": repo, "pr": pr_num, "minute": minute, "kind": kind,
            "issue": issue, "link_strength": strength, "mentions": mentions,
            "time_known": time_known,
        }
        for field in ("attempt", "worker"):
            if field in row:
                clean[field] = require_name(row[field], f"prs[{idx}].{field}")
        out.append((minute, idx, clean))
    out.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in out]


def load_export(data, now_override=None):
    """Validate and normalize one local v1 pre-PR export."""
    require_fields(
        data, "export",
        ("version", "now_minute", "repos", "observed", *SOURCES),
        ("max_source_age", "lease_ttl", "baselines"),
    )
    if require_int(data["version"], "version", 1) != 1:
        raise PrePrError("unsupported export version")
    file_now = require_int(data["now_minute"], "now_minute")
    now = file_now if now_override is None else require_int(now_override, "minute")

    raw_repos = data["repos"]
    if not isinstance(raw_repos, list) or not raw_repos:
        raise PrePrError("repos: expected a nonempty list of repositories")
    repos = []
    for item in raw_repos:
        repo = require_repo(item, "repos")
        if repo in repos:
            raise PrePrError("repos: duplicate repository entry")
        repos.append(repo)
    repos.sort()
    repo_set = set(repos)

    max_age = require_int(data.get("max_source_age", DEFAULT_MAX_SOURCE_AGE), "max_source_age")
    lease_ttl = require_int(data.get("lease_ttl", DEFAULT_LEASE_TTL), "lease_ttl", 1)
    baselines = _validate_baselines(data.get("baselines"))

    raw_streams = {source: data[source] for source in SOURCES}
    health, obs_minutes = _validate_observed(data["observed"], repos, raw_streams, now, max_age)

    deduped = {}
    dup_by_repo = {repo: {} for repo in repos}
    for source in SOURCES:
        unique_rows, counts_by_repo = _dedupe_stream(raw_streams[source], source, repos)
        deduped[source] = unique_rows
        for repo in repos:
            dup_by_repo[repo][source] = counts_by_repo[repo]

    streams = {
        "assignments": _validate_assignments(deduped["assignments"], repo_set, obs_minutes),
        "leases": _validate_leases(deduped["leases"], repo_set, obs_minutes, lease_ttl),
        "progress": _validate_progress(deduped["progress"], repo_set, obs_minutes),
        "checks": _validate_checks(deduped["checks"], repo_set, obs_minutes),
        "prs": _validate_prs(deduped["prs"], repo_set, obs_minutes),
    }

    # Ensure each (repo, attempt) belongs to a single issue across assignments/leases/progress/checks.
    attempt_owner = {}
    for source in ("assignments", "leases", "progress", "checks"):
        for event in streams[source]:
            attempt = event.get("attempt")
            if attempt is None:
                continue
            key = (event["repo"], attempt)
            prev = attempt_owner.setdefault(key, event["issue"])
            if prev != event["issue"]:
                raise PrePrError(f"{source}: attempt ID reused across multiple issues in one repo")

    return {
        "version": 1,
        "now_minute": now,
        "repos": repos,
        "max_source_age": max_age,
        "lease_ttl": lease_ttl,
        "baselines": baselines,
        "signal_health": health,
        "observed_minutes": obs_minutes,
        "streams": streams,
        "deduplicated_by_repo": dup_by_repo,
    }
