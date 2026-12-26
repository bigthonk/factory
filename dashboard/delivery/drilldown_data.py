"""Load, validate, join and reconcile verified and scorecard outputs for delivery drill-down.

Offline and read-only. Consumes existing JSON outputs from metrics/verified and metrics/scorecard
without modifying shared schemas.
"""
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from dashboard.delivery.report import STATUSES, issue_key
from metrics.scorecard import scorecard
from metrics.verified import report as verified

STATES = ("accepted", "unverified", "unclear", "not_landed")
WINDOW_STATUSES = verified.WINDOWS
REGRESSION_KINDS = verified.REGRESSIONS
LINK_KINDS = verified.LINKS
LANDING_STATES = verified.LANDINGS
CHECK_RESULTS = ("passed", "failed", "missing")
INTERVENTION_STATUSES = ("observed", "incomplete", "missing")
SCORECARD_STATUSES = ("observed", "open", "missing", "not_applicable")
WEEK_RE = re.compile(r"2\d{3}-\d\d-\d\d")


def is_nonneg_int(value):
    return type(value) is int and value >= 0


def is_week(value):
    if not isinstance(value, str) or not WEEK_RE.fullmatch(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def load_json_file(path):
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except json.JSONDecodeError as error:
        raise ValueError("%s: invalid JSON: %s" % (path, error)) from error
    if not isinstance(data, dict):
        raise ValueError("%s: expected a JSON object" % path)
    return data


def _check_summary_block(block, where):
    required = {
        "accepted_issues", "late_evidence", "landed_pulls", "windows",
        "pending_with_regression", "issues_by_regression", "issues_regressed_later",
        "first_check", "interventions",
    }
    if not isinstance(block, dict) or not required <= set(block):
        raise ValueError(where + "missing required summary fields")
    for field in ("accepted_issues", "late_evidence", "landed_pulls",
                  "pending_with_regression", "issues_regressed_later"):
        if not is_nonneg_int(block[field]):
            raise ValueError(where + field + " must be a nonnegative integer")
    windows = block["windows"]
    if not isinstance(windows, dict) or set(windows) != set(WINDOW_STATUSES) or not all(
            is_nonneg_int(v) for v in windows.values()):
        raise ValueError(where + "invalid windows breakdown")
    kinds = block["issues_by_regression"]
    if not isinstance(kinds, dict) or set(kinds) != set(REGRESSION_KINDS) or not all(
            is_nonneg_int(v) for v in kinds.values()):
        raise ValueError(where + "invalid issues_by_regression breakdown")
    checks = block["first_check"]
    if not isinstance(checks, dict) or set(checks) != {"passed", "observed", "missing"} or not all(
            is_nonneg_int(v) for v in checks.values()):
        raise ValueError(where + "invalid first_check summary")
    people = block["interventions"]
    if (not isinstance(people, dict)
            or set(people) != {"minutes", "count", "without_minutes", "issues"}
            or not all(is_nonneg_int(people[k]) for k in ("minutes", "count", "without_minutes"))
            or not isinstance(people["issues"], dict)
            or set(people["issues"]) != set(INTERVENTION_STATUSES)
            or not all(is_nonneg_int(v) for v in people["issues"].values())):
        raise ValueError(where + "invalid interventions summary")


def _expected_summary_fields(rows, merges):
    """Recompute verified.summarize fields from issue and merged_pull rows."""
    computed = verified.summarize(rows, merges)
    return computed


def _verify_block_matches(reported, computed, where):
    keys = (
        "accepted_issues", "late_evidence", "landed_pulls", "windows",
        "pending_with_regression", "issues_by_regression", "issues_regressed_later",
        "first_check", "interventions",
    )
    for key in keys:
        if reported[key] != computed[key]:
            raise ValueError(
                "%s%s (%r) does not reconcile with rows (%r)" % (where, key, reported[key], computed[key])
            )


def validate_verified(data):
    """Validate a metrics/verified JSON report and check internal reconciliation."""
    if not isinstance(data, dict):
        raise ValueError("verified report must be a JSON object")
    required = {
        "as_of", "window_days", "records", "recorded_later", "summary",
        "repositories", "cohorts", "issues", "merged_pulls",
        "unnamed_links", "unmatched_records",
    }
    missing = required - set(data)
    if missing:
        raise ValueError("verified report missing fields: " + ", ".join(sorted(missing)))
    if not verified.is_time(data["as_of"]):
        raise ValueError("verified report as_of must be a UTC timestamp")
    if type(data["window_days"]) is not int or data["window_days"] <= 0:
        raise ValueError("verified report window_days must be a positive integer")
    for field in ("records", "recorded_later"):
        if not is_nonneg_int(data[field]):
            raise ValueError("verified report %s must be a nonnegative integer" % field)

    repositories = data["repositories"]
    if not isinstance(repositories, dict) or not repositories:
        raise ValueError("verified report must have at least one repository")
    for repo_name, repo_info in repositories.items():
        if not verified.is_plain(repo_name):
            raise ValueError("invalid repository name: %r" % (repo_name,))
        if not isinstance(repo_info, dict):
            raise ValueError("repository %s must be an object" % repo_name)
        if not verified.is_time(repo_info.get("read_at")):
            raise ValueError("repository %s has invalid read_at" % repo_name)
        obs = repo_info.get("observed_through")
        if obs is not None and not verified.is_time(obs):
            raise ValueError("repository %s has invalid observed_through" % repo_name)
        _check_summary_block(repo_info, "repository %s: " % repo_name)

    summary = data["summary"]
    _check_summary_block(summary, "summary: ")
    if (not isinstance(summary.get("issues"), dict)
            or set(summary["issues"]) != set(STATES)
            or not all(is_nonneg_int(v) for v in summary["issues"].values())):
        raise ValueError("summary: invalid issues state breakdown")
    mp_summary = summary.get("merged_pulls")
    if not isinstance(mp_summary, dict) or set(mp_summary) != set(LINK_KINDS):
        raise ValueError("summary: invalid merged_pulls breakdown")
    for link, counts in mp_summary.items():
        if (not isinstance(counts, dict) or set(counts) != {"merged", "on_default"}
                or not all(is_nonneg_int(v) for v in counts.values())):
            raise ValueError("summary: invalid merged_pulls.%s counts" % link)

    issues = data["issues"]
    if not isinstance(issues, list):
        raise ValueError("verified report issues must be a list")
    seen_issues = set()
    for index, row in enumerate(issues):
        where = "issue[%d]: " % index
        if not isinstance(row, dict):
            raise ValueError(where + "must be an object")
        req_issue = {
            "repository", "issue", "github_status", "state", "reason", "accepted_at",
            "week", "evidence", "evidence_recorded_at", "late_evidence", "pulls",
            "window", "regressions", "interventions", "first_check",
        }
        if not req_issue <= set(row):
            raise ValueError(where + "missing required fields")
        repo = row["repository"]
        if not isinstance(repo, str) or repo not in repositories:
            raise ValueError(where + "repository not found in repositories")
        if not verified.is_number(row["issue"]):
            raise ValueError(where + "issue must be a positive integer")
        key = (repo, row["issue"])
        if key in seen_issues:
            raise ValueError("duplicate issue row for %s#%d" % key)
        seen_issues.add(key)
        if row["github_status"] not in STATUSES:
            raise ValueError(where + "invalid github_status")
        if row["state"] not in STATES:
            raise ValueError(where + "invalid state")
        if row["reason"] is not None and not isinstance(row["reason"], str):
            raise ValueError(where + "reason must be a string or null")
        if not isinstance(row["late_evidence"], bool):
            raise ValueError(where + "late_evidence must be boolean")
        if not isinstance(row["pulls"], list) or not all(verified.is_number(p) for p in row["pulls"]):
            raise ValueError(where + "pulls must be a list of positive integers")
        if len(set(row["pulls"])) != len(row["pulls"]):
            raise ValueError(where + "duplicate pull numbers in pulls")
        if row["evidence"] is not None and not verified.is_plain(row["evidence"]):
            raise ValueError(where + "evidence must be a plain identifier without URLs")
        for time_field in ("accepted_at", "evidence_recorded_at"):
            val = row[time_field]
            if val is not None and not verified.is_time(val):
                raise ValueError(where + time_field + " must be a UTC timestamp or null")
        if row["week"] is not None and not is_week(row["week"]):
            raise ValueError(where + "week must be YYYY-MM-DD or null")
        if row["state"] == "accepted":
            if row["accepted_at"] is None or row["evidence"] is None or row["week"] is None:
                raise ValueError(where + "accepted issue needs accepted_at, evidence and week")
            if not row["pulls"]:
                raise ValueError(where + "accepted issue needs at least one pull")
            if row["first_check"] not in CHECK_RESULTS:
                raise ValueError(where + "accepted issue needs valid first_check")
            win = row["window"]
            if (not isinstance(win, dict)
                    or set(win) != {"status", "ends_at", "regressed", "loose_ends"}
                    or win["status"] not in WINDOW_STATUSES
                    or not verified.is_time(win["ends_at"])
                    or not isinstance(win["regressed"], bool)
                    or not isinstance(win["loose_ends"], list)
                    or not all(isinstance(s, str) for s in win["loose_ends"])):
                raise ValueError(where + "accepted issue has invalid window")
        else:
            if row["window"] is not None:
                raise ValueError(where + "non-accepted issue must not have a window")
            if row["first_check"] is not None and row["first_check"] not in CHECK_RESULTS:
                raise ValueError(where + "invalid first_check")
        if not isinstance(row["regressions"], list):
            raise ValueError(where + "regressions must be a list")
        for reg in row["regressions"]:
            if (not isinstance(reg, dict)
                    or set(reg) != {"kind", "at", "pull", "in_window"}
                    or reg["kind"] not in REGRESSION_KINDS
                    or not verified.is_time(reg["at"])
                    or (reg["pull"] is not None and not verified.is_number(reg["pull"]))
                    or not isinstance(reg["in_window"], bool)):
                raise ValueError(where + "invalid regression record")
        if row["state"] == "accepted":
            win = row["window"]
            in_win = any(r["in_window"] for r in row["regressions"])
            if win["regressed"] != in_win:
                raise ValueError(where + "window.regressed does not match in_window regressions")
            if win["status"] == "regressed" and not win["regressed"]:
                raise ValueError(where + "regressed window must have regressed=true")
            if win["status"] == "clean" and (win["regressed"] or win["loose_ends"]):
                raise ValueError(where + "clean window cannot have regressions or loose ends")
            if win["status"] == "unclear" and (win["regressed"] or not win["loose_ends"]):
                raise ValueError(where + "unclear window must have loose ends and no in-window regression")
        people = row["interventions"]
        if (not isinstance(people, dict)
                or set(people) != {"status", "count", "minutes", "without_minutes"}
                or people["status"] not in INTERVENTION_STATUSES
                or not all(is_nonneg_int(people[k]) for k in ("count", "minutes", "without_minutes"))):
            raise ValueError(where + "invalid interventions object")

    merged_pulls = data["merged_pulls"]
    if not isinstance(merged_pulls, list):
        raise ValueError("verified report merged_pulls must be a list")
    seen_pulls = set()
    for index, pull in enumerate(merged_pulls):
        where = "merged_pulls[%d]: " % index
        if not isinstance(pull, dict):
            raise ValueError(where + "must be an object")
        req_pull = {"repository", "pull", "link", "landing", "week", "unresolved_references"}
        if not req_pull <= set(pull):
            raise ValueError(where + "missing required fields")
        repo = pull["repository"]
        if not isinstance(repo, str) or repo not in repositories:
            raise ValueError(where + "repository not found in repositories")
        if not verified.is_number(pull["pull"]):
            raise ValueError(where + "pull must be a positive integer")
        key = (repo, pull["pull"])
        if key in seen_pulls:
            raise ValueError("duplicate merged_pull for %s#%d" % key)
        seen_pulls.add(key)
        if pull["link"] not in LINK_KINDS:
            raise ValueError(where + "invalid link kind")
        if pull["landing"] not in LANDING_STATES:
            raise ValueError(where + "invalid landing state")
        if pull["week"] is not None and not is_week(pull["week"]):
            raise ValueError(where + "invalid week")
        refs = pull["unresolved_references"]
        if not isinstance(refs, list) or not all(verified.is_number(n) for n in refs):
            raise ValueError(where + "unresolved_references must be a list of positive integers")

    cohorts = data["cohorts"]
    if not isinstance(cohorts, list):
        raise ValueError("verified report cohorts must be a list")
    seen_cohorts = set()
    for index, cohort in enumerate(cohorts):
        where = "cohorts[%d]: " % index
        if not isinstance(cohort, dict) or not {"repository", "week"} <= set(cohort):
            raise ValueError(where + "must be an object with repository and week")
        repo, week = cohort["repository"], cohort["week"]
        if not isinstance(repo, str) or repo not in repositories:
            raise ValueError(where + "repository not found in repositories")
        if week is not None and not is_week(week):
            raise ValueError(where + "invalid week")
        if (repo, week) in seen_cohorts:
            raise ValueError("duplicate cohort for (%s, %s)" % (repo, week))
        seen_cohorts.add((repo, week))
        _check_summary_block(cohort, where)

    for index, item in enumerate(data["unnamed_links"] if isinstance(data["unnamed_links"], list) else []):
        if (not isinstance(item, dict) or set(item) != {"repository", "issue", "count"}
                or item["repository"] not in repositories
                or not verified.is_number(item["issue"])
                or not is_nonneg_int(item["count"])):
            raise ValueError("unnamed_links[%d]: invalid entry" % index)
    if not isinstance(data["unnamed_links"], list):
        raise ValueError("verified report unnamed_links must be a list")

    if not isinstance(data["unmatched_records"], list):
        raise ValueError("verified report unmatched_records must be a list")
    for index, item in enumerate(data["unmatched_records"]):
        if (not isinstance(item, dict) or set(item) != {"id", "repository", "reason"}
                or not verified.is_plain(item["id"])
                or not verified.is_plain(item["repository"])
                or not isinstance(item["reason"], str)):
            raise ValueError("unmatched_records[%d]: invalid entry" % index)

    # Check internal reconciliation of verified report against its own rows.
    _verify_block_matches(summary, _expected_summary_fields(issues, merged_pulls), "summary: ")
    states = Counter(row["state"] for row in issues)
    expected_states = {state: states[state] for state in STATES}
    if summary["issues"] != expected_states:
        raise ValueError("summary.issues does not reconcile with issue rows")
    for link in LINK_KINDS:
        group = [m for m in merged_pulls if m["link"] == link]
        expected = dict(merged=len(group), on_default=sum(m["landing"] == "landed" for m in group))
        if summary["merged_pulls"][link] != expected:
            raise ValueError("summary.merged_pulls.%s does not reconcile with merged_pulls rows" % link)
    for repo_name, repo_info in repositories.items():
        repo_issues = [r for r in issues if r["repository"] == repo_name]
        repo_merges = [m for m in merged_pulls if m["repository"] == repo_name]
        _verify_block_matches(repo_info, _expected_summary_fields(repo_issues, repo_merges),
                              "repository %s: " % repo_name)
    landed_pulls = [m for m in merged_pulls if m["landing"] == "landed"]
    expected_keys = {(r["repository"], r["week"]) for r in issues if r["week"]}
    expected_keys |= {(m["repository"], m["week"]) for m in landed_pulls}
    if seen_cohorts != expected_keys:
        raise ValueError("cohorts list does not match the (repository, week) keys of issues and landed pulls")
    for cohort in cohorts:
        repo, week = cohort["repository"], cohort["week"]
        c_issues = [r for r in issues if (r["repository"], r["week"]) == (repo, week)]
        c_merges = [m for m in landed_pulls if (m["repository"], m["week"]) == (repo, week)]
        _verify_block_matches(cohort, _expected_summary_fields(c_issues, c_merges),
                              "cohort (%s, %s): " % (repo, week))
    return data


def validate_scorecard(data):
    """Validate a metrics/scorecard JSON report and check internal reconciliation."""
    if not isinstance(data, dict):
        raise ValueError("scorecard report must be a JSON object")
    required = {"as_of_minute", "events", "summary", "issues"}
    missing = required - set(data)
    if missing:
        raise ValueError("scorecard report missing fields: " + ", ".join(sorted(missing)))
    if not is_nonneg_int(data["as_of_minute"]) or not is_nonneg_int(data["events"]):
        raise ValueError("scorecard as_of_minute and events must be nonnegative integers")
    issues = data["issues"]
    if not isinstance(issues, dict):
        raise ValueError("scorecard issues must be an object")
    for name, row in issues.items():
        if not verified.is_plain(name):
            raise ValueError("invalid scorecard issue name: %r" % (name,))
        where = "scorecard issue %s: " % name
        if not isinstance(row, dict):
            raise ValueError(where + "must be an object")
        req = {
            "landed_minute", "accepted_minute", "verified_off_default", "reopened",
            "first_check", "retries", "interventions",
            "queue_time", "active_time", "review_delay",
        }
        if not req <= set(row):
            raise ValueError(where + "missing required fields")
        for minute_field in ("landed_minute", "accepted_minute"):
            val = row[minute_field]
            if val is not None and not is_nonneg_int(val):
                raise ValueError(where + minute_field + " must be a nonnegative integer or null")
        if not isinstance(row["verified_off_default"], bool):
            raise ValueError(where + "verified_off_default must be boolean")
        if not is_nonneg_int(row["reopened"]) or not is_nonneg_int(row["interventions"]):
            raise ValueError(where + "reopened and interventions must be nonnegative integers")
        fc = row["first_check"]
        if (not isinstance(fc, dict) or fc.get("status") not in SCORECARD_STATUSES
                or fc.get("result") not in (None, "passed", "failed")):
            raise ValueError(where + "invalid first_check")
        ret = row["retries"]
        if (not isinstance(ret, dict) or ret.get("status") not in SCORECARD_STATUSES
                or (ret.get("count") is not None and not is_nonneg_int(ret["count"]))
                or (ret.get("parallel") is not None and not is_nonneg_int(ret["parallel"]))):
            raise ValueError(where + "invalid retries")
        for timing in ("queue_time", "active_time", "review_delay"):
            part = row[timing]
            if not isinstance(part, dict) or part.get("status") not in SCORECARD_STATUSES:
                raise ValueError(where + "invalid " + timing)

    summary = data["summary"]
    if not isinstance(summary, dict) or not {"issues", "outcomes", "changes"} <= set(summary):
        raise ValueError("scorecard summary missing required fields")
    if not is_nonneg_int(summary["issues"]):
        raise ValueError("scorecard summary.issues must be a nonnegative integer")
    outcomes = summary["outcomes"]
    req_outcomes = {"landed", "accepted", "landed_not_accepted", "verified_off_default", "reopened"}
    if not isinstance(outcomes, dict) or set(outcomes) != req_outcomes or not all(
            is_nonneg_int(v) for v in outcomes.values()):
        raise ValueError("scorecard summary.outcomes is invalid")
    changes = summary["changes"]
    req_changes = {"total", "on_default", "landed_elsewhere", "not_landed"}
    if not isinstance(changes, dict) or set(changes) != req_changes or not all(
            is_nonneg_int(v) for v in changes.values()):
        raise ValueError("scorecard summary.changes is invalid")
    if changes["on_default"] + changes["landed_elsewhere"] + changes["not_landed"] != changes["total"]:
        raise ValueError("scorecard summary.changes components do not sum to total")

    rows = list(issues.values())
    if summary["issues"] != len(rows):
        raise ValueError("scorecard summary.issues does not match issue rows")
    landed = sum(r["landed_minute"] is not None for r in rows)
    accepted = sum(r["accepted_minute"] is not None for r in rows)
    expected_outcomes = dict(
        landed=landed,
        accepted=accepted,
        landed_not_accepted=landed - accepted,
        verified_off_default=sum(r["verified_off_default"] for r in rows),
        reopened=sum(r["reopened"] > 0 for r in rows),
    )
    if outcomes != expected_outcomes:
        raise ValueError(
            "scorecard summary.outcomes (%r) does not reconcile with issue rows (%r)"
            % (outcomes, expected_outcomes)
        )
    return data


# Model and reconciliation ---------------------------------------------------------

def canonical_key(repository, number):
    return "%s#%d" % (repository, number)


def make_slug(text):
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "item"


def unique_slugs(keys, prefix):
    """Map keys to unique deterministic HTML IDs/filenames."""
    used, result = {}, {}
    for key in keys:
        base = "%s-%s" % (prefix, make_slug(key))
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = "%s-%d" % (base, suffix)
            suffix += 1
        used[candidate] = key
        result[key] = candidate
    return result


def observation_detail(row, repo_info, as_of):
    """Classify an issue's observation state, distinguishing unfinished/unwatched from clean."""
    if row["state"] != "accepted":
        if row["state"] == "unverified":
            return dict(
                code="not_applicable_unverified",
                label="No observation window (unverified)",
                detail="Work landed without a standing acceptance, so no 7-day observation window started.",
            )
        if row["state"] == "unclear":
            return dict(
                code="not_applicable_unclear",
                label="No observation window (unclear)",
                detail=row["reason"] or "Landing status is unclear.",
            )
        return dict(
            code="not_applicable_not_landed",
            label="Not on default branch",
            detail=row["reason"] or "Work has not reached the default branch.",
        )

    win = row["window"]
    status = win["status"]
    ends_at = win["ends_at"]
    observed_through = repo_info["observed_through"]
    watched_text = observed_through or "never"
    later = [r for r in row["regressions"] if not r["in_window"]]

    if status == "clean":
        if later:
            return dict(
                code="clean_later_regression",
                label="Clean in 7 days (regressed later)",
                detail="7-day window watched through %s with no in-window regression; %d regression(s) occurred after 7 days."
                % (ends_at, len(later)),
            )
        return dict(
            code="clean",
            label="Clean (observation complete)",
            detail="7-day observation window completed at %s and was watched through %s with no regressions or loose ends."
            % (ends_at, watched_text),
        )
    if status == "regressed":
        return dict(
            code="regressed",
            label="Regressed in 7 days",
            detail="Complete 7-day window ending %s recorded an in-window regression." % ends_at,
        )
    if status == "unclear":
        return dict(
            code="unclear",
            label="Unclear observation (not clean)",
            detail="Window reached %s, but unexplained evidence remains: %s."
            % (ends_at, "; ".join(win["loose_ends"]) or "unresolved loose ends"),
        )
    # status == "pending"
    if win["regressed"]:
        return dict(
            code="pending_regressed",
            label="Still in observation — already regressed",
            detail="7-day window runs to %s (watched through %s) and has already recorded a regression."
            % (ends_at, watched_text),
        )
    if ends_at <= as_of:
        return dict(
            code="pending_unwatched",
            label="Unwatched past window end (not clean)",
            detail="7-day window ended at %s, but repository regression watch only covers through %s. Missing watch evidence — not clean."
            % (ends_at, watched_text),
        )
    return dict(
        code="pending_running",
        label="Still in observation (unfinished)",
        detail="7-day observation window is unfinished until %s (watched through %s). Not clean yet."
        % (ends_at, watched_text),
    )


def missing_evidence_for_issue(row, repo_info, as_of, sc_row, has_scorecard, unnamed_count):
    """List every piece of missing, incomplete or conflicting evidence for one issue."""
    gaps = []
    state = row["state"]
    if state == "unverified":
        gaps.append("Unverified landing: %s." % (row["reason"] or "no standing acceptance"))
    elif state == "unclear":
        gaps.append("Unclear landing: %s." % (row["reason"] or "GitHub evidence is inconclusive"))
    elif state == "not_landed":
        if row["github_status"] == "merged_elsewhere":
            gaps.append("Merged off the default branch (stack or feature branch); not shown on default branch.")
        elif row["reason"] and row["reason"] != "no acceptance record":
            gaps.append(row["reason"].capitalize() + ".")

    if state == "accepted":
        win = row["window"]
        watched_text = repo_info["observed_through"] or "never"
        if row["late_evidence"]:
            gaps.append(
                "Delayed acceptance evidence: recorded at %s, after the %s cohort week ended."
                % (row["evidence_recorded_at"], row["week"])
            )
        if row["evidence_recorded_at"] and row["evidence_recorded_at"] < row["accepted_at"]:
            gaps.append(
                "Acceptance recorded at %s before default-branch landing completed at %s (e.g., stack parent or multi-PR landing)."
                % (row["evidence_recorded_at"], row["accepted_at"])
            )
        if win["status"] == "pending":
            if win["ends_at"] <= as_of:
                gaps.append(
                    "Missing watch coverage: observation window ended at %s, but regressions were watched only through %s."
                    % (win["ends_at"], watched_text)
                )
            else:
                gaps.append(
                    "Unfinished observation period: window runs until %s (watched through %s); cannot be counted as clean."
                    % (win["ends_at"], watched_text)
                )
        elif win["status"] == "unclear":
            for end in win["loose_ends"]:
                gaps.append("Unclear window: %s." % end)
        if row["first_check"] == "missing":
            gaps.append("First check is missing (unrecorded, conflicting, or a pull request landed before the first logged check).")

    people = row["interventions"]
    if people["status"] == "missing":
        gaps.append("Intervention time is missing (no intervention record; unknown, not zero).")
    elif people["status"] == "incomplete":
        gaps.append(
            "Intervention time is incomplete (%d intervention(s) have no recorded minutes)."
            % people["without_minutes"]
        )

    if unnamed_count:
        gaps.append("GitHub shows %d unnamed link(s) or commit(s) for this issue." % unnamed_count)

    if not has_scorecard:
        gaps.append("No scorecard report supplied; event-log retries, timing and off-default flags are unknown.")
    elif sc_row is None:
        gaps.append("Missing from scorecard report (no matching event-log issue).")
    else:
        has_verified_reopen = any(r["kind"] == "reopened" for r in row["regressions"])
        if state == "accepted" and sc_row["accepted_minute"] is None:
            if sc_row["reopened"] > 0:
                gaps.append(
                    "Scorecard clears accepted_minute after reopen; verified retains first acceptance in its cohort and tracks the regression."
                )
            else:
                gaps.append("Scorecard does not show an accepted_minute while verified counts this issue as accepted.")
        if state == "unverified" and sc_row["accepted_minute"] is not None:
            gaps.append(
                "Scorecard recorded an accepted event, but verified rejected it (%s)."
                % (row["reason"] or "missing evidence")
            )
        if sc_row["verified_off_default"]:
            gaps.append("Scorecard flags this issue as verified off the default branch (stack/feature branch).")
        if sc_row["reopened"] > 0 and not has_verified_reopen:
            gaps.append(
                "Scorecard records %d reopen(s) that are not listed in verified regressions."
                % sc_row["reopened"]
            )
        if has_verified_reopen and sc_row["reopened"] == 0:
            gaps.append("Verified records a reopen that does not appear in scorecard events.")
        if sc_row["first_check"]["status"] == "missing":
            gaps.append("Scorecard first check is missing.")
        if sc_row["retries"]["status"] == "missing":
            gaps.append("Scorecard retry count is missing (attempt start missing).")
        if sc_row["review_delay"]["status"] == "missing":
            gaps.append("Scorecard review delay is missing (unmatched review event).")
    return gaps


def _build_issue_record(row, repo_info, as_of, sc_row, has_scorecard, unnamed_count, anchor_id, role):
    key = canonical_key(row["repository"], row["issue"])
    obs = observation_detail(row, repo_info, as_of)
    gaps = missing_evidence_for_issue(row, repo_info, as_of, sc_row, has_scorecard, unnamed_count)
    in_window_regs = [r for r in row["regressions"] if r["in_window"]]
    later_regs = [r for r in row["regressions"] if not r["in_window"]]
    reopened_in_window = any(r["kind"] == "reopened" for r in in_window_regs)
    reopened_later = any(r["kind"] == "reopened" for r in later_regs)
    reopened_any = reopened_in_window or reopened_later or row["github_status"] == "reopened"
    return dict(
        key=key,
        anchor_id=anchor_id,
        source="verified",
        role=role,
        repository=row["repository"],
        issue=row["issue"],
        state=row["state"],
        github_status=row["github_status"],
        reason=row["reason"],
        accepted_at=row["accepted_at"],
        week=row["week"],
        evidence=row["evidence"],
        evidence_recorded_at=row["evidence_recorded_at"],
        late_evidence=row["late_evidence"],
        pulls=list(row["pulls"]),
        window=row["window"],
        observation=obs,
        regressions=list(row["regressions"]),
        in_window_regressions=in_window_regs,
        later_regressions=later_regs,
        reopened_in_window=reopened_in_window,
        reopened_later=reopened_later,
        reopened_any=reopened_any,
        first_check=row["first_check"],
        interventions=row["interventions"],
        scorecard=sc_row,
        missing_evidence=gaps,
    )


def _build_scorecard_only_record(name, sc_row, anchor_id):
    parsed = issue_key(name)
    repo = parsed[0] if parsed else None
    num = parsed[1] if parsed else None
    gaps = ["Present only in scorecard report; missing from verified GitHub outcomes."]
    if sc_row["verified_off_default"]:
        gaps.append("Scorecard flags this issue as verified off the default branch.")
    if sc_row["first_check"]["status"] == "missing":
        gaps.append("Scorecard first check is missing.")
    if sc_row["retries"]["status"] == "missing":
        gaps.append("Scorecard retry count is missing.")
    if sc_row["review_delay"]["status"] == "missing":
        gaps.append("Scorecard review delay is missing.")
    return dict(
        key=name,
        anchor_id=anchor_id,
        source="scorecard_only",
        role="scorecard_only",
        repository=repo,
        issue=num,
        state="scorecard_only",
        github_status=None,
        reason="Not present in verified report",
        accepted_at=None,
        week=None,
        evidence=None,
        evidence_recorded_at=None,
        late_evidence=False,
        pulls=[],
        window=None,
        observation=dict(
            code="scorecard_only",
            label="Not in verified report (observation unknown)",
            detail="This issue appears in the scorecard event log but not in the verified report, so 7-day observation status is unknown.",
        ),
        regressions=[],
        in_window_regressions=[],
        later_regressions=[],
        reopened_in_window=False,
        reopened_later=False,
        reopened_any=sc_row["reopened"] > 0,
        first_check=None,
        interventions=None,
        scorecard=sc_row,
        missing_evidence=gaps,
    )


def _pull_attribution_map(verified_data):
    """Map (repository, pull) -> sorted list of canonical issue keys from verified data alone."""
    mapping = {}
    for row in verified_data["issues"]:
        key = canonical_key(row["repository"], row["issue"])
        for pull in row["pulls"]:
            mapping.setdefault((row["repository"], pull), set()).add(key)
        for reg in row["regressions"]:
            if reg["pull"] is not None:
                mapping.setdefault((row["repository"], reg["pull"]), set()).add(key)
    return {k: sorted(v) for k, v in mapping.items()}


def _sort_issue_keys(keys):
    def key_fn(name):
        parsed = issue_key(name)
        if parsed:
            return (0, parsed[0], parsed[1], name)
        return (1, "", 0, name)
    return sorted(keys, key=key_fn)


def _build_cohort_view(
    cohort_id, kind, filename, label, repository, week,
    verified_data, scorecard_data, pull_map, unnamed_map,
    source_block, cohort_accepted_keys, scope_pulls,
    all_verified_by_key, sc_issues,
):
    has_scorecard = scorecard_data is not None
    as_of = verified_data["as_of"]
    repositories = verified_data["repositories"]

    # Determine which deduplicated issues appear on this cohort page and their role.
    issue_roles = {}
    if kind == "all":
        for key in all_verified_by_key:
            issue_roles[key] = "cohort"
        sc_only_keys = _sort_issue_keys(set(sc_issues) - set(all_verified_by_key))
    elif kind == "repository":
        for key, row in all_verified_by_key.items():
            if row["repository"] == repository:
                issue_roles[key] = "cohort"
        sc_only_keys = _sort_issue_keys(
            name for name in sc_issues
            if name not in all_verified_by_key and (issue_key(name) or (None, None))[0] == repository
        )
    else:
        # Weekly cohort: cohort accepted issues + any cross-cohort issue linked to a landed PR this week
        # + repository undated (unverified/unclear/not_landed) issues so every count link resolves.
        for key in cohort_accepted_keys:
            issue_roles[key] = "cohort_accepted"
        for pull in scope_pulls:
            for key in pull_map.get((pull["repository"], pull["pull"]), ()):
                if key not in issue_roles:
                    issue_roles[key] = "cross_cohort_landing"
        for key, row in all_verified_by_key.items():
            if row["repository"] == repository and row["state"] != "accepted" and key not in issue_roles:
                issue_roles[key] = "repo_undated"
        sc_only_keys = []

    ordered_keys = _sort_issue_keys(issue_roles.keys()) + sc_only_keys
    anchors = unique_slugs(ordered_keys, "issue")

    issues_by_key = {}
    issues_list = []
    for key in _sort_issue_keys(issue_roles.keys()):
        row = all_verified_by_key[key]
        rec = _build_issue_record(
            row, repositories[row["repository"]], as_of,
            sc_issues.get(key), has_scorecard, unnamed_map.get(key, 0),
            anchors[key], issue_roles[key],
        )
        issues_by_key[key] = rec
        issues_list.append(rec)
    for name in sc_only_keys:
        rec = _build_scorecard_only_record(name, sc_issues[name], anchors[name])
        issues_by_key[name] = rec
        issues_list.append(rec)

    # Enrich merged pulls in scope with direct anchor links to deduplicated issues.
    pull_rows = []
    for pull in sorted(scope_pulls, key=lambda m: (m["repository"], m["pull"])):
        linked_keys = [k for k in pull_map.get((pull["repository"], pull["pull"]), ()) if k in issues_by_key]
        if linked_keys:
            note = None
        elif pull["link"] == "no_link":
            note = "No issue link in GitHub outcomes"
        elif pull["link"] == "uncertain_link":
            note = "Only an uncertain issue link in GitHub outcomes"
        elif pull["link"] == "unverified":
            note = "Linked to an unverified issue (verified output does not name the issue on merged_pulls)"
        elif pull["link"] == "rework":
            note = "Later rework or revert pull request (issue not named on merged_pulls)"
        else:
            note = "Not attributed in verified output"
        pull_rows.append(dict(
            repository=pull["repository"],
            pull=pull["pull"],
            link=pull["link"],
            landing=pull["landing"],
            week=pull["week"],
            unresolved_references=list(pull["unresolved_references"]),
            issue_keys=linked_keys,
            attribution_note=note,
        ))

    # Compute exact bucket memberships (deduplicated issue keys!).
    accepted_keys = _sort_issue_keys(cohort_accepted_keys)
    clean_keys = [k for k in accepted_keys if issues_by_key[k]["window"]["status"] == "clean"]
    pending_keys = [k for k in accepted_keys if issues_by_key[k]["window"]["status"] == "pending"]
    pending_running_keys = [k for k in pending_keys if issues_by_key[k]["observation"]["code"] == "pending_running"]
    pending_unwatched_keys = [k for k in pending_keys if issues_by_key[k]["observation"]["code"] == "pending_unwatched"]
    pending_regressed_keys = [k for k in pending_keys if issues_by_key[k]["observation"]["code"] == "pending_regressed"]
    regressed_complete_keys = [k for k in accepted_keys if issues_by_key[k]["window"]["status"] == "regressed"]
    unclear_win_keys = [k for k in accepted_keys if issues_by_key[k]["window"]["status"] == "unclear"]
    regressed_any_7d_keys = [
        k for k in accepted_keys
        if issues_by_key[k]["window"]["status"] == "regressed"
        or (issues_by_key[k]["window"]["status"] == "pending" and issues_by_key[k]["window"]["regressed"])
    ]
    reopened_7d_keys = [k for k in accepted_keys if issues_by_key[k]["reopened_in_window"]]
    reverted_7d_keys = [
        k for k in accepted_keys
        if any(r["kind"] == "reverted" for r in issues_by_key[k]["in_window_regressions"])
    ]
    follow_up_7d_keys = [
        k for k in accepted_keys
        if any(r["kind"] == "follow_up" for r in issues_by_key[k]["in_window_regressions"])
    ]
    regressed_later_keys = [k for k in accepted_keys if issues_by_key[k]["later_regressions"]]
    late_keys = [k for k in accepted_keys if issues_by_key[k]["late_evidence"]]

    if kind in ("all", "repository"):
        repo_unverified_keys = [
            k for k in _sort_issue_keys(issue_roles) if issues_by_key[k]["state"] == "unverified"
        ]
        repo_unclear_keys = [
            k for k in _sort_issue_keys(issue_roles) if issues_by_key[k]["state"] == "unclear"
        ]
        repo_not_landed_keys = [
            k for k in _sort_issue_keys(issue_roles) if issues_by_key[k]["state"] == "not_landed"
        ]
        merged_issue_keys = _sort_issue_keys(set(accepted_keys) | set(repo_unverified_keys))
        landed_pulls_count = sum(p["landing"] == "landed" for p in pull_rows)
        off_default_pulls_count = sum(p["landing"] != "landed" for p in pull_rows)
        unverified_pulls_count = sum(
            p["landing"] == "landed" and p["link"] in ("unverified", "uncertain_link", "no_link")
            for p in pull_rows
        )
        unverified_status = "observed"
        unverified_count = len(repo_unverified_keys)
        unverified_note = (
            "Issues with landed work on the default branch but no standing acceptance evidence."
            if repo_unverified_keys else "No unverified landed issues in this scope."
        )
    else:
        repo_unverified_keys = [
            k for k in _sort_issue_keys(issue_roles)
            if issues_by_key[k]["state"] == "unverified"
        ]
        repo_unclear_keys = [
            k for k in _sort_issue_keys(issue_roles)
            if issues_by_key[k]["state"] == "unclear"
        ]
        repo_not_landed_keys = [
            k for k in _sort_issue_keys(issue_roles)
            if issues_by_key[k]["state"] == "not_landed"
        ]
        cross_cohort_keys = [
            k for k in _sort_issue_keys(issue_roles)
            if issue_roles[k] == "cross_cohort_landing"
        ]
        # In a weekly cohort, merged_issue_keys are the deduplicated issues whose PR(s) actually landed in this week.
        merged_issue_keys = _sort_issue_keys(
            {k for pull in pull_rows for k in pull["issue_keys"]}
        )
        landed_pulls_count = len(pull_rows)
        off_default_pulls_count = None
        unverified_pulls_count = sum(
            p["link"] in ("unverified", "uncertain_link", "no_link") for p in pull_rows
        )
        if not repo_unverified_keys and not unverified_pulls_count:
            unverified_status = "observed"
            unverified_count = 0
            unverified_note = "No unverified issues in %s and no unverified landed PRs in this week." % repository
        else:
            unverified_status = "unknown"
            unverified_count = None
            unverified_note = (
                "Weekly unverified issue count is unknown because verified output does not assign a week "
                "to unverified issues. This week has %d unverified/unlinked landed PR(s); %s has %d "
                "undated unverified issue(s) overall (listed below)."
                % (unverified_pulls_count, repository, len(repo_unverified_keys))
            )

    # Build buckets with direct deduplicated issue links.
    buckets = [
        dict(
            id="bucket-merged",
            label="Merged work (deduplicated landed issues)",
            count=len(merged_issue_keys),
            status="observed",
            note=(
                "%d landed PR(s) on the default branch linked to %d deduplicated issue(s)."
                % (landed_pulls_count, len(merged_issue_keys))
                + (" Includes cross-cohort PR landings from issues accepted in an earlier week."
                   if kind == "weekly" and len(merged_issue_keys) > len(accepted_keys) else "")
                + (" %d landed PR(s) have unverified, uncertain or missing issue links."
                   % unverified_pulls_count if unverified_pulls_count else "")
            ),
            issue_keys=merged_issue_keys,
        ),
        dict(
            id="bucket-accepted",
            label="Verified accepted issues",
            count=len(accepted_keys),
            status="observed",
            note=(
                "Issues counted once in their first standing acceptance cohort (clean + observing + regressed + unclear = %d)."
                % len(accepted_keys)
            ),
            issue_keys=accepted_keys,
        ),
        dict(
            id="bucket-clean",
            label="Verified clean (complete observation)",
            count=len(clean_keys),
            status="observed",
            note="Complete 7-day watched observation window with no in-window regression and no loose ends.",
            issue_keys=clean_keys,
        ),
        dict(
            id="bucket-observing",
            label="Still in observation (all pending)",
            count=len(pending_keys),
            status="observed",
            note=(
                "7-day observation window is not complete (%d still running, %d unwatched past window end, %d already regressed). Never counted as clean."
                % (len(pending_running_keys), len(pending_unwatched_keys), len(pending_regressed_keys))
            ),
            issue_keys=pending_keys,
        ),
        dict(
            id="bucket-observing-running",
            label="Still running (unfinished window)",
            count=len(pending_running_keys),
            status="observed",
            note="7-day observation window ends after as_of with no regression recorded yet; not clean yet.",
            issue_keys=pending_running_keys,
        ),
        dict(
            id="bucket-observing-unwatched",
            label="Unwatched past window end",
            count=len(pending_unwatched_keys),
            status="observed",
            note="7-day window ended at or before as_of, but repository watch coverage has not reached its end. Missing watch evidence — not clean.",
            issue_keys=pending_unwatched_keys,
        ),
        dict(
            id="bucket-pending-regressed",
            label="Pending observation — already regressed",
            count=len(pending_regressed_keys),
            status="observed",
            note="Still inside the 7-day window, but a regression has already been recorded.",
            issue_keys=pending_regressed_keys,
        ),
        dict(
            id="bucket-reopened",
            label="Reopened in 7-day window",
            count=len(reopened_7d_keys),
            status="observed",
            note="Accepted issues with a recorded reopen inside the 7-day window (matches verified issues_by_regression.reopened).",
            issue_keys=reopened_7d_keys,
        ),
        dict(
            id="bucket-reverted",
            label="Reverted in 7-day window",
            count=len(reverted_7d_keys),
            status="observed",
            note="Accepted issues with a recorded revert inside the 7-day window (matches verified issues_by_regression.reverted).",
            issue_keys=reverted_7d_keys,
        ),
        dict(
            id="bucket-follow-up",
            label="Follow-up fix in 7-day window",
            count=len(follow_up_7d_keys),
            status="observed",
            note="Accepted issues with a recorded follow-up fix inside the 7-day window (matches verified issues_by_regression.follow_up).",
            issue_keys=follow_up_7d_keys,
        ),
        dict(
            id="bucket-regressed-complete",
            label="Regressed in 7 days (complete windows)",
            count=len(regressed_complete_keys),
            status="observed",
            note="Complete watched 7-day windows that recorded an in-window regression (matches verified windows.regressed).",
            issue_keys=regressed_complete_keys,
        ),
        dict(
            id="bucket-regressed",
            label="Regressed in 7 days (all kinds, complete + pending)",
            count=len(regressed_any_7d_keys),
            status="observed",
            note=(
                "Deduplicated issues with any 7-day regression: %d complete window(s) + %d pending window(s) already regressed "
                "(by kind, overlapping: %d reopened, %d reverted, %d follow-up fix)."
                % (len(regressed_complete_keys), len(pending_regressed_keys),
                   len(reopened_7d_keys), len(reverted_7d_keys), len(follow_up_7d_keys))
            ),
            issue_keys=regressed_any_7d_keys,
        ),
        dict(
            id="bucket-unclear-window",
            label="Unclear 7-day observation",
            count=len(unclear_win_keys),
            status="observed",
            note="Window completed with no logged regression, but GitHub shows unexplained activity (e.g., undated reopen or unclassified PR). Not clean.",
            issue_keys=unclear_win_keys,
        ),
        dict(
            id="bucket-late",
            label="Delayed / late acceptance evidence",
            count=len(late_keys),
            status="observed",
            note="Acceptance evidence recorded after the cohort week ended.",
            issue_keys=late_keys,
        ),
        dict(
            id="bucket-regressed-later",
            label="Regressed after 7-day window",
            count=len(regressed_later_keys),
            status="observed",
            note="Reopen, revert or follow-up fix recorded after the 7-day window closed.",
            issue_keys=regressed_later_keys,
        ),
        dict(
            id="bucket-unverified",
            label="Unverified landed work" if kind != "weekly" else "Unverified landed work (repository undated)",
            count=unverified_count,
            status=unverified_status,
            note=unverified_note,
            issue_keys=repo_unverified_keys,
        ),
        dict(
            id="bucket-unclear-issue",
            label="Unclear landing status" if kind != "weekly" else "Unclear landing status (repository undated)",
            count=len(repo_unclear_keys) if kind != "weekly" else (0 if not repo_unclear_keys else None),
            status="observed" if (kind != "weekly" or not repo_unclear_keys) else "unknown",
            note=(
                "GitHub evidence does not establish whether work reached the default branch."
                if kind != "weekly"
                else "Verified output does not assign a week to unclear issues; repository items are shown below."
            ),
            issue_keys=repo_unclear_keys,
        ),
        dict(
            id="bucket-not-landed",
            label="Not landed / merged off default" if kind != "weekly" else "Not landed / off default (repository undated)",
            count=len(repo_not_landed_keys) if kind != "weekly" else (0 if not repo_not_landed_keys else None),
            status="observed" if (kind != "weekly" or not repo_not_landed_keys) else "unknown",
            note=(
                "Open, in-progress, or merged only onto a non-default stack/feature branch."
                if kind != "weekly"
                else "Verified output does not assign a week to non-landed issues; repository items are shown below."
            ),
            issue_keys=repo_not_landed_keys,
        ),
    ]
    if sc_only_keys or (has_scorecard and kind in ("all", "repository")):
        buckets.append(dict(
            id="bucket-scorecard-only",
            label="Scorecard-only issues (not in verified report)",
            count=len(sc_only_keys),
            status="observed",
            note="Issues present in the scorecard event log with no matching entry in verified outcomes.",
            issue_keys=sc_only_keys,
        ))
    buckets_by_id = {b["id"]: b for b in buckets}

    # Build source reconciliation rows against verified and scorecard reports!
    reconciliation = _reconcile_cohort(
        kind, repository, verified_data, scorecard_data, source_block,
        issues_by_key, accepted_keys, clean_keys, pending_keys, pending_regressed_keys,
        regressed_complete_keys, unclear_win_keys, reopened_7d_keys, reverted_7d_keys,
        follow_up_7d_keys, regressed_later_keys, late_keys,
        repo_unverified_keys, repo_unclear_keys, repo_not_landed_keys,
        sc_only_keys, pull_rows, landed_pulls_count, off_default_pulls_count,
    )

    # Collect cohort-level evidence gaps.
    gaps = _cohort_gaps(
        kind, repository, week, verified_data, scorecard_data,
        issues_list, pull_rows, pending_running_keys, pending_unwatched_keys,
        unclear_win_keys, repo_unverified_keys, sc_only_keys,
    )

    counts = dict(
        landed_pulls=landed_pulls_count,
        merged_pulls_total=len(pull_rows),
        off_default_pulls=off_default_pulls_count,
        unverified_pulls=unverified_pulls_count,
        merged_issues=len(merged_issue_keys),
        accepted=len(accepted_keys),
        clean=len(clean_keys),
        observing=len(pending_keys),
        pending_running=len(pending_running_keys),
        pending_unwatched=len(pending_unwatched_keys),
        pending_regressed=len(pending_regressed_keys),
        regressed_complete=len(regressed_complete_keys),
        regressed_any_7d=len(regressed_any_7d_keys),
        unclear_window=len(unclear_win_keys),
        reopened_7d=len(reopened_7d_keys),
        reverted_7d=len(reverted_7d_keys),
        follow_up_7d=len(follow_up_7d_keys),
        regressed_later=len(regressed_later_keys),
        late_evidence=len(late_keys),
        unverified=unverified_count,
        unverified_status=unverified_status,
        repo_unverified=len(repo_unverified_keys),
        unclear_issues=len(repo_unclear_keys) if kind != "weekly" else None,
        not_landed=len(repo_not_landed_keys) if kind != "weekly" else None,
        scorecard_only=len(sc_only_keys) if has_scorecard else None,
        deduplicated_issues=len(issues_list),
    )

    return dict(
        id=cohort_id,
        kind=kind,
        filename=filename,
        label=label,
        repository=repository,
        week=week,
        counts=counts,
        buckets=buckets,
        buckets_by_id=buckets_by_id,
        merged_pulls=pull_rows,
        issues=issues_list,
        issues_by_key=issues_by_key,
        reconciliation=reconciliation,
        gaps=gaps,
        first_check=source_block["first_check"],
        interventions=source_block["interventions"],
    )


def _reconcile_cohort(
    kind, repository, verified_data, scorecard_data, source_block,
    issues_by_key, accepted_keys, clean_keys, pending_keys, pending_regressed_keys,
    regressed_complete_keys, unclear_win_keys, reopened_7d_keys, reverted_7d_keys,
    follow_up_7d_keys, regressed_later_keys, late_keys,
    repo_unverified_keys, repo_unclear_keys, repo_not_landed_keys,
    sc_only_keys, pull_rows, landed_pulls_count, off_default_pulls_count,
):
    has_scorecard = scorecard_data is not None
    rows = []

    def add(metric, v_val, d_val, s_val, status, explanation, target):
        rows.append(dict(
            metric=metric, verified=v_val, drilldown=d_val, scorecard=s_val,
            status=status, explanation=explanation, target=target,
        ))

    if has_scorecard and kind == "all":
        sc_sum = scorecard_data["summary"]
        sc_out = sc_sum["outcomes"]
        sc_chg = sc_sum["changes"]
        sc_landed_issues = sc_out["landed"]
        sc_accepted = sc_out["accepted"]
        sc_reopened = sc_out["reopened"]
        sc_landed_not_acc = sc_out["landed_not_accepted"]
        sc_off_default = sc_out["verified_off_default"]
        sc_changes_on_default = sc_chg["on_default"]
        sc_changes_elsewhere = sc_chg["landed_elsewhere"]
        sc_total_issues = sc_sum["issues"]
    elif has_scorecard and kind == "repository":
        scoped_sc = [
            rec["scorecard"] for rec in issues_by_key.values() if rec["scorecard"] is not None
        ]
        sc_landed_issues = sum(r["landed_minute"] is not None for r in scoped_sc)
        sc_accepted = sum(r["accepted_minute"] is not None for r in scoped_sc)
        sc_reopened = sum(r["reopened"] > 0 for r in scoped_sc)
        sc_landed_not_acc = sc_landed_issues - sc_accepted
        sc_off_default = sum(r["verified_off_default"] for r in scoped_sc)
        sc_changes_on_default = None
        sc_changes_elsewhere = None
        sc_total_issues = len(scoped_sc)
    else:
        sc_landed_issues = sc_accepted = sc_reopened = sc_landed_not_acc = None
        sc_off_default = sc_changes_on_default = sc_changes_elsewhere = sc_total_issues = None

    # 1. Landed pull requests on default branch
    add(
        "Landed pull requests (on default)",
        str(source_block["landed_pulls"]),
        str(landed_pulls_count),
        "%d changes on default" % sc_changes_on_default if sc_changes_on_default is not None else (
            "not per-repository in scorecard" if has_scorecard and kind == "repository"
            else "not week-sliced in scorecard" if has_scorecard else "no scorecard supplied"
        ),
        "reconciled" if landed_pulls_count == source_block["landed_pulls"] else "mismatch",
        "Matches verified landed_pulls exactly. Multiple PRs can belong to one issue, and rework/unlinked PRs are counted here.",
        "merged-pulls",
    )

    # 2. Verified accepted issues
    if has_scorecard and sc_accepted is not None:
        both_acc = sum(
            1 for k in accepted_keys
            if issues_by_key[k]["scorecard"] and issues_by_key[k]["scorecard"]["accepted_minute"] is not None
        )
        v_only_acc = [
            k for k in accepted_keys
            if not issues_by_key[k]["scorecard"] or issues_by_key[k]["scorecard"]["accepted_minute"] is None
        ]
        s_only_acc = [
            k for k, rec in issues_by_key.items()
            if k not in accepted_keys and rec["scorecard"] and rec["scorecard"]["accepted_minute"] is not None
        ]
        if not v_only_acc and not s_only_acc:
            acc_status = "reconciled"
            acc_note = "Exact agreement between verified and scorecard (%d issues)." % both_acc
        else:
            acc_status = "explained_difference"
            parts = ["%d accepted in both" % both_acc]
            if v_only_acc:
                parts.append("verified only: " + ", ".join(v_only_acc))
            if s_only_acc:
                parts.append("scorecard only: " + ", ".join(s_only_acc))
            acc_note = "; ".join(parts) + ". Reopens clear scorecard acceptance, while verified requires evidence."
    else:
        acc_status = "reconciled" if not has_scorecard else "cohort_scope_limit"
        acc_note = (
            "Matches verified accepted_issues (%d = %d clean + %d observing + %d regressed + %d unclear)."
            % (len(accepted_keys), len(clean_keys), len(pending_keys),
               len(regressed_complete_keys), len(unclear_win_keys))
        )
    add(
        "Verified accepted issues",
        str(source_block["accepted_issues"]),
        str(len(accepted_keys)),
        str(sc_accepted) if sc_accepted is not None else (
            "no weekly cohort in scorecard" if has_scorecard else "no scorecard supplied"
        ),
        acc_status,
        acc_note,
        "bucket-accepted",
    )

    # 3. Observation windows (clean, observing, regressed, unclear)
    add(
        "Clean (complete 7-day window)",
        str(source_block["windows"]["clean"]),
        str(len(clean_keys)),
        "not tracked in scorecard",
        "reconciled",
        "Only complete watched windows with no in-window regression and no loose ends.",
        "bucket-clean",
    )
    add(
        "Still in observation (pending)",
        str(source_block["windows"]["pending"]),
        "%d (%d already regressed)" % (len(pending_keys), len(pending_regressed_keys)),
        "not tracked in scorecard",
        "reconciled",
        "Unfinished or unwatched 7-day observation periods; kept separate from clean.",
        "bucket-observing",
    )
    add(
        "Regressed in 7 days (complete windows)",
        str(source_block["windows"]["regressed"]),
        str(len(regressed_complete_keys)),
        "not tracked in scorecard",
        "reconciled",
        "Matches verified windows.regressed. Total deduplicated 7-day regressed including pending = %d."
        % (len(regressed_complete_keys) + len(pending_regressed_keys)),
        "bucket-regressed-complete",
    )
    add(
        "Unclear 7-day observation",
        str(source_block["windows"]["unclear"]),
        str(len(unclear_win_keys)),
        "not tracked in scorecard",
        "reconciled",
        "Complete windows with unexplained GitHub activity (never counted as clean).",
        "bucket-unclear-window",
    )

    # 4. Reopened issues
    if has_scorecard and sc_reopened is not None:
        reop_status = "reconciled" if sc_reopened == len(reopened_7d_keys) else "explained_difference"
        reop_note = (
            "Verified counts in-window reopens (%d); scorecard counts any event-log reopen (%d). "
            "Other 7-day regressions in verified: %d reverted, %d follow-up fix."
            % (len(reopened_7d_keys), sc_reopened, len(reverted_7d_keys), len(follow_up_7d_keys))
        )
    else:
        reop_status = "reconciled"
        reop_note = (
            "Matches verified issues_by_regression.reopened. Other 7-day regressions: %d reverted, %d follow-up fix; after 7 days: %d."
            % (len(reverted_7d_keys), len(follow_up_7d_keys), len(regressed_later_keys))
        )
    add(
        "Reopened issues (7-day window)",
        str(source_block["issues_by_regression"]["reopened"]),
        str(len(reopened_7d_keys)),
        str(sc_reopened) if sc_reopened is not None else (
            "no weekly cohort in scorecard" if has_scorecard else "no scorecard supplied"
        ),
        reop_status,
        reop_note,
        "bucket-reopened",
    )

    # 5. Delayed / late acceptance evidence
    add(
        "Delayed acceptance (late evidence)",
        str(source_block["late_evidence"]),
        str(len(late_keys)),
        "not tracked in scorecard",
        "reconciled",
        "Issues whose acceptance evidence was recorded after the cohort week ended.",
        "bucket-late",
    )

    # 6. Unverified landed issues
    if kind in ("all", "repository"):
        v_unv = str(len(repo_unverified_keys))
        d_unv = str(len(repo_unverified_keys))
        if has_scorecard and sc_landed_not_acc is not None:
            unv_status = "reconciled" if sc_landed_not_acc == len(repo_unverified_keys) else "explained_difference"
            unv_note = (
                "Verified unverified issues (%d) vs scorecard landed_not_accepted (%d). "
                "Differences arise when reopened issues lose scorecard acceptance or an acceptance lacks evidence."
                % (len(repo_unverified_keys), sc_landed_not_acc)
            )
        else:
            unv_status = "reconciled"
            unv_note = "Issues with landed work on the default branch and no standing acceptance."
    else:
        v_unv = "undated by week (%d in %s)" % (len(repo_unverified_keys), repository)
        d_unv = "0" if (not repo_unverified_keys and not sum(
            p["link"] in ("unverified", "uncertain_link", "no_link") for p in pull_rows
        )) else "Unknown for week (%d in %s)" % (len(repo_unverified_keys), repository)
        unv_status = "cohort_scope_limit" if repo_unverified_keys else "reconciled"
        unv_note = "Verified output does not assign a week to unverified issues; shown at repository level instead of assuming zero."
    add(
        "Unverified landed issues",
        v_unv,
        d_unv,
        "%d landed_not_accepted" % sc_landed_not_acc if sc_landed_not_acc is not None else (
            "no weekly cohort in scorecard" if has_scorecard else "no scorecard supplied"
        ),
        unv_status,
        unv_note,
        "bucket-unverified",
    )

    # 7. Off-default / stack merges & scorecard coverage
    if kind in ("all", "repository"):
        add(
            "Merged off default (stack/feature branches)",
            "%d merged PR(s) not on default" % off_default_pulls_count,
            "%d PR(s), %d not-landed issue(s)" % (off_default_pulls_count, len(repo_not_landed_keys)),
            (
                "%d verified_off_default issue(s)" % sc_off_default
                + (", %d change(s) landed elsewhere" % sc_changes_elsewhere if sc_changes_elsewhere is not None else "")
            ) if sc_off_default is not None else "no scorecard supplied",
            "reconciled" if has_scorecard else "missing_source",
            "Merged into a stack or non-default branch does not count as landed on the default branch or verified accepted.",
            "bucket-not-landed",
        )
        v_total = sum(1 for r in issues_by_key.values() if r["source"] == "verified")
        joined = sum(1 for r in issues_by_key.values() if r["source"] == "verified" and r["scorecard"] is not None)
        add(
            "Deduplicated issues coverage",
            str(v_total),
            "%d total (%d verified%s)" % (
                len(issues_by_key), v_total,
                ", %d scorecard-only" % len(sc_only_keys) if sc_only_keys else "",
            ),
            "%d (%d joined, %d scorecard-only)" % (sc_total_issues, joined, len(sc_only_keys))
            if sc_total_issues is not None else "no scorecard supplied",
            "reconciled" if (has_scorecard and joined == v_total and not sc_only_keys) else (
                "explained_difference" if has_scorecard else "missing_source"
            ),
            (
                "All verified and scorecard issues match 1-to-1."
                if (has_scorecard and joined == v_total and not sc_only_keys)
                else "Verified issues without scorecard: %d. Scorecard issues without verified: %d."
                % (v_total - joined, len(sc_only_keys))
                if has_scorecard
                else "No scorecard report supplied; only verified issues are present."
            ),
            "issues",
        )
    return rows


def _cohort_gaps(
    kind, repository, week, verified_data, scorecard_data,
    issues_list, pull_rows, pending_running_keys, pending_unwatched_keys,
    unclear_win_keys, repo_unverified_keys, sc_only_keys,
):
    gaps = []
    if verified_data["recorded_later"]:
        gaps.append(
            "%d log record(s) recorded after as_of (%s) were excluded from the verified report."
            % (verified_data["recorded_later"], verified_data["as_of"])
        )
    repos = verified_data["repositories"] if kind == "all" else {repository: verified_data["repositories"][repository]}
    for repo_name, info in sorted(repos.items()):
        if info["observed_through"] is None:
            gaps.append(
                "%s has no regression watch record (observed_through is null); observation windows cannot be marked clean."
                % repo_name
            )
        elif info["observed_through"] < info["read_at"]:
            gaps.append(
                "%s regression watch ends at %s, before its GitHub read at %s."
                % (repo_name, info["observed_through"], info["read_at"])
            )
    if pending_running_keys:
        gaps.append(
            "%d accepted issue(s) are still inside an unfinished 7-day observation window (%s) and must not be read as clean."
            % (len(pending_running_keys), ", ".join(pending_running_keys))
        )
    if pending_unwatched_keys:
        gaps.append(
            "%d accepted issue(s) passed their 7-day end time without watch coverage (%s) and cannot be marked clean."
            % (len(pending_unwatched_keys), ", ".join(pending_unwatched_keys))
        )
    if unclear_win_keys:
        gaps.append(
            "%d accepted issue(s) have unclear 7-day windows (%s) due to unexplained GitHub activity."
            % (len(unclear_win_keys), ", ".join(unclear_win_keys))
        )
    if kind == "weekly" and repo_unverified_keys:
        gaps.append(
            "Verified output does not assign a week to unverified issues (%d undated in %s: %s)."
            % (len(repo_unverified_keys), repository, ", ".join(repo_unverified_keys))
        )
    for pull in pull_rows:
        if pull["link"] in ("no_link", "uncertain_link"):
            label = "no issue link" if pull["link"] == "no_link" else "only an uncertain issue link"
            gaps.append("Merged PR %s#%d has %s." % (pull["repository"], pull["pull"], label))
        if pull["unresolved_references"]:
            gaps.append(
                "Merged PR %s#%d references unresolved issue(s): %s."
                % (pull["repository"], pull["pull"], ", ".join("#%d" % n for n in pull["unresolved_references"]))
            )
    for item in verified_data["unnamed_links"]:
        if kind == "all" or item["repository"] == repository:
            gaps.append(
                "%s#%d has %d unnamed closing link(s) or commit(s) in GitHub outcomes."
                % (item["repository"], item["issue"], item["count"])
            )
    for item in verified_data["unmatched_records"]:
        if kind == "all" or item["repository"] == repository:
            gaps.append(
                "Unmatched log record %s for %s: %s." % (item["id"], item["repository"], item["reason"])
            )
    if scorecard_data is None:
        gaps.append(
            "No scorecard report was provided; event-log retries, attempt timing, and off-default flags are missing (unknown, not zero)."
        )
    else:
        missing_sc = [r["key"] for r in issues_list if r["source"] == "verified" and r["scorecard"] is None]
        if missing_sc:
            gaps.append(
                "%d verified issue(s) have no matching scorecard entry: %s."
                % (len(missing_sc), ", ".join(missing_sc))
            )
        if sc_only_keys:
            gaps.append(
                "%d scorecard issue(s) are not in the verified report: %s."
                % (len(sc_only_keys), ", ".join(sc_only_keys))
            )
        if kind == "weekly":
            gaps.append(
                "Scorecard uses relative minutes without UTC dates, so scorecard totals reconcile on the repository and all-cohorts views."
            )
    return gaps


def build(verified_data, scorecard_data=None):
    """Build the complete delivery drill-down view across All, Repository and Weekly cohorts."""
    validate_verified(verified_data)
    if scorecard_data is not None:
        validate_scorecard(scorecard_data)

    pull_map = _pull_attribution_map(verified_data)
    unnamed_map = {
        canonical_key(item["repository"], item["issue"]): item["count"]
        for item in verified_data["unnamed_links"]
    }
    all_verified_by_key = {
        canonical_key(row["repository"], row["issue"]): row
        for row in verified_data["issues"]
    }
    sc_issues = scorecard_data["issues"] if scorecard_data is not None else {}

    # Build deterministic cohort registry: All cohorts, Repositories, Weekly cohorts.
    specs = [("all", "all", "All cohorts", None, None, verified_data["summary"])]
    for repo_name in sorted(verified_data["repositories"]):
        specs.append((
            "repo:%s" % repo_name, "repository", repo_name, repo_name, None,
            verified_data["repositories"][repo_name],
        ))
    for cohort in sorted(verified_data["cohorts"], key=lambda c: (c["week"] or "undated", c["repository"])):
        week_label = cohort["week"] or "undated"
        specs.append((
            "cohort:%s/%s" % (week_label, cohort["repository"]),
            "weekly",
            "%s · %s" % (week_label, cohort["repository"]),
            cohort["repository"],
            cohort["week"],
            cohort,
        ))

    other_ids = [spec[0] for spec in specs[1:]]
    slug_map = unique_slugs(other_ids, "view")
    filenames = {"all": "index.html"}
    for cid in other_ids:
        filenames[cid] = slug_map[cid] + ".html"

    cohorts = []
    cohorts_by_id = {}
    for cid, kind, label, repo, week, block in specs:
        if kind == "all":
            accepted_keys = [
                k for k, r in all_verified_by_key.items() if r["state"] == "accepted"
            ]
            scope_pulls = list(verified_data["merged_pulls"])
        elif kind == "repository":
            accepted_keys = [
                k for k, r in all_verified_by_key.items()
                if r["state"] == "accepted" and r["repository"] == repo
            ]
            scope_pulls = [m for m in verified_data["merged_pulls"] if m["repository"] == repo]
        else:
            accepted_keys = [
                k for k, r in all_verified_by_key.items()
                if r["state"] == "accepted" and r["repository"] == repo and r["week"] == week
            ]
            scope_pulls = [
                m for m in verified_data["merged_pulls"]
                if m["landing"] == "landed" and m["repository"] == repo and m["week"] == week
            ]

        view = _build_cohort_view(
            cid, kind, filenames[cid], label, repo, week,
            verified_data, scorecard_data, pull_map, unnamed_map,
            block, accepted_keys, scope_pulls, all_verified_by_key, sc_issues,
        )
        cohorts.append(view)
        cohorts_by_id[cid] = view

    return dict(
        as_of=verified_data["as_of"],
        window_days=verified_data["window_days"],
        records=verified_data["records"],
        recorded_later=verified_data["recorded_later"],
        has_scorecard=scorecard_data is not None,
        scorecard_as_of_minute=scorecard_data["as_of_minute"] if scorecard_data else None,
        scorecard_events=scorecard_data["events"] if scorecard_data else None,
        repositories=verified_data["repositories"],
        cohorts=cohorts,
        cohorts_by_id=cohorts_by_id,
    )
