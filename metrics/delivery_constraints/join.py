"""Join check_pressure, review_yield, timeline, and verified outputs for one cohort."""

from collections import Counter, defaultdict
from math import sqrt

from metrics.check_pressure import pressure
from metrics.verified import report as verified
from .inputs import (
    check_opaque,
    is_int,
    ms_to_utc,
    parse_utc,
    require,
    utc_to_ms,
    validate_intervals,
    validate_manifest,
)
from .intervals import (
    STAGES,
    WAIT_STAGES,
    WORK_STAGES,
    partition_window,
    summarize_from_timeline_only,
    union_length,
)

RESOLVED_CHECK_RESULTS = frozenset(("success", "neutral", "skipped"))
FAILED_CHECK_RESULTS = frozenset(("failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"))
PENDING_CHECK_RESULTS = frozenset(pressure.PENDING)
MISSING_CHECK_RESULTS = frozenset(("missing", "ambiguous", "unknown"))
ALLOWED_CHECK_RESULTS = (
    RESOLVED_CHECK_RESULTS | FAILED_CHECK_RESULTS | PENDING_CHECK_RESULTS | MISSING_CHECK_RESULTS
)
ALLOWED_HEAD_STATUSES = frozenset(("observed", "unresolved", "none_required", "unknown"))
ALLOWED_JOB_ROLES = frozenset(("required", "optional", "obsolete", "unknown"))
ALLOWED_TIMELINE_STATES = frozenset(("accepted", "open", "claim_missing", "not_claimed"))
ALLOWED_STAGE_STATUSES = frozenset(("observed", "open", "missing", "not_recorded"))
ALLOWED_VERIFIED_STATES = frozenset(("accepted", "unverified", "unclear", "not_landed"))
ALLOWED_WINDOW_STATUSES = frozenset(verified.WINDOWS)
ALLOWED_REGRESSION_KINDS = frozenset(verified.REGRESSIONS)
ALLOWED_FIRST_CHECKS = frozenset((None, "passed", "failed", "missing"))
ALLOWED_FINDING_SEVERITIES = frozenset(("nit", "should-fix", "blocker"))
ALLOWED_FINDING_SCOPES = frozenset(("in", "out"))
ALLOWED_FINDING_VERDICTS = frozenset((None, "verified", "rejected"))
ALLOWED_REVIEW_VERDICTS = frozenset((None, "clean", "changes-requested"))

ALLOWED_BLOCKER_KEYS = frozenset((
    "quota_wait",
    "ci_queue",
    "ci_failure",
    "ci_pending",
    "review_wait",
    "review_finding",
    "merge_wait",
    "human_intervention",
    "missing_acceptance_evidence",
    "regression_reopened",
    "regression_reverted",
    "regression_follow_up",
    "abandoned",
    "none_observed",
    "untimed_only",
    "unknown",
))

ACCEPTANCE_DISCREPANCIES = frozenset((
    "timeline_accepted_without_verified_record",
    "delivered_pr_missing_from_cohort_revisions",
    "manifest_abandoned_but_verified_accepted",
    "verified_accepted_not_accepted_in_timeline",
    "verified_and_timeline_acceptance_times_differ",
    "timeline_accepted_without_verified_acceptance",
))
WALL_CLOCK_DISCREPANCIES = frozenset((
    "interval_unrecorded_differs_from_timeline",
    "interval_stage_mismatch_with_timeline",
))


def wilson_ci_95(successes, total):
    """95% Wilson score interval for a binomial proportion."""
    if total <= 0:
        return None
    z = 1.96
    p = successes / total
    denom = total + z * z
    center = (successes + z * z / 2.0) / denom
    margin = z * sqrt(total * p * (1.0 - p) + z * z / 4.0) / denom
    return [round(max(0.0, center - margin), 4), round(min(1.0, center + margin), 4)]


def percentile(values, percent):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[(len(ordered) * percent + 99) // 100 - 1]


def _require_nonneg_int(value, field, *, allow_none=False):
    if value is None and allow_none:
        return None
    require(is_int(value) and value >= 0, f"expected nonnegative integer in {field}")
    return value


def _require_pos_int(value, field, *, allow_none=False):
    if value is None and allow_none:
        return None
    require(is_int(value) and value > 0, f"expected positive integer in {field}")
    return value


def _require_bool(value, field, *, allow_none=False):
    if value is None and allow_none:
        return None
    require(type(value) is bool, f"expected boolean in {field}")
    return value


def index_check_pressure(cp_out):
    if cp_out is None:
        return None
    require(isinstance(cp_out, dict), "check_pressure output must be an object")
    warnings = cp_out.get("warnings", [])
    require(isinstance(warnings, list) and all(isinstance(w, str) for w in warnings),
            "check_pressure warnings must be a list of strings")

    raw_heads = cp_out.get("heads", [])
    require(isinstance(raw_heads, list), "check_pressure heads must be a list")
    heads = {}
    for row in raw_heads:
        require(isinstance(row, dict), "check_pressure head entry must be an object")
        repo = check_opaque(row.get("repository"), "check_pressure.head.repository")
        pr = _require_pos_int(row.get("pr"), "check_pressure.head.pr")
        sha = check_opaque(row.get("head_sha"), "check_pressure.head.head_sha")
        status = row.get("status")
        require(status in ALLOWED_HEAD_STATUSES, "invalid check_pressure head status")
        _require_nonneg_int(row.get("critical_queue_s"), "check_pressure.head.critical_queue_s", allow_none=True)
        checks = row.get("checks")
        if checks is not None:
            require(isinstance(checks, list), "check_pressure head checks must be a list")
            for chk in checks:
                require(isinstance(chk, dict), "check_pressure check item must be an object")
                check_opaque(chk.get("workflow"), "check_pressure.check.workflow")
                check_opaque(chk.get("name"), "check_pressure.check.name")
                _require_pos_int(chk.get("id"), "check_pressure.check.id", allow_none=True)
                require(chk.get("result") in ALLOWED_CHECK_RESULTS, "invalid check_pressure check result")
        gates = row.get("gates")
        if gates is not None:
            require(isinstance(gates, list), "check_pressure head gates must be a list")
            for gate in gates:
                require(isinstance(gate, dict), "check_pressure gate item must be an object")
                check_opaque(gate.get("workflow"), "check_pressure.gate.workflow")
                check_opaque(gate.get("name"), "check_pressure.gate.name")
                _require_pos_int(gate.get("id"), "check_pressure.gate.id", allow_none=True)
                require(gate.get("result") in ALLOWED_CHECK_RESULTS, "invalid check_pressure gate result")
        key = (repo, pr, sha)
        require(key not in heads, "duplicate head in check_pressure output")
        heads[key] = row

    raw_jobs = cp_out.get("jobs", [])
    require(isinstance(raw_jobs, list), "check_pressure jobs must be a list")
    jobs_by_rev = defaultdict(list)
    seen_jobs = set()
    for job in raw_jobs:
        require(isinstance(job, dict), "check_pressure job entry must be an object")
        repo = check_opaque(job.get("repository"), "check_pressure.job.repository")
        pr = _require_pos_int(job.get("pr"), "check_pressure.job.pr", allow_none=True)
        sha = check_opaque(job.get("head_sha"), "check_pressure.job.head_sha")
        jid = _require_pos_int(job.get("id"), "check_pressure.job.id")
        require((repo, jid) not in seen_jobs, "duplicate job in check_pressure output")
        seen_jobs.add((repo, jid))
        check_opaque(job.get("workflow"), "check_pressure.job.workflow")
        check_opaque(job.get("name"), "check_pressure.job.name")
        require(job.get("role") in ALLOWED_JOB_ROLES, "invalid check_pressure job role")
        require(job.get("result") in ALLOWED_CHECK_RESULTS, "invalid check_pressure job result")
        _require_bool(job.get("never_started"), "check_pressure.job.never_started")
        _require_nonneg_int(job.get("queue_s"), "check_pressure.job.queue_s", allow_none=True)
        _require_nonneg_int(job.get("runner_s"), "check_pressure.job.runner_s", allow_none=True)
        _require_nonneg_int(job.get("useful_overlap_s"), "check_pressure.job.useful_overlap_s", allow_none=True)
        jobs_by_rev[(repo, pr, sha)].append(dict(
            job, queue_s=job.get("queue_s"), runner_s=job.get("runner_s"),
            useful_overlap_s=job.get("useful_overlap_s"),
        ))

    return dict(
        warnings=list(warnings),
        heads=heads,
        jobs_by_rev=jobs_by_rev,
    )


def index_review_yield(ry_out):
    if ry_out is None:
        return None
    require(isinstance(ry_out, dict) and isinstance(ry_out.get("issues"), dict),
            "review_yield output must be an object with issues")
    issues = {}
    for issue_name, row in ry_out["issues"].items():
        check_opaque(issue_name, "review_yield.issue")
        require(isinstance(row, dict) and isinstance(row.get("rounds"), list),
                "review_yield issue row must have a rounds list")
        rounds = []
        seen_events = set()
        for rnd in row["rounds"]:
            require(isinstance(rnd, dict), "review_yield round must be an object")
            check_opaque(rnd.get("event"), "review_yield.round.event")
            require(rnd["event"] not in seen_events, "duplicate review event")
            seen_events.add(rnd["event"])
            _require_pos_int(rnd.get("round"), "review_yield.round.round")
            check_opaque(rnd.get("revision"), "review_yield.round.revision")
            _require_nonneg_int(rnd.get("minutes"), "review_yield.round.minutes", allow_none=True)
            require(rnd.get("verdict") in ALLOWED_REVIEW_VERDICTS, "invalid review_yield verdict")
            _require_bool(rnd.get("stale"), "review_yield.round.stale")
            _require_bool(rnd.get("by_author"), "review_yield.round.by_author")
            findings = rnd.get("findings")
            if findings is not None:
                require(isinstance(findings, list), "review_yield findings must be a list or null")
                for item in findings:
                    require(isinstance(item, dict), "review_yield finding must be an object")
                    check_opaque(item.get("id"), "review_yield.finding.id")
                    require(item.get("severity") in ALLOWED_FINDING_SEVERITIES, "invalid finding severity")
                    require(item.get("scope") in ALLOWED_FINDING_SCOPES, "invalid finding scope")
                    require(item.get("verdict") in ALLOWED_FINDING_VERDICTS, "invalid finding verdict")
                    _require_bool(item.get("reproducible"), "review_yield.finding.reproducible", allow_none=True)
                    _require_bool(item.get("repeat"), "review_yield.finding.repeat")
                    _require_bool(item.get("recurrence"), "review_yield.finding.recurrence")
                    _require_bool(item.get("candidate"), "review_yield.finding.candidate")
                    _require_bool(item.get("first_verified"), "review_yield.finding.first_verified")
            rounds.append(dict(rnd, minutes=rnd.get("minutes"), verdict=rnd.get("verdict"), findings=findings))
        issues[issue_name] = dict(rounds=rounds)
    return issues


def index_timeline(tl_out):
    if tl_out is None:
        return None
    require(isinstance(tl_out, dict) and isinstance(tl_out.get("issues"), dict),
            "timeline output must be an object with issues")
    as_of_ms = _require_nonneg_int(tl_out.get("as_of_ms"), "timeline.as_of_ms")
    issues = {}
    for name, row in tl_out["issues"].items():
        check_opaque(name, "timeline.issue")
        require(isinstance(row, dict), "timeline issue entry must be an object")
        state = row.get("state")
        require(state in ALLOWED_TIMELINE_STATES, "invalid timeline issue state")
        if state in ("accepted", "open"):
            claim_ms = _require_nonneg_int(row.get("claim_ms"), "timeline.claim_ms")
            close_ms = _require_nonneg_int(row.get("close_ms"), "timeline.close_ms")
            require(close_ms >= claim_ms, "timeline close_ms precedes claim_ms")
            elapsed_ms = _require_nonneg_int(row.get("elapsed_ms"), "timeline.elapsed_ms")
            require(elapsed_ms == close_ms - claim_ms, "timeline elapsed_ms disagrees with window")
            _require_nonneg_int(row.get("unrecorded_ms"), "timeline.unrecorded_ms")
            _require_nonneg_int(row.get("ambiguous_ms"), "timeline.ambiguous_ms")
            stages = row.get("stages")
            require(isinstance(stages, dict) and set(stages) == set(STAGES),
                    "timeline stages must cover all defined stages")
            for stage, srow in stages.items():
                require(isinstance(srow, dict), "timeline stage entry must be an object")
                require(srow.get("status") in ALLOWED_STAGE_STATUSES, "invalid timeline stage status")
                _require_nonneg_int(srow.get("elapsed_ms"), "timeline.stage.elapsed_ms", allow_none=True)
                _require_nonneg_int(srow.get("critical_ms"), "timeline.stage.critical_ms")
            cpath = row.get("critical_path")
            require(isinstance(cpath, list), "timeline critical_path must be a list")
            previous = claim_ms
            path_ms = Counter()
            for step in cpath:
                require(isinstance(step, dict), "timeline critical_path step must be an object")
                require(step.get("stage") in STAGES, "invalid critical_path stage")
                s_ms = _require_nonneg_int(step.get("start_ms"), "timeline.step.start_ms")
                e_ms = _require_nonneg_int(step.get("end_ms"), "timeline.step.end_ms")
                require(previous <= s_ms <= e_ms <= close_ms, "overlapping or out-of-window critical_path")
                path_ms[step["stage"]] += e_ms - s_ms
                previous = e_ms
            require(sum(path_ms.values()) + row["unrecorded_ms"] + row["ambiguous_ms"] == elapsed_ms,
                    "timeline critical path does not reconcile")
            for stage, values in stages.items():
                require(path_ms[stage] == values["critical_ms"] <= (values.get("elapsed_ms") or 0) <= elapsed_ms,
                        "inconsistent timeline stage totals")
        else:
            require("claim_ms" not in row and "close_ms" not in row, "unexpected untraced timeline window")
        issues[name] = row

    raw_excl = tl_out.get("excluded_spans", [])
    require(isinstance(raw_excl, list), "timeline excluded_spans must be a list")
    excluded_by_issue = defaultdict(list)
    for row in raw_excl:
        require(isinstance(row, dict), "timeline excluded_span must be an object")
        iss = check_opaque(row.get("issue"), "timeline.excluded.issue")
        if row.get("id") != "(events)":
            check_opaque(row.get("id"), "timeline.excluded.id")
        require(row.get("stage") in STAGES, "invalid timeline excluded_span stage")
        check_opaque(row.get("reason"), "timeline.excluded.reason")
        excluded_by_issue[iss].append(row)

    return dict(as_of_ms=as_of_ms, issues=issues, excluded_by_issue=excluded_by_issue)


def index_verified(ver_out):
    if ver_out is None:
        return None
    require(isinstance(ver_out, dict) and isinstance(ver_out.get("issues"), list),
            "verified output must be an object with issues")
    as_of = ver_out.get("as_of")
    parse_utc(as_of, "verified.as_of")
    issues = {}
    for row in ver_out["issues"]:
        require(isinstance(row, dict), "verified issue entry must be an object")
        repo = check_opaque(row.get("repository"), "verified.issue.repository")
        num = _require_pos_int(row.get("issue"), "verified.issue.issue")
        state = row.get("state")
        require(state in ALLOWED_VERIFIED_STATES, "invalid verified issue state")
        if state == "accepted":
            parse_utc(row.get("accepted_at"), "verified.issue.accepted_at")
            pulls = row.get("pulls")
            require(isinstance(pulls, list) and len(pulls) > 0 and all(is_int(p) and p > 0 for p in pulls),
                    "verified accepted issue must list positive integer pulls")
        win = row.get("window")
        if win is not None:
            require(isinstance(win, dict) and win.get("status") in ALLOWED_WINDOW_STATUSES,
                    "invalid verified window status")
        require(row.get("first_check") in ALLOWED_FIRST_CHECKS, "invalid verified first_check value")
        regs = row.get("regressions", [])
        require(isinstance(regs, list), "verified regressions must be a list")
        for reg in regs:
            require(isinstance(reg, dict), "verified regression must be an object")
            require(reg.get("kind") in ALLOWED_REGRESSION_KINDS, "invalid regression kind in verified output")
            parse_utc(reg.get("at"), "verified.regression.at")
            _require_bool(reg.get("in_window"), "verified.regression.in_window")
            _require_pos_int(reg.get("pull"), "verified.regression.pull", allow_none=True)
        key = (repo, num)
        require(key not in issues, "duplicate issue in verified output")
        issues[key] = row

    return dict(as_of=as_of, issues=issues)


def summarize_revision_checks(repo, pr, sha, cp_index):
    key = (repo, pr, sha)
    linked = cp_index is not None and None not in key
    jobs = cp_index["jobs_by_rev"].get(key, []) if linked else []
    head = cp_index["heads"].get(key) if linked else None
    if not jobs and head is None:
        return dict(
            status="missing", head_status=None, critical_queue_s=None, gates=None, last_completion=None,
            jobs=None, required_jobs=None, obsolete_jobs=None, optional_jobs=None,
            queue_s=None, observed_queue_s=None, runner_s=None, observed_runner_s=None,
            useful_overlap_s=None, unknown_queue=None, unknown_runner=None,
            failed_checks=None, pending_checks=None, missing_or_ambiguous_checks=None,
            has_warnings=bool(cp_index["warnings"]) if cp_index else None,
        )
    queues = [j["queue_s"] for j in jobs if j["queue_s"] is not None]
    runners = [j["runner_s"] for j in jobs if j["runner_s"] is not None]
    overlaps = [j["useful_overlap_s"] for j in jobs if j["useful_overlap_s"] is not None]
    unknown_q = sum(j["queue_s"] is None and j["result"] != "skipped" for j in jobs)
    unknown_r = sum(j["runner_s"] is None and j["result"] != "skipped" and not j["never_started"]
                    for j in jobs)

    failed_checks = []
    pending_checks = []
    missing_or_ambiguous_checks = []

    def classify(workflow, name, jid, result):
        item = dict(workflow=workflow, name=name, id=jid, result=result)
        if result in FAILED_CHECK_RESULTS:
            failed_checks.append(item)
        elif result in PENDING_CHECK_RESULTS:
            pending_checks.append(item)
        elif result in MISSING_CHECK_RESULTS:
            missing_or_ambiguous_checks.append(item)

    if head is not None and head.get("checks") is not None:
        for check in head["checks"]:
            classify(check["workflow"], check["name"], check.get("id"), check["result"])
    else:
        for job in jobs:
            if job["role"] != "optional":
                classify(job["workflow"], job["name"], job["id"], job["result"])

    partial = (
        bool(cp_index["warnings"])
        or any(j["role"] == "unknown" for j in jobs)
        or unknown_q > 0
        or unknown_r > 0
        or bool(missing_or_ambiguous_checks)
        or (head is not None and head["status"] == "unknown")
    )
    gates = None
    if head is not None and head.get("gates") is not None:
        gates = [dict(workflow=g["workflow"], name=g["name"], id=g.get("id"), result=g["result"])
                 for g in head["gates"]]
    return dict(
        status="partial" if partial else "observed",
        head_status=head["status"] if head else None,
        critical_queue_s=head.get("critical_queue_s") if head else None,
        gates=gates,
        last_completion=head.get("last_completion") if head else None,
        jobs=len(jobs),
        required_jobs=sum(j["role"] == "required" for j in jobs),
        obsolete_jobs=sum(j["role"] == "obsolete" for j in jobs),
        optional_jobs=sum(j["role"] == "optional" for j in jobs),
        queue_s=sum(queues) if (queues and unknown_q == 0) else None,
        observed_queue_s=sum(queues) if queues else None,
        runner_s=sum(runners) if (runners and unknown_r == 0) else None,
        observed_runner_s=sum(runners) if runners else None,
        useful_overlap_s=sum(overlaps) if overlaps else None,
        unknown_queue=unknown_q,
        unknown_runner=unknown_r,
        failed_checks=failed_checks,
        pending_checks=pending_checks,
        missing_or_ambiguous_checks=missing_or_ambiguous_checks,
        has_warnings=bool(cp_index["warnings"]),
    )


def summarize_revision_reviews(rev_id, ry_issue_name, ry_index):
    if ry_index is None or ry_issue_name is None or ry_issue_name not in ry_index:
        return dict(
            status="missing",
            rounds=[],
            round_count=None,
            reviewer_minutes=None,
            observed_reviewer_minutes=None,
            missing_minutes=None,
            missing_verdicts=None,
            missing_finding_lists=None,
            new_verified=None,
            repeats=None,
            recurrences=None,
            late_blockers_reported=None,
            late_blockers_verified=None,
            late_blocker_ids=[],
            verified_late_blocker_ids=[],
        )
    ry_row = ry_index[ry_issue_name]
    matching = [r for r in ry_row["rounds"] if r["revision"] == rev_id]
    if not matching:
        return dict(
            status="observed",
            rounds=[],
            round_count=0,
            reviewer_minutes=0,
            observed_reviewer_minutes=0,
            missing_minutes=0,
            missing_verdicts=0,
            missing_finding_lists=0,
            new_verified=0,
            repeats=0,
            recurrences=0,
            late_blockers_reported=0,
            late_blockers_verified=0,
            late_blocker_ids=[],
            verified_late_blocker_ids=[],
        )

    findings = [f for r in matching for f in (r["findings"] or [])]
    timed = [r["minutes"] for r in matching if r["minutes"] is not None]
    missing_minutes = len(matching) - len(timed)
    missing_verdicts = sum(r["verdict"] is None for r in matching)
    missing_lists = sum(r["findings"] is None for r in matching)
    late = [
        f for r in matching if r["round"] >= 3
        for f in (r["findings"] or [])
        if f["candidate"] and not f["repeat"] and f["severity"] == "blocker"
    ]
    partial = missing_minutes > 0 or missing_verdicts > 0 or missing_lists > 0
    return dict(
        status="partial" if partial else "observed",
        rounds=[
            dict(
                event=r["event"],
                round=r["round"],
                minutes=r["minutes"],
                verdict=r["verdict"],
                stale=r["stale"],
                by_author=r["by_author"],
                blocking_findings=[
                    dict(
                        id=f["id"],
                        severity=f["severity"],
                        verdict=f.get("verdict"),
                        reproducible=f.get("reproducible"),
                        repeat=f["repeat"],
                        recurrence=f["recurrence"],
                        first_verified=f["first_verified"],
                        late_blocker=(r["round"] >= 3 and f["candidate"] and not f["repeat"]
                                      and f["severity"] == "blocker"),
                    )
                    for f in (r["findings"] or [])
                    if f["candidate"]
                ],
            )
            for r in matching
        ],
        round_count=len(matching),
        reviewer_minutes=sum(timed) if missing_minutes == 0 else None,
        observed_reviewer_minutes=sum(timed) if timed else None,
        missing_minutes=missing_minutes,
        missing_verdicts=missing_verdicts,
        missing_finding_lists=missing_lists,
        new_verified=None if missing_lists else sum(
            not f["repeat"] and f["candidate"] and f["first_verified"] for f in findings
        ),
        repeats=None if missing_lists else sum(f["repeat"] for f in findings),
        recurrences=None if missing_lists else sum(f["recurrence"] for f in findings),
        late_blockers_reported=None if missing_lists else len(late),
        late_blockers_verified=None if missing_lists else sum(f["first_verified"] for f in late),
        late_blocker_ids=sorted({f["id"] for f in late}),
        verified_late_blocker_ids=sorted({f["id"] for f in late if f["first_verified"]}),
    )


def detect_late_blocker_resets(revisions_joined, issue_intervals):
    """Detect late blockers (round >= 3) that triggered a subsequent revision and CI reset.

    Verifies the complete explicit trigger tuple (finding_id, round, event) and
    never claims a revision explicitly triggered by another finding or round.
    """
    resets = []
    trigger_discrepancies = []

    # Process each target once. A specific link overrides any sequence inference.
    for idx, target in enumerate(revisions_joined):
        earlier = revisions_joined[:idx]
        trigger = target["triggered_by_review"]
        if trigger:
            matches = [
                (rev, rnd, finding)
                for rev in earlier
                for rnd in rev["review_yield"]["rounds"]
                if rnd["round"] == trigger["round"]
                and trigger["event"] in (None, rnd["event"])
                for finding in rnd["blocking_findings"]
                if finding["id"] == trigger["finding_id"]
            ]
            if len(matches) != 1:
                trigger_discrepancies.append("unmatched_triggered_by_review")
                continue
            rev, rnd, finding = matches[0]
            if not finding["late_blocker"]:
                trigger_discrepancies.append("trigger_not_late_blocker")
                continue
            attribution = "explicit"
            entries = [(rnd, finding)]
        else:
            rev = next((r for r in reversed(earlier)
                        if target["pr"] is not None and r["pr"] == target["pr"]), None)
            if rev is None:
                continue
            entries = [(rnd, f) for rnd in rev["review_yield"]["rounds"]
                       for f in rnd["blocking_findings"] if f["late_blocker"]]
            if not entries:
                continue
            attribution = "inferred_sequence"

        reset_ci_spans = [
            (s["start_ms"], s["end_ms"])
            for s in issue_intervals
            if s.get("revision") == target["revision"] and s["stage"] in ("ci_queue", "ci_execution")
        ]
        if not target["check_pressure"]["jobs"] and not reset_ci_spans:
            continue
        resets.append(dict(
            attribution=attribution,
            trigger_round=min(rnd["round"] for rnd, _ in entries),
            trigger_revision=rev["revision"],
            trigger_pr=rev["pr"],
            finding_ids=sorted({f["id"] for _, f in entries}),
            verified_finding_ids=sorted({f["id"] for _, f in entries if f["first_verified"]}),
            reset_revision=target["revision"],
            reset_pr=target["pr"],
            obsolete_ci_queue_s=rev["check_pressure"]["queue_s"],
            obsolete_ci_runner_s=rev["check_pressure"]["runner_s"],
            reset_ci_queue_s=target["check_pressure"]["queue_s"],
            reset_ci_runner_s=target["check_pressure"]["runner_s"],
            reset_ci_wall_ms=union_length(reset_ci_spans) if reset_ci_spans else None,
        ))
    return resets, sorted(set(trigger_discrepancies))


def collect_blockers(
    issue_spec,
    revisions_joined,
    issue_intervals,
    partition,
    ver_row,
    cp_index,
    origin_dt,
    review_event_times,
    check_job_times,
    has_earlier_uncertainty,
):
    """Find all observable blockers and identify the earliest one honestly."""
    timed = []
    untimed = []
    window_start = issue_spec.get("_window_start")
    window_end = issue_spec.get("_window_end")
    tl_ci_queue_revs = set()

    def record_at(at_ms, record):
        if at_ms is None:
            untimed.append(record)
        elif ((window_start is None or at_ms >= window_start)
              and (window_end is None or at_ms <= window_end)):
            timed.append(dict(at_ms=at_ms, at=ms_to_utc(at_ms, origin_dt), **record))

    # 1. Wait-stage intervals from timeline (or critical path fallback).
    wait_source = (
        issue_intervals
        if partition and partition["granularity"] == "exact_intervals"
        else (partition["critical_wait_intervals"] if partition else [])
    )
    for span in wait_source:
        stage = span["stage"]
        if STAGES[stage] != "wait":
            continue
        start = span["start_ms"]
        end = span["end_ms"]
        if window_start is not None:
            start = max(start, window_start)
        if window_end is not None:
            end = min(end, window_end)
        if end <= start:
            continue
        if stage == "ci_queue":
            tl_ci_queue_revs.add((span.get("revision"), span.get("pr")))
        category = "review_wait" if stage == "review" else ("merge_wait" if stage == "merge" else stage)
        timed.append(dict(
            at_ms=start,
            at=ms_to_utc(start, origin_dt),
            category=category,
            source="timeline",
            revision=span.get("revision"),
            pr=span.get("pr"),
            detail=dict(stage=stage, duration_ms=end - start),
        ))

    # 2. Check failures, pending checks, and fallback CI queue waits from check_pressure.
    #    Missing/ambiguous checks are coverage gaps, NEVER observed CI failures.
    repo = issue_spec["repository"]
    for rev in revisions_joined:
        cp_rev = rev["check_pressure"]
        if (
            cp_index is not None
            and repo is not None
            and rev["pr"] is not None
            and rev["head_sha"] is not None
            and (rev["revision"], rev["pr"]) not in tl_ci_queue_revs
        ):
            for job in cp_index["jobs_by_rev"].get((repo, rev["pr"], rev["head_sha"]), []):
                if job["role"] == "optional" or not job["queue_s"]:
                    continue
                at_ms = None
                if check_job_times:
                    jt = check_job_times.get((repo, job["id"]))
                    if jt and jt["created_ms"] is not None:
                        at_ms = jt["created_ms"]
                rec = dict(
                    category="ci_queue",
                    source="check_pressure",
                    revision=rev["revision"],
                    pr=rev["pr"],
                    detail=dict(workflow=job["workflow"], name=job["name"], queue_s=job["queue_s"]),
                )
                record_at(at_ms, rec)

        for check in cp_rev["failed_checks"] or []:
            jid = check.get("id")
            at_ms = None
            if check_job_times and repo is not None and jid is not None:
                jt = check_job_times.get((repo, jid))
                # A failure becomes observable at completion, never at creation.
                if jt and jt["end_ms"] is not None:
                    at_ms = jt["end_ms"]
            record = dict(
                category="ci_failure",
                source="check_pressure",
                revision=rev["revision"],
                pr=rev["pr"],
                detail=dict(workflow=check["workflow"], name=check["name"], result=check["result"]),
            )
            record_at(at_ms, record)

        for check in cp_rev["pending_checks"] or []:
            jid = check.get("id")
            at_ms = None
            if check_job_times and repo is not None and jid is not None:
                jt = check_job_times.get((repo, jid))
                if jt and jt["created_ms"] is not None:
                    at_ms = jt["created_ms"]
            record = dict(
                category="ci_pending",
                source="check_pressure",
                revision=rev["revision"],
                pr=rev["pr"],
                detail=dict(workflow=check["workflow"], name=check["name"], result=check["result"]),
            )
            record_at(at_ms, record)

    # 3. Blocking review findings from review_yield.
    for rev in revisions_joined:
        ry_issue = rev["review_issue"]
        for rnd in rev["review_yield"]["rounds"]:
            if rnd["stale"] or rnd["by_author"]:
                continue
            if not rnd["blocking_findings"] and rnd["verdict"] != "changes-requested":
                continue
            at_ms = None
            if review_event_times and ry_issue is not None:
                at_ms = review_event_times.get((ry_issue, rnd["event"]))
            record = dict(
                category="review_finding",
                source="review_yield",
                revision=rev["revision"],
                pr=rev["pr"],
                detail=dict(
                    round=rnd["round"],
                    event=rnd["event"],
                    verdict=rnd["verdict"],
                    finding_ids=[f["id"] for f in rnd["blocking_findings"]],
                    has_late_blocker=any(f["late_blocker"] for f in rnd["blocking_findings"]),
                ),
            )
            record_at(at_ms, record)

    # 4. Verified delivery blockers (unverified landing or regressions).
    if ver_row is not None:
        if ver_row["state"] == "unverified":
            untimed.append(dict(
                category="missing_acceptance_evidence",
                source="verified",
                revision=None,
                pr=None,
                detail=dict(verified_state="unverified"),
            ))
        for reg in ver_row.get("regressions", []):
            at_ms = utc_to_ms(reg["at"], origin_dt, "regression.at")
            if window_end is None or at_ms <= window_end:
                timed.append(dict(
                    at_ms=at_ms,
                    at=reg["at"],
                    category="regression_" + reg["kind"],
                    source="verified",
                    revision=None,
                    pr=reg.get("pull"),
                    detail=dict(kind=reg["kind"], in_window=reg["in_window"]),
                ))

    # 5. Explicit abandonment.
    if issue_spec["disposition"] == "abandoned":
        if issue_spec["abandoned_ms"] is not None:
            timed.append(dict(
                at_ms=issue_spec["abandoned_ms"],
                at=issue_spec["abandoned_at"],
                category="abandoned",
                source="cohort_manifest",
                revision=None,
                pr=None,
                detail=dict(disposition="abandoned"),
            ))
        else:
            untimed.append(dict(
                category="abandoned",
                source="cohort_manifest",
                revision=None,
                pr=None,
                detail=dict(disposition="abandoned"),
            ))

    timed.sort(key=lambda b: (b["at_ms"], b["category"], b["source"], b["revision"] or "", b["pr"] or 0))
    if not timed and not untimed:
        no_gap = not has_earlier_uncertainty and (partition is not None and partition["unrecorded_ms"] == 0)
        status = "none_observed" if no_gap else "unknown"
        return dict(
            status=status,
            blocker=None,
            tied_blockers=[],
            preceded_by_unrecorded_gap=False if status == "none_observed" else None,
            may_be_earlier_unobserved=(status == "unknown"),
            untimed_blockers=[],
            all_timed_blockers=[],
        )
    if not timed:
        return dict(
            status="untimed_only",
            blocker=None,
            tied_blockers=[],
            preceded_by_unrecorded_gap=None,
            may_be_earlier_unobserved=True,
            untimed_blockers=untimed,
            all_timed_blockers=[],
        )

    earliest_ms = timed[0]["at_ms"]
    earliest_group = [b for b in timed if b["at_ms"] == earliest_ms]
    preceded_by_gap = False
    if partition is not None:
        if partition["granularity"] == "exact_intervals":
            preceded_by_gap = any(g["start_ms"] < earliest_ms for g in partition["unrecorded_intervals"])
        elif partition["unrecorded_ms"] > 0 or partition["ambiguous_ms"] > 0:
            preceded_by_gap = True
    else:
        preceded_by_gap = True

    may_be_earlier = preceded_by_gap or bool(untimed) or has_earlier_uncertainty
    return dict(
        status="observed",
        blocker=earliest_group[0],
        tied_blockers=earliest_group[1:],
        preceded_by_unrecorded_gap=preceded_by_gap,
        may_be_earlier_unobserved=may_be_earlier,
        untimed_blockers=untimed,
        all_timed_blockers=timed,
    )


def evaluate_issue_confidence(
    delivery_status,
    source_status,
    partition,
    excluded_non_outside,
    missing_implied_stages,
    discrepancies,
    cp_warnings,
    rev_check_partials,
    rev_review_partials,
    incomplete_concurrency,
):
    """Deterministic, auditable per-issue confidence level with explicit reasons."""
    reasons = []
    if partition is None:
        reasons.append("missing_timeline_window")
    recorded_share = None
    if partition is not None and partition["elapsed_ms"] > 0:
        recorded_share = round(partition["covered_ms"] / partition["elapsed_ms"], 4)
    elif partition is not None and partition["elapsed_ms"] == 0:
        recorded_share = 1.0

    for src, state in sorted(source_status.items()):
        if state == "missing":
            reasons.append(f"missing_{src}")
        elif state == "partial":
            reasons.append(f"partial_{src}")
    if excluded_non_outside:
        reasons.append("excluded_timeline_spans")
    if missing_implied_stages:
        reasons.append("missing_implied_timeline_stages")
    if cp_warnings:
        reasons.append("check_pressure_warnings")
    if discrepancies:
        reasons.append("cross_source_discrepancy")
    if partition is not None and partition["granularity"] != "exact_intervals":
        reasons.append("summary_only_timeline_intervals")
    if incomplete_concurrency:
        reasons.append("unmapped_interval_pr_or_revision")
    if delivery_status == "censored":
        reasons.append("censored_unresolved")
    if recorded_share is not None and recorded_share < 1.0:
        reasons.append("unrecorded_wall_time")
    if rev_check_partials:
        reasons.append("partial_check_timing")
    if rev_review_partials:
        reasons.append("partial_review_metadata")

    if (
        partition is None
        or source_status["verified"] == "missing"
        or (recorded_share is not None and recorded_share < 0.5)
    ):
        level = "insufficient"
    elif (
        any(state == "missing" for state in source_status.values())
        or bool(cp_warnings)
        or bool(excluded_non_outside)
        or bool(missing_implied_stages)
        or bool(discrepancies)
        or (recorded_share is not None and recorded_share < 0.8)
    ):
        level = "low"
    elif (
        delivery_status == "censored"
        or (recorded_share is not None and recorded_share < 1.0)
        or any(state == "partial" for state in source_status.values())
        or partition["granularity"] != "exact_intervals"
        or incomplete_concurrency
        or bool(rev_check_partials)
        or bool(rev_review_partials)
    ):
        level = "medium"
    else:
        level = "high"

    return dict(level=level, recorded_time_share=recorded_share, reasons=sorted(set(reasons)))


def tag_issue_intervals(issue_spec, raw_intervals):
    """Attach revision and PR tags to an issue's intervals using manifest span_ids/attempts/changes."""
    span_map = {}
    attempt_map = {}
    change_map = {}
    for rev in issue_spec["revisions"]:
        for sid in rev["span_ids"]:
            span_map[sid] = (rev["revision"], rev["pr"])
        for att in rev["attempts"]:
            if att not in attempt_map:
                attempt_map[att] = (rev["revision"], rev["pr"])
            else:
                attempt_map[att] = (None, None)
        for ch in rev.get("changes", []):
            if ch not in change_map:
                change_map[ch] = (rev["revision"], rev["pr"])
            else:
                change_map[ch] = (None, None)

    unique_revs = issue_spec["revisions"]
    single_rev = (unique_revs[0]["revision"], unique_revs[0]["pr"]) if len(unique_revs) == 1 else (None, None)

    rev_pr = {r["revision"]: r["pr"] for r in unique_revs}
    tagged = []
    for item in raw_intervals:
        rev = item.get("revision")
        pr = item.get("pr")
        expected = span_map.get(item["id"])
        if rev is not None:
            require(rev in rev_pr, "unknown interval revision")
            require(not expected or rev == expected[0], "interval revision conflicts with span mapping")
            require(pr is None or rev_pr[rev] in (None, pr), "interval PR conflicts with revision")
            pr = pr or rev_pr[rev]
        if rev is None and item["id"] in span_map:
            rev, pr = span_map[item["id"]]
        elif rev is None and item.get("change") in change_map:
            rev, pr = change_map[item["change"]]
        elif rev is None and item.get("attempt") in attempt_map:
            rev, pr = attempt_map[item["attempt"]]
        elif rev is None and single_rev[0] is not None:
            rev, pr = single_rev
        explicit_pr = item.get("pr")
        require(explicit_pr is None or pr in (None, explicit_pr), "interval PR conflicts with mapping")
        tagged.append(dict(item, revision=rev, pr=pr or explicit_pr))
    return tagged


def aggregate_wall_clock(issue_rows):
    """Sum reconciled wall-clock metrics across a list of traced issue rows."""
    traced = [r for r in issue_rows if r["wall_clock"] is not None]
    exact_all = bool(traced) and all(r["wall_clock"]["granularity"] == "exact_intervals" for r in traced)
    summary_all = bool(traced) and all(
        r["wall_clock"]["granularity"] == "timeline_critical_path_only" for r in traced
    )
    gross_all = bool(traced) and all(r["wall_clock"]["gross_by_stage"] is not None for r in traced)

    elapsed = sum(r["wall_clock"]["elapsed_ms"] for r in traced)
    covered = sum(r["wall_clock"]["covered_ms"] for r in traced)
    unrecorded = sum(r["wall_clock"]["unrecorded_ms"] for r in traced)
    ambiguous = sum(r["wall_clock"]["ambiguous_ms"] for r in traced)
    post_abandonment = sum(r["post_abandonment_ms"] for r in traced)
    post_timeline_to_censor = sum(r["window"]["post_timeline_to_censor_ms"] for r in issue_rows)

    sole_wait_by_stage = {stage: 0 for stage in WAIT_STAGES} if exact_all else {stage: None for stage in WAIT_STAGES}
    sole_work_by_stage = {stage: 0 for stage in WORK_STAGES} if exact_all else {stage: None for stage in WORK_STAGES}
    binding_wait_by_stage = {stage: 0 for stage in WAIT_STAGES} if exact_all else {stage: None for stage in WAIT_STAGES}
    binding_work_by_stage = {stage: 0 for stage in WORK_STAGES} if exact_all else {stage: None for stage in WORK_STAGES}
    critical_wait_by_stage = (
        {stage: 0 for stage in WAIT_STAGES} if summary_all else {stage: None for stage in WAIT_STAGES}
    )
    critical_work_by_stage = (
        {stage: 0 for stage in WORK_STAGES} if summary_all else {stage: None for stage in WORK_STAGES}
    )
    gross_by_stage = {stage: 0 for stage in STAGES} if gross_all else {stage: None for stage in STAGES}

    parallel_combos = defaultdict(int)
    shadowed_by_stage = defaultdict(int)
    sole_wait = 0 if exact_all else None
    sole_work = 0 if exact_all else None
    parallel = 0 if exact_all else None
    binding_tie = 0 if exact_all else None
    critical_wait = 0 if summary_all else None
    critical_work = 0 if summary_all else None
    naive_sum = 0 if gross_all else None
    overlap_excess = 0 if gross_all else None
    ci_and_review = 0 if exact_all else None
    same_stage = 0 if exact_all else None
    multi_pr_complete = exact_all and all(
        r["wall_clock"]["parallel_activity"]["multi_pr_overlap_complete"] for r in traced
    )
    multi_pr_min = 0 if exact_all else None

    for row in traced:
        wc = row["wall_clock"]
        if exact_all:
            sole_wait += wc["sole_wait_ms"]
            sole_work += wc["sole_work_ms"]
            parallel += wc["parallel_cross_stage_ms"]
            binding_tie += wc["binding_tie_ms"]
            for stage in WAIT_STAGES:
                sole_wait_by_stage[stage] += wc["sole_wait_by_stage"][stage]
                binding_wait_by_stage[stage] += wc["binding_wait_by_stage"][stage]
            for stage in WORK_STAGES:
                sole_work_by_stage[stage] += wc["sole_work_by_stage"][stage]
                binding_work_by_stage[stage] += wc["binding_work_by_stage"][stage]
            pa = wc["parallel_activity"]
            ci_and_review += pa["ci_and_review_ms"]
            same_stage += pa["same_stage_ms"]
            multi_pr_min += pa["multi_pr_overlap_min_ms"]
            for k, v in pa["by_stage_combination"].items():
                parallel_combos[k] += v
            for k, v in pa["shadowed_by_stage"].items():
                shadowed_by_stage[k] += v
        if summary_all:
            critical_wait += wc["critical_wait_ms"]
            critical_work += wc["critical_work_ms"]
            for stage in WAIT_STAGES:
                critical_wait_by_stage[stage] += wc["critical_wait_by_stage"][stage]
            for stage in WORK_STAGES:
                critical_work_by_stage[stage] += wc["critical_work_by_stage"][stage]
        if gross_all:
            naive_sum += wc["naive_stage_sum_ms"]
            overlap_excess += wc["stage_overlap_excess_ms"]
            for stage in STAGES:
                value = wc["gross_by_stage"][stage]
                if value is None:
                    gross_by_stage[stage] = None
                elif gross_by_stage[stage] is not None:
                    gross_by_stage[stage] += value

    if exact_all:
        assert sole_wait + sole_work + parallel + unrecorded == elapsed
    elif summary_all:
        assert critical_wait + critical_work + ambiguous + unrecorded == elapsed

    elapsed_values = [r["wall_clock"]["elapsed_ms"] for r in traced]
    wait_bounds = {}
    for stage in WAIT_STAGES:
        gross_val = gross_by_stage[stage]
        wait_bounds[stage] = dict(
            exclusive_ms=sole_wait_by_stage[stage],
            binding_ms=binding_wait_by_stage[stage],
            critical_path_ms=critical_wait_by_stage[stage],
            gross_observed_ms=gross_val,
            max_with_unrecorded_ms=(gross_val + unrecorded) if gross_val is not None else None,
        )

    granularity = (
        "none"
        if not traced
        else ("exact_intervals" if exact_all else ("timeline_critical_path_only" if summary_all else "mixed"))
    )

    return dict(
        granularity=granularity,
        issues=len(issue_rows),
        traced_issues=len(traced),
        untraced_issues=len(issue_rows) - len(traced),
        elapsed_ms=elapsed,
        p50_elapsed_ms=percentile(elapsed_values, 50),
        p90_elapsed_ms=percentile(elapsed_values, 90),
        covered_ms=covered,
        unrecorded_ms=unrecorded,
        sole_wait_ms=sole_wait,
        sole_work_ms=sole_work,
        parallel_cross_stage_ms=parallel,
        critical_wait_ms=critical_wait,
        critical_work_ms=critical_work,
        ambiguous_ms=ambiguous,
        post_abandonment_ms=post_abandonment,
        post_timeline_to_censor_ms=post_timeline_to_censor,
        sole_wait_by_stage=sole_wait_by_stage,
        sole_work_by_stage=sole_work_by_stage,
        critical_wait_by_stage=critical_wait_by_stage,
        critical_work_by_stage=critical_work_by_stage,
        binding_wait_by_stage=binding_wait_by_stage,
        binding_work_by_stage=binding_work_by_stage,
        binding_tie_ms=binding_tie,
        gross_by_stage=gross_by_stage,
        naive_stage_sum_ms=naive_sum,
        double_counted_overlap_ms=overlap_excess,
        recorded_time_share=round(covered / elapsed, 4) if elapsed else None,
        wait_attribution_bounds=wait_bounds,
        parallel_activity=dict(
            granularity=granularity,
            cross_stage_ms=parallel,
            same_stage_ms=same_stage,
            ci_and_review_ms=ci_and_review,
            multi_pr_overlap_ms=multi_pr_min if multi_pr_complete else None,
            multi_pr_overlap_min_ms=multi_pr_min,
            multi_pr_overlap_complete=multi_pr_complete,
            by_stage_combination=dict(sorted(parallel_combos.items())) if exact_all else {},
            shadowed_by_stage=dict(sorted(shadowed_by_stage.items())) if exact_all else {},
        ),
    )


def join_outputs(
    manifest_data,
    *,
    check_pressure=None,
    review_yield=None,
    timeline_report=None,
    verified_report=None,
    intervals=None,
    review_event_times=None,
    check_job_times=None,
    as_of=None,
):
    """Join outputs from the 4 existing metrics tools by issue and revision."""
    manifest = validate_manifest(manifest_data)
    origin_dt = manifest["origin_dt"]
    cp_index = index_check_pressure(check_pressure)
    ry_index = index_review_yield(review_yield)
    tl_index = index_timeline(timeline_report)
    ver_index = index_verified(verified_report)
    norm_intervals = validate_intervals(intervals)

    cohort_as_of = as_of if as_of is not None else manifest["as_of"]
    if cohort_as_of is None and ver_index and ver_index["as_of"]:
        cohort_as_of = ver_index["as_of"]
    if cohort_as_of is None and tl_index and tl_index["as_of_ms"] is not None:
        cohort_as_of = ms_to_utc(tl_index["as_of_ms"], origin_dt)
    require(cohort_as_of is not None, "could not determine cohort as_of timestamp")
    cohort_as_of_ms = utc_to_ms(cohort_as_of, origin_dt, "as_of")
    require(cohort_as_of_ms > 0, "cohort as_of must be after origin")

    # Fail closed on cutoff mismatches or future evidence beyond cohort_as_of.
    if tl_index is not None:
        require(tl_index["as_of_ms"] == cohort_as_of_ms, "timeline cutoff does not match cohort as_of")
        for row in tl_index["issues"].values():
            if "close_ms" in row:
                require(row["close_ms"] <= cohort_as_of_ms, "timeline issue window exceeds cohort as_of")
    if ver_index is not None:
        require(ver_index["as_of"] == cohort_as_of, "verified cutoff does not match cohort as_of")
        for row in ver_index["issues"].values():
            if row["state"] == "accepted":
                acc_ms = utc_to_ms(row["accepted_at"], origin_dt, "verified.accepted_at")
                require(acc_ms <= cohort_as_of_ms, "verified acceptance exceeds cohort as_of")
            for reg in row.get("regressions", []):
                reg_ms = utc_to_ms(reg["at"], origin_dt, "verified.regression.at")
                require(reg_ms <= cohort_as_of_ms, "verified regression exceeds cohort as_of")
    if cp_index is not None:
        for head in cp_index["heads"].values():
            if head.get("last_completion") is not None:
                comp_ms = utc_to_ms(head["last_completion"], origin_dt, "check_pressure.last_completion", allow_offset=True)
                require(comp_ms <= cohort_as_of_ms, "check_pressure completion exceeds cohort as_of")
    if norm_intervals is not None:
        require(tl_index is not None, "intervals require timeline output")
        for iv in norm_intervals:
            require(iv["end_ms"] <= cohort_as_of_ms, "explicit interval exceeds cohort as_of")
    for spec in manifest["issues"]:
        if spec["abandoned_ms"] is not None:
            require(spec["abandoned_ms"] <= cohort_as_of_ms, "abandoned_at exceeds cohort as_of")

    cohort_warnings = []
    if cp_index and cp_index["warnings"]:
        cohort_warnings.append("check_pressure_warnings_present")

    intervals_by_tl_issue = defaultdict(list)
    if norm_intervals is not None:
        for item in norm_intervals:
            intervals_by_tl_issue[item["issue"]].append(item)

    mapped_tl_issues = set()
    mapped_ry_issues = set()
    mapped_ver_issues = set()
    mapped_cp_revs = set()

    joined_issues = []
    cohort_discrepancies = []

    for spec in manifest["issues"]:
        issue_name = spec["issue"]
        repo = spec["repository"]
        gh_issue = spec["github_issue"]
        tl_name = spec["timeline_issue"]
        ry_name = spec["review_issue"]

        if tl_name is not None:
            mapped_tl_issues.add(tl_name)
        if ry_name is not None:
            mapped_ry_issues.add(ry_name)
        if repo is not None and gh_issue is not None:
            mapped_ver_issues.add((repo, gh_issue))

        tl_row = tl_index["issues"].get(tl_name) if (tl_index and tl_name is not None) else None
        ver_row = (
            ver_index["issues"].get((repo, gh_issue))
            if (ver_index and repo is not None and gh_issue is not None)
            else None
        )
        excluded_spans = tl_index["excluded_by_issue"].get(tl_name, []) if (tl_index and tl_name) else []
        excluded_non_outside = [s for s in excluded_spans if s["reason"] != "outside"]

        revisions_joined = []
        for rev in spec["revisions"]:
            if rev["review_issue"] is not None:
                mapped_ry_issues.add(rev["review_issue"])
            if repo is not None and rev["pr"] is not None and rev["head_sha"] is not None:
                mapped_cp_revs.add((repo, rev["pr"], rev["head_sha"]))
            cp_rev = summarize_revision_checks(repo, rev["pr"], rev["head_sha"], cp_index)
            ry_rev = summarize_revision_reviews(rev["revision"], rev["review_issue"], ry_index)
            revisions_joined.append(dict(
                revision=rev["revision"],
                pr=rev["pr"],
                head_sha=rev["head_sha"],
                review_issue=rev["review_issue"],
                triggered_by_review=rev["triggered_by_review"],
                check_pressure=cp_rev,
                review_yield=ry_rev,
            ))

        # Authoritative delivery status (accepted vs censored).
        discrepancies = []
        accepted_at = None
        accepted_ms = None
        censor_reason = None
        censored_at = None
        censored_ms = None
        delivered_pulls = []

        if ver_row is None:
            delivery_status = "censored"
            censor_reason = "abandoned" if spec["disposition"] == "abandoned" else "missing_delivery_record"
            censored_at = spec["abandoned_at"] or cohort_as_of
            censored_ms = spec["abandoned_ms"] if (spec["disposition"] == "abandoned" and spec["abandoned_ms"] is not None) else cohort_as_of_ms
            if tl_row and tl_row.get("state") == "accepted":
                discrepancies.append("timeline_accepted_without_verified_record")
        elif ver_row["state"] == "accepted":
            delivery_status = "accepted"
            accepted_at = ver_row["accepted_at"]
            accepted_ms = utc_to_ms(accepted_at, origin_dt, "verified.accepted_at")
            delivered_pulls = list(ver_row["pulls"])
            if spec["disposition"] == "abandoned":
                discrepancies.append("manifest_abandoned_but_verified_accepted")
            if tl_row and tl_row.get("state") != "accepted":
                discrepancies.append("verified_accepted_not_accepted_in_timeline")
            elif tl_row and tl_row.get("close_ms") != accepted_ms:
                discrepancies.append("verified_and_timeline_acceptance_times_differ")
            known_prs = {r["pr"] for r in spec["revisions"] if r["pr"] is not None}
            if any(p not in known_prs for p in delivered_pulls):
                discrepancies.append("delivered_pr_missing_from_cohort_revisions")
        else:
            delivery_status = "censored"
            if spec["disposition"] == "abandoned":
                censor_reason = "abandoned"
                censored_at = spec["abandoned_at"] or cohort_as_of
                censored_ms = spec["abandoned_ms"] if spec["abandoned_ms"] is not None else cohort_as_of_ms
            elif ver_row["state"] == "unverified":
                censor_reason = "unverified_landing"
                censored_at = cohort_as_of
                censored_ms = cohort_as_of_ms
            elif ver_row["state"] == "unclear":
                censor_reason = "unclear"
                censored_at = cohort_as_of
                censored_ms = cohort_as_of_ms
            else:
                censor_reason = "in_progress"
                censored_at = cohort_as_of
                censored_ms = cohort_as_of_ms
            if tl_row and tl_row.get("state") == "accepted":
                discrepancies.append("timeline_accepted_without_verified_acceptance")

        # Observation window & wall-clock partition.
        partition = None
        issue_intervals = []
        post_abandonment_ms = 0
        post_timeline_to_censor_ms = 0
        timeline_elapsed_ms = None
        missing_implied_stages = []
        window_start = window_end = None
        distinct_prs = {r["pr"] for r in spec["revisions"] if r["pr"] is not None}
        distinct_revs = {r["revision"] for r in spec["revisions"]}

        if tl_row is not None and "claim_ms" in tl_row and "close_ms" in tl_row:
            claim_ms = tl_row["claim_ms"]
            tl_close_ms = tl_row["close_ms"]
            timeline_elapsed_ms = tl_row["elapsed_ms"]
            effective_close_ms = tl_close_ms

            if delivery_status == "accepted" and accepted_ms is not None and tl_row.get("state") != "accepted":
                if claim_ms <= accepted_ms <= tl_close_ms:
                    effective_close_ms = accepted_ms
            elif censor_reason == "abandoned" and spec["abandoned_ms"] is not None:
                require(
                    claim_ms <= spec["abandoned_ms"] <= tl_close_ms,
                    "abandoned_at falls outside issue timeline window",
                )
                effective_close_ms = spec["abandoned_ms"]
                post_abandonment_ms = tl_close_ms - effective_close_ms

            if delivery_status == "censored" and censored_ms is not None and censored_ms > effective_close_ms:
                post_timeline_to_censor_ms = censored_ms - effective_close_ms

            window_start, window_end = claim_ms, effective_close_ms
            missing_implied_stages = sorted(
                stage for stage, row in tl_row.get("stages", {}).items() if row["status"] == "missing"
            )

            if norm_intervals is not None:
                raw_issue_iv = intervals_by_tl_issue.get(tl_name, [])
                if censor_reason == "abandoned" and spec["abandoned_ms"] is not None:
                    for iv in raw_issue_iv:
                        require(
                            iv["start_ms"] <= effective_close_ms,
                            "interval starts after issue abandoned_at",
                        )
                        if not iv["running"]:
                            require(
                                iv["end_ms"] <= effective_close_ms,
                                "completed interval extends past issue abandoned_at",
                            )
                issue_intervals = [
                    dict(iv, start_ms=max(claim_ms, iv["start_ms"]), end_ms=min(effective_close_ms, iv["end_ms"]))
                    for iv in tag_issue_intervals(spec, raw_issue_iv)
                    if iv["start_ms"] < effective_close_ms and iv["end_ms"] > claim_ms
                ]
                partition = partition_window(
                    (claim_ms, effective_close_ms),
                    issue_intervals,
                    multi_pr_possible=(len(distinct_prs | set(delivered_pulls)) != 1
                                       or any(r["pr"] is None for r in spec["revisions"])),
                    multi_revision_possible=(len(distinct_revs) != 1),
                )
                # Check the original window even when the reported window ends earlier.
                full = partition if effective_close_ms == tl_close_ms else partition_window(
                    (claim_ms, tl_close_ms), raw_issue_iv
                )
                if full["unrecorded_ms"] != tl_row["unrecorded_ms"]:
                    discrepancies.append("interval_unrecorded_differs_from_timeline")
                for stage in STAGES:
                    tl_stage_ms = tl_row["stages"][stage]["elapsed_ms"] or 0
                    if full["gross_by_stage"][stage] != tl_stage_ms:
                        discrepancies.append("interval_stage_mismatch_with_timeline")
                        break
            else:
                partition = summarize_from_timeline_only(tl_row, (claim_ms, effective_close_ms))

            # The partition accounts for observed spans only. Preserve its observed
            # sum, but never publish incomplete stage totals as measured zeros.
            if partition["gross_by_stage"] is not None:
                for stage in missing_implied_stages:
                    partition["gross_by_stage"][stage] = None

        # Check CI coverage consistency between check_pressure and timeline.
        if (
            tl_row is not None
            and "stages" in tl_row
            and any((r["check_pressure"]["jobs"] or 0) > 0 for r in revisions_joined)
            and tl_row["stages"]["ci_execution"]["status"] == "not_recorded"
            and tl_row["stages"]["ci_queue"]["status"] == "not_recorded"
        ):
            discrepancies.append("ci_spans_missing_for_observed_checks")

        # Detect review rounds on revisions omitted from the cohort manifest.
        if ry_index is not None:
            mapped_rev_pairs = {
                (r["review_issue"], r["revision"])
                for r in spec["revisions"]
                if r["review_issue"] is not None
            }
            issue_ry_names = {
                name for name in ([ry_name] + [r["review_issue"] for r in spec["revisions"]])
                if name is not None and name in ry_index
            }
            for rname in sorted(issue_ry_names):
                for rnd in ry_index[rname]["rounds"]:
                    if (rname, rnd["revision"]) not in mapped_rev_pairs:
                        discrepancies.append("unmapped_review_revisions")
                        break

        # Late blocker resetting CI detection (strict trigger verification).
        late_resets, trigger_discs = detect_late_blocker_resets(revisions_joined, issue_intervals)
        discrepancies.extend(trigger_discs)
        discrepancies = sorted(set(discrepancies))

        # Source coverage summary.
        rev_cp_states = [r["check_pressure"]["status"] for r in revisions_joined]
        rev_ry_states = [r["review_yield"]["status"] for r in revisions_joined]
        cp_status = (
            "missing"
            if not rev_cp_states or all(s == "missing" for s in rev_cp_states)
            else ("observed" if all(s == "observed" for s in rev_cp_states) else "partial")
        )
        ry_present = (
            ry_index is not None
            and any(
                name is not None and name in ry_index
                for name in ([ry_name] + [r["review_issue"] for r in spec["revisions"]])
            )
        )
        ry_status = (
            "missing"
            if not ry_present
            else (
                "partial"
                if any(s != "observed" for s in rev_ry_states) or "unmapped_review_revisions" in discrepancies
                else "observed"
            )
        )
        tl_status = (
            "missing"
            if partition is None
            else (
                "partial"
                if excluded_non_outside
                or missing_implied_stages
                or partition["unrecorded_ms"] > 0
                or post_timeline_to_censor_ms > 0
                else "observed"
            )
        )
        ver_status = (
            "missing"
            if ver_row is None
            else (
                "partial"
                if ver_row["state"] == "unclear"
                or (ver_row.get("window") and ver_row["window"]["status"] == "unclear")
                else "observed"
            )
        )
        source_status = dict(
            check_pressure=cp_status,
            review_yield=ry_status,
            timeline=tl_status,
            verified=ver_status,
        )

        incomplete_concurrency = False
        if partition is not None and partition["granularity"] == "exact_intervals":
            pa = partition["parallel_activity"]
            incomplete_concurrency = (not pa["multi_pr_overlap_complete"]) or (not pa["multi_revision_overlap_complete"])

        # Earliest observable blocker.
        spec_with_window = dict(
            spec, _window_start=window_start,
            _window_end=window_end if window_end is not None else (
                accepted_ms if accepted_ms is not None else censored_ms
            ),
        )
        has_earlier_uncertainty = (
            any(source_status[s] != "observed" for s in ("check_pressure", "review_yield", "verified"))
            or bool(excluded_non_outside)
            or bool(missing_implied_stages)
            or partition is None
            or partition["granularity"] != "exact_intervals"
            or bool(discrepancies)
        )
        earliest_blocker = collect_blockers(
            spec_with_window,
            revisions_joined,
            issue_intervals,
            partition,
            ver_row,
            cp_index,
            origin_dt,
            review_event_times,
            check_job_times,
            has_earlier_uncertainty,
        )

        confidence = evaluate_issue_confidence(
            delivery_status,
            source_status,
            partition,
            excluded_non_outside,
            missing_implied_stages,
            discrepancies,
            bool(cp_index and cp_index["warnings"]),
            any(r["check_pressure"]["status"] == "partial" for r in revisions_joined),
            any(r["review_yield"]["status"] == "partial" for r in revisions_joined),
            incomplete_concurrency,
        )

        # Aggregate review yield across the issue's revisions (never coerce missing to 0).
        missing_ry_revs = sum(r["review_yield"]["status"] == "missing" for r in revisions_joined)
        if ry_status == "missing":
            ry_totals = dict(
                rounds=None,
                observed_rounds=None,
                reviewer_minutes=None,
                observed_reviewer_minutes=None,
                missing_revisions=len(revisions_joined),
                missing_minutes=None,
                missing_verdicts=None,
                missing_finding_lists=None,
                new_verified=None,
                repeats=None,
                recurrences=None,
                late_blockers_reported=None,
                late_blockers_verified=None,
            )
        else:
            obs_ry = [r["review_yield"] for r in revisions_joined if r["review_yield"]["status"] != "missing"]
            known_mins = [r["observed_reviewer_minutes"] for r in obs_ry if r["observed_reviewer_minutes"] is not None]
            missing_mins = sum(r["missing_minutes"] for r in obs_ry)
            missing_verdicts = sum(r["missing_verdicts"] for r in obs_ry)
            missing_lists = sum(r["missing_finding_lists"] for r in obs_ry)
            complete_revs = (missing_ry_revs == 0) and ("unmapped_review_revisions" not in discrepancies)
            complete_lists = complete_revs and (missing_lists == 0)
            obs_rounds = sum(r["round_count"] for r in obs_ry)
            ry_totals = dict(
                rounds=obs_rounds if complete_revs else None,
                observed_rounds=obs_rounds,
                reviewer_minutes=sum(known_mins) if (complete_revs and missing_mins == 0) else None,
                observed_reviewer_minutes=sum(known_mins) if known_mins else None,
                missing_revisions=missing_ry_revs,
                missing_minutes=missing_mins,
                missing_verdicts=missing_verdicts,
                missing_finding_lists=missing_lists,
                new_verified=sum(r["new_verified"] for r in obs_ry) if complete_lists else None,
                repeats=sum(r["repeats"] for r in obs_ry) if complete_lists else None,
                recurrences=sum(r["recurrences"] for r in obs_ry) if complete_lists else None,
                late_blockers_reported=sum(r["late_blockers_reported"] for r in obs_ry) if complete_lists else None,
                late_blockers_verified=sum(r["late_blockers_verified"] for r in obs_ry) if complete_lists else None,
            )

        # Aggregate check pressure across the issue's revisions (never coerce missing to 0).
        missing_cp_revs = sum(r["check_pressure"]["status"] == "missing" for r in revisions_joined)
        if cp_status == "missing":
            cp_totals = dict(
                jobs=None,
                observed_jobs=None,
                required_jobs=None,
                obsolete_jobs=None,
                queue_s=None,
                observed_queue_s=None,
                runner_s=None,
                observed_runner_s=None,
                missing_revisions=len(revisions_joined),
                unknown_queue=None,
                unknown_runner=None,
                missing_or_ambiguous_checks=None,
            )
        else:
            obs_cp = [r["check_pressure"] for r in revisions_joined if r["check_pressure"]["status"] != "missing"]
            complete_cp_revs = missing_cp_revs == 0
            unk_q = sum(r["unknown_queue"] for r in obs_cp)
            unk_r = sum(r["unknown_runner"] for r in obs_cp)
            obs_qs = [r["observed_queue_s"] for r in obs_cp if r["observed_queue_s"] is not None]
            obs_rs = [r["observed_runner_s"] for r in obs_cp if r["observed_runner_s"] is not None]
            obs_jobs = sum(r["jobs"] for r in obs_cp)
            cp_totals = dict(
                jobs=obs_jobs if complete_cp_revs else None,
                observed_jobs=obs_jobs,
                required_jobs=sum(r["required_jobs"] for r in obs_cp) if complete_cp_revs else None,
                obsolete_jobs=sum(r["obsolete_jobs"] for r in obs_cp) if complete_cp_revs else None,
                queue_s=sum(obs_qs) if (complete_cp_revs and unk_q == 0 and obs_qs) else None,
                observed_queue_s=sum(obs_qs) if obs_qs else None,
                runner_s=sum(obs_rs) if (complete_cp_revs and unk_r == 0 and obs_rs) else None,
                observed_runner_s=sum(obs_rs) if obs_rs else None,
                missing_revisions=missing_cp_revs,
                unknown_queue=unk_q,
                unknown_runner=unk_r,
                missing_or_ambiguous_checks=sum(len(r["missing_or_ambiguous_checks"]) for r in obs_cp),
            )

        cohort_discrepancies.extend(dict(issue=issue_name, reason=d) for d in discrepancies)

        joined_issues.append(dict(
            issue=issue_name,
            repository=repo,
            github_issue=gh_issue,
            delivery=dict(
                status=delivery_status,
                censor_reason=censor_reason,
                accepted_at=accepted_at,
                censored_at=censored_at,
                censored_ms=censored_ms,
                delivered_pulls=delivered_pulls,
                pull_count=len(delivered_pulls) if delivery_status == "accepted" else len(distinct_prs),
                verified_state=ver_row["state"] if ver_row else None,
                window_status=ver_row["window"]["status"] if (ver_row and ver_row.get("window")) else None,
                first_check=ver_row.get("first_check") if ver_row else None,
            ),
            window=dict(
                claim_ms=window_start,
                close_ms=window_end,
                measured_through_ms=window_end,
                claim_at=ms_to_utc(window_start, origin_dt),
                close_at=ms_to_utc(window_end, origin_dt),
                measured_through_at=ms_to_utc(window_end, origin_dt),
                timeline_elapsed_ms=timeline_elapsed_ms,
                post_abandonment_ms=post_abandonment_ms,
                post_timeline_to_censor_ms=post_timeline_to_censor_ms,
            ),
            post_abandonment_ms=post_abandonment_ms,
            wall_clock=partition,
            check_pressure=cp_totals,
            review_yield=ry_totals,
            late_blocker_resets=late_resets,
            earliest_blocker=earliest_blocker,
            coverage=dict(
                sources=source_status,
                excluded_spans=len(excluded_spans),
                excluded_non_outside_spans=len(excluded_non_outside),
                missing_implied_stages=missing_implied_stages,
                unmapped_pr_intervals=partition["unmapped_pr_intervals"] if partition else None,
                unmapped_revision_intervals=partition["unmapped_revision_intervals"] if partition else None,
                discrepancies=discrepancies,
            ),
            confidence=confidence,
            revisions=[
                {k: v for k, v in r.items() if k != "review_issue"}
                for r in revisions_joined
            ],
        ))

    # Surface all unmapped upstream records.
    unmapped = dict(
        timeline_issues=sorted(set(tl_index["issues"]) - mapped_tl_issues) if tl_index else [],
        review_yield_issues=sorted(set(ry_index) - mapped_ry_issues) if ry_index else [],
        verified_issues=[
            dict(repository=r, issue=n)
            for r, n in sorted(set(ver_index["issues"]) - mapped_ver_issues)
        ] if ver_index else [],
        check_pressure_revisions=[
            dict(repository=r, pr=p, head_sha=s)
            for r, p, s in sorted(
                (set(cp_index["jobs_by_rev"]) | set(cp_index["heads"])) - mapped_cp_revs,
                key=lambda key: (key[0], key[1] or 0, key[2]),
            )
        ] if cp_index else [],
        intervals=sorted(set(intervals_by_tl_issue) - mapped_tl_issues) if norm_intervals is not None else [],
    )

    accepted_rows = [r for r in joined_issues if r["delivery"]["status"] == "accepted"]
    censored_rows = [r for r in joined_issues if r["delivery"]["status"] == "censored"]
    censor_counts = Counter(r["delivery"]["censor_reason"] for r in censored_rows)
    confidence_counts = Counter(r["confidence"]["level"] for r in joined_issues)

    total_issues = len(joined_issues)
    accepted_count = len(accepted_rows)
    missing_disp = censor_counts["missing_delivery_record"]
    in_progress = censor_counts["in_progress"]
    unclear = censor_counts["unclear"]
    unverified_land = censor_counts["unverified_landing"]
    known_disp = total_issues - missing_disp
    resolved_or_abandoned = accepted_count + censor_counts["abandoned"]
    could_still_accept = in_progress + unclear + unverified_land + missing_disp

    acceptance_stats = dict(
        accepted_issues=accepted_count,
        censored_issues=len(censored_rows),
        total_cohort_issues=total_issues,
        censor_breakdown={
            reason: censor_counts[reason]
            for reason in ("in_progress", "abandoned", "unverified_landing", "unclear", "missing_delivery_record")
        },
        accepted_of_known_cohort=dict(
            numerator=accepted_count,
            denominator=known_disp,
            rate=round(accepted_count / known_disp, 4) if known_disp else None,
            ci_95=wilson_ci_95(accepted_count, known_disp),
            missing_disposition=missing_disp,
        ),
        accepted_of_terminal=dict(
            numerator=accepted_count,
            denominator=resolved_or_abandoned,
            rate=round(accepted_count / resolved_or_abandoned, 4) if resolved_or_abandoned else None,
            ci_95=wilson_ci_95(accepted_count, resolved_or_abandoned),
            excluded_non_terminal=total_issues - resolved_or_abandoned,
        ),
        censoring_bounds=dict(
            min_possible_rate=round(accepted_count / total_issues, 4) if total_issues else None,
            max_possible_rate=round((accepted_count + could_still_accept) / total_issues, 4)
            if total_issues else None,
        ),
    )

    accepted_wall = aggregate_wall_clock(accepted_rows)
    censored_wall = aggregate_wall_clock(censored_rows)
    all_wall = aggregate_wall_clock(joined_issues)

    # Independent reconciliation checks (keep acceptance vs wall-clock separate).
    delivered_pulls_accepted = sorted({
        (r["repository"], p)
        for r in accepted_rows
        for p in r["delivery"]["delivered_pulls"]
    })
    tl_accepted_in_cohort = sum(
        1 for spec in manifest["issues"]
        if tl_index and spec["timeline_issue"] in tl_index["issues"]
        and tl_index["issues"][spec["timeline_issue"]].get("state") == "accepted"
    ) if tl_index else None
    ver_accepted_in_cohort = sum(
        1 for spec in manifest["issues"]
        if ver_index and (spec["repository"], spec["github_issue"]) in ver_index["issues"]
        and ver_index["issues"][(spec["repository"], spec["github_issue"])]["state"] == "accepted"
    ) if ver_index else None
    tl_total_elapsed = sum(
        r["window"]["timeline_elapsed_ms"]
        for r in joined_issues
        if r["window"]["timeline_elapsed_ms"] is not None
    )
    reconciled_tl_sum = all_wall["elapsed_ms"] + all_wall["post_abandonment_ms"]
    wall_discrepancies = [d for d in cohort_discrepancies if d["reason"] in WALL_CLOCK_DISCREPANCIES]
    acceptance_discrepancies = [d for d in cohort_discrepancies if d["reason"] in ACCEPTANCE_DISCREPANCIES]

    wall_ok = (
        None
        if tl_index is None or all_wall["untraced_issues"]
        else (
            all_wall["elapsed_ms"] == accepted_wall["elapsed_ms"] + censored_wall["elapsed_ms"]
            and reconciled_tl_sum == tl_total_elapsed
            and not wall_discrepancies
        )
    )
    # Independent acceptance reconciliation requires BOTH verified and timeline coverage.
    has_both_acceptance_sources = (
        ver_index is not None
        and tl_index is not None
        and all(r["coverage"]["sources"]["verified"] != "missing" for r in joined_issues)
        and all(r["coverage"]["sources"]["timeline"] != "missing" for r in joined_issues)
    )
    accepted_ok = (
        None
        if not has_both_acceptance_sources and not (tl_index and ver_index and acceptance_discrepancies)
        else (
            accepted_count == ver_accepted_in_cohort == tl_accepted_in_cohort
            and not acceptance_discrepancies
        )
    )

    source_coverage = {
        src: {
            state: sum(r["coverage"]["sources"][src] == state for r in joined_issues)
            for state in ("observed", "partial", "missing")
        }
        for src in ("check_pressure", "review_yield", "timeline", "verified")
    }

    earliest_blocker_counts = Counter(
        r["earliest_blocker"]["blocker"]["category"]
        if r["earliest_blocker"]["blocker"] is not None
        else r["earliest_blocker"]["status"]
        for r in joined_issues
    )

    all_late_resets = [
        dict(issue=r["issue"], **reset)
        for r in joined_issues
        for reset in r["late_blocker_resets"]
    ]
    missing_reset_cov = sum(
        r["coverage"]["sources"]["review_yield"] != "observed"
        or r["coverage"]["sources"]["check_pressure"] != "observed"
        or "unmatched_triggered_by_review" in r["coverage"]["discrepancies"]
        or (r["review_yield"]["missing_finding_lists"] or 0) > 0
        or (r["review_yield"]["missing_revisions"] or 0) > 0
        or "unmapped_review_revisions" in r["coverage"]["discrepancies"]
        for r in joined_issues
    )
    reset_complete = missing_reset_cov == 0

    return dict(
        cohort_id=manifest["cohort_id"],
        origin=manifest["origin"],
        as_of=cohort_as_of,
        warnings=cohort_warnings,
        summary=dict(
            delivery=acceptance_stats,
            accepted_wall_clock=accepted_wall,
            censored_wall_clock=censored_wall,
            cohort_wall_clock=all_wall,
            earliest_blockers=dict(sorted(earliest_blocker_counts.items())),
            late_blocker_ci_resets=dict(
                count=len(all_late_resets) if reset_complete else None,
                observed_count=len(all_late_resets),
                observed_explicit_count=sum(r["attribution"] == "explicit" for r in all_late_resets),
                observed_inferred_count=sum(r["attribution"] == "inferred_sequence" for r in all_late_resets),
                observed_issues_affected=len({r["issue"] for r in all_late_resets}),
                observed_verified_count=sum(bool(r["verified_finding_ids"]) for r in all_late_resets),
                complete_coverage=reset_complete,
                missing_coverage_issues=missing_reset_cov,
            ),
            coverage=dict(
                sources=source_coverage,
                unmapped_counts={k: len(v) for k, v in unmapped.items()},
                excluded_timeline_spans=sum(r["coverage"]["excluded_spans"] for r in joined_issues),
                issues_with_unrecorded_time=sum(
                    r["wall_clock"] is not None and r["wall_clock"]["unrecorded_ms"] > 0
                    for r in joined_issues
                ),
            ),
            confidence=dict(
                small_sample_warning=(total_issues < 10 or accepted_count < 5),
                issue_levels={
                    level: confidence_counts[level]
                    for level in ("high", "medium", "low", "insufficient")
                },
            ),
        ),
        reconciliation=dict(
            wall_clock_reconciled=wall_ok,
            accepted_counts_reconciled=accepted_ok,
            cohort_accepted_issues=accepted_count,
            verified_accepted_issues_in_cohort=ver_accepted_in_cohort,
            timeline_accepted_issues_in_cohort=tl_accepted_in_cohort,
            delivered_pulls_for_accepted_issues=len(delivered_pulls_accepted),
            accepted_elapsed_ms=accepted_wall["elapsed_ms"],
            censored_active_elapsed_ms=censored_wall["elapsed_ms"],
            post_abandonment_ms=all_wall["post_abandonment_ms"],
            post_timeline_to_censor_ms=all_wall["post_timeline_to_censor_ms"],
            timeline_total_elapsed_ms=tl_total_elapsed,
            naive_stage_sum_ms=all_wall["naive_stage_sum_ms"],
            double_counted_overlap_ms=all_wall["double_counted_overlap_ms"],
            acceptance_discrepancies=acceptance_discrepancies,
            wall_clock_discrepancies=wall_discrepancies,
            discrepancies=cohort_discrepancies,
        ),
        late_blocker_resets=all_late_resets,
        unmapped_upstream_records=unmapped,
        issues=joined_issues,
    )


def aggregate(report):
    """Strip all issue, repository, PR, SHA, finding, and event identifiers for cross-boundary sharing."""
    summary = dict(report["summary"])
    # Enforce fixed allowlist on blocker categories so no untrusted string can enter aggregate keys.
    blockers = {}
    for key, count in summary.get("earliest_blockers", {}).items():
        require(key in ALLOWED_BLOCKER_KEYS, "unexpected blocker category in aggregate summary")
        blockers[key] = count
    summary["earliest_blockers"] = blockers

    reconciliation = dict(report["reconciliation"])
    reconciliation["acceptance_discrepancy_count"] = len(reconciliation.pop("acceptance_discrepancies"))
    reconciliation["wall_clock_discrepancy_count"] = len(reconciliation.pop("wall_clock_discrepancies"))
    reconciliation["discrepancy_count"] = len(reconciliation.pop("discrepancies"))
    return dict(
        mode="aggregate",
        warnings=list(report["warnings"]),
        summary=summary,
        reconciliation=reconciliation,
    )
