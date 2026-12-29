"""Explain which requested workflows the selected and running executables can serve."""
import re

from metrics.handoff_audit.inputs import fields, require
from metrics.verified.report import is_plain

from . import _artifact, _hex, _label
from .candidate import _manifest


ROLES = ("selected", "running")
STATUSES = ("wrong_artifact", "failed", "unresolved_provenance", "missing_check", "verified")
# A job failure describes CI. Only these two reasons speak against the retained bytes.
NEGATIVE = ("probe_failed", "withdrawn")
CITED = ("required_index", "job_id", "run_attempt", "status", "reason")


def _token(value):
    require(isinstance(value, str) and re.fullmatch("[a-z0-9_]{1,64}", value))


def _labels(values):
    require(isinstance(values, list) and 1 <= len(values) <= 32)
    for value in values:
        _label(value)
    require(len(set(values)) == len(values))


def _request(request):
    fields(request, ("project", "repository", "workflows"))
    _label(request["project"])
    require(is_plain(request["repository"]))
    workflows = request["workflows"]
    require(isinstance(workflows, list) and 1 <= len(workflows) <= 32)
    for workflow in workflows:
        fields(workflow, ("name", "platforms", "requires"))
        _labels([workflow["name"]])
        _labels(workflow["platforms"])
        _labels(workflow["requires"])
        # The exact lowercase os-architecture spelling of the candidate report.
        require(all(re.fullmatch("[a-z0-9_]+-[a-z0-9_]+", p) for p in workflow["platforms"]))
    require(len({w["name"] for w in workflows}) == len(workflows))


def _rows(spec, release, rows):
    """Accept candidate rows only when they agree with the manifest they are paired with."""
    require(isinstance(rows, list) and len(rows) == len(spec["claims"]))
    indexed = {}
    for claim, row in zip(spec["claims"], rows):
        fields(row, ("capability", "platform", "status", "reasons", "checks"))
        key = claim["capability"], claim["platform"]
        require((row["capability"], row["platform"]) == key and row["status"] in STATUSES)
        reasons, checks = row["reasons"], row["checks"]
        require(isinstance(reasons, list) and isinstance(checks, list))
        for reason in reasons:
            _token(reason)
        for check in checks:
            fields(check, (*CITED, "evidence", "gaps"))
            require(type(check["required_index"]) is int and check["status"] in STATUSES)
            require(all(check[k] is None or type(check[k]) is int
                        for k in ("job_id", "run_attempt")))
            _token(check["reason"])
        passed = row["status"] == "verified"
        require(passed == (not reasons))
        require(not passed or all(check["status"] == "verified" for check in checks))
        # A relabelled or unmeasured build cannot borrow a verified row.
        build, measured, why = _artifact(release, key[1])
        require(measured is True or why in reasons)
        require(bool(build and build["withdrawn"]) == ("withdrawn" in reasons))
        require(not release or release["revision"] == spec["revision"]
                or "candidate_revision_mismatch" in reasons)
        indexed[key] = row
    return indexed


def _candidates(request, candidates):
    require(isinstance(candidates, list) and len(candidates) <= 32)
    builds, rows = {}, {}
    for item in candidates:
        fields(item, ("label", "spec", "releases", "rows"))
        label, spec = item["label"], item["spec"]
        _label(label)
        require(label not in rows)
        release = _manifest(spec, item["releases"])
        require((spec["project"], spec["repository"])
                == (request["project"], request["repository"]))
        rows[label] = _rows(spec, release, item["rows"])
        for asset in release["assets"] if release else ():
            # Identical bytes under two labels would make every citation ambiguous.
            key = asset["platform"], asset["sha256"]
            require(key not in builds)
            builds[key] = label
    return builds, rows


def _receipts(request, receipts):
    platforms = [p for w in request["workflows"] for p in w["platforms"]]
    require(isinstance(receipts, list))
    indexed = {}
    for receipt in receipts:
        fields(receipt, ("project", "repository", "role", "platform", "sha256"))
        require((receipt["project"], receipt["repository"])
                == (request["project"], request["repository"]))
        key = receipt["platform"], receipt["role"]
        require(key[0] in platforms and key[1] in ROLES and key not in indexed)
        _hex(receipt["sha256"], 64)
        indexed[key] = receipt["sha256"]
    return indexed


def _cite(role, label, capability, row):
    if row is None:
        state, status, reasons, checks = "unknown", None, ["claim_missing"], []
    else:
        status, reasons = row["status"], list(row["reasons"])
        checks = [{key: check[key] for key in CITED} for check in row["checks"]]
        if any(reason in NEGATIVE for reason in reasons):
            state = "negative"
        elif status == "verified" and checks:
            state = "verified"
        else:
            # A claim with no required job passed nothing on this executable.
            state, reasons = "unknown", reasons or ["probe_missing"]
    return dict(role=role, build=label, capability=capability, state=state,
                status=status, reasons=reasons, checks=checks)


def _coverage(role, label, platform, requires, rows):
    # Exact platform only. Another target's row never answers for this one.
    return [_cite(role, label, name, rows[label].get((name, platform))) for name in requires]


def _observed(role, digest, platform, requires, builds, rows):
    """Cite each required capability, or the one gap that hides all of them."""
    label = builds.get((platform, digest))
    if label is not None:
        return _coverage(role, label, platform, requires, rows)
    gap = "receipt_missing" if digest is None else "candidate_missing"
    return [dict(role=role, build=None, capability=None, state="unknown",
                 status=None, reasons=[gap], checks=[])]


def _state(items):
    states = {item["state"] for item in items}
    return next(s for s in ("negative", "unknown", "verified") if s in states)


def _alternatives(request, requires, platform, current, rows):
    """List retained builds verified here and what else each would stop verifying."""
    def state(label, other):
        return _state(_coverage("alternative", label, platform, other["requires"], rows))

    # The asked workflow is negative on the current build, so it never lists itself.
    kept = [w for w in request["workflows"]
            if platform in w["platforms"] and state(current, w) == "verified"]
    found = []
    for label in rows:
        evidence = _coverage("alternative", label, platform, requires, rows)
        if _state(evidence) == "verified":
            regresses = [dict(workflow=w["name"], state=state(label, w))
                         for w in kept if state(label, w) != "verified"]
            found.append(dict(build=label, evidence=evidence, regresses=regresses))
    return found


def _row(request, workflow, platform, receipts, builds, rows):
    digests = [receipts.get((platform, role)) for role in ROLES]
    selected, running = (
        _observed(role, digest, platform, workflow["requires"], builds, rows)
        for role, digest in zip(ROLES, digests))
    alternatives = []
    if _state(selected) == "negative":
        status, reason = "needs_different_build", "selected_build_negative"
        deciding = [item for item in selected if item["state"] == "negative"]
        alternatives = _alternatives(request, workflow["requires"], platform,
                                     selected[0]["build"], rows)
    elif _state(selected) == "unknown":
        status = "insufficient_evidence"
        reason = "selected_build_unverified" if digests[0] else "selected_receipt_missing"
        deciding = [item for item in selected if item["state"] == "unknown"]
    elif digests[1] is None:
        status, reason, deciding = "insufficient_evidence", "running_receipt_missing", running
    elif _state(running) == "verified":
        status = "verified_usable"
        reason = ("running_selected_build" if digests[0] == digests[1]
                  else "running_other_verified_build")
        deciding = selected + running
    else:
        status = "needs_reconnect"
        reason = "running_image_" + ("negative" if _state(running) == "negative"
                                     else "unverified")
        deciding = selected + [item for item in running if item["state"] != "verified"]
    missing = [item for item in selected + running if item["state"] == "unknown"]
    held = {role: dict(build=items[0]["build"], state=_state(items))
            for role, items in zip(ROLES, (selected, running))}
    return dict(workflow=workflow["name"], platform=platform, status=status, reason=reason,
                **held, deciding=deciding, missing_checks=missing, alternatives=alternatives)


def report(request, candidates, receipts, *, access):
    """Join retained candidate results in memory. Never install, restart or launch."""
    if access != "public-synthetic":
        raise PermissionError("upgrade evidence unavailable")
    _request(request)
    builds, rows = _candidates(request, candidates)
    indexed = _receipts(request, receipts)
    return [_row(request, workflow, platform, indexed, builds, rows)
            for workflow in request["workflows"] for platform in workflow["platforms"]]
