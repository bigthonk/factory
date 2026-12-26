"""Load, validate, join and reconcile verified and scorecard outputs for delivery drill-down.

Offline and read-only. Consumes existing JSON outputs from metrics/verified and metrics/scorecard
without modifying shared schemas.
"""
import json
import re
from collections import Counter
from datetime import datetime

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


def is_in(value, allowed):
    return isinstance(value, str) and value in allowed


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
    """Validate a metrics/verified JSON report, observation coverage, PR references and reconciliation."""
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
    if type(data["window_days"]) is not int or data["window_days"] != verified.WINDOW_DAYS:
        raise ValueError(
            "verified report window_days must equal %d (got %r)"
            % (verified.WINDOW_DAYS, data["window_days"])
        )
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
        if "read_at" not in repo_info or not verified.is_time(repo_info["read_at"]):
            raise ValueError("repository %s has invalid read_at" % repo_name)
        if repo_info["read_at"] > data["as_of"]:
            raise ValueError("repository %s read_at cannot be after as_of" % repo_name)
        if "observed_through" not in repo_info:
            raise ValueError("repository %s is missing observed_through" % repo_name)
        obs = repo_info["observed_through"]
        if obs is not None and not verified.is_time(obs):
            raise ValueError("repository %s has invalid observed_through" % repo_name)
        if obs is not None and obs > repo_info["read_at"]:
            raise ValueError("repository %s observed_through cannot exceed read_at" % repo_name)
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

    merged_pulls = data["merged_pulls"]
    if not isinstance(merged_pulls, list):
        raise ValueError("verified report merged_pulls must be a list")
    pulls_by_key = {}
    for index, pull in enumerate(merged_pulls):
        where = "merged_pulls[%d]: " % index
        if not isinstance(pull, dict):
            raise ValueError(where + "must be an object")
        req_pull = {"repository", "pull", "link", "landing", "week", "unresolved_references"}
        if not req_pull <= set(pull):
            raise ValueError(where + "missing required fields")
        repo = pull["repository"]
        if not is_in(repo, repositories):
            raise ValueError(where + "repository not found in repositories")
        if not verified.is_number(pull["pull"]):
            raise ValueError(where + "pull must be a positive integer")
        key = (repo, pull["pull"])
        if key in pulls_by_key:
            raise ValueError("duplicate merged_pull for %s#%d" % key)
        pulls_by_key[key] = pull
        if not is_in(pull["link"], LINK_KINDS):
            raise ValueError(where + "invalid link kind")
        if not is_in(pull["landing"], LANDING_STATES):
            raise ValueError(where + "invalid landing state")
        if pull["week"] is not None and not is_week(pull["week"]):
            raise ValueError(where + "invalid week")
        refs = pull["unresolved_references"]
        if not isinstance(refs, list) or not all(verified.is_number(n) for n in refs):
            raise ValueError(where + "unresolved_references must be a list of positive integers")

    issues = data["issues"]
    if not isinstance(issues, list):
        raise ValueError("verified report issues must be a list")
    seen_issues = set()
    accepted_pull_keys = set()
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
        if not is_in(repo, repositories):
            raise ValueError(where + "repository not found in repositories")
        if not verified.is_number(row["issue"]):
            raise ValueError(where + "issue must be a positive integer")
        key = (repo, row["issue"])
        if key in seen_issues:
            raise ValueError("duplicate issue row for %s#%d" % key)
        seen_issues.add(key)
        if not is_in(row["github_status"], STATUSES):
            raise ValueError(where + "invalid github_status")
        if not is_in(row["state"], STATES):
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
        if not isinstance(row["regressions"], list):
            raise ValueError(where + "regressions must be a list")
        for reg in row["regressions"]:
            if (not isinstance(reg, dict)
                    or set(reg) != {"kind", "at", "pull", "in_window"}
                    or not is_in(reg["kind"], REGRESSION_KINDS)
                    or not verified.is_time(reg["at"])
                    or (reg["pull"] is not None and not verified.is_number(reg["pull"]))
                    or not isinstance(reg["in_window"], bool)):
                raise ValueError(where + "invalid regression record")
            if reg["at"] > data["as_of"]:
                raise ValueError(where + "regression timestamp cannot be after as_of")
        if row["state"] == "accepted":
            if (row["accepted_at"] is None or row["evidence"] is None
                    or row["evidence_recorded_at"] is None or row["week"] is None):
                raise ValueError(
                    where + "accepted issue needs accepted_at, evidence, evidence_recorded_at and week"
                )
            if row["accepted_at"] > data["as_of"]:
                raise ValueError(where + "accepted_at cannot be after as_of")
            if row["evidence_recorded_at"] > data["as_of"]:
                raise ValueError(where + "evidence_recorded_at cannot be after as_of")
            expected_week = verified.week_of(row["accepted_at"])
            if row["week"] != expected_week:
                raise ValueError(where + "week does not match accepted_at")
            expected_late = row["evidence_recorded_at"] >= verified.add_days(expected_week + "T00:00:00Z", 7)
            if row["late_evidence"] != expected_late:
                raise ValueError(where + "late_evidence does not match evidence_recorded_at and week")
            if not row["pulls"]:
                raise ValueError(where + "accepted issue needs at least one pull")
            for p_num in row["pulls"]:
                p_row = pulls_by_key.get((repo, p_num))
                if p_row is None:
                    raise ValueError(where + "accepted pull #%d not found in merged_pulls" % p_num)
                if p_row["landing"] != "landed" or p_row["link"] != "accepted":
                    raise ValueError(
                        where + "accepted pull #%d must have landing='landed' and link='accepted'" % p_num
                    )
                accepted_pull_keys.add((repo, p_num))
            if not is_in(row["first_check"], CHECK_RESULTS):
                raise ValueError(where + "accepted issue needs valid first_check")
            win = row["window"]
            if (not isinstance(win, dict)
                    or set(win) != {"status", "ends_at", "regressed", "loose_ends"}
                    or not is_in(win["status"], WINDOW_STATUSES)
                    or not verified.is_time(win["ends_at"])
                    or not isinstance(win["regressed"], bool)
                    or not isinstance(win["loose_ends"], list)
                    or not all(isinstance(s, str) for s in win["loose_ends"])):
                raise ValueError(where + "accepted issue has invalid window")
            expected_end = verified.add_days(row["accepted_at"], data["window_days"])
            if win["ends_at"] != expected_end:
                raise ValueError(where + "window.ends_at does not match accepted_at + window_days")
            for reg in row["regressions"]:
                if reg["at"] < row["accepted_at"]:
                    raise ValueError(where + "regression timestamp precedes accepted_at")
                if reg["in_window"] != (reg["at"] < win["ends_at"]):
                    raise ValueError(where + "regression in_window flag does not match window.ends_at")
            in_win = any(r["in_window"] for r in row["regressions"])
            if win["regressed"] != in_win:
                raise ValueError(where + "window.regressed does not match in_window regressions")
            obs = repositories[repo]["observed_through"]
            if obs is None or obs < win["ends_at"]:
                expected_status = "pending"
            elif win["regressed"]:
                expected_status = "regressed"
            elif win["loose_ends"]:
                expected_status = "unclear"
            else:
                expected_status = "clean"
            if win["status"] != expected_status:
                raise ValueError(
                    "%swindow.status (%s) contradicts observation coverage and evidence (expected %s)"
                    % (where, win["status"], expected_status)
                )
        else:
            if row["window"] is not None:
                raise ValueError(where + "non-accepted issue must not have a window")
            if row["pulls"]:
                raise ValueError(where + "non-accepted issue must not list standing accepted pulls")
            if row["first_check"] is not None and not is_in(row["first_check"], CHECK_RESULTS):
                raise ValueError(where + "invalid first_check")
        people = row["interventions"]
        if (not isinstance(people, dict)
                or set(people) != {"status", "count", "minutes", "without_minutes"}
                or not is_in(people["status"], INTERVENTION_STATUSES)
                or not all(is_nonneg_int(people[k]) for k in ("count", "minutes", "without_minutes"))):
            raise ValueError(where + "invalid interventions object")

    for p_key, p_row in pulls_by_key.items():
        if p_row["link"] == "accepted":
            if p_row["landing"] != "landed" or p_key not in accepted_pull_keys:
                raise ValueError(
                    "merged_pull %s#%d has link='accepted' without a matching landed accepted issue" % p_key
                )

    cohorts = data["cohorts"]
    if not isinstance(cohorts, list):
        raise ValueError("verified report cohorts must be a list")
    seen_cohorts = set()
    for index, cohort in enumerate(cohorts):
        where = "cohorts[%d]: " % index
        if not isinstance(cohort, dict) or not {"repository", "week"} <= set(cohort):
            raise ValueError(where + "must be an object with repository and week")
        repo, week = cohort["repository"], cohort["week"]
        if not is_in(repo, repositories):
            raise ValueError(where + "repository not found in repositories")
        if week is not None and not is_week(week):
            raise ValueError(where + "invalid week")
        if (repo, week) in seen_cohorts:
            raise ValueError("duplicate cohort for (%s, %s)" % (repo, week))
        seen_cohorts.add((repo, week))
        _check_summary_block(cohort, where)

    if not isinstance(data["unnamed_links"], list):
        raise ValueError("verified report unnamed_links must be a list")
    for index, item in enumerate(data["unnamed_links"]):
        if (not isinstance(item, dict) or set(item) != {"repository", "issue", "count"}
                or not is_in(item["repository"], repositories)
                or not verified.is_number(item["issue"])
                or not is_nonneg_int(item["count"])):
            raise ValueError("unnamed_links[%d]: invalid entry" % index)

    if not isinstance(data["unmatched_records"], list):
        raise ValueError("verified report unmatched_records must be a list")
    for index, item in enumerate(data["unmatched_records"]):
        if (not isinstance(item, dict) or set(item) != {"id", "repository", "reason"}
                or not verified.is_plain(item["id"])
                or not verified.is_plain(item["repository"])
                or not isinstance(item["reason"], str)):
            raise ValueError("unmatched_records[%d]: invalid entry" % index)

    # Check internal reconciliation of verified report against its own rows.
    _verify_block_matches(summary, verified.summarize(issues, merged_pulls), "summary: ")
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
        _verify_block_matches(repo_info, verified.summarize(repo_issues, repo_merges),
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
        _verify_block_matches(cohort, verified.summarize(c_issues, c_merges),
                              "cohort (%s, %s): " % (repo, week))
    return data


def validate_scorecard(data):
    """Validate a metrics/scorecard JSON report, nested types, cutoffs and reconstructible totals."""
    if not isinstance(data, dict):
        raise ValueError("scorecard report must be a JSON object")
    required = {"as_of_minute", "events", "summary", "issues"}
    missing = required - set(data)
    if missing:
        raise ValueError("scorecard report missing fields: " + ", ".join(sorted(missing)))
    if not is_nonneg_int(data["as_of_minute"]) or not is_nonneg_int(data["events"]):
        raise ValueError("scorecard as_of_minute and events must be nonnegative integers")
    as_of_minute = data["as_of_minute"]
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
            if val is not None:
                if not is_nonneg_int(val):
                    raise ValueError(where + minute_field + " must be a nonnegative integer or null")
                if val > as_of_minute:
                    raise ValueError(where + minute_field + " cannot exceed as_of_minute")
        if row["accepted_minute"] is not None:
            if row["landed_minute"] is None:
                raise ValueError(where + "accepted_minute requires landed_minute")
            if row["accepted_minute"] < row["landed_minute"]:
                raise ValueError(where + "accepted_minute cannot precede landed_minute")
        if not isinstance(row["verified_off_default"], bool):
            raise ValueError(where + "verified_off_default must be boolean")
        if not is_nonneg_int(row["reopened"]) or not is_nonneg_int(row["interventions"]):
            raise ValueError(where + "reopened and interventions must be nonnegative integers")

        fc = row["first_check"]
        if not isinstance(fc, dict) or "status" not in fc or "result" not in fc:
            raise ValueError(where + "invalid first_check")
        if not is_in(fc["status"], SCORECARD_STATUSES):
            raise ValueError(where + "invalid first_check status")
        if fc["status"] == "observed":
            if not is_in(fc["result"], ("passed", "failed")):
                raise ValueError(where + "observed first_check requires passed or failed result")
        elif fc["result"] is not None:
            raise ValueError(where + "non-observed first_check must have null result")

        ret = row["retries"]
        if not isinstance(ret, dict) or not {"status", "count", "parallel"} <= set(ret):
            raise ValueError(where + "invalid retries")
        if not is_in(ret["status"], SCORECARD_STATUSES):
            raise ValueError(where + "invalid retries status")
        if ret["status"] == "observed":
            if not is_nonneg_int(ret["count"]) or not is_nonneg_int(ret["parallel"]):
                raise ValueError(where + "observed retries require nonnegative integer count and parallel")
        elif ret["count"] is not None or ret["parallel"] is not None:
            raise ValueError(where + "non-observed retries must have null count and parallel")

        for timing in ("queue_time", "active_time", "review_delay"):
            part = row[timing]
            if not isinstance(part, dict) or "status" not in part or "minutes" not in part:
                raise ValueError(where + "invalid " + timing)
            if not is_in(part["status"], SCORECARD_STATUSES):
                raise ValueError(where + "invalid " + timing + " status")
            if part["status"] in ("observed", "open"):
                if not is_nonneg_int(part["minutes"]):
                    raise ValueError(where + timing + " requires nonnegative integer minutes")
            elif part["minutes"] is not None:
                raise ValueError(where + timing + " must have null minutes when " + part["status"])
        active = row["active_time"]
        if "worker_minutes" not in active:
            raise ValueError(where + "active_time missing worker_minutes")
        if active["status"] in ("observed", "open"):
            if not is_nonneg_int(active["worker_minutes"]):
                raise ValueError(where + "active_time requires nonnegative integer worker_minutes")
        elif active["worker_minutes"] is not None:
            raise ValueError(where + "active_time worker_minutes must be null when " + active["status"])
        rev = row["review_delay"]
        if "reviews" not in rev or not is_nonneg_int(rev["reviews"]):
            raise ValueError(where + "review_delay requires nonnegative integer reviews")

    summary = data["summary"]
    req_summary = {
        "issues", "outcomes", "changes", "first_check", "retries",
        "interventions", "queue_time", "active_time", "review_delay",
    }
    if not isinstance(summary, dict) or not req_summary <= set(summary):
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

    # Recompute and verify all other reconstructible scorecard summary blocks.
    fc_rows = [r["first_check"] for r in rows]
    expected_fc = dict(
        scorecard.coverage(fc_rows),
        passed=sum(r["result"] == "passed" for r in fc_rows),
    )
    if summary["first_check"] != expected_fc:
        raise ValueError("scorecard summary.first_check does not reconcile with issue rows")

    ret_rows = [r["retries"] for r in rows]
    obs_ret = [r for r in ret_rows if r["status"] == "observed"]
    expected_ret = dict(
        scorecard.coverage(ret_rows),
        count=sum(r["count"] for r in obs_ret),
        parallel=sum(r["parallel"] for r in obs_ret),
    )
    if summary["retries"] != expected_ret:
        raise ValueError("scorecard summary.retries does not reconcile with issue rows")

    expected_int = dict(
        count=sum(r["interventions"] for r in rows),
        issues=sum(r["interventions"] > 0 for r in rows),
    )
    if summary["interventions"] != expected_int:
        raise ValueError("scorecard summary.interventions does not reconcile with issue rows")

    expected_q = scorecard.summarize_time([r["queue_time"] for r in rows])
    if summary["queue_time"] != expected_q:
        raise ValueError("scorecard summary.queue_time does not reconcile with issue rows")

    act_rows = [r["active_time"] for r in rows]
    expected_act = dict(
        scorecard.summarize_time(act_rows),
        worker_minutes=sum(r["worker_minutes"] for r in act_rows if r["status"] == "observed"),
    )
    if summary["active_time"] != expected_act:
        raise ValueError("scorecard summary.active_time does not reconcile with issue rows")

    rev_rows = [r["review_delay"] for r in rows]
    expected_rev = dict(
        scorecard.summarize_time(rev_rows),
        reviews=sum(r["reviews"] for r in rev_rows),
    )
    if summary["review_delay"] != expected_rev:
        raise ValueError("scorecard summary.review_delay does not reconcile with issue rows")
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
    """Classify an issue's observation state, preserving both watch coverage and regressions."""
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
    loose_note = (
        " Unexplained loose ends also present: %s." % "; ".join(win["loose_ends"])
        if win["loose_ends"] else ""
    )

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
            detail="Complete 7-day window ending %s recorded an in-window regression.%s"
            % (ends_at, loose_note),
        )
    if status == "unclear":
        return dict(
            code="unclear",
            label="Unclear observation (not clean)",
            detail="Window reached %s, but unexplained evidence remains: %s."
            % (ends_at, "; ".join(win["loose_ends"])),
        )
    elapsed = ends_at <= as_of
    if win["regressed"]:
        if elapsed:
            return dict(
                code="pending_unwatched_regressed",
                label="Unwatched past end — regressed",
                detail="7-day window ended at %s, repository watch covers only through %s (missing watch coverage), and an in-window regression is already recorded.%s"
                % (ends_at, watched_text, loose_note),
            )
        return dict(
            code="pending_running_regressed",
            label="Still in observation — already regressed",
            detail="7-day window runs until %s (watched through %s) and has already recorded an in-window regression.%s"
            % (ends_at, watched_text, loose_note),
        )
    if elapsed:
        return dict(
            code="pending_unwatched",
            label="Unwatched past window end (not clean)",
            detail="7-day window ended at %s, but repository regression watch only covers through %s. Missing watch evidence — not clean.%s"
            % (ends_at, watched_text, loose_note),
        )
    return dict(
        code="pending_running",
        label="Still in observation (unfinished)",
        detail="7-day observation window is unfinished until %s (watched through %s). Not clean yet.%s"
        % (ends_at, watched_text, loose_note),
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
        if row["evidence_recorded_at"] < row["accepted_at"]:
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
        for end in win["loose_ends"]:
            gaps.append("Unexplained window evidence: %s." % end)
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
            gaps.append(
                "Scorecard flags verified_off_default (an accepted event exists without confirmed default-branch landing)."
            )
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
        gaps.append("Scorecard flags verified_off_default (accepted event without confirmed default-branch landing).")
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


def _compare_issue_sets(v_keys, s_keys, uncovered_v_keys):
    """Compare two issue sets by exact membership, accounting for missing scorecard coverage."""
    v_set, s_set = set(v_keys), set(s_keys)
    agreed = _sort_issue_keys(v_set & s_set)
    v_only = _sort_issue_keys(v_set - s_set)
    s_only = _sort_issue_keys(s_set - v_set)
    if v_only or s_only:
        status = "explained_difference"
    elif uncovered_v_keys:
        status = "partial_coverage"
    else:
        status = "reconciled"
    return status, agreed, v_only, s_only


def _format_set_diff(agreed, v_only, s_only, uncovered_v_keys=(), suffix=""):
    parts = ["%d matched in both" % len(agreed)]
    if v_only:
        parts.append("verified only: " + ", ".join(v_only))
    if s_only:
        parts.append("scorecard only: " + ", ".join(s_only))
    if not v_only and not s_only and uncovered_v_keys:
        parts.append(
            "uncovered in scorecard (%d): %s" % (len(uncovered_v_keys), ", ".join(uncovered_v_keys))
        )
    text = "; ".join(parts) + "."
    return text + (" " + suffix if suffix else "")


def _build_cohort_view(
    cohort_id, kind, filename, label, repository, week,
    verified_data, scorecard_data, pull_map, unnamed_map,
    source_block, cohort_accepted_keys, scope_pulls,
    all_verified_by_key, sc_issues,
):
    has_scorecard = scorecard_data is not None
    as_of = verified_data["as_of"]
    repositories = verified_data["repositories"]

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

    landed_pull_rows = [p for p in pull_rows if p["landing"] == "landed"]
    off_default_pull_rows = [p for p in pull_rows if p["landing"] == "not_on_default"]
    unknown_landing_pull_rows = [p for p in pull_rows if p["landing"] == "unknown"]
    not_merged_pull_rows = [p for p in pull_rows if p["landing"] == "not_merged"]
    unverified_landed_pull_rows = [
        p for p in landed_pull_rows if p["link"] in ("unverified", "uncertain_link", "no_link")
    ]

    # Exact deduplicated bucket memberships.
    accepted_keys = _sort_issue_keys(cohort_accepted_keys)
    clean_keys = [k for k in accepted_keys if issues_by_key[k]["window"]["status"] == "clean"]
    pending_keys = [k for k in accepted_keys if issues_by_key[k]["window"]["status"] == "pending"]
    pending_running_keys = [k for k in pending_keys if issues_by_key[k]["observation"]["code"] == "pending_running"]
    pending_unwatched_keys = [k for k in pending_keys if issues_by_key[k]["observation"]["code"] == "pending_unwatched"]
    pending_running_regressed_keys = [
        k for k in pending_keys if issues_by_key[k]["observation"]["code"] == "pending_running_regressed"
    ]
    pending_unwatched_regressed_keys = [
        k for k in pending_keys if issues_by_key[k]["observation"]["code"] == "pending_unwatched_regressed"
    ]
    pending_regressed_keys = _sort_issue_keys(
        set(pending_running_regressed_keys) | set(pending_unwatched_regressed_keys)
    )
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

    fc_passed_keys = [k for k in accepted_keys if issues_by_key[k]["first_check"] == "passed"]
    fc_observed_keys = [k for k in accepted_keys if issues_by_key[k]["first_check"] in ("passed", "failed")]
    fc_missing_keys = [k for k in accepted_keys if issues_by_key[k]["first_check"] == "missing"]
    ppl_observed_keys = [k for k in accepted_keys if issues_by_key[k]["interventions"]["status"] == "observed"]
    ppl_incomplete_keys = [k for k in accepted_keys if issues_by_key[k]["interventions"]["status"] == "incomplete"]
    ppl_missing_keys = [k for k in accepted_keys if issues_by_key[k]["interventions"]["status"] == "missing"]

    repo_unverified_keys = [
        k for k in _sort_issue_keys(issue_roles) if issues_by_key[k]["state"] == "unverified"
    ]
    repo_unclear_keys = [
        k for k in _sort_issue_keys(issue_roles) if issues_by_key[k]["state"] == "unclear"
    ]
    repo_not_landed_keys = [
        k for k in _sort_issue_keys(issue_roles) if issues_by_key[k]["state"] == "not_landed"
    ]
    repo_merged_elsewhere_keys = [
        k for k in repo_not_landed_keys if issues_by_key[k]["github_status"] == "merged_elsewhere"
    ]

    # Scorecard populations in scope (for all/repository views).
    scoped_sc = {
        k: rec["scorecard"] for k, rec in issues_by_key.items() if rec["scorecard"] is not None
    } if (has_scorecard and kind in ("all", "repository")) else {}
    sc_landed_keys = _sort_issue_keys(k for k, r in scoped_sc.items() if r["landed_minute"] is not None)
    sc_accepted_keys = _sort_issue_keys(k for k, r in scoped_sc.items() if r["accepted_minute"] is not None)
    sc_reopened_keys = _sort_issue_keys(k for k, r in scoped_sc.items() if r["reopened"] > 0)
    sc_landed_not_acc_keys = _sort_issue_keys(
        k for k, r in scoped_sc.items() if r["landed_minute"] is not None and r["accepted_minute"] is None
    )
    sc_off_default_keys = _sort_issue_keys(k for k, r in scoped_sc.items() if r["verified_off_default"])

    if kind in ("all", "repository"):
        merged_issue_keys = _sort_issue_keys(set(accepted_keys) | set(repo_unverified_keys))
        landed_pulls_count = len(landed_pull_rows)
        off_default_pulls_count = len(off_default_pull_rows)
        unknown_landing_pulls_count = len(unknown_landing_pull_rows)
        unverified_pulls_count = len(unverified_landed_pull_rows)
        unverified_status = "observed"
        unverified_count = len(repo_unverified_keys)
        unverified_note = (
            "Issues with landed work on the default branch but no standing acceptance evidence."
            if repo_unverified_keys else "No unverified landed issues in this scope."
        )
        merged_note = (
            "%d landed PR(s) on the default branch linked to %d deduplicated landed issue(s)."
            % (landed_pulls_count, len(merged_issue_keys))
            + (" %d landed PR(s) have unverified, uncertain or missing issue links."
               % unverified_pulls_count if unverified_pulls_count else "")
        )
    else:
        merged_issue_keys = _sort_issue_keys(
            {k for pull in landed_pull_rows for k in pull["issue_keys"]}
        )
        cross_weeks = sorted({
            issues_by_key[k]["week"]
            for k in merged_issue_keys
            if issue_roles.get(k) == "cross_cohort_landing" and issues_by_key[k]["week"]
        })
        landed_pulls_count = len(landed_pull_rows)
        off_default_pulls_count = None
        unknown_landing_pulls_count = None
        unverified_pulls_count = len(unverified_landed_pull_rows)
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
        cross_note = (
            " Includes PR landings for issues whose acceptance cohort is another week (%s)."
            % ", ".join(cross_weeks)
            if cross_weeks else ""
        )
        merged_note = (
            "%d landed PR(s) on the default branch in this week attributed to %d deduplicated issue(s)."
            % (landed_pulls_count, len(merged_issue_keys))
            + cross_note
            + (" %d landed PR(s) have unverified, uncertain or missing issue links."
               % unverified_pulls_count if unverified_pulls_count else "")
        )

    incomplete_obs = bool(pending_keys or unclear_win_keys)
    obs_qual = (
        " Observation is incomplete (%d pending, %d unclear), so zero recorded regressions is not a clean result."
        % (len(pending_keys), len(unclear_win_keys))
        if incomplete_obs else ""
    )

    buckets = [
        dict(
            id="bucket-merged",
            label="Merged work (deduplicated landed issues)",
            count=len(merged_issue_keys),
            status="observed",
            note=merged_note,
            issue_keys=merged_issue_keys,
        ),
        dict(
            id="bucket-accepted",
            label="Verified accepted issues",
            count=len(accepted_keys),
            status="observed",
            note=(
                "Issues counted once in their first standing acceptance cohort "
                "(clean + observing + regressed + unclear = %d)." % len(accepted_keys)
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
                "7-day observation window is not complete (%d still running, %d unwatched past window end, "
                "%d already regressed [%d running, %d unwatched]). Never counted as clean."
                % (len(pending_running_keys), len(pending_unwatched_keys), len(pending_regressed_keys),
                   len(pending_running_regressed_keys), len(pending_unwatched_regressed_keys))
            ),
            issue_keys=pending_keys,
        ),
        dict(
            id="bucket-observing-running",
            label="Still running (unfinished window, no regression yet)",
            count=len(pending_running_keys),
            status="observed",
            note="7-day observation window ends after as_of with no regression recorded yet; not clean yet.",
            issue_keys=pending_running_keys,
        ),
        dict(
            id="bucket-observing-unwatched",
            label="Unwatched past window end (no regression recorded)",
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
            note=(
                "Pending observation windows with an in-window regression already recorded "
                "(%d still running, %d unwatched past window end)."
                % (len(pending_running_regressed_keys), len(pending_unwatched_regressed_keys))
            ),
            issue_keys=pending_regressed_keys,
        ),
        dict(
            id="bucket-reopened",
            label="Reopened in 7-day window",
            count=len(reopened_7d_keys),
            status="observed",
            note="Accepted issues with a recorded reopen inside the 7-day window (matches verified issues_by_regression.reopened)." + obs_qual,
            issue_keys=reopened_7d_keys,
        ),
        dict(
            id="bucket-reverted",
            label="Reverted in 7-day window",
            count=len(reverted_7d_keys),
            status="observed",
            note="Accepted issues with a recorded revert inside the 7-day window (matches verified issues_by_regression.reverted)." + obs_qual,
            issue_keys=reverted_7d_keys,
        ),
        dict(
            id="bucket-follow-up",
            label="Follow-up fix in 7-day window",
            count=len(follow_up_7d_keys),
            status="observed",
            note="Accepted issues with a recorded follow-up fix inside the 7-day window (matches verified issues_by_regression.follow_up)." + obs_qual,
            issue_keys=follow_up_7d_keys,
        ),
        dict(
            id="bucket-regressed-complete",
            label="Regressed in 7 days (complete windows)",
            count=len(regressed_complete_keys),
            status="observed",
            note="Complete watched 7-day windows that recorded an in-window regression (matches verified windows.regressed)." + obs_qual,
            issue_keys=regressed_complete_keys,
        ),
        dict(
            id="bucket-regressed",
            label="Regressed in 7 days (all kinds, complete + pending)",
            count=len(regressed_any_7d_keys),
            status="observed",
            note=(
                "Deduplicated issues with any recorded 7-day regression: %d complete window(s) + %d pending window(s) already regressed "
                "(by kind, overlapping: %d reopened, %d reverted, %d follow-up fix)."
                % (len(regressed_complete_keys), len(pending_regressed_keys),
                   len(reopened_7d_keys), len(reverted_7d_keys), len(follow_up_7d_keys))
            ) + obs_qual,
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
            id="bucket-first-check-passed",
            label="First check passed (accepted issues)",
            count=len(fc_passed_keys),
            status="observed",
            note="Accepted issues whose first check passed.",
            issue_keys=fc_passed_keys,
        ),
        dict(
            id="bucket-first-check-observed",
            label="First check observed (accepted issues)",
            count=len(fc_observed_keys),
            status="observed",
            note="Accepted issues with an observed first check (passed or failed).",
            issue_keys=fc_observed_keys,
        ),
        dict(
            id="bucket-first-check-missing",
            label="First check missing (accepted issues)",
            count=len(fc_missing_keys),
            status="observed",
            note="Accepted issues whose first check is missing (never counted as passed or failed).",
            issue_keys=fc_missing_keys,
        ),
        dict(
            id="bucket-interventions-observed",
            label="Intervention minutes complete (accepted issues)",
            count=len(ppl_observed_keys),
            status="observed",
            note="Accepted issues with complete human intervention minutes recorded (including explicit 0 min).",
            issue_keys=ppl_observed_keys,
        ),
        dict(
            id="bucket-interventions-incomplete",
            label="Intervention minutes incomplete (accepted issues)",
            count=len(ppl_incomplete_keys),
            status="observed",
            note="Accepted issues with at least one intervention missing minutes.",
            issue_keys=ppl_incomplete_keys,
        ),
        dict(
            id="bucket-interventions-missing",
            label="Intervention record missing (accepted issues)",
            count=len(ppl_missing_keys),
            status="observed",
            note="Accepted issues with no intervention record (unknown, not zero).",
            issue_keys=ppl_missing_keys,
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
            id="bucket-merged-elsewhere",
            label="Merged off default (github_status=merged_elsewhere)" if kind != "weekly"
            else "Merged off default (repository undated)",
            count=len(repo_merged_elsewhere_keys) if kind != "weekly" else (0 if not repo_merged_elsewhere_keys else None),
            status="observed" if (kind != "weekly" or not repo_merged_elsewhere_keys) else "unknown",
            note="Issues confirmed merged only onto a non-default stack or feature branch.",
            issue_keys=repo_merged_elsewhere_keys,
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
    if scoped_sc:
        buckets += [
            dict(
                id="bucket-sc-landed",
                label="Scorecard: landed on default",
                count=len(sc_landed_keys),
                status="observed",
                note="Issues in scope with a non-null landed_minute in the scorecard report.",
                issue_keys=sc_landed_keys,
            ),
            dict(
                id="bucket-sc-accepted",
                label="Scorecard: currently accepted",
                count=len(sc_accepted_keys),
                status="observed",
                note="Issues in scope with a non-null accepted_minute in the scorecard report.",
                issue_keys=sc_accepted_keys,
            ),
            dict(
                id="bucket-sc-reopened",
                label="Scorecard: reopened",
                count=len(sc_reopened_keys),
                status="observed",
                note="Issues in scope with reopened > 0 in the scorecard report.",
                issue_keys=sc_reopened_keys,
            ),
            dict(
                id="bucket-sc-landed-not-accepted",
                label="Scorecard: landed, not accepted",
                count=len(sc_landed_not_acc_keys),
                status="observed",
                note="Issues in scope with landed_minute set and accepted_minute null in the scorecard report.",
                issue_keys=sc_landed_not_acc_keys,
            ),
            dict(
                id="bucket-sc-off-default",
                label="Scorecard: accepted without default landing (verified_off_default)",
                count=len(sc_off_default_keys),
                status="observed",
                note="Issues with verified_off_default=true in scorecard (accepted event without confirmed default-branch landing; does not prove a branch merge).",
                issue_keys=sc_off_default_keys,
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

    reconciliation = _reconcile_cohort(
        kind, repository, scorecard_data, source_block,
        issues_by_key, merged_issue_keys, accepted_keys, clean_keys,
        pending_keys, pending_regressed_keys, regressed_complete_keys,
        unclear_win_keys, reopened_7d_keys, reverted_7d_keys,
        follow_up_7d_keys, regressed_later_keys, late_keys,
        repo_unverified_keys, repo_merged_elsewhere_keys, sc_only_keys,
        scoped_sc, sc_landed_keys, sc_accepted_keys, sc_reopened_keys,
        sc_landed_not_acc_keys, sc_off_default_keys,
        landed_pulls_count, off_default_pulls_count, unknown_landing_pulls_count,
        unverified_pulls_count,
    )

    gaps = _cohort_gaps(
        kind, repository, verified_data, scorecard_data,
        issues_list, pull_rows, pending_running_keys, pending_unwatched_keys,
        pending_unwatched_regressed_keys, unclear_win_keys,
        repo_unverified_keys, unknown_landing_pull_rows, sc_only_keys,
    )

    counts = dict(
        landed_pulls=landed_pulls_count,
        merged_pulls_total=len(pull_rows),
        off_default_pulls=off_default_pulls_count,
        unknown_landing_pulls=unknown_landing_pulls_count,
        not_merged_pulls=len(not_merged_pull_rows) if kind != "weekly" else None,
        unverified_pulls=unverified_pulls_count,
        merged_issues=len(merged_issue_keys),
        accepted=len(accepted_keys),
        clean=len(clean_keys),
        observing=len(pending_keys),
        pending_running=len(pending_running_keys),
        pending_unwatched=len(pending_unwatched_keys),
        pending_regressed=len(pending_regressed_keys),
        pending_running_regressed=len(pending_running_regressed_keys),
        pending_unwatched_regressed=len(pending_unwatched_regressed_keys),
        regressed_complete=len(regressed_complete_keys),
        regressed_any_7d=len(regressed_any_7d_keys),
        unclear_window=len(unclear_win_keys),
        incomplete_observation=incomplete_obs,
        reopened_7d=len(reopened_7d_keys),
        reverted_7d=len(reverted_7d_keys),
        follow_up_7d=len(follow_up_7d_keys),
        regressed_later=len(regressed_later_keys),
        late_evidence=len(late_keys),
        unverified=unverified_count,
        unverified_status=unverified_status,
        repo_unverified=len(repo_unverified_keys),
        unclear_issues=len(repo_unclear_keys) if kind != "weekly" else None,
        merged_elsewhere_issues=len(repo_merged_elsewhere_keys) if kind != "weekly" else None,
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
        pull_groups=dict(
            landed=landed_pull_rows,
            off_default=off_default_pull_rows,
            unknown=unknown_landing_pull_rows,
            not_merged=not_merged_pull_rows,
            unverified=unverified_landed_pull_rows,
        ),
        issues=issues_list,
        issues_by_key=issues_by_key,
        reconciliation=reconciliation,
        gaps=gaps,
        first_check=source_block["first_check"],
        interventions=source_block["interventions"],
    )


def _reconcile_cohort(
    kind, repository, scorecard_data, source_block,
    issues_by_key, merged_issue_keys, accepted_keys, clean_keys,
    pending_keys, pending_regressed_keys, regressed_complete_keys,
    unclear_win_keys, reopened_7d_keys, reverted_7d_keys,
    follow_up_7d_keys, regressed_later_keys, late_keys,
    repo_unverified_keys, repo_merged_elsewhere_keys, sc_only_keys,
    scoped_sc, sc_landed_keys, sc_accepted_keys, sc_reopened_keys,
    sc_landed_not_acc_keys, sc_off_default_keys,
    landed_pulls_count, off_default_pulls_count, unknown_landing_pulls_count,
    unverified_pulls_count,
):
    has_scorecard = scorecard_data is not None
    verified_keys_in_scope = _sort_issue_keys(
        k for k, rec in issues_by_key.items() if rec["source"] == "verified"
    )
    uncovered_v_keys = _sort_issue_keys(
        k for k in verified_keys_in_scope if issues_by_key[k]["scorecard"] is None
    )
    # Require actual scorecard coverage in scope before comparing outcome sets!
    has_sc_coverage = has_scorecard and kind in ("all", "repository") and bool(scoped_sc)
    no_repo_sc_coverage = has_scorecard and kind in ("all", "repository") and not scoped_sc and (
        bool(verified_keys_in_scope) or bool(scorecard_data["issues"])
    )

    sc_changes_on_default = scorecard_data["summary"]["changes"]["on_default"] if (has_scorecard and kind == "all") else None
    sc_changes_elsewhere = scorecard_data["summary"]["changes"]["landed_elsewhere"] if (has_scorecard and kind == "all") else None
    sc_total_issues = scorecard_data["summary"]["issues"] if (has_scorecard and kind == "all") else (
        len(scoped_sc) if has_scorecard and kind == "repository" else None
    )

    rows = []

    def add(metric, v_val, d_val, s_val, status, explanation, target,
            v_target=None, s_target=None, extra_targets=()):
        rows.append(dict(
            metric=metric,
            verified=v_val,
            drilldown=d_val,
            scorecard=s_val,
            status=status,
            explanation=explanation,
            target=target,
            v_target=v_target if v_target is not None else target,
            s_target=s_target,
            extra_targets=list(extra_targets),
        ))

    def no_sc_text():
        if not has_scorecard:
            return "no scorecard supplied", "missing_source"
        if kind == "weekly":
            return "not week-sliced in scorecard", "cohort_scope_limit"
        if no_repo_sc_coverage:
            return "no matching scorecard issues in scope", "missing_source"
        return "0 (no issues in either source)", "reconciled"

    # 1. Landed pull requests on default branch
    if sc_changes_on_default is not None:
        pr_status = "incomparable_measure"
        pr_sc_text = "%d changes on default" % sc_changes_on_default
        pr_note = (
            "Drill-down matches verified landed_pulls (%d) exactly. Scorecard counts event-log changes on default (%d), "
            "which is a different unit and coverage (excludes unlinked/rework PRs without events)."
            % (landed_pulls_count, sc_changes_on_default)
        )
    elif has_scorecard:
        pr_status = "cohort_scope_limit" if kind == "weekly" else "incomparable_measure"
        pr_sc_text = "not week-sliced in scorecard" if kind == "weekly" else "not per-repository in scorecard"
        pr_note = "Drill-down matches verified landed_pulls (%d) exactly; scorecard change totals are global only." % landed_pulls_count
    else:
        pr_status = "missing_source"
        pr_sc_text = "no scorecard supplied"
        pr_note = "Drill-down matches verified landed_pulls (%d) exactly; no scorecard was provided." % landed_pulls_count
    add(
        "Landed pull requests (on default)",
        str(source_block["landed_pulls"]),
        str(landed_pulls_count),
        pr_sc_text,
        pr_status,
        pr_note,
        "pulls-landed",
    )

    # 2. Deduplicated landed issues
    if has_sc_coverage:
        st, agreed, v_only, s_only = _compare_issue_sets(merged_issue_keys, sc_landed_keys, uncovered_v_keys)
        add(
            "Landed issues (deduplicated)",
            "%d (%d accepted + %d unverified)" % (len(merged_issue_keys), len(accepted_keys), len(repo_unverified_keys)),
            str(len(merged_issue_keys)),
            "%d landed" % len(sc_landed_keys),
            st,
            _format_set_diff(agreed, v_only, s_only, uncovered_v_keys,
                             "Compares exact issue membership across verified landed issues and scorecard landed issues."),
            "bucket-merged",
            s_target="bucket-sc-landed",
        )
    elif kind in ("all", "repository"):
        s_txt, st = no_sc_text()
        add(
            "Landed issues (deduplicated)",
            "%d (%d accepted + %d unverified)" % (len(merged_issue_keys), len(accepted_keys), len(repo_unverified_keys)),
            str(len(merged_issue_keys)),
            s_txt,
            st,
            "Matches verified accepted + unverified landed issues; absence of scorecard coverage is never treated as zero.",
            "bucket-merged",
        )
    else:
        add(
            "Landed issues attributed in week",
            "derived from landed_pulls (%d)" % landed_pulls_count,
            str(len(merged_issue_keys)),
            "not week-sliced in scorecard" if has_scorecard else "no scorecard supplied",
            "cohort_scope_limit" if has_scorecard else "verified_only",
            "Deduplicated issues linked to PRs that landed in this week (may include issues accepted in another week).",
            "bucket-merged",
            v_target="pulls-landed",
        )

    # 3. Verified accepted issues
    if has_sc_coverage:
        st, agreed, v_only, s_only = _compare_issue_sets(accepted_keys, sc_accepted_keys, uncovered_v_keys)
        acc_note = _format_set_diff(
            agreed, v_only, s_only, uncovered_v_keys,
            "Reopens clear scorecard acceptance while verified keeps first acceptance and requires evidence."
            if st == "explained_difference" else (
                "Matched on covered issues; uncovered verified issues prevent full cross-report agreement."
                if st == "partial_coverage" else "Exact issue-set agreement with full scorecard coverage."
            ),
        )
        add("Verified accepted issues", str(source_block["accepted_issues"]), str(len(accepted_keys)),
            str(len(sc_accepted_keys)), st, acc_note, "bucket-accepted", s_target="bucket-sc-accepted")
    else:
        s_txt, st = no_sc_text()
        add(
            "Verified accepted issues",
            str(source_block["accepted_issues"]),
            str(len(accepted_keys)),
            s_txt,
            st,
            "Matches verified accepted_issues (%d = %d clean + %d observing + %d regressed + %d unclear)."
            % (len(accepted_keys), len(clean_keys), len(pending_keys),
               len(regressed_complete_keys), len(unclear_win_keys)),
            "bucket-accepted",
        )

    # 4. Observation windows (verified-only dimension)
    add(
        "Clean (complete 7-day window)",
        str(source_block["windows"]["clean"]),
        str(len(clean_keys)),
        "not tracked in scorecard",
        "verified_only",
        "Matches verified windows.clean. Only complete watched windows with no in-window regression and no loose ends.",
        "bucket-clean",
    )
    add(
        "Still in observation (pending)",
        str(source_block["windows"]["pending"]),
        "%d (%d already regressed)" % (len(pending_keys), len(pending_regressed_keys)),
        "not tracked in scorecard",
        "verified_only",
        "Matches verified windows.pending and pending_with_regression. Unfinished or unwatched windows stay separate from clean.",
        "bucket-observing",
    )
    add(
        "Regressed in 7 days (complete windows)",
        str(source_block["windows"]["regressed"]),
        str(len(regressed_complete_keys)),
        "not tracked in scorecard",
        "verified_only",
        "Matches verified windows.regressed. Total deduplicated 7-day regressed including pending = %d."
        % (len(regressed_complete_keys) + len(pending_regressed_keys)),
        "bucket-regressed-complete",
    )
    add(
        "Unclear 7-day observation",
        str(source_block["windows"]["unclear"]),
        str(len(unclear_win_keys)),
        "not tracked in scorecard",
        "verified_only",
        "Matches verified windows.unclear. Complete windows with unexplained GitHub activity (never counted as clean).",
        "bucket-unclear-window",
    )

    # 5. Reopened issues
    if has_sc_coverage:
        st, agreed, v_only, s_only = _compare_issue_sets(reopened_7d_keys, sc_reopened_keys, uncovered_v_keys)
        reop_note = _format_set_diff(
            agreed, v_only, s_only, uncovered_v_keys,
            "Verified counts in-window reopens; scorecard counts any event-log reopen. "
            "Other verified 7-day regressions: %d reverted, %d follow-up fix."
            % (len(reverted_7d_keys), len(follow_up_7d_keys)),
        )
        add("Reopened issues (7-day window)", str(source_block["issues_by_regression"]["reopened"]),
            str(len(reopened_7d_keys)), str(len(sc_reopened_keys)), st, reop_note,
            "bucket-reopened", s_target="bucket-sc-reopened")
    else:
        s_txt, st = no_sc_text()
        add(
            "Reopened issues (7-day window)",
            str(source_block["issues_by_regression"]["reopened"]),
            str(len(reopened_7d_keys)),
            s_txt,
            st,
            "Matches verified issues_by_regression.reopened. Other 7-day regressions: %d reverted, %d follow-up fix; after 7 days: %d."
            % (len(reverted_7d_keys), len(follow_up_7d_keys), len(regressed_later_keys)),
            "bucket-reopened",
        )

    # 6. Delayed / late acceptance evidence
    add(
        "Delayed acceptance (late evidence)",
        str(source_block["late_evidence"]),
        str(len(late_keys)),
        "not tracked in scorecard",
        "verified_only",
        "Matches verified late_evidence: acceptance evidence recorded after the cohort week ended.",
        "bucket-late",
    )

    # 7. Unverified landed issues vs scorecard landed_not_accepted
    if kind in ("all", "repository"):
        if has_sc_coverage:
            st, agreed, v_only, s_only = _compare_issue_sets(
                repo_unverified_keys, sc_landed_not_acc_keys, uncovered_v_keys
            )
            unv_note = _format_set_diff(
                agreed, v_only, s_only, uncovered_v_keys,
                "Differences arise when reopened issues lose scorecard acceptance or an acceptance lacks verified evidence."
                if st == "explained_difference" else (
                    "Matched on covered issues; uncovered verified issues prevent full agreement."
                    if st == "partial_coverage" else "Exact issue-set agreement with full scorecard coverage."
                ),
            )
            add("Unverified landed issues", str(len(repo_unverified_keys)), str(len(repo_unverified_keys)),
                "%d landed_not_accepted" % len(sc_landed_not_acc_keys), st, unv_note,
                "bucket-unverified", s_target="bucket-sc-landed-not-accepted")
        else:
            s_txt, st = no_sc_text()
            add("Unverified landed issues", str(len(repo_unverified_keys)), str(len(repo_unverified_keys)),
                s_txt, st,
                "Matches verified issues with state=unverified; absence of scorecard coverage is never treated as zero.",
                "bucket-unverified")
    else:
        v_unv = "undated by week (%d in %s)" % (len(repo_unverified_keys), repository)
        d_unv = "0" if (not repo_unverified_keys and not unverified_pulls_count) else (
            "Unknown for week (%d in %s)" % (len(repo_unverified_keys), repository)
        )
        add(
            "Unverified landed issues",
            v_unv,
            d_unv,
            "not week-sliced in scorecard" if has_scorecard else "no scorecard supplied",
            "cohort_scope_limit" if (repo_unverified_keys or unverified_pulls_count or has_scorecard) else "verified_only",
            "Verified output does not assign a week to unverified issues; shown at repository level instead of assuming zero.",
            "bucket-unverified",
        )

    # 8. Confirmed off-default merges (verified) kept separate from scorecard verified_off_default (S3)
    if kind in ("all", "repository"):
        if sc_changes_elsewhere is not None:
            off_sc_text = "%d change(s) landed elsewhere" % sc_changes_elsewhere
            off_status = "incomparable_measure"
            off_note = (
                "Verified tracks confirmed not_on_default PRs and merged_elsewhere issues separately from unknown landings. "
                "Scorecard changes.landed_elsewhere counts event-log changes without issue attribution."
            )
        elif has_scorecard:
            off_sc_text = "not per-repository in scorecard"
            off_status = "incomparable_measure" if has_sc_coverage else "missing_source"
            off_note = (
                "Verified tracks confirmed not_on_default PRs and merged_elsewhere issues; scorecard change totals are global only."
            )
        else:
            off_sc_text = "no scorecard supplied"
            off_status = "missing_source"
            off_note = "Verified tracks confirmed not_on_default PRs and merged_elsewhere issues separately from unknown landings."
        add(
            "Confirmed off-default merges (verified)",
            "%d not_on_default PR(s), %d issue(s)" % (off_default_pulls_count, len(repo_merged_elsewhere_keys)),
            "%d PR(s), %d issue(s)" % (off_default_pulls_count, len(repo_merged_elsewhere_keys)),
            off_sc_text,
            off_status,
            off_note,
            "bucket-merged-elsewhere",
            v_target="pulls-off-default",
            extra_targets=[
                ("pulls-off-default", "%d PR(s)" % off_default_pulls_count),
                ("bucket-merged-elsewhere", "%d issue(s)" % len(repo_merged_elsewhere_keys)),
            ],
        )

        # Separate row for scorecard verified_off_default (does NOT prove a branch merge!)
        if has_sc_coverage:
            add(
                "Scorecard accepted without default landing",
                "not a direct verified category (%d merged_elsewhere)" % len(repo_merged_elsewhere_keys),
                "%d scorecard issue(s)" % len(sc_off_default_keys),
                "%d verified_off_default" % len(sc_off_default_keys),
                "incomparable_measure",
                "Scorecard sets verified_off_default whenever an acceptance event exists without a confirmed default-branch landing "
                "(including unmerged acceptances as well as off-default stack merges).",
                "bucket-sc-off-default",
                v_target="bucket-merged-elsewhere",
                s_target="bucket-sc-off-default",
            )

        if unknown_landing_pulls_count:
            add(
                "Merged PRs with unknown landing",
                "%d unknown PR(s)" % unknown_landing_pulls_count,
                str(unknown_landing_pulls_count),
                "not tracked in scorecard",
                "verified_only",
                "Missing landing evidence: kept separate from confirmed off-default merges.",
                "pulls-unknown-landing",
            )

        v_total = len(verified_keys_in_scope)
        joined = v_total - len(uncovered_v_keys)
        if not has_scorecard:
            cov_status = "missing_source"
            cov_sc = "no scorecard supplied"
            cov_note = "No scorecard report supplied; only verified issues are present."
        elif no_repo_sc_coverage:
            cov_status = "missing_source"
            cov_sc = "0 matching in scope"
            cov_note = "Scorecard has no issues matching this scope; all %d verified issue(s) lack scorecard coverage." % v_total
        elif joined == v_total and not sc_only_keys:
            cov_status = "reconciled"
            cov_sc = "%d (%d joined, 0 scorecard-only)" % (sc_total_issues, joined)
            cov_note = "All verified and scorecard issues in this scope match 1-to-1."
        else:
            cov_status = "explained_difference" if sc_only_keys else "partial_coverage"
            cov_sc = "%d (%d joined, %d scorecard-only)" % (sc_total_issues, joined, len(sc_only_keys))
            cov_note = (
                "Verified issues without scorecard: %d. Scorecard issues without verified: %d."
                % (len(uncovered_v_keys), len(sc_only_keys))
            )
        add(
            "Deduplicated issues coverage",
            str(v_total),
            "%d total (%d verified%s)" % (
                len(issues_by_key), v_total,
                ", %d scorecard-only" % len(sc_only_keys) if sc_only_keys else "",
            ),
            cov_sc,
            cov_status,
            cov_note,
            "issues",
            s_target="bucket-scorecard-only" if sc_only_keys else ("issues" if has_sc_coverage else None),
        )
    return rows


def _cohort_gaps(
    kind, repository, verified_data, scorecard_data,
    issues_list, pull_rows, pending_running_keys, pending_unwatched_keys,
    pending_unwatched_regressed_keys, unclear_win_keys,
    repo_unverified_keys, unknown_landing_pull_rows, sc_only_keys,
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
    unwatched_all = _sort_issue_keys(set(pending_unwatched_keys) | set(pending_unwatched_regressed_keys))
    if unwatched_all:
        gaps.append(
            "%d accepted issue(s) passed their 7-day end time without complete watch coverage (%s) and cannot be marked clean."
            % (len(unwatched_all), ", ".join(unwatched_all))
        )
    if unclear_win_keys:
        gaps.append(
            "%d accepted issue(s) have unclear 7-day windows (%s) due to unexplained GitHub activity."
            % (len(unclear_win_keys), ", ".join(unclear_win_keys))
        )
    for rec in issues_list:
        if rec["window"] and rec["window"]["status"] != "unclear" and rec["window"]["loose_ends"]:
            for end in rec["window"]["loose_ends"]:
                gaps.append("%s (%s window): %s." % (rec["key"], rec["window"]["status"], end))
    if kind == "weekly" and repo_unverified_keys:
        gaps.append(
            "Verified output does not assign a week to unverified issues (%d undated in %s: %s)."
            % (len(repo_unverified_keys), repository, ", ".join(repo_unverified_keys))
        )
    for pull in unknown_landing_pull_rows:
        gaps.append(
            "Merged PR %s#%d has unknown landing status (missing default-branch evidence; not confirmed off default)."
            % (pull["repository"], pull["pull"])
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
