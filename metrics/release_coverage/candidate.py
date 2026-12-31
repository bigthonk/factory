"""Reconcile a retained candidate with required landing jobs and pinned probes."""
from hashlib import sha256
import json
import re

from examples import verified_binary
from metrics.check_pressure import cancelled
from metrics.handoff_audit.inputs import fields, require
from metrics.verified.report import is_number, is_plain
from review.test_receipts.receipt import identifier
from workers.build_isolation import Artifact

from . import _artifact, _hex, _label, _tag, _validate_releases


def run_id(spec, claim, workflow, run, attempt, job):
    """Test owner's binding for one probe in one physical job, before observation."""
    key = [spec["project"], spec["repository"], spec["tag"], spec["revision"],
           claim["issue"], claim["pull"], claim["capability"], claim["platform"],
           workflow, run, attempt, job]
    return sha256(json.dumps(key).encode("ascii")).hexdigest()


def _manifest(spec, releases):
    fields(spec, ("project", "repository", "tag", "revision", "claims"))
    _label(spec["project"])
    require(is_plain(spec["repository"]))
    _tag(spec["tag"])
    _hex(spec["revision"], 40)
    require(int(spec["revision"], 16) != 0)
    require(isinstance(spec["claims"], list) and 1 <= len(spec["claims"]) <= 32)
    seen = set()
    for claim in spec["claims"]:
        fields(claim, ("issue", "pull", "capability", "platform", "output"))
        require(is_number(claim["issue"]) and is_number(claim["pull"]))
        _label(claim["capability"])
        _label(claim["platform"])
        require(re.fullmatch(r"[a-z0-9_]+-[a-z0-9_]+", claim["platform"]))
        identifier(claim["output"])
        key = claim["capability"], claim["platform"]
        require(key not in seen)
        seen.add(key)

    scope = dict(project=spec["project"], acceptance=dict(repository=spec["repository"]),
                 tags=[spec["tag"]], revision=spec["revision"])
    release = _validate_releases(scope, releases).get(spec["tag"])
    require(not release or "backport" not in release)
    return release


def _probe(build, claim, attempt, landed, completed, access):
    if not build:
        return "unresolved_provenance", "build_unknown"
    if not attempt:
        return "unresolved_provenance", "attempt_missing"
    if attempt.plan.output != claim["output"]:
        return "unresolved_provenance", "different_case"
    expected = Artifact(build["sha256"], build["platform"], build["revision"])
    decision = verified_binary.verify(expected, attempt, access=access)
    if decision["verdict"] == "incompatible":
        actual = attempt.launch.artifact
        if actual and actual.target != expected.target:
            return "wrong_artifact", "platform_mismatch"
        if actual and actual.revision != expected.revision:
            return "wrong_artifact", "receipt_revision_mismatch"
        if actual and actual.sha256 != expected.sha256:
            return "wrong_artifact", "receipt_digest_mismatch"
        return "wrong_artifact", decision["reason"]
    if decision["verdict"] == "unknown":
        return "unresolved_provenance", "receipt_unverified"
    if build["platform"].split("-")[0] != decision["receipt"]["platform"]:
        return "wrong_artifact", "platform_mismatch"
    if not landed <= attempt.started_at <= attempt.ended_at <= completed:
        return "unresolved_provenance", "outside_job_window"
    if decision["verdict"] == "failed":
        return "failed", "probe_failed"
    return "verified", "probe_passed"


def _checks(spec, claim, landing, build, attempts, access):
    rows = []
    for check in landing["covered"] + landing["missing"]:
        latest = check["attempts"][-1] if check["attempts"] else {}
        row = dict(required_index=check["required_index"], evidence=check["evidence"],
                   gaps=check["gaps"], run_attempt=latest.get("run_attempt"),
                   job_id=latest.get("job_id"))
        if check["state"] == "failure":
            status, reason = "failed", "required_failure"
        elif check["state"] != "success" or check["gaps"]:
            status, reason = "missing_check", check["evidence"]
        else:
            key = run_id(spec, claim, check["workflow_id"], check["run_id"],
                         latest["run_attempt"], latest["job_id"])
            status, reason = _probe(build, claim, attempts.get(key), landing["landed_at"],
                                    latest["completed_at"], access)
        rows.append(dict(row, status=status, reason=reason))
    return sorted(rows, key=lambda row: row["required_index"])


def _evaluate(spec, claim, release, landing, attempts, access):
    build, verified, artifact = _artifact(release, claim["platform"])
    problems = []
    if release and release["revision"] != spec["revision"]:
        problems.append(("wrong_artifact", "candidate_revision_mismatch"))
    if verified is not True:
        problems.append(("wrong_artifact" if verified is False else "unresolved_provenance",
                         artifact))
    if build and build["withdrawn"]:
        problems.append(("failed", "withdrawn"))

    checks = []
    if not landing or not landing["revision"]:
        problems.append(("unresolved_provenance", "landing_unknown"))
    elif landing["revision"] != spec["revision"]:
        problems.append(("wrong_artifact", "different_landing"))
    elif landing["covered"] is None:
        problems.append(("missing_check", "requirements_unknown"))
    else:
        if landing["post_merge_reason"] == "missing_validation":
            problems.append(("unresolved_provenance", "missing_validation"))
        checks = _checks(spec, claim, landing, build, attempts, access)
        problems.extend((c["status"], c["reason"]) for c in checks if c["status"] != "verified")

    priority = ("wrong_artifact", "failed", "unresolved_provenance", "missing_check")
    statuses = {status for status, _ in problems}
    return dict(capability=claim["capability"], platform=claim["platform"],
                status=next((s for s in priority if s in statuses), "verified"),
                reasons=[reason for _, reason in problems], checks=checks)


def report(spec, releases, checkpoint, selection, workflows, attempts, *, access):
    """Read only authorized, in-memory evidence. Never run the tested executable."""
    if access != "public-synthetic":
        raise PermissionError("candidate evidence unavailable")
    release = _manifest(spec, releases)
    repo = spec["repository"]
    require(checkpoint["repository"] == selection["repository"] == repo)
    require(isinstance(workflows, list))
    for workflow in workflows:
        require(workflow["repository"] == repo)
        for key in ("jobs", "cancellations"):
            for item in workflow.get(key, []):
                require(item.get("repository", repo) == repo)

    indexed = {}
    for attempt in attempts:
        require(isinstance(attempt, verified_binary.Attempt))
        key = attempt.plan.run_id
        identifier(key)
        require(key not in indexed)
        indexed[key] = attempt
    coverage = cancelled.build(checkpoint, selection, workflows)
    landings = {(r["issue"], r["pull"]): r for r in coverage["issues"]}
    return [_evaluate(spec, claim, release, landings.get((claim["issue"], claim["pull"])),
                      indexed, access) for claim in spec["claims"]]
