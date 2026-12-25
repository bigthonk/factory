"""Descriptive model comparisons from a local snapshot of issue outcomes."""

import argparse
from collections import defaultdict
from decimal import Decimal
import json
from math import sqrt
from pathlib import Path
import re


FIXTURE = Path(__file__).with_name("outcomes.jsonl")
COHORT = ("task_type", "language", "size", "risk")
PARTICIPANT = ("role", "provider", "model_version")
MEASURES = ("rework_tokens", "human_minutes", "billed_cents")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+#_-]*")


def unique_fields(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError("duplicate field")
    return row


def check_fields(row, labels, measures):
    if not isinstance(row, dict) or row.keys() != set(labels + measures):
        raise ValueError(f"expected fields {', '.join(labels + measures)}")
    for key in labels:
        if not isinstance(row[key], str) or not LABEL.fullmatch(row[key]):
            raise ValueError(f"invalid {key}")


def validate_issue(row, attempts):
    check_fields(row, ("issue",) + COHORT, ("verified", "first_check_passed", "attempts"))
    for key in ("verified", "first_check_passed"):
        if row[key] is not None and type(row[key]) is not bool:
            raise ValueError(f"invalid {key}")
    if not isinstance(row["attempts"], list) or not row["attempts"]:
        raise ValueError("expected at least one attempt")
    for attempt in row["attempts"]:
        check_fields(attempt, ("attempt",) + PARTICIPANT, MEASURES)
        if attempt["attempt"] in attempts:
            raise ValueError("duplicate attempt")
        attempts.add(attempt["attempt"])
        if attempt["role"] not in ("generation", "review", "rescue"):
            raise ValueError("invalid role")
        for key in MEASURES:
            value = attempt[key]
            if value is not None and not (type(value) is int and 0 <= value < 2**53):
                raise ValueError(f"invalid {key}")


def read_issues(path):
    issues = {}
    attempts = set()
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            try:
                row = json.loads(line, object_pairs_hook=unique_fields)
                validate_issue(row, attempts)
                if row["issue"] in issues:
                    raise ValueError("duplicate issue")
                issues[row["issue"]] = row
            except (ValueError, RecursionError) as error:
                raise ValueError(f"line {number}: {error}") from error
    if not issues:
        raise ValueError("empty snapshot")
    return issues


def rate(observations):
    """Successes over known outcomes, with a Wilson 95% score interval."""
    known = [value for value in observations if value is not None]
    n = len(known)
    missing = len(observations) - n
    if not n:
        return f"0/0 n/a ({missing} missing)"
    successes = sum(known)
    p = successes / n
    z = 1.96
    center = (successes + z**2 / 2) / (n + z**2)
    margin = z * sqrt(n * p * (1 - p) + z**2 / 4) / (n + z**2)
    low, high = max(0, center - margin), min(1, center + margin)
    return f"{successes}/{n} {p:.1%} [{low:.1%}, {high:.1%}] ({missing} missing)"


def summarize(issues, attempts):
    # Retries add work and spend, never extra observations of an outcome.
    accepted = [issue for issue in issues if issue["verified"]]
    verified = [issue["verified"] for issue in issues]
    first_pass = [issue["first_check_passed"] for issue in accepted]
    cells = [len(issues), len(attempts), rate(verified), rate(first_pass)]
    for key in MEASURES:
        known = [a[key] for a in attempts if a[key] is not None]
        total = sum(known) if known else "n/a"
        cells.append(f"{total} ({len(attempts) - len(known)} missing)")
    per_result = "n/a"
    if accepted and None not in verified and all(a["billed_cents"] is not None for a in attempts):
        cents = sum(a["billed_cents"] for a in attempts)
        per_result = f"{Decimal(cents) / len(accepted):.2f}"
    return cells + [per_result]


def group_attempts(issues):
    groups = defaultdict(lambda: defaultdict(list))
    for issue_id, issue in issues.items():
        cohort = tuple(issue[key] for key in COHORT)
        for attempt in issue["attempts"]:
            participant = tuple(attempt[key] for key in PARTICIPANT)
            for group in (cohort, ()):
                groups[group][participant].append((issue_id, attempt))
    return groups


def report(issues):
    groups = group_attempts(issues)
    lines = [
        "# Model comparison",
        "",
        "Descriptive only. Assignment mix can reverse pooled rates. No ranking or routing.",
        "Rates show 95% Wilson intervals. First pass covers verified issues only.",
        "Outcomes cover the whole issue, including later rescue. Costs cover only the row's attempts.",
        "Work and billed cents are observed attempt totals. Missing counts are in parentheses.",
        "An issue can appear under multiple participants. Do not add rows.",
        "Cohorts use task type / language / size / risk.",
    ]
    for cohort in sorted(groups.keys() - {()}) + [()]:
        title = " / ".join(cohort) if cohort else "Pooled across task classes and difficulty"
        lines.extend([
            "",
            f"## {title}",
            "",
            "| Role | Provider | Model version | Issues | Attempts | Verified | First pass "
            "| Rework tokens | Human minutes | Billed cents | Cents / verified |",
            "| --- " * 11 + "|",
        ])
        for participant, entries in sorted(groups[cohort].items()):
            distinct = {issue_id for issue_id, _ in entries}
            cells = summarize([issues[key] for key in distinct], [a for _, a in entries])
            lines.append("| " + " | ".join(map(str, [*participant, *cells])) + " |")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", nargs="?", type=Path, default=FIXTURE)
    args = parser.parse_args()
    try:
        issues = read_issues(args.snapshot)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(report(issues))


if __name__ == "__main__":
    main()
