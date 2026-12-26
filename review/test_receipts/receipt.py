"""Compare local suite reports to the required cases for one test run."""

import argparse
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path


RUN = {"run_id", "revision", "platform"}
REPORT = RUN | {"suite", "selection", "started_at", "ended_at", "state", "results"}
OUTCOMES = ("passed", "failed", "skipped", "ignored", "cancelled")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def unique_object(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON key")
    return obj


def read_object(path):
    try:
        with path.open(encoding="utf-8") as stream:
            obj = json.load(stream, object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError):
        # Never echo paths, parser exceptions or input fragments.
        raise ValueError("unreadable or ambiguous JSON") from None
    require(isinstance(obj, dict), "expected an object")
    return obj


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:-]+", value),
            "invalid identifier")


def case_ids(values):
    require(isinstance(values, list), "expected a case list")
    for value in values:
        identifier(value)
    require(len(values) == len(set(values)), "duplicate case")
    return set(values)


def timestamp(value):
    require(isinstance(value, str) and
            re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value),
            "expected UTC timestamp")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise ValueError("invalid UTC timestamp") from None


def compare_suite(report, required):
    state = report["state"]
    require(state in ("finished", "cancelled", "failed"), "invalid suite state")
    start = timestamp(report["started_at"])
    end = report["ended_at"]
    if end is not None or state != "cancelled":
        require(timestamp(end) >= start, "suite ended before start")

    selection = report["selection"]
    selected = required if selection == "all" else case_ids(selection)
    require(selected <= required, "unknown selection")
    results = report["results"]
    require(isinstance(results, dict) and results.keys() <= selected,
            "result outside selection")
    require(all(status in OUTCOMES for status in results.values()), "unknown outcome")

    checks = {}
    for case in sorted(required):
        if case not in selected:
            checks[case] = "filtered"
        else:
            checks[case] = results.get(case, "absent")

    return {
        "state": state,
        "started_at": report["started_at"],
        "ended_at": end,
        "selection": selection,
        "checks": checks,
    }


def receipt(inventory_path, report_paths):
    inventory = read_object(inventory_path)
    require(inventory.keys() == RUN | {"suites"}, "invalid inventory fields")
    run = {key: inventory[key] for key in RUN}
    for value in run.values():
        identifier(value)
    suites = inventory["suites"]
    require(isinstance(suites, dict) and suites, "empty or invalid inventory")
    required = {}
    for suite, cases in suites.items():
        identifier(suite)
        required[suite] = case_ids(cases)
        require(required[suite], "empty suite inventory")

    evidence = {}
    for index, path in enumerate(report_paths, start=1):
        try:
            report = read_object(path)
            require(report.keys() - {"stdout", "stderr", "logs"} == REPORT,
                    "invalid report fields")
            require(all(report[key] == value for key, value in run.items()),
                    "run, revision or platform mismatch")
            suite = report["suite"]
            identifier(suite)
            require(suite in required and suite not in evidence,
                    "unknown or duplicate suite")
            evidence[suite] = compare_suite(report, required[suite])
        except ValueError as error:
            raise ValueError(f"report {index}: {error}") from None

    for suite in required.keys() - evidence.keys():
        evidence[suite] = {
            "state": "absent",
            "selection": None,
            "started_at": None,
            "ended_at": None,
            "checks": dict.fromkeys(required[suite], "absent"),
        }

    counts = Counter(status for row in evidence.values() for status in row["checks"].values())
    states = {row["state"] for row in evidence.values()}
    if counts["failed"] or "failed" in states:
        verdict = "failed"
    elif states == {"finished"} and set(counts) == {"passed"}:
        verdict = "passed"
    else:
        verdict = "incomplete"

    return {
        **run,
        "suites": evidence,
        "totals": {
            "passed": counts["passed"],
            "failed": counts["failed"],
            "skipped": counts["skipped"] + counts["ignored"],
            "filtered": counts["filtered"],
            "absent": counts["absent"],
            "cancelled": counts["cancelled"],
        },
        "verdict": verdict,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("reports", nargs="*", type=Path)
    args = parser.parse_args()
    try:
        result = receipt(args.inventory, args.reports)
    except ValueError as error:
        print(f"Invalid evidence: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["verdict"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
