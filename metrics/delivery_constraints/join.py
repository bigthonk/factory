"""Join check_pressure, review_yield, timeline, and verified outputs for one cohort."""

from collections import Counter, defaultdict
from math import sqrt

from .inputs import (
    ConstraintError,
    MINUTE_MS,
    ms_to_utc,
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
)

RESOLVED_CHECK_RESULTS = ("success", "neutral", "skipped")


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


def index_check_pressure(cp_out):
    if cp_out is None:
        return None
    require(isinstance(cp_out, dict), "check_pressure output must be an object")
    heads = {}
    for row in cp_out.get("heads", []):
        key = (row["repository"], row["pr"], row["head_sha"])
        heads[key] = row
    jobs_by_rev = defaultdict(list)
    for job in cp_out.get("jobs", []):
        key = (job["repository"], job["pr"], job["head_sha"])
        jobs_by_rev[key].append(job)
    return dict(
        warnings=list(cp_out.get("warnings", [])),
        heads=heads,
        jobs_by_rev=jobs_by_rev,
        scenarios=list(cp_out.get("scenarios", [])),
    )


def index_review_yield(ry_out):
    if ry_out is None:
        return None
    require(isinstance(ry_out, dict) and isinstance(ry_out.get("issues"), dict),
            "review_yield output must be an object with issues")
    return ry_out["issues"]


def index_timeline(tl_out):
    if tl_out is None:
        return None
    require(isinstance(tl_out, dict) and isinstance(tl_out.get("issues"), dict),
            "timeline output must be an object with issues")
    excluded_by_issue = defaultdict(list)
    for row in tl_out.get("excluded_spans", []):
        excluded_by_issue[row["issue"]].append(row)
    return dict(
        as_of_ms=tl_out.get("as_of_ms"),
        issues=tl_out["issues"],
        excluded_by_issue=excluded_by_issue,
    )


def index_verified(ver_out):
    if ver_out is None:
        return None
    require(isinstance(ver_out, dict) and isinstance(ver_out.get("issues"), list),
            "verified output must be an object with issues")
    issues = {}
    for row in ver_out["issues"]:
        issues[(row["repository"], row["issue"])] = row
    merges = {}
    for row in ver_out.get("merged_pulls", []):
        merges[(row["repository"], row["pull"])] = row
    return dict(
        as_of=ver_out.get("as_of"),
        issues=issues,
        merges=merges,
        unnamed_links=list(ver_out.get("unnamed_links", [])),
        unmatched_records=list(ver_out.get("unmatched_records", [])),
    )


def summarize_revision_checks(repo, pr, sha, cp_index):
    if cp_index is None or repo is None or pr is None or sha is None:
        return dict(
            status="missing",
            head_status=None,
            critical_queue_s=None,
            gates=None,
            last_completion=None,
            jobs=0,
            required_jobs=0,
            obsolete_jobs=0,
            optional_jobs=0,
            queue_s=None,
            runner_s=None,
            useful_overlap_s=None,
            unknown_queue=0,
            unknown_runner=0,
            unresolved_checks=[],
            has_warnings=bool(cp_index["warnings"]) if cp_index else False,
        )
    key = (repo, pr, sha)
    jobs = cp_index["jobs_by_rev"].get(key, [])
    head = cp_index["heads"].get(key)
    if not jobs and head is None:
        return dict(
            status="missing",
            head_status=None,
            critical_queue_s=None,
            gates=None,
            last_completion=None,
            jobs=0,
            required_jobs=0,
            obsolete_jobs=0,
            optional_jobs=0,
            queue_s=None,
            runner_s=None,
            useful_overlap_s=None,
            unknown_queue=0,
            unknown_runner=0,
            unresolved_checks=[],
            has_warnings=bool(cp_index["warnings"]),
        )
    queues = [j["queue_s"] for j in jobs if j["queue_s"] is not None]
    runners = [j["runner_s"] for j in jobs if j["runner_s"] is not None]
    overlaps = [j["useful_overlap_s"] for j in jobs if j["useful_overlap_s"] is not None]
    unknown_q = sum(j["queue_s"] is None and j["result"] != "skipped" for j in jobs)
    unknown_r = sum(j["runner_s"] is None and j["result"] != "skipped" and not j["never_started"]
                    for j in jobs)
    unresolved = []
    if head is not None and head.get("checks") is not None:
        for check in head["checks"]:
            if check["result"] not in RESOLVED_CHECK_RESULTS:
                unresolved.append(dict(
                    workflow=check["workflow"],
                    name=check["name"],
                    id=check["id"],
                    result=check["result"],
                ))
    else:
        for job in jobs:
            if job["role"] != "optional" and job["result"] not in RESOLVED_CHECK_RESULTS:
                unresolved.append(dict(
                    workflow=job["workflow"],
                    name=job["name"],
                    id=job["id"],
                    result=job["result"],
                ))
    partial = (
        bool(cp_index["warnings"])
        or unknown_q > 0
        or unknown_r > 0
        or (head is not None and head["status"] == "unknown")
    )
    gates = None
    if head is not None and head.get("gates") is not None:
        gates = [dict(workflow=g["workflow"], name=g["name"], id=g["id"], result=g["result"])
                 for g in head["gates"]]
    return dict(
        status="partial" if partial else "observed",
        head_status=head["status"] if head else None,
        critical_queue_s=head["critical_queue_s"] if head else None,
        gates=gates,
        last_completion=head.get("last_completion") if head else None,
        jobs=len(jobs),
        required_jobs=sum(j["role"] == "required" for j in jobs),
        obsolete_jobs=sum(j["role"] == "obsolete" for j in jobs),
        optional_jobs=sum(j["role"] == "optional" for j in jobs),
        queue_s=sum(queues) if queues else None,
        runner_s=sum(runners) if runners else None,
        useful_overlap_s=sum(overlaps) if overlaps else None,
        unknown_queue=unknown_q,
        unknown_runner=unknown_r,
        unresolved_checks=unresolved,
        has_warnings=bool(cp_index["warnings"]),
    )


def summarize_revision_reviews(rev_id, ry_issue_name, ry_index):
    if ry_index is None or ry_issue_name is None or ry_issue_name not in ry_index:
        return dict(
            status="missing",
            rounds=[],
            round_count=None,
            reviewer_minutes=None,
            missing_minutes=0,
            missing_verdicts=0,
            missing_finding_lists=0,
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
                        verdict=f["verdict"],
                        reproducible=f["reproducible"],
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
        reviewer_minutes=sum(timed) if timed else (None if missing_minutes else 0),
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
    """Detect late blockers (round >= 3) that triggered a subsequent revision and CI reset."""
    resets = []
    for idx, rev in enumerate(revisions_joined):
        ry = rev["review_yield"]
        if not ry["late_blocker_ids"]:
            continue
        late_rounds = [
            r["round"] for r in ry["rounds"]
            if any(f["late_blocker"] for f in r["blocking_findings"])
        ]
        trigger_round = min(late_rounds)
        # Find the next revision triggered by this late blocker: explicit trigger link
        # takes precedence, otherwise the next revision on the same PR.
        target = None
        for nxt in revisions_joined[idx + 1:]:
            trig = nxt.get("triggered_by_review")
            if trig and trig["finding_id"] in ry["late_blocker_ids"]:
                target = nxt
                break
        if target is None:
            for nxt in revisions_joined[idx + 1:]:
                if nxt["pr"] is not None and nxt["pr"] == rev["pr"]:
                    target = nxt
                    break
        if target is None:
            continue
        has_reset_ci = (
            target["check_pressure"]["jobs"] > 0
            or any(
                s.get("revision") == target["revision"] and s["stage"] in ("ci_queue", "ci_execution")
                for s in issue_intervals
            )
        )
        if not has_reset_ci:
            continue
        reset_ci_spans = [
            (s["start_ms"], s["end_ms"])
            for s in issue_intervals
            if s.get("revision") == target["revision"] and s["stage"] in ("ci_queue", "ci_execution")
        ]
        reset_ci_wall_ms = None
        if reset_ci_spans:
            # Union wall-clock duration of the reset CI stages.
            from .intervals import union_length
            reset_ci_wall_ms = union_length(reset_ci_spans)
        resets.append(dict(
            trigger_round=trigger_round,
            trigger_revision=rev["revision"],
            trigger_pr=rev["pr"],
            finding_ids=ry["late_blocker_ids"],
            verified_finding_ids=ry["verified_late_blocker_ids"],
            reset_revision=target["revision"],
            reset_pr=target["pr"],
            obsolete_ci_queue_s=rev["check_pressure"]["queue_s"],
            obsolete_ci_runner_s=rev["check_pressure"]["runner_s"],
            reset_ci_queue_s=target["check_pressure"]["queue_s"],
            reset_ci_runner_s=target["check_pressure"]["runner_s"],
            reset_ci_wall_ms=reset_ci_wall_ms,
        ))
    return resets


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

    # 1. Wait-stage intervals from timeline (or critical path fallback).
    wait_source = issue_intervals if partition and partition["granularity"] == "exact_intervals" else (
        partition["sole_wait_intervals"] if partition else []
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

    # 2. Check failures / unresolved required checks (and fallback CI queue waits when
    # timeline lacks CI queue spans for a revision) from check_pressure.
    repo = issue_spec["repository"]
    for rev in revisions_joined:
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
                if at_ms is not None and (window_end is None or at_ms <= window_end):
                    timed.append(dict(at_ms=at_ms, at=ms_to_utc(at_ms, origin_dt), **rec))
                else:
                    untimed.append(rec)
        for check in rev["check_pressure"]["unresolved_checks"]:
            jid = check.get("id")
            at_ms = None
            if check_job_times and repo is not None and jid is not None:
                jt = check_job_times.get((repo, jid))
                if jt:
                    at_ms = jt["end_ms"] if jt["end_ms"] is not None else jt["created_ms"]
            record = dict(
                category="ci_failure",
                source="check_pressure",
                revision=rev["revision"],
                pr=rev["pr"],
                detail=dict(workflow=check["workflow"], name=check["name"], result=check["result"]),
            )
            if at_ms is not None and (window_end is None or at_ms <= window_end):
                timed.append(dict(at_ms=at_ms, at=ms_to_utc(at_ms, origin_dt), **record))
            else:
                untimed.append(record)

    # 3. Blocking review findings from review_yield.
    for rev in revisions_joined:
        ry_issue = rev["review_issue"]
        for rnd in rev["review_yield"]["rounds"]:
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
            if at_ms is not None and (window_end is None or at_ms <= window_end):
                timed.append(dict(at_ms=at_ms, at=ms_to_utc(at_ms, origin_dt), **record))
            else:
                untimed.append(record)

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

    # Deduplicate identical timed blocker entries and sort chronologically.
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
            blocker=untimed[0],
            tied_blockers=untimed[1:],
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
        elif partition["unrecorded_ms"] > 0:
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
                # Ambiguous attempt shared across multiple revisions -> do not guess.
                attempt_map[att] = (None, None)
        for ch in rev.get("changes", []):
            if ch not in change_map:
                change_map[ch] = (rev["revision"], rev["pr"])
            else:
                change_map[ch] = (None, None)

    unique_revs = issue_spec["revisions"]
    single_rev = (unique_revs[0]["revision"], unique_revs[0]["pr"]) if len(unique_revs) == 1 else (None, None)

    tagged = []
    for item in raw_intervals:
        rev = item.get("revision")
        pr = item.get("pr")
        if rev is None and item["id"] in span_map:
            rev, pr = span_map[item["id"]]
        elif rev is None and item.get("change") in change_map:
            rev, pr = change_map[item["change"]]
        elif rev is None and item.get("attempt") in attempt_map:
            rev, pr = attempt_map[item["attempt"]]
        elif rev is None and single_rev[0] is not None:
            rev, pr = single_rev
        tagged.append(dict(item, revision=rev, pr=pr))
    return tagged


def aggregate_wall_clock(issue_rows):
    """Sum reconciled wall-clock metrics across a list of traced issue rows."""
    traced = [r for r in issue_rows if r["wall_clock"] is not None]
    sole_wait_by_stage = {stage: 0 for stage in WAIT_STAGES}
    sole_work_by_stage = {stage: 0 for stage in WORK_STAGES}
    binding_wait_by_stage = {stage: 0 for stage in WAIT_STAGES}
    binding_work_by_stage = {stage: 0 for stage in WORK_STAGES}
    gross_by_stage = {stage: 0 for stage in STAGES}
    parallel_combos = defaultdict(int)
    shadowed_by_stage = defaultdict(int)

    elapsed = covered = unrecorded = sole_wait = sole_work = parallel = ambiguous = 0
    binding_tie = naive_sum = overlap_excess = 0
    post_abandonment = 0
    ci_and_review = multi_pr = same_stage = 0
    exact_all = all(r["wall_clock"]["granularity"] == "exact_intervals" for r in traced)

    for row in traced:
        wc = row["wall_clock"]
        elapsed += wc["elapsed_ms"]
        covered += wc["covered_ms"]
        unrecorded += wc["unrecorded_ms"]
        sole_wait += wc["sole_wait_ms"]
        sole_work += wc["sole_work_ms"]
        parallel += wc["parallel_cross_stage_ms"]
        ambiguous += wc["ambiguous_ms"]
        binding_tie += wc["binding_tie_ms"]
        naive_sum += wc["naive_stage_sum_ms"]
        overlap_excess += wc["stage_overlap_excess_ms"]
        post_abandonment += row["post_abandonment_ms"]
        for stage in WAIT_STAGES:
            sole_wait_by_stage[stage] += wc["sole_wait_by_stage"][stage]
            binding_wait_by_stage[stage] += wc["binding_wait_by_stage"][stage]
        for stage in WORK_STAGES:
            sole_work_by_stage[stage] += wc["sole_work_by_stage"][stage]
            binding_work_by_stage[stage] += wc["binding_work_by_stage"][stage]
        for stage in STAGES:
            gross_by_stage[stage] += wc["gross_by_stage"][stage]
        pa = wc["parallel_activity"]
        if exact_all:
            ci_and_review += pa["ci_and_review_ms"]
            multi_pr += pa["multi_pr_overlap_ms"]
            same_stage += pa["same_stage_ms"]
            for k, v in pa["by_stage_combination"].items():
                parallel_combos[k] += v
            for k, v in pa["shadowed_by_stage"].items():
                shadowed_by_stage[k] += v

    assert sole_wait + sole_work + parallel + ambiguous + unrecorded == elapsed
    elapsed_values = [r["wall_clock"]["elapsed_ms"] for r in traced]

    # Wait attribution bounds per wait stage: [exclusive sole wait, gross observed + unrecorded].
    wait_bounds = {}
    for stage in WAIT_STAGES:
        low = sole_wait_by_stage[stage]
        obs_high = gross_by_stage[stage]
        wait_bounds[stage] = dict(
            exclusive_ms=low,
            binding_ms=binding_wait_by_stage[stage],
            gross_observed_ms=obs_high,
            max_with_unrecorded_ms=obs_high + unrecorded,
        )

    return dict(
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
        ambiguous_ms=ambiguous,
        post_abandonment_ms=post_abandonment,
        sole_wait_by_stage=sole_wait_by_stage,
        sole_work_by_stage=sole_work_by_stage,
        binding_wait_by_stage=binding_wait_by_stage,
        binding_work_by_stage=binding_work_by_stage,
        binding_tie_ms=binding_tie,
        gross_by_stage=gross_by_stage,
        naive_stage_sum_ms=naive_sum,
        double_counted_overlap_ms=overlap_excess,
        recorded_time_share=round(covered / elapsed, 4) if elapsed else None,
        wait_attribution_bounds=wait_bounds,
        parallel_activity=dict(
            granularity="exact_intervals" if exact_all else "mixed_or_summary",
            cross_stage_ms=parallel if exact_all else None,
            same_stage_ms=same_stage if exact_all else None,
            ci_and_review_ms=ci_and_review if exact_all else None,
            multi_pr_overlap_ms=multi_pr if exact_all else None,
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

    cohort_as_of = as_of or manifest["as_of"]
    if cohort_as_of is None and ver_index and ver_index["as_of"]:
        cohort_as_of = ver_index["as_of"]
    if cohort_as_of is None and tl_index and tl_index["as_of_ms"] is not None:
        cohort_as_of = ms_to_utc(tl_index["as_of_ms"], origin_dt)
    require(cohort_as_of is not None, "could not determine cohort as_of timestamp")
    cohort_as_of_ms = utc_to_ms(cohort_as_of, origin_dt, "as_of")

    cohort_warnings = []
    if cp_index and cp_index["warnings"]:
        cohort_warnings.append("check_pressure_warnings_present")
    if tl_index and tl_index["as_of_ms"] is not None and tl_index["as_of_ms"] != cohort_as_of_ms:
        cohort_warnings.append("timeline_as_of_differs_from_cohort_as_of")
    if ver_index and ver_index["as_of"] is not None and ver_index["as_of"] != cohort_as_of:
        cohort_warnings.append("verified_as_of_differs_from_cohort_as_of")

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

        # Join revisions across check_pressure and review_yield.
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

        # Determine authoritative delivery status (accepted vs censored).
        discrepancies = []
        accepted_at = None
        accepted_ms = None
        censor_reason = None
        censored_at = None
        delivered_pulls = []

        if ver_row is None:
            delivery_status = "censored"
            censor_reason = "abandoned" if spec["disposition"] == "abandoned" else "missing_delivery_record"
            censored_at = spec["abandoned_at"] if spec["disposition"] == "abandoned" else cohort_as_of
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
            elif ver_row["state"] == "unverified":
                censor_reason = "unverified_landing"
                censored_at = cohort_as_of
            elif ver_row["state"] == "unclear":
                censor_reason = "unclear"
                censored_at = cohort_as_of
            else:
                censor_reason = "in_progress"
                censored_at = cohort_as_of
            if tl_row and tl_row.get("state") == "accepted":
                discrepancies.append("timeline_accepted_without_verified_acceptance")

        # Determine effective observation window and wall-clock partition.
        partition = None
        issue_intervals = []
        post_abandonment_ms = 0
        timeline_elapsed_ms = None
        missing_implied_stages = []
        window_start = window_end = None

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
                issue_intervals = tag_issue_intervals(spec, raw_issue_iv)
                partition = partition_window((claim_ms, effective_close_ms), issue_intervals)
                # Cross-check exact reconciliation with timeline when unclipped.
                if effective_close_ms == tl_close_ms:
                    if partition["unrecorded_ms"] != tl_row["unrecorded_ms"]:
                        discrepancies.append("interval_unrecorded_differs_from_timeline")
            else:
                partition = summarize_from_timeline_only(tl_row, (claim_ms, effective_close_ms))

        # Check CI coverage consistency between check_pressure and timeline.
        if (
            tl_row is not None
            and "stages" in tl_row
            and any(r["check_pressure"]["jobs"] > 0 for r in revisions_joined)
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

        # Late blocker resetting CI detection.
        late_resets = detect_late_blocker_resets(revisions_joined, issue_intervals)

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
                if any(s != "observed" for s in rev_ry_states)
                else "observed"
            )
        )
        tl_status = (
            "missing"
            if partition is None
            else (
                "partial"
                if excluded_non_outside or missing_implied_stages or partition["unrecorded_ms"] > 0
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

        # Earliest observable blocker.
        spec_with_window = dict(spec, _window_start=window_start, _window_end=window_end)
        has_earlier_uncertainty = (
            any(source_status[s] != "observed" for s in ("check_pressure", "review_yield", "verified"))
            or bool(excluded_non_outside)
            or bool(missing_implied_stages)
            or partition is None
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
        )

        # Aggregate review yield across the issue's revisions (preserving None for missing).
        if ry_status == "missing":
            ry_totals = dict(
                rounds=None,
                reviewer_minutes=None,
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
            known_mins = [
                r["review_yield"]["reviewer_minutes"]
                for r in revisions_joined
                if r["review_yield"]["reviewer_minutes"] is not None
            ]
            missing_mins = sum(r["review_yield"]["missing_minutes"] for r in revisions_joined)
            missing_verdicts = sum(r["review_yield"]["missing_verdicts"] for r in revisions_joined)
            missing_lists = sum(r["review_yield"]["missing_finding_lists"] for r in revisions_joined)
            ry_totals = dict(
                rounds=sum(r["review_yield"]["round_count"] or 0 for r in revisions_joined),
                reviewer_minutes=None if (missing_mins > 0 and not known_mins) else sum(known_mins),
                missing_minutes=missing_mins,
                missing_verdicts=missing_verdicts,
                missing_finding_lists=missing_lists,
                new_verified=None if missing_lists else sum(
                    r["review_yield"]["new_verified"] or 0 for r in revisions_joined
                ),
                repeats=None if missing_lists else sum(
                    r["review_yield"]["repeats"] or 0 for r in revisions_joined
                ),
                recurrences=None if missing_lists else sum(
                    r["review_yield"]["recurrences"] or 0 for r in revisions_joined
                ),
                late_blockers_reported=None if missing_lists else sum(
                    r["review_yield"]["late_blockers_reported"] or 0 for r in revisions_joined
                ),
                late_blockers_verified=None if missing_lists else sum(
                    r["review_yield"]["late_blockers_verified"] or 0 for r in revisions_joined
                ),
            )

        # Aggregate check pressure across the issue's revisions (preserving None for missing).
        if cp_status == "missing":
            cp_totals = dict(
                jobs=None,
                required_jobs=None,
                obsolete_jobs=None,
                queue_s=None,
                runner_s=None,
                unknown_queue=None,
                unknown_runner=None,
            )
        else:
            obs_revs = [r["check_pressure"] for r in revisions_joined if r["check_pressure"]["status"] != "missing"]
            qs = [r["queue_s"] for r in obs_revs if r["queue_s"] is not None]
            rs = [r["runner_s"] for r in obs_revs if r["runner_s"] is not None]
            cp_totals = dict(
                jobs=sum(r["jobs"] for r in obs_revs),
                required_jobs=sum(r["required_jobs"] for r in obs_revs),
                obsolete_jobs=sum(r["obsolete_jobs"] for r in obs_revs),
                queue_s=sum(qs) if qs else None,
                runner_s=sum(rs) if rs else None,
                unknown_queue=sum(r["unknown_queue"] for r in obs_revs),
                unknown_runner=sum(r["unknown_runner"] for r in obs_revs),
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
                delivered_pulls=delivered_pulls,
                pull_count=len(delivered_pulls) if delivery_status == "accepted" else len(
                    {r["pr"] for r in revisions_joined if r["pr"] is not None}
                ),
                verified_state=ver_row["state"] if ver_row else None,
                window_status=ver_row["window"]["status"] if (ver_row and ver_row.get("window")) else None,
                first_check=ver_row["first_check"] if ver_row else None,
            ),
            window=dict(
                claim_ms=window_start,
                close_ms=window_end,
                claim_at=ms_to_utc(window_start, origin_dt),
                close_at=ms_to_utc(window_end, origin_dt),
                timeline_elapsed_ms=timeline_elapsed_ms,
                post_abandonment_ms=post_abandonment_ms,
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
                discrepancies=discrepancies,
            ),
            confidence=confidence,
            revisions=[
                {k: v for k, v in r.items() if k != "review_issue"}
                for r in revisions_joined
            ],
        ))

    # Detect unmapped records in upstream outputs so nothing disappears silently.
    unmapped = dict(
        timeline_issues=sorted(set(tl_index["issues"]) - mapped_tl_issues) if tl_index else [],
        review_yield_issues=sorted(set(ry_index) - mapped_ry_issues) if ry_index else [],
        verified_issues=[
            dict(repository=r, issue=n)
            for r, n in sorted(set(ver_index["issues"]) - mapped_ver_issues)
        ] if ver_index else [],
        check_pressure_revisions=[
            dict(repository=r, pr=p, head_sha=s)
            for r, p, s in sorted(set(cp_index["jobs_by_rev"]) - mapped_cp_revs)
        ] if cp_index else [],
    )

    accepted_rows = [r for r in joined_issues if r["delivery"]["status"] == "accepted"]
    censored_rows = [r for r in joined_issues if r["delivery"]["status"] == "censored"]
    censor_counts = Counter(r["delivery"]["censor_reason"] for r in censored_rows)
    confidence_counts = Counter(r["confidence"]["level"] for r in joined_issues)

    # Cohort acceptance rate + censoring bounds.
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

    # Reconciliation against upstream totals.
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
    wall_ok = (
        None
        if tl_index is None or all_wall["traced_issues"] == 0
        else (
            all_wall["elapsed_ms"] == accepted_wall["elapsed_ms"] + censored_wall["elapsed_ms"]
            and reconciled_tl_sum == tl_total_elapsed
        )
    )
    accepted_ok = (
        None
        if ver_index is None and tl_index is None
        else (
            (ver_accepted_in_cohort is None or accepted_count == ver_accepted_in_cohort)
            and (tl_accepted_in_cohort is None or accepted_count == tl_accepted_in_cohort)
            and not cohort_discrepancies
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
                count=len(all_late_resets),
                issues_affected=len({r["issue"] for r in all_late_resets}),
                verified_count=sum(bool(r["verified_finding_ids"]) for r in all_late_resets),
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
            timeline_total_elapsed_ms=tl_total_elapsed,
            naive_stage_sum_ms=all_wall["naive_stage_sum_ms"],
            double_counted_overlap_ms=all_wall["double_counted_overlap_ms"],
            discrepancies=cohort_discrepancies,
        ),
        late_blocker_resets=all_late_resets,
        unmapped_upstream_records=unmapped,
        issues=joined_issues,
    )


def aggregate(report):
    """Strip all issue, repository, PR, SHA, finding, and event identifiers for cross-boundary sharing."""
    reconciliation = dict(report["reconciliation"])
    reconciliation["discrepancy_count"] = len(reconciliation.pop("discrepancies"))
    return dict(
        mode="aggregate",
        warnings=list(report["warnings"]),
        summary=report["summary"],
        reconciliation=reconciliation,
    )
