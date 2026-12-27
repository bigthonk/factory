"""Compare saved GitHub browser failures with one later attempt, offline."""
import argparse
import json
import re
import sys

from integrations.github.failure_clusters import clusters
from integrations.github.failure_origin.origin import CONCLUSIONS, valid_sha


REQUIRED_ENV = {"runner", "toolchain", "browser", "selection"}
EXECUTED = ("failed", "passed")
RESULTS = EXECUTED + ("skipped", "ignored", "filtered", "absent", "cancelled")


def observed(value):
    return (isinstance(value, str) and bool(value.strip())
            and value.strip().lower() not in ("unknown", "unavailable", "n/a", "missing"))


def git_id(value):
    return valid_sha(value) and value != "0" * 40


def snapshot(export):
    """Index one attempt by logical browser job, never by the latest verdict."""
    if not isinstance(export, dict) or not isinstance(export.get("jobs"), list):
        raise ValueError
    repo = export.get("repository")
    if not isinstance(repo, str) or not re.fullmatch(
            r"[A-Za-z0-9-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repo):
        raise ValueError
    jobs = {}
    identity = None
    for job in clusters.unique_jobs(export["jobs"]):
        if not clusters.valid_metadata(job) or not git_id(job["revision"]):
            raise ValueError
        key = (job["run_id"], job["run_attempt"])
        if identity and key != identity:
            raise ValueError
        identity = key
        if job["kind"] == "browser":
            if job["name"] in jobs:
                raise ValueError
            jobs[job["name"]] = job
    return jobs, identity


def receipt(job):
    """An unbound or stale receipt cannot establish execution."""
    evidence = job.get("receipt")
    if not isinstance(evidence, dict):
        return {}
    job_id = evidence.get("job_id")
    if type(job_id) is not int or job_id != job["job_id"]:
        return {}
    return evidence


def result(evidence, field):
    value = evidence.get(field)
    return value if value in RESULTS else "unknown"


def describe(repo, job):
    ref = clusters.reference(job)
    link = f"https://github.com/{repo}/actions/runs/{ref['run_id']}/job/{ref['job_id']}"
    conclusion = job.get("conclusion")
    evidence = receipt(job)
    return dict(ref, link=link,
                conclusion=conclusion if conclusion in CONCLUSIONS else "unknown",
                case_result=result(evidence, "case_result"),
                assertion_result=result(evidence, "assertion_result"))


def compare_pair(repo, failed, later):
    initial = describe(repo, failed)
    retry = describe(repo, later) if later else None
    changes, gaps = set(), set()

    def compare(field, left, right, valid=observed):
        if not valid(left) or not valid(right):
            gaps.add(field)
        elif left != right:
            changes.add(field)

    if initial["conclusion"] not in ("success", "failure"):
        gaps.add("unfinished_or_unsupported_initial_job")
    if initial["case_result"] != "failed" or initial["assertion_result"] != "failed":
        gaps.add("unconfirmed_initial_failure")
    if not later:
        gaps.add("missing_rerun_job")
    else:
        for field in ("revision", "tested_revision", "tested_tree"):
            compare(field, failed.get(field), later.get(field), git_id)
        before, after = receipt(failed), receipt(later)
        if not after:
            gaps.add("missing_or_unbound_receipt")
        for field in ("suite", "case", "assertion"):
            compare(field, before.get(field), after.get(field))

        left, right = failed.get("environment"), later.get("environment")
        if not isinstance(left, dict) or not isinstance(right, dict):
            gaps.add("environment")
        else:
            for key in REQUIRED_ENV | left.keys() | right.keys():
                # Never expose arbitrary exporter keys or values.
                label = key if key in REQUIRED_ENV else "other"
                compare("environment." + label, left.get(key), right.get(key))

        if retry["conclusion"] not in ("success", "failure"):
            gaps.add("unfinished_or_unsupported_job")
        if retry["case_result"] not in EXECUTED:
            gaps.add("unconfirmed_case_execution")
        if retry["assertion_result"] not in EXECUTED:
            gaps.add("unconfirmed_assertion_execution")
        if retry["case_result"] == "passed" and retry["assertion_result"] == "failed":
            gaps.add("inconsistent_receipt")

    comparison = "incomplete" if gaps else "identical_observed_inputs"
    if changes:
        comparison = "known_changes"
    passed = None
    if comparison == "identical_observed_inputs":
        passed = retry["case_result"] == retry["assertion_result"] == "passed"
    return dict(initial=initial, rerun=retry, comparison=comparison,
                changes=sorted(changes), gaps=sorted(gaps), passed_on_same_inputs=passed)


def analyze(initial, rerun):
    first, earlier = snapshot(initial)
    second, later = snapshot(rerun)
    repo = initial["repository"]
    if repo != rerun["repository"]:
        raise ValueError
    if earlier and later and (earlier[0] != later[0] or earlier[1] >= later[1]):
        raise ValueError
    # Reject reuse of a physical job ID across attempts, including gates.
    if {job["job_id"] for job in initial["jobs"]} & {job["job_id"] for job in rerun["jobs"]}:
        raise ValueError

    gaps = []
    for label, export in (("initial", initial), ("rerun", rerun)):
        if export.get("complete") is not True:
            gaps.append(label + "_inventory_incomplete")
    pairs = []
    observed_failure = False
    for name, job in first.items():
        evidence = receipt(job)
        failed = (job.get("conclusion") == "failure" or evidence.get("case_result") == "failed"
                  or evidence.get("assertion_result") == "failed")
        observed_failure |= failed
        # A timeout can hide a recorded failure. Keep inconclusive jobs linked too.
        if failed or job.get("conclusion") != "success":
            pairs.append(compare_pair(repo, job, second.get(name)))
    if not observed_failure:
        gaps.append("no_initial_failure_observed")
    return dict(comparisons=pairs, gaps=gaps,
                coverage="partial" if gaps or any(p["gaps"] for p in pairs) else "complete",
                cause="unknown", flakiness="unknown", required_checks_waived=False)


def read(path):
    with open(path, encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=clusters.unique_fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("initial", help="saved initial job export")
    parser.add_argument("rerun", help="later attempt export for the same run")
    args = parser.parse_args()
    try:
        report = analyze(read(args.initial), read(args.rerun))
    except (OSError, ValueError, RecursionError):
        print("Cannot read or validate the paired exports.", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
