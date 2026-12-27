"""Render joined delivery constraint reports as JSON or Markdown."""

import json

from metrics.scorecard.scorecard import table
from .inputs import MINUTE_MS
from .intervals import WAIT_STAGES


def to_json(report):
    return json.dumps(report, indent=2, sort_keys=True) + "\n"


def fmt_value(value):
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def reset_coverage(summary):
    resets = summary["late_blocker_ci_resets"]
    if resets["complete_coverage"]:
        return "Observed resets: %d." % resets["count"]
    return (
        "Observed resets: %d. Cohort total unknown. Issues with incomplete review or check coverage: %d."
        % (resets["observed_count"], resets["missing_coverage_issues"])
    )


def fmt_min(ms):
    if ms is None:
        return "unknown"
    text = "%.2f" % (ms / MINUTE_MS)
    return text.rstrip("0").rstrip(".")


def fmt_pct(value):
    if value is None:
        return "unknown"
    return "%.1f%%" % (value * 100.0)


def fmt_ci(bounds):
    if not bounds:
        return "n/a"
    return "[%.1f%%, %.1f%%]" % (bounds[0] * 100.0, bounds[1] * 100.0)


def fmt_stage(name):
    return name.replace("_", " ").replace("ci ", "CI ")


def _fmt_wall_equation(label, wc):
    if wc["granularity"] == "exact_intervals":
        return "- %s wall-clock (exact): %sm elapsed = %sm sole wait + %sm sole work + %sm parallel + %sm unrecorded." % (
            label,
            fmt_min(wc["elapsed_ms"]),
            fmt_min(wc["sole_wait_ms"]),
            fmt_min(wc["sole_work_ms"]),
            fmt_min(wc["parallel_cross_stage_ms"]),
            fmt_min(wc["unrecorded_ms"]),
        )
    if wc["granularity"] == "timeline_critical_path_only":
        return (
            "- %s wall-clock (summary-only; exclusive/parallel unknown): "
            "%sm elapsed = %sm critical wait + %sm critical work + %sm ambiguous + %sm unrecorded."
            % (
                label,
                fmt_min(wc["elapsed_ms"]),
                fmt_min(wc["critical_wait_ms"]),
                fmt_min(wc["critical_work_ms"]),
                fmt_min(wc["ambiguous_ms"]),
                fmt_min(wc["unrecorded_ms"]),
            )
        )
    return "- %s wall-clock (%s): %sm elapsed (%sm covered, %sm ambiguous, %sm unrecorded)." % (
        label,
        wc["granularity"],
        fmt_min(wc["elapsed_ms"]),
        fmt_min(wc["covered_ms"]),
        fmt_min(wc["ambiguous_ms"]),
        fmt_min(wc["unrecorded_ms"]),
    )


def to_markdown(report):
    if report.get("mode") == "aggregate":
        return _aggregate_markdown(report)
    summary = report["summary"]
    delivery = summary["delivery"]
    acc_wc = summary["accepted_wall_clock"]
    cen_wc = summary["censored_wall_clock"]
    rec = report["reconciliation"]
    known = delivery["accepted_of_known_cohort"]
    term = delivery["accepted_of_terminal"]
    bounds = delivery["censoring_bounds"]

    lines = [
        "# Delivery constraints cohort report",
        "",
        "Cohort `%s` (origin %s, as of %s). Durations are in minutes unless labeled otherwise."
        % (report["cohort_id"], report["origin"], report["as_of"]),
        "",
    ]
    if report["warnings"]:
        lines += ["Warnings: " + ", ".join(report["warnings"]) + ".", ""]
    if summary["confidence"]["small_sample_warning"]:
        lines += [
            "Small sample warning: cohort has %d issues (%d accepted). Interpret rates and bounds with caution."
            % (delivery["total_cohort_issues"], delivery["accepted_issues"]),
            "",
        ]

    lines += [
        "## Delivery outcomes and censoring",
        "",
        "- Accepted issues: %d of %d known-disposition issues (%s, 95%% Wilson CI %s; missing disposition: %d)."
        % (
            known["numerator"],
            known["denominator"],
            fmt_pct(known["rate"]),
            fmt_ci(known["ci_95"]),
            known["missing_disposition"],
        ),
        "- Accepted of terminal (accepted + abandoned): %d of %d (%s, 95%% Wilson CI %s; non-terminal excluded: %d)."
        % (
            term["numerator"],
            term["denominator"],
            fmt_pct(term["rate"]),
            fmt_ci(term["ci_95"]),
            term["excluded_non_terminal"],
        ),
        "- Censoring bounds on cohort acceptance rate: [%s, %s]."
        % (fmt_pct(bounds["min_possible_rate"]), fmt_pct(bounds["max_possible_rate"])),
        "- Censored (unresolved) issues: %d (in progress: %d, abandoned: %d, unverified landing: %d, unclear: %d, missing delivery record: %d)."
        % (
            delivery["censored_issues"],
            delivery["censor_breakdown"]["in_progress"],
            delivery["censor_breakdown"]["abandoned"],
            delivery["censor_breakdown"]["unverified_landing"],
            delivery["censor_breakdown"]["unclear"],
            delivery["censor_breakdown"]["missing_delivery_record"],
        ),
        "",
        "## Wall-clock attribution (non-overlapping) and parallel activity",
        "",
        "Open issues show elapsed time so far. Dated abandonments end at the recorded abandonment time.",
        "",
    ]
    lines += table(
        [
            "Slice",
            "Granularity",
            "Issues",
            "Elapsed",
            "Sole wait",
            "Sole work",
            "Parallel overlap",
            "Critical wait",
            "Critical work",
            "Ambiguous",
            "Unrecorded",
            "CI+review overlap",
            "Multi-PR overlap",
            "Naive sum",
            "Double-count avoided",
        ],
        [
            [
                label,
                wc["granularity"],
                wc["traced_issues"],
                fmt_min(wc["elapsed_ms"]),
                fmt_min(wc["sole_wait_ms"]),
                fmt_min(wc["sole_work_ms"]),
                fmt_min(wc["parallel_cross_stage_ms"]),
                fmt_min(wc["critical_wait_ms"]),
                fmt_min(wc["critical_work_ms"]),
                fmt_min(wc["ambiguous_ms"]),
                fmt_min(wc["unrecorded_ms"]),
                fmt_min(wc["parallel_activity"]["ci_and_review_ms"]),
                fmt_min(wc["parallel_activity"]["multi_pr_overlap_ms"]),
                fmt_min(wc["naive_stage_sum_ms"]),
                fmt_min(wc["double_counted_overlap_ms"]),
            ]
            for label, wc in (("Accepted", acc_wc), ("Censored", cen_wc))
        ],
    )

    lines += ["## Wait stage bounds (accepted issues)", ""]
    lines += table(
        [
            "Wait stage",
            "Exclusive sole wait",
            "Binding wait (incl. overlap)",
            "Critical path (summary)",
            "Gross observed",
            "Max incl. unrecorded",
        ],
        [
            [
                fmt_stage(stage),
                fmt_min(acc_wc["wait_attribution_bounds"][stage]["exclusive_ms"]),
                fmt_min(acc_wc["wait_attribution_bounds"][stage]["binding_ms"]),
                fmt_min(acc_wc["wait_attribution_bounds"][stage]["critical_path_ms"]),
                fmt_min(acc_wc["wait_attribution_bounds"][stage]["gross_observed_ms"]),
                fmt_min(acc_wc["wait_attribution_bounds"][stage]["max_with_unrecorded_ms"]),
            ]
            for stage in WAIT_STAGES
        ],
    )

    lines += ["## Issues", ""]
    issue_rows = []
    for row in report["issues"]:
        wc = row["wall_clock"]
        eb = row["earliest_blocker"]
        if eb["blocker"] is not None:
            eb_text = eb["blocker"]["category"]
            if eb["blocker"].get("at_ms") is not None:
                eb_text += " @ " + fmt_min(eb["blocker"]["at_ms"]) + "m"
            if wc and wc["granularity"] == "timeline_critical_path_only":
                eb_text += " (summary only, earlier waits possible)"
            elif eb["may_be_earlier_unobserved"]:
                eb_text += " (gap/untimed)"
        else:
            eb_text = eb["status"]
        status = row["delivery"]["status"]
        if status == "censored":
            status = "censored (%s)" % row["delivery"]["censor_reason"]
        issue_rows.append([
            "`%s`" % row["issue"],
            status,
            row["delivery"]["pull_count"],
            fmt_min(wc["elapsed_ms"]) if wc else "unknown",
            fmt_min(wc["sole_wait_ms"]) if wc else "unknown",
            fmt_min(wc["sole_work_ms"]) if wc else "unknown",
            fmt_min(wc["parallel_cross_stage_ms"]) if wc else "unknown",
            fmt_min(wc["unrecorded_ms"]) if wc else "unknown",
            eb_text,
            row["confidence"]["level"],
        ])
    lines += table(
        [
            "Issue",
            "Delivery",
            "PRs",
            "Elapsed",
            "Sole wait",
            "Sole work",
            "Parallel",
            "Unrecorded",
            "Earliest blocker",
            "Confidence",
        ],
        issue_rows,
    )

    lines += ["## Late blockers resetting CI", ""]
    if report["late_blocker_resets"]:
        lines += table(
            [
                "Issue",
                "Attribution",
                "Round",
                "Trigger rev",
                "Findings",
                "Reset rev",
                "Obsolete CI (s)",
                "Reset CI (s)",
                "Reset CI wall (m)",
            ],
            [
                [
                    "`%s`" % r["issue"],
                    r["attribution"],
                    r["trigger_round"],
                    "`%s`" % r["trigger_revision"],
                    ", ".join(r["finding_ids"]),
                    "`%s`" % r["reset_revision"],
                    "q=%s r=%s" % (fmt_value(r["obsolete_ci_queue_s"]), fmt_value(r["obsolete_ci_runner_s"])),
                    "q=%s r=%s" % (fmt_value(r["reset_ci_queue_s"]), fmt_value(r["reset_ci_runner_s"])),
                    fmt_min(r["reset_ci_wall_ms"]),
                ]
                for r in report["late_blocker_resets"]
            ],
        )
    lines += [reset_coverage(summary), ""]

    lines += [
        "## Coverage and reconciliation",
        "",
        "- Wall-clock reconciled: %s (accepted %sm + censored active %sm + post-abandonment %sm = %sm vs timeline %sm; post-timeline-to-censor %sm)."
        % (
            fmt_value(rec["wall_clock_reconciled"]),
            fmt_min(rec["accepted_elapsed_ms"]),
            fmt_min(rec["censored_active_elapsed_ms"]),
            fmt_min(rec["post_abandonment_ms"]),
            fmt_min(rec["accepted_elapsed_ms"] + rec["censored_active_elapsed_ms"] + rec["post_abandonment_ms"]),
            fmt_min(rec["timeline_total_elapsed_ms"]),
            fmt_min(rec["post_timeline_to_censor_ms"]),
        ),
        "- Accepted counts reconciled: %s (cohort %d accepted issues delivered by %d landed PRs; verified=%s, timeline=%s)."
        % (
            fmt_value(rec["accepted_counts_reconciled"]),
            rec["cohort_accepted_issues"],
            rec["delivered_pulls_for_accepted_issues"],
            fmt_value(rec["verified_accepted_issues_in_cohort"]),
            fmt_value(rec["timeline_accepted_issues_in_cohort"]),
        ),
        "- Confidence levels: high=%d, medium=%d, low=%d, insufficient=%d."
        % tuple(summary["confidence"]["issue_levels"][k] for k in ("high", "medium", "low", "insufficient")),
        "",
    ]
    lines += table(
        ["Source", "Observed", "Partial", "Missing"],
        [
            [src, counts["observed"], counts["partial"], counts["missing"]]
            for src, counts in summary["coverage"]["sources"].items()
        ],
    )
    if rec["discrepancies"]:
        lines += ["### Join discrepancies", ""]
        lines += table(
            ["Issue", "Reason"],
            [["`%s`" % item["issue"], item["reason"]] for item in rec["discrepancies"]],
        )
    unmapped = report["unmapped_upstream_records"]
    if any(unmapped.values()):
        lines += ["### Unmapped upstream records", ""]
        rows = []
        for source, records in unmapped.items():
            for record in records:
                if isinstance(record, dict):
                    record = ", ".join("%s=%s" % (key, fmt_value(value)) for key, value in record.items())
                rows.append([source, "`%s`" % record])
        lines += table(["Source", "Unmapped key"], rows)
    return "\n".join(lines).rstrip("\n") + "\n"


def _aggregate_markdown(report):
    summary = report["summary"]
    delivery = summary["delivery"]
    acc_wc = summary["accepted_wall_clock"]
    cen_wc = summary["censored_wall_clock"]
    rec = report["reconciliation"]
    known = delivery["accepted_of_known_cohort"]
    lines = [
        "# Delivery constraints cohort summary (aggregate)",
        "",
        "Identifiers stripped. Inspect small cells for disclosure risk before sharing.",
        "",
        "- Accepted issues: %d of %d known-disposition (%s, 95%% CI %s); censored: %d."
        % (
            known["numerator"],
            known["denominator"],
            fmt_pct(known["rate"]),
            fmt_ci(known["ci_95"]),
            delivery["censored_issues"],
        ),
        _fmt_wall_equation("Accepted", acc_wc),
        _fmt_wall_equation("Censored", cen_wc),
        "- " + reset_coverage(summary),
        "- Wall-clock reconciled: %s. Accepted counts reconciled: %s. Discrepancies: %d."
        % (fmt_value(rec["wall_clock_reconciled"]), fmt_value(rec["accepted_counts_reconciled"]), rec["discrepancy_count"]),
        "",
    ]
    return "\n".join(lines).rstrip("\n") + "\n"
