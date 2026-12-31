"""Recheck accepted issues against local workflow inventories. Print JSON only."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import sys

from integrations.github.failure_clusters import clusters
from integrations.github.failure_origin.origin import valid_sha
from integrations.github.failure_ownership import attempts, ownership
from metrics.verified import report


STATES = ("reopened", "insufficient_coverage", "pending", "still_verified")
ACTIVE = ("queued", "in_progress", "pending", "waiting", "requested")


def claim_key(row):
    if not (report.is_plain(row["repository"]) and report.is_number(row["issue"])
            and report.is_time(row["accepted_at"]) and report.is_plain(row["evidence"])):
        raise ValueError
    return row["repository"], row["issue"], row["accepted_at"], row["evidence"]


def proof_index(proofs):
    """Keep the required set independent of the jobs that happen to appear."""
    if not isinstance(proofs, list):
        raise ValueError
    index = {}
    for proof in proofs:
        key = claim_key(proof)
        if key in index or not isinstance(proof["required"], list):
            raise ValueError
        seen = set()
        for check in proof["required"]:
            if (not clusters.valid_metadata(check) or outcome(check) != "success"
                    or not report.is_number(check["job_id"])
                    or not report.is_number(check["workflow_id"])
                    or (check["kind"] == "browser" and not valid_sha(check.get("tested_revision")))
                    or "repository" in check):
                raise ValueError
            job = check["workflow_id"], check["run_id"], check["name"]
            if job in seen:
                raise ValueError
            seen.add(job)
        index[key] = proof
    return index


def workflow_index(exports):
    """Use the attempts importer's identity and duplicate checks, without reading logs."""
    index = {}
    for export in exports:
        scope = ownership.scope(export)
        if not scope or scope in index or not isinstance(export["jobs"], list):
            raise ValueError
        gaps = []
        runs = defaultdict(lambda: defaultdict(dict))
        for job in attempts.inventory(export, gaps):
            runs[job["run_id"]][job["run_attempt"]][job["name"]] = job
        # Rejected metadata may lack a trustworthy run or job identity.
        index[scope] = runs, export.get("complete") is True and not gaps
    return index


def inventories(exports):
    return {scope: runs if complete else None
            for scope, (runs, complete) in workflow_index(exports).items()}


def name_digest(name):
    return hashlib.sha256(json.dumps(name).encode()).hexdigest()[:24]


def outcome(job):
    status, conclusion = job.get("status"), job.get("conclusion")
    if status in ACTIVE and conclusion is None:
        return "pending"
    if job.get("status", "completed") == "completed" and conclusion in ("success", "failure"):
        return conclusion
    return "unknown"


def check_result(repository, check, workflows):
    ref = dict(workflow_id=check["workflow_id"], run_id=check["run_id"],
               revision=check["revision"], kind=check["kind"],
               name_digest=name_digest(check["name"]),
               original=dict(job_id=check["job_id"], run_attempt=check["run_attempt"],
                             outcome="success"), current=None)
    if check["kind"] == "browser":
        ref["tested_revision"] = check["tested_revision"]

    def gap(reason):
        return dict(ref, state="insufficient_coverage", reason=reason)

    scope = repository, check["workflow_id"]
    if scope not in workflows:
        return gap("missing_workflow")
    runs = workflows[scope]
    if runs is None:
        return gap("incomplete_or_ambiguous_inventory")
    run = runs.get(check["run_id"])
    if not run or len(run) != max(run):
        return gap("missing_run_attempt")

    name = check["name"]
    original = run.get(check["run_attempt"], {}).get(name)
    if not original or original["job_id"] != check["job_id"] or outcome(original) != "success":
        return gap("unconfirmed_original")
    current = run[max(run)].get(name)
    if not current:
        return gap("missing_current_job")

    for job in (original, current):
        reason = None
        if job["revision"] != check["revision"] or job["kind"] != check["kind"]:
            reason = "different_head_or_kind"
        elif check["kind"] == "browser" and job.get("tested_revision") != check["tested_revision"]:
            reason = "different_or_unknown_checkout"
        if reason:
            return dict(gap(reason), unmatched_job=dict(job_id=job["job_id"],
                                                        run_attempt=job["run_attempt"]))

    result = outcome(current)
    ref["current"] = dict(job_id=current["job_id"], run_attempt=current["run_attempt"],
                          outcome=result)
    if result == "unknown":
        return gap("unknown_outcome")
    states = {"success": "still_verified", "failure": "reopened", "pending": "pending"}
    return dict(ref, state=states[result])


def build(history, proofs, exports):
    """Partition the historical accepted cohort once, preserving the archived report."""
    bindings = proof_index(proofs)
    workflows = inventories(exports)
    rows = []
    seen = set()
    for entry in history["issues"]:
        if entry["state"] != "accepted":
            continue
        key = claim_key(entry)
        repo, number, accepted_at, evidence = key
        if (repo, number) in seen:
            raise ValueError
        seen.add((repo, number))
        row = dict(repository=repo, issue=number, accepted_at=accepted_at, evidence=evidence,
                   checks=[], state="insufficient_coverage")
        proof = bindings.get(key)
        if not proof or proof.get("complete") is not True or not proof["required"]:
            row["reason"] = "missing_or_incomplete_proof"
        else:
            row["checks"] = [check_result(repo, job, workflows) for job in proof["required"]]
            states = {check["state"] for check in row["checks"]}
            row["state"] = next(state for state in STATES if state in states)
        rows.append(row)

    total = history["summary"]["accepted_issues"]
    if type(total) is not int or total != len(rows) or not report.is_time(history["as_of"]):
        raise ValueError
    counts = Counter(row["state"] for row in rows)
    return dict(historical=dict(as_of=history["as_of"], accepted_issues=total),
                current={state: counts[state] for state in STATES}, issues=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", help="saved JSON from metrics.verified.report")
    parser.add_argument("proofs", help="original required jobs by acceptance")
    parser.add_argument("workflows", nargs="*", help="one current inventory per repository/workflow")
    args = parser.parse_args()
    try:
        result = build(ownership.read(args.history), ownership.read(args.proofs),
                       [ownership.read(path) for path in args.workflows])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print("Cannot read or validate revalidation inputs.", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
