"""Check proposed acceptances against the landed commit and required push jobs."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
import sys

from integrations.github import outcomes, reader
from integrations.github.failure_origin.origin import valid_sha
from integrations.github.failure_ownership import ownership
from metrics.verified import report, revalidate


STATES = ("unknown", "landed", "awaiting_verification", "failed", "verified")


def validation_index(events):
    """Index proposed report records by the revision actually validated."""
    if not isinstance(events, list):
        raise ValueError
    seen = {}
    index = defaultdict(list)
    for event in events:
        record = event.copy()
        revision = record.pop("revision", None)
        report.validate(record)
        if record["kind"] != "accepted" or seen.setdefault(record["id"], event) != event:
            raise ValueError
        if valid_sha(revision) and "evidence" in record and len(record["pulls"]) == 1:
            key = record["repository"], record["issue"], record["pulls"][0], revision
            index[key].append(record)
    return index


def observation(job, check, branch, revision, landed):
    row = dict(run_attempt=job["run_attempt"], job_id=job["job_id"], outcome="unknown")
    if job.get("branch") != branch or job.get("event") != "push":
        return dict(row, reason="not_default_push")
    if job["revision"] != revision or job["kind"] != check["kind"]:
        return dict(row, reason="different_revision_or_kind")
    tested = job.get("tested_revision")
    if (job["kind"] == "browser" or tested is not None) and tested != revision:
        return dict(row, reason="different_or_unknown_checkout")
    result = revalidate.outcome(job)
    end = job.get("completed_at")
    if result == "pending" and end is None:
        return dict(row, outcome=result)
    if result not in ("success", "failure"):
        return dict(row, reason="unsupported_outcome")
    if not report.is_time(end) or end < landed:
        return dict(row, reason="missing_or_stale_completion")
    return dict(row, outcome=result, completed_at=end)


def check_result(check, workflows, repo, branch, revision, landed):
    workflow, run, name = check["workflow_id"], check["run_id"], check["name"]
    if (set(check) != {"workflow_id", "run_id", "name", "kind"}
            or not report.is_number(workflow) or not report.is_number(run)
            or not isinstance(name, str) or not name.strip()
            or check["kind"] not in ("browser", "aggregate")):
        raise ValueError
    runs, complete = workflows.get((repo, workflow), ({}, False))
    by_attempt = runs.get(run, {})
    history = [observation(jobs[name], check, branch, revision, landed)
               for _, jobs in sorted(by_attempt.items()) if name in jobs]
    gaps = []
    if not complete:
        gaps.append("incomplete_or_missing_inventory")
    if not by_attempt or name not in by_attempt[max(by_attempt)]:
        gaps.append("missing_current_job")
    if by_attempt and len(by_attempt) != max(by_attempt):
        gaps.append("missing_attempt")

    # A pending or unusable retry cannot clear an observed failure.
    failed = False
    green_since = last_end = None
    for item in history:
        end = item.get("completed_at")
        if end:
            if last_end and end < last_end and "inconsistent_completion_order" not in gaps:
                gaps.append("inconsistent_completion_order")
            last_end = end
        if item["outcome"] == "failure":
            failed = True
        if item["outcome"] == "success":
            failed = False
            green_since = green_since or end
        else:
            green_since = None
    state = "unknown"
    if not gaps and green_since:
        state = "success"
    elif failed:
        state = "failure"
    elif not gaps and history[-1]["outcome"] == "pending":
        state = "pending"
    return dict(workflow_id=workflow, run_id=run, kind=check["kind"],
                name_digest=revalidate.name_digest(name),
                state=state, passed_at=green_since if state == "success" else None,
                attempts=history, gaps=gaps)


def assess(claim, snapshot, github, repo, workflows, validations):
    issue, pull = claim["issue"], claim["pull"]
    if not report.is_number(issue) or not report.is_number(pull):
        raise ValueError
    row = dict(issue=issue, pull=pull, state="unknown", landed_at=None, revision=None,
               checks=[], validation_recorded_at=None, verified_at=None, confirmation_seconds=None)
    linked = github["issues"].get(issue, {})
    if linked.get("status") != "landed" or not any(
            tie["pull"] == pull and tie["strength"] in ("confirmed", "stated")
            for tie in linked["associations"]):
        return dict(row, reason="unconfirmed_issue_landing")
    landing = github["pulls"][pull]["landing"]
    if landing["state"] != "landed":
        return dict(row, reason="unconfirmed_pull_landing")

    # For a stack it is the carrier's merge, not the selected pull's head or merge.
    landed = landing["at"]
    row.update(state="landed", landed_at=landed, via=landing["via"])
    if not report.is_time(landed) or not report.is_number(landing["via"]):
        return dict(row, reason="undated_landing")
    if any(event["issue"] == issue and event["event"] == "reopened" and event["at"] >= landed
           for event in snapshot["issues/events"]["items"].values()):
        return dict(row, state="unknown", reason="reopened_since_landing")
    carrier = snapshot["pulls"]["items"][str(landing["via"])]
    if carrier["number"] != landing["via"] or carrier["base"] != github["default_branch"]:
        raise ValueError
    revision = carrier["merge_commit"]
    if not valid_sha(revision):
        return dict(row, reason="unknown_landing_commit")
    row["revision"] = revision
    required = claim.get("required", [])
    if not isinstance(required, list):
        raise ValueError
    if not required or claim.get("complete") is not True:
        return dict(row, reason="missing_or_incomplete_requirements")

    seen = set()
    for check in required:
        result = check_result(check, workflows, repo, github["default_branch"], revision, landed)
        identity = check["workflow_id"], check["run_id"], check["name"]
        if identity in seen:
            raise ValueError
        seen.add(identity)
        row["checks"].append(result)

    records = validations.get((repo, issue, pull, revision), ())
    validated = min((v["recorded_at"] for v in records if v["at"] > landed), default=None)
    row["validation_recorded_at"] = validated
    states = {check["state"] for check in row["checks"]}
    if "failure" in states:
        return dict(row, state="failed", reason="required_failure")
    if states != {"success"} or not validated:
        return dict(row, state="awaiting_verification",
                    reason="checks_outstanding" if states != {"success"} else "missing_validation")
    verified = max(validated, *(check["passed_at"] for check in row["checks"]))
    duration = datetime.strptime(verified, report.STAMP) - datetime.strptime(landed, report.STAMP)
    return dict(row, state="verified", verified_at=verified, confirmation_seconds=int(duration.total_seconds()))


def build(checkpoint, selection, exports):
    repo = checkpoint["repository"]
    snapshot = checkpoint["snapshot"]
    if (checkpoint["version"] != reader.VERSION or checkpoint["reading"] != {}
            or not report.is_plain(repo)
            or selection["repository"] != repo or not isinstance(selection["claims"], list)
            or not all(snapshot[key]["complete"] is True for key in reader.REQUIRED)):
        raise ValueError
    github = outcomes.reconstruct(snapshot)
    if not isinstance(github["default_branch"], str) or not github["default_branch"].strip():
        raise ValueError
    workflows = revalidate.workflow_index(exports)
    validations = validation_index(selection.get("validations", []))
    rows = [assess(claim, snapshot, github, repo, workflows, validations)
            for claim in selection["claims"]]
    if len({row["issue"] for row in rows}) != len(rows):
        raise ValueError
    counts = Counter(row["state"] for row in rows)
    return dict(repository=repo, counts={state: counts[state] for state in STATES}, issues=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", help="completed GitHub reader checkpoint")
    parser.add_argument("selection", help="required checks and proposed validations")
    parser.add_argument("workflows", nargs="*", help="workflow inventories with push metadata")
    args = parser.parse_args()
    try:
        result = build(ownership.read(args.checkpoint), ownership.read(args.selection),
                       [ownership.read(path) for path in args.workflows])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print("Cannot read or validate post-merge inputs.", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
