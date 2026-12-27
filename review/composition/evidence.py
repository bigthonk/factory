"""Compare the final review's case citations with one pinned run."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sys

from metrics.review_yield.report import unique_events
from review.disposition_state import state
from review.test_receipts import receipt


OUTCOMES = receipt.OUTCOMES + ("filtered", "absent")


def run_key(record):
    key = tuple(record[field] for field in ("revision", "run_id", "platform"))
    for value in key:
        receipt.identifier(value)
    return key


def required_cases(inventory):
    suites = inventory["suites"]
    receipt.require(isinstance(suites, dict) and suites, "expected suites")
    required = set()
    for suite, cases in suites.items():
        receipt.identifier(suite)
        ids = receipt.case_ids(cases)
        receipt.require(ids, "empty suite")
        required.update((suite, case) for case in ids)
    return required


def citations(events, issue, head, pin, required, problems):
    assessment = state.assess(events, issue=issue, head=head)
    # Never fall back to an earlier independent review after an incomplete one.
    final = next((e for e in reversed(events)
                  if e["issue"] == issue and e["kind"] == "review"), None)
    claims = defaultdict(set)
    if final is None or "verdict" not in final:
        problems.append("missing_verdict")
    elif final["revision"] != head:
        problems.append("stale_verdict")
    elif final["id"] not in assessment["current_reviews"]:
        problems.append("ineligible_or_incomplete_verdict")
    elif final.get("test_refs") is None:
        problems.append("missing_references")
    else:
        refs = final["test_refs"]
        receipt.require(isinstance(refs, list), "expected list")
        for index, ref in enumerate(refs, 1):
            receipt.identifier(ref["case"])
            if "suite" not in ref:
                problems.append(f"reference {index}: unqualified_case")
                continue
            receipt.identifier(ref["suite"])
            key = (ref["suite"], ref["case"])
            receipt.require(ref["outcome"] in OUTCOMES, "unknown claim")
            if pin[0] != head or run_key({"revision": head, **ref}) != pin:
                problems.append(f"reference {index}: stale_reference")
            elif key not in required:
                problems.append(f"reference {index}: unknown_case")
            else:
                claims[key].add(ref["outcome"])
    return final["id"] if final else None, claims


def inspect_receipt(record, index, required, observed, problems):
    """Check selection and summary against the supplied per-case observations."""
    suites = record["suites"]
    receipt.require(isinstance(suites, dict), "expected suites")
    counts = Counter()
    states = set()
    seen = set()
    for suite, row in suites.items():
        receipt.identifier(suite)
        checks = row["checks"]
        receipt.require(isinstance(checks, dict) and checks, "expected checks")
        for case, result in checks.items():
            receipt.identifier(case)
            receipt.require(result in OUTCOMES, "unknown outcome")
            seen.add((suite, case))
            counts[result] += 1
            observed[suite, case].add(result)

        status = row["state"]
        receipt.require(status in ("finished", "failed", "cancelled", "absent"),
                        "invalid suite state")
        states.add(status)
        if status != "finished":
            problems.append(f"receipt {index}: {suite} {status}")
        if status == "absent":
            consistent = (row["selection"] is None and set(checks.values()) == {"absent"}
                          and row["started_at"] is None and row["ended_at"] is None)
        else:
            selection = checks if row["selection"] == "all" else set(row["selection"])
            results = {k: v for k, v in checks.items() if v in receipt.OUTCOMES and k in selection}
            expected = receipt.compare_suite(dict(row, results=results), set(checks))
            consistent = expected["checks"] == checks
        if not consistent:
            problems.append(f"receipt {index}: {suite} selection_conflict")

    if seen != required:
        problems.append(f"receipt {index}: inventory_mismatch")
    counts["skipped"] += counts.pop("ignored", 0)
    totals = {name: counts[name] for name in OUTCOMES if name != "ignored"}
    if counts["failed"] or "failed" in states:
        verdict = "failed"
    elif states == {"finished"} and counts["passed"] == len(seen):
        verdict = "passed"
    else:
        verdict = "incomplete"
    if (record["verdict"] != verdict or record["totals"] != totals
            or any(type(v) is not int for v in record["totals"].values())):
        problems.append(f"receipt {index}: summary_conflict")


def compare(events, inventory, receipts, *, issue, head):
    events, receipts = list(events), list(receipts)
    for data in (events, inventory, receipts):
        state.check_access(data)
    events = list(unique_events(events))
    problems = []
    required = required_cases(inventory)
    pin = run_key(inventory)
    if pin[0] != head:
        problems.append("stale_inventory")
    review, claims = citations(events, issue, head, pin, required, problems)

    observed = defaultdict(set)
    current = None
    for index, record in enumerate(receipts, 1):
        if run_key(record) != pin or pin[0] != head:
            problems.append(f"receipt {index}: stale_receipt")
            continue
        if current is not None and record != current:
            problems.append(f"receipt {index}: conflicting_receipts")
        current = record
        inspect_receipt(record, index, required, observed, problems)
    if current is None:
        problems.append("missing_current_receipt")

    cases = []
    for key in sorted(required):
        cited, actual = claims[key], observed[key]
        gaps = []
        if not cited:
            gaps.append("uncited")
        if not actual:
            gaps.append("missing_case")
        if len(actual | cited) > 1:
            gaps.append("conflicting_outcomes")
        gaps.extend(sorted(actual - {"passed"}))
        cases.append(dict(suite=key[0], case=key[1], cited=sorted(cited),
                          observed=sorted(actual), problems=gaps))

    matched = not problems and not any(row["problems"] for row in cases)
    return dict(issue=issue, head=head, review=review, run_id=pin[1], platform=pin[2],
                status="matched" if matched else "attention", problems=problems, cases=cases)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", type=Path)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("receipts", type=Path, nargs="*")
    parser.add_argument("--issue", required=True)
    parser.add_argument("--head", required=True)
    args = parser.parse_args()
    try:
        with args.history.open(encoding="utf-8") as stream:
            events = [json.loads(line, object_pairs_hook=receipt.unique_object)
                      for line in stream if line.strip()]
        result = compare(events, receipt.read_object(args.inventory),
                         [receipt.read_object(path) for path in args.receipts],
                         issue=args.issue, head=args.head)
    except state.AccessDenied:
        print("Access unavailable", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        print("Invalid or unreadable review evidence", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "matched" else 1


if __name__ == "__main__":
    sys.exit(main())
