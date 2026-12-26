"""Offline synthetic verification replay comparing scanner output against hand labels."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .scanner import format_text_report, load_json_file, scan_export

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
QUEUE_FIXTURE = FIXTURES_DIR / "queue_replay.json"
LABELS_FIXTURE = FIXTURES_DIR / "hand_labels.json"


def _index_prs(report: Dict[str, Any]) -> Dict[int, Dict[str, Any]]:
    indexed: Dict[int, Dict[str, Any]] = {}
    for bucket in ("current_holds", "outdated_holds", "incomplete", "no_explicit_hold"):
        for pr in report[bucket]:
            indexed[pr["number"]] = pr
    return indexed


def run_replay(
    queue_path: Path = QUEUE_FIXTURE,
    labels_path: Path = LABELS_FIXTURE,
) -> Tuple[bool, Dict[str, Any]]:
    """Replay synthetic public structures and compare every PR against hand labels."""
    payload = load_json_file(queue_path)
    labels = load_json_file(labels_path)

    report = scan_export(payload, expected_boundary="public-synthetic")
    serialized = json.dumps(report)

    mismatches: List[str] = []

    # Verify default redaction: forbidden prose strings from fixtures must not appear in output.
    for forbidden in (
        "SECRET_UNAUTHORIZED_TOKEN_LEAK",
        "Final write skips journal row count check",
        "Restricted label leaked before mismatch error",
        "fifth review attempt ended before returning a verdict",
        "older commit skipped boundary validation",
    ):
        if forbidden in serialized:
            mismatches.append("redaction failure: found quoted prose %r in default output" % forbidden)

    if not report["quoted_material_redacted"]:
        mismatches.append("expected quoted_material_redacted=true by default")

    for key, expected_val in labels["expected_summary"].items():
        actual_val = report["summary"].get(key)
        if actual_val != expected_val:
            mismatches.append(
                "summary.%s: expected %r, got %r" % (key, expected_val, actual_val)
            )

    indexed = _index_prs(report)
    comparisons: List[Dict[str, Any]] = []

    for pr_key, expected in sorted(labels["prs"].items(), key=lambda kv: int(kv[0])):
        num = int(pr_key)
        actual = indexed.get(num)
        pr_errors: List[str] = []
        if actual is None:
            pr_errors.append("PR #%d missing from report" % num)
        else:
            for field in (
                "queue_bucket",
                "has_explicit_hold",
                "cited_head",
                "head_match",
                "unresolved_counts",
                "missing_verdict",
                "open_finding_ids",
                "data_completeness",
                "clearance",
                "closes_issues",
            ):
                if actual.get(field) != expected.get(field):
                    pr_errors.append(
                        "%s: expected %r, got %r" % (field, expected.get(field), actual.get(field))
                    )
            for required_kind in expected.get("required_hold_kinds", []):
                if required_kind not in actual["hold_kinds"]:
                    pr_errors.append("missing hold kind %r (got %r)" % (required_kind, actual["hold_kinds"]))
            if not expected.get("required_hold_kinds") and actual["hold_kinds"]:
                pr_errors.append("expected no hold kinds, got %r" % actual["hold_kinds"])
            if "historical_fixed_rounds_observed" in expected:
                if actual["historical_fixed_rounds_observed"] != expected["historical_fixed_rounds_observed"]:
                    pr_errors.append(
                        "historical_fixed_rounds_observed: expected %r, got %r"
                        % (expected["historical_fixed_rounds_observed"], actual["historical_fixed_rounds_observed"])
                    )
            if "outdated_hold_count" in expected:
                if len(actual["outdated_holds"]) != expected["outdated_hold_count"]:
                    pr_errors.append(
                        "outdated_holds count: expected %r, got %r"
                        % (expected["outdated_hold_count"], len(actual["outdated_holds"]))
                    )
            if "missing_sources" in expected:
                if actual["missing_sources"] != expected["missing_sources"]:
                    pr_errors.append(
                        "missing_sources: expected %r, got %r"
                        % (expected["missing_sources"], actual["missing_sources"])
                    )
            if "unauthorized_sources_excluded" in expected:
                if actual["unauthorized_sources_excluded"] != expected["unauthorized_sources_excluded"]:
                    pr_errors.append(
                        "unauthorized_sources_excluded: expected %r, got %r"
                        % (expected["unauthorized_sources_excluded"], actual["unauthorized_sources_excluded"])
                    )
            if actual["has_explicit_hold"] is True and not actual["evidence_links"]:
                pr_errors.append("explicit hold reported without evidence_links")
            for link in actual["evidence_links"]:
                if link["redacted"] is not True or link["quoted_excerpt"] is not None:
                    pr_errors.append("evidence link was not redacted by default")

        if pr_errors:
            mismatches.extend("PR #%d: %s" % (num, err) for err in pr_errors)
        comparisons.append(
            {
                "pr": num,
                "label": expected["label"],
                "matched": not pr_errors,
                "errors": pr_errors,
            }
        )

    ok = not mismatches
    status_line = (
        "REPLAY PASSED: %d/%d synthetic PR scenarios matched hand labels."
        % (sum(1 for c in comparisons if c["matched"]), len(comparisons))
        if ok
        else "REPLAY FAILED: %d mismatch(es) across %d scenarios." % (len(mismatches), len(comparisons))
    )
    summary_lines = [status_line, "", format_text_report(report)]
    if mismatches:
        summary_lines.append("")
        summary_lines.append("Mismatches:")
        summary_lines.extend("  - %s" % m for m in mismatches)

    return ok, {
        "ok": ok,
        "comparisons": comparisons,
        "mismatches": mismatches,
        "report": report,
        "summary_text": "\n".join(summary_lines),
    }


if __name__ == "__main__":
    import sys

    passed, output = run_replay()
    sys.stdout.write(output["summary_text"] + "\n")
    sys.exit(0 if passed else 1)
