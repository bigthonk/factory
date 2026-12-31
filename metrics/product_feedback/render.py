"""Print the ranking as a short page. Only fixed words, counts and local labels appear."""
from metrics.scorecard.scorecard import table

TITLES = {
    "recurring_product": "Recurring, product evidence cited",
    "recurring_open": "Recurring, cause open",
    "recurring_other": "Recurring, other or mixed causes",
    "not_recurring": "Not recurring",
}
REASONS = {
    "not_assessed": "nobody assessed it",
    "contested": "assessments disagree",
    "symptoms_only": "only symptoms cited",
    "self_assessed": "assessed by its own worker",
    "worker_unknown": "a worker is not recorded",
    "name_unverified": "a name could not be checked across case",
}
GAPS = {
    "memory_rows_without_an_attempt": "Memory rows with no matching attempt",
    "audit_rows_without_an_attempt": "Audit rows with no matching attempt",
    "reviewed_issues_without_events": "Reviewed issues missing from the worker export",
    "unlabelled_findings": "Review findings with no failure label",
    "labels_without_a_match": "Labels that match no record",
    "failures_without_a_group": "Failures with no stage and capability label",
}


ROWS = 5  # failures, issues and row numbers listed at each place; the JSON output has them all


def cut(rows, what):
    """Return the first rows and a note on the rest."""
    more = len(rows) - ROWS
    return rows[:ROWS], [f"{more} more {what} in the JSON output.", ""] if more > 0 else []


def some(values):
    more = len(values) - ROWS
    return ", ".join(map(str, values[:ROWS])) + (f" and {more} more" if more > 0 else "")


def title(group):
    return f"{group['stage']} / {group['capability']}" if group["stage"] else "not labelled"


def show_known(row):
    if not row["recorded"]:
        return "missing"
    missing = f", {row['missing']} missing" if row["missing"] else ""
    return f"{row['total']} ({row['recorded']} recorded{missing})"


def reference(row):
    cause = row["cause"]
    if row["reason"]:
        cause += f" ({REASONS[row['reason']]})"
    elif row["basis"]:
        cause += f" ({', '.join(row['basis'])})"
    where = "; ".join(f"{s.replace('_', ' ')} {some(n)}" for s, n in row["rows"].items())
    return [row["issue"], row["outcome"], cause, where]


def failure_lines(row):
    counts, clients, work = row["issues"], row["clients"], row["rework"]
    affected, known = counts["affected"], counts["affected"] + counts["clear"]
    rate = f"{affected} of {known} known results" if counts["clear"] else "no clear issue to compare with"
    yield (f"**{row['failure']}** · {TITLES[row['evidence']]}. Issues affected: {affected} ({rate}). "
           f"Attempts identified: {row['attempts']}. Clients recorded: {clients['distinct']}, "
           f"with {clients['missing_attempts']} attempts missing one.")
    if row["during_outage"]:
        yield f"Issues where every attempt that met it also met a lookup outage: {row['during_outage']}."
    yield (f"Rework on these issues, whatever the reason: retries {show_known(work['retries'])}, "
           f"revisions requested in review {show_known(work['requested_revisions'])}, "
           f"failed checks {work['failed_checks']}, reviews {work['reviews']}, reopened {work['reopened']}.")
    if row["counterexamples"]:
        yield f"Counterexamples, clear of this failure: {some(row['counterexamples'])}."


def to_markdown(report, top=5):
    issues, closed, ranking = report["issues"], report["closed"], report["ranking"]
    lines = ["# Repeated friction to triage", "",
             "For a person to read. It opens no ticket and proposes no fix.", "",
             f"{closed['total']} closed issues: {issues['accepted']} accepted, {issues['abandoned']} abandoned. "
             f"Open issues left out of the ranking: {issues['open']}.", ""]
    if ranking:
        lines += table(
            ["Rank", "Stage / capability", "Evidence", "Affected", "Clear", "Incomplete", "Use unknown"],
            [[g["rank"], title(g), TITLES[g["evidence"]], *g["issues"].values()] for g in ranking[:top]])
        if len(ranking) > top:
            lines += [f"{len(ranking) - top} more groups are in the JSON output.", ""]
        lines += ["**Evidence** describes the strongest single failure in the group. The counts cover all of them, "
                  "so several issues can share a group in which nothing recurred.", "",
                  "Each row splits the same closed issues. **Clear** issues used the capability, have complete "
                  "records and did not meet the failure. The last two columns are missing data, not good news.", ""]
    else:
        lines += ["No named failure is recorded on a closed issue.", ""]
    for group in ranking[:top]:
        lines += [f"## {group['rank']}. {title(group)}", ""]
        failures, more_failures = cut(group["failures"], "failures")
        for row in failures:
            for line in failure_lines(row):
                lines += [line, ""]
            references, more = cut(row["references"], "affected issues")
            lines += table(["Issue", "Outcome", "Cause", "Local rows"], [reference(r) for r in references])
            lines += more
        lines += more_failures
        if group["open_issues"]:
            lines += [f"Open issues with a failure in this group: {group['open_issues']}.", ""]
    lines += ["## What is missing", "",
              f"- Closed issues with no named failure: {closed['recorded_without_failure']} with complete records, "
              f"{closed['incomplete_without_failure']} without. Only the first group is a negative result.",
              f"- Closed issues with a failed check or attempt, a review finding, a requested revision or a reopen that no record ties to a named failure: {closed['unnamed_failure']}."]
    if report["open_with_a_named_failure"]:
        lines.append(f"- Open issues with a named failure, not ranked yet: {report['open_with_a_named_failure']}.")
    lines += [f"- {text}: {report['gaps'][k]}." for k, text in GAPS.items() if report["gaps"][k]]
    if report["missing_sources"]:
        lines.append(f"- Sources with no rows: {', '.join(report['missing_sources'])}.")
    return "\n".join(lines) + "\n"
