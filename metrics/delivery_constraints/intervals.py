"""Exact non-overlapping wait attribution and parallel activity decomposition."""

from collections import defaultdict

from metrics.timeline import timeline

STAGES = timeline.STAGES
WAIT_STAGES = tuple(stage for stage, kind in STAGES.items() if kind == "wait")
WORK_STAGES = tuple(stage for stage, kind in STAGES.items() if kind == "work")
CI_STAGES = ("ci_queue", "ci_execution")


def union_length(spans):
    """Exact wall-clock union length of (start_ms, end_ms) intervals."""
    total = 0
    right = None
    for start, end in sorted(spans):
        if end <= start:
            continue
        if right is None or start > right:
            right = start
        if end > right:
            total += end - right
            right = end
    return total


def partition_window(window, spans, *, multi_pr_possible=False, multi_revision_possible=False):
    """Partition [claim_ms, close_ms] into non-overlapping elementary segments.

    Every millisecond in [claim_ms, close_ms] belongs to exactly one category:
    - sole wait (one wait stage active, no work active)
    - sole work (one work stage active, no wait active)
    - parallel cross-stage activity (two or more distinct stages active simultaneously)
    - unrecorded (no active span)

    Same-stage concurrency (e.g. two CI jobs running in parallel) and multi-PR
    concurrency are computed separately without breaking the wall-clock identity.
    """
    claim_ms, close_ms = window
    elapsed_ms = close_ms - claim_ms
    clipped = []
    for span in spans:
        start = max(span["start_ms"], claim_ms)
        end = min(span["end_ms"], close_ms)
        if end > start:
            clipped.append(dict(span, start_ms=start, end_ms=end))

    unmapped_pr_intervals = sum(s.get("pr") is None for s in clipped)
    unmapped_revision_intervals = sum(s.get("revision") is None for s in clipped)

    points = {claim_ms, close_ms}
    for span in clipped:
        points.add(span["start_ms"])
        points.add(span["end_ms"])
    ordered = sorted(points)

    sole_wait_by_stage = {stage: 0 for stage in WAIT_STAGES}
    sole_work_by_stage = {stage: 0 for stage in WORK_STAGES}
    parallel_by_stages = defaultdict(int)
    same_stage_parallel_by_stage = defaultdict(int)
    stage_union_spans = defaultdict(list)
    for span in clipped:
        stage_union_spans[span["stage"]].append((span["start_ms"], span["end_ms"]))

    sole_wait_intervals = []
    parallel_intervals = []
    unrecorded_intervals = []

    parallel_wait_wait_ms = 0
    parallel_work_wait_ms = 0
    parallel_work_work_ms = 0
    ci_and_review_ms = 0
    observed_multi_pr_overlap_ms = 0
    observed_multi_revision_overlap_ms = 0
    same_stage_parallel_ms = 0
    unrecorded_ms = 0

    for left, right in zip(ordered, ordered[1:]):
        duration = right - left
        if duration <= 0:
            continue
        active = [s for s in clipped if s["start_ms"] <= left and s["end_ms"] >= right]
        if not active:
            unrecorded_ms += duration
            if unrecorded_intervals and unrecorded_intervals[-1]["end_ms"] == left:
                unrecorded_intervals[-1]["end_ms"] = right
                unrecorded_intervals[-1]["duration_ms"] += duration
            else:
                unrecorded_intervals.append(dict(start_ms=left, end_ms=right, duration_ms=duration))
            continue

        by_stage = defaultdict(list)
        for span in active:
            by_stage[span["stage"]].append(span)

        # Track same-stage concurrency (2+ simultaneous spans of the same stage).
        has_same_stage = False
        for stage, members in by_stage.items():
            if len(members) >= 2:
                has_same_stage = True
                same_stage_parallel_by_stage[stage] += duration
        if has_same_stage:
            same_stage_parallel_ms += duration

        prs = sorted({s["pr"] for s in active if s.get("pr") is not None})
        revs = sorted({s["revision"] for s in active if s.get("revision") is not None})
        if len(prs) >= 2:
            observed_multi_pr_overlap_ms += duration
        if len(revs) >= 2:
            observed_multi_revision_overlap_ms += duration

        stages = tuple(sorted(by_stage))
        if len(stages) == 1:
            stage = stages[0]
            if STAGES[stage] == "wait":
                sole_wait_by_stage[stage] += duration
                entry = dict(
                    stage=stage,
                    start_ms=left,
                    end_ms=right,
                    duration_ms=duration,
                    revisions=revs,
                    prs=prs,
                )
                if (
                    sole_wait_intervals
                    and sole_wait_intervals[-1]["stage"] == stage
                    and sole_wait_intervals[-1]["end_ms"] == left
                    and sole_wait_intervals[-1]["revisions"] == revs
                    and sole_wait_intervals[-1]["prs"] == prs
                ):
                    sole_wait_intervals[-1]["end_ms"] = right
                    sole_wait_intervals[-1]["duration_ms"] += duration
                else:
                    sole_wait_intervals.append(entry)
            else:
                sole_work_by_stage[stage] += duration
        else:
            stage_key = "+".join(stages)
            parallel_by_stages[stage_key] += duration
            kinds = {STAGES[stage] for stage in stages}
            if kinds == {"wait"}:
                parallel_wait_wait_ms += duration
            elif kinds == {"work"}:
                parallel_work_work_ms += duration
            else:
                parallel_work_wait_ms += duration

            if "review" in by_stage and any(s in by_stage for s in CI_STAGES):
                ci_and_review_ms += duration

            # Identify which stage continues strictly latest (binding vs shadowed),
            # never guessing when two active stages finish simultaneously.
            stage_ends = {stage: max(s["end_ms"] for s in members) for stage, members in by_stage.items()}
            max_end = max(stage_ends.values())
            latest_stages = sorted(stage for stage, end in stage_ends.items() if end == max_end)
            binding_stage = latest_stages[0] if len(latest_stages) == 1 else "tie"
            shadowed_stages = sorted(stage for stage, end in stage_ends.items() if end < max_end)

            entry = dict(
                stages=list(stages),
                start_ms=left,
                end_ms=right,
                duration_ms=duration,
                binding_stage=binding_stage,
                shadowed_stages=shadowed_stages,
                revisions=revs,
                prs=prs,
            )
            if (
                parallel_intervals
                and parallel_intervals[-1]["stages"] == entry["stages"]
                and parallel_intervals[-1]["end_ms"] == left
                and parallel_intervals[-1]["binding_stage"] == binding_stage
                and parallel_intervals[-1]["shadowed_stages"] == shadowed_stages
                and parallel_intervals[-1]["revisions"] == revs
                and parallel_intervals[-1]["prs"] == prs
            ):
                parallel_intervals[-1]["end_ms"] = right
                parallel_intervals[-1]["duration_ms"] += duration
            else:
                parallel_intervals.append(entry)

    sole_wait_ms = sum(sole_wait_by_stage.values())
    sole_work_ms = sum(sole_work_by_stage.values())
    parallel_cross_stage_ms = sum(parallel_by_stages.values())
    covered_ms = elapsed_ms - unrecorded_ms

    gross_by_stage = {stage: union_length(stage_union_spans[stage]) for stage in STAGES}
    naive_stage_sum_ms = sum(gross_by_stage.values())
    raw_span_sum_ms = sum(s["end_ms"] - s["start_ms"] for s in clipped)

    # Binding attribution assigns each cross-stage overlap segment to its unique
    # latest-ending stage (or leaves ties in binding_tie_ms).
    binding_wait_by_stage = dict(sole_wait_by_stage)
    binding_work_by_stage = dict(sole_work_by_stage)
    binding_tie_ms = 0
    shadowed_by_stage = defaultdict(int)
    for seg in parallel_intervals:
        dur = seg["duration_ms"]
        owner = seg["binding_stage"]
        if owner == "tie":
            binding_tie_ms += dur
        elif STAGES[owner] == "wait":
            binding_wait_by_stage[owner] += dur
        else:
            binding_work_by_stage[owner] += dur
        for stage in seg["shadowed_stages"]:
            shadowed_by_stage[stage] += dur

    multi_pr_complete = not (multi_pr_possible and unmapped_pr_intervals > 0)
    multi_rev_complete = not (multi_revision_possible and unmapped_revision_intervals > 0)

    # Verify exact wall-clock reconciliation identities.
    assert sole_wait_ms + sole_work_ms + parallel_cross_stage_ms + unrecorded_ms == elapsed_ms
    assert (
        sum(binding_wait_by_stage.values())
        + sum(binding_work_by_stage.values())
        + binding_tie_ms
        + unrecorded_ms
        == elapsed_ms
    )

    return dict(
        granularity="exact_intervals",
        elapsed_ms=elapsed_ms,
        covered_ms=covered_ms,
        unrecorded_ms=unrecorded_ms,
        sole_wait_ms=sole_wait_ms,
        sole_work_ms=sole_work_ms,
        parallel_cross_stage_ms=parallel_cross_stage_ms,
        critical_wait_ms=None,
        critical_work_ms=None,
        ambiguous_ms=0,
        sole_wait_by_stage=sole_wait_by_stage,
        sole_work_by_stage=sole_work_by_stage,
        critical_wait_by_stage=None,
        critical_work_by_stage=None,
        binding_wait_by_stage=binding_wait_by_stage,
        binding_work_by_stage=binding_work_by_stage,
        binding_tie_ms=binding_tie_ms,
        gross_by_stage=gross_by_stage,
        naive_stage_sum_ms=naive_stage_sum_ms,
        stage_overlap_excess_ms=naive_stage_sum_ms - covered_ms,
        raw_span_sum_ms=raw_span_sum_ms,
        sole_wait_intervals=sole_wait_intervals,
        critical_wait_intervals=[],
        unrecorded_intervals=unrecorded_intervals,
        unmapped_pr_intervals=unmapped_pr_intervals,
        unmapped_revision_intervals=unmapped_revision_intervals,
        parallel_activity=dict(
            cross_stage_ms=parallel_cross_stage_ms,
            same_stage_ms=same_stage_parallel_ms,
            wait_wait_ms=parallel_wait_wait_ms,
            work_wait_ms=parallel_work_wait_ms,
            work_work_ms=parallel_work_work_ms,
            ci_and_review_ms=ci_and_review_ms,
            multi_pr_overlap_ms=observed_multi_pr_overlap_ms if multi_pr_complete else None,
            multi_pr_overlap_min_ms=observed_multi_pr_overlap_ms,
            multi_pr_overlap_complete=multi_pr_complete,
            multi_revision_overlap_ms=observed_multi_revision_overlap_ms if multi_rev_complete else None,
            multi_revision_overlap_min_ms=observed_multi_revision_overlap_ms,
            multi_revision_overlap_complete=multi_rev_complete,
            by_stage_combination=dict(sorted(parallel_by_stages.items())),
            same_stage_by_stage=dict(sorted(same_stage_parallel_by_stage.items())),
            shadowed_by_stage=dict(sorted(shadowed_by_stage.items())),
            intervals=parallel_intervals,
        ),
    )


def summarize_from_timeline_only(tl_issue, window):
    """Summary-only attribution when only precomputed timeline output (no raw spans) is supplied.

    Critical-path membership does NOT establish exclusivity; sole wait, sole work,
    binding attribution, and exact parallel overlap are unknown (None) here.
    """
    claim_ms, close_ms = window
    elapsed_ms = close_ms - claim_ms
    path = tl_issue.get("critical_path", [])
    critical_wait_by_stage = {stage: 0 for stage in WAIT_STAGES}
    critical_work_by_stage = {stage: 0 for stage in WORK_STAGES}
    critical_wait_intervals = []
    covered_steps = []

    for step in path:
        start = max(step["start_ms"], claim_ms)
        end = min(step["end_ms"], close_ms)
        if end <= start:
            continue
        stage = step["stage"]
        dur = end - start
        covered_steps.append((start, end))
        if STAGES[stage] == "wait":
            critical_wait_by_stage[stage] += dur
            critical_wait_intervals.append(dict(
                stage=stage,
                start_ms=start,
                end_ms=end,
                duration_ms=dur,
                revisions=[],
                prs=[],
            ))
        else:
            critical_work_by_stage[stage] += dur

    critical_wait_ms = sum(critical_wait_by_stage.values())
    critical_work_ms = sum(critical_work_by_stage.values())

    if close_ms == tl_issue["close_ms"] and claim_ms == tl_issue["claim_ms"]:
        unrecorded_ms = tl_issue["unrecorded_ms"]
        ambiguous_ms = tl_issue["ambiguous_ms"]
        covered_ms = elapsed_ms - unrecorded_ms
        gross_by_stage = {
            stage: (tl_issue["stages"][stage]["elapsed_ms"] or 0) for stage in STAGES
        }
        naive_stage_sum_ms = sum(gross_by_stage.values())
        stage_overlap_excess_ms = max(0, naive_stage_sum_ms - covered_ms)
    else:
        covered_ms = union_length(covered_steps)
        ambiguous_ms = 0
        unrecorded_ms = elapsed_ms - covered_ms
        gross_by_stage = None
        naive_stage_sum_ms = None
        stage_overlap_excess_ms = None

    # Reconcile: critical waits + critical work + ambiguous + unrecorded == elapsed.
    assert critical_wait_ms + critical_work_ms + ambiguous_ms + unrecorded_ms == elapsed_ms

    return dict(
        granularity="timeline_critical_path_only",
        elapsed_ms=elapsed_ms,
        covered_ms=covered_ms,
        unrecorded_ms=unrecorded_ms,
        sole_wait_ms=None,
        sole_work_ms=None,
        parallel_cross_stage_ms=None,
        critical_wait_ms=critical_wait_ms,
        critical_work_ms=critical_work_ms,
        ambiguous_ms=ambiguous_ms,
        sole_wait_by_stage={stage: None for stage in WAIT_STAGES},
        sole_work_by_stage={stage: None for stage in WORK_STAGES},
        critical_wait_by_stage=critical_wait_by_stage,
        critical_work_by_stage=critical_work_by_stage,
        binding_wait_by_stage={stage: None for stage in WAIT_STAGES},
        binding_work_by_stage={stage: None for stage in WORK_STAGES},
        binding_tie_ms=None,
        gross_by_stage=gross_by_stage,
        naive_stage_sum_ms=naive_stage_sum_ms,
        stage_overlap_excess_ms=stage_overlap_excess_ms,
        raw_span_sum_ms=None,
        sole_wait_intervals=[],
        critical_wait_intervals=critical_wait_intervals,
        unrecorded_intervals=[],
        unmapped_pr_intervals=None,
        unmapped_revision_intervals=None,
        parallel_activity=dict(
            cross_stage_ms=None,
            same_stage_ms=None,
            wait_wait_ms=None,
            work_wait_ms=None,
            work_work_ms=None,
            ci_and_review_ms=None,
            multi_pr_overlap_ms=None,
            multi_pr_overlap_min_ms=None,
            multi_pr_overlap_complete=False,
            multi_revision_overlap_ms=None,
            multi_revision_overlap_min_ms=None,
            multi_revision_overlap_complete=False,
            by_stage_combination={},
            same_stage_by_stage={},
            shadowed_by_stage={},
            intervals=[],
        ),
    )
