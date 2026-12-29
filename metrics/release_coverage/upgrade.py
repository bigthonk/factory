"""Explain which requested workflows the selected and running executables can serve."""
import re

from metrics.handoff_audit.inputs import fields, require
from metrics.verified.report import is_plain

from . import _artifact, _hex, _label
from .candidate import _manifest


ROLES = ("selected", "running")
# Candidate statuses in the order its summary applies them.
STATUSES = ("wrong_artifact", "failed", "unresolved_provenance", "missing_check", "verified")
# A job failure describes CI. Only these two reasons speak against the retained bytes.
NEGATIVE = ("probe_failed", "withdrawn")
CITED = ("required_index", "job_id", "run_attempt", "status", "reason")
# Reasons the candidate report derives from the manifest, then from the landing.
MANIFEST = dict(candidate_revision_mismatch="wrong_artifact",
                build_revision_mismatch="wrong_artifact", digest_mismatch="wrong_artifact",
                release_missing="unresolved_provenance", asset_missing="unresolved_provenance",
                platform_mismatch="unresolved_provenance",
                verification_missing="unresolved_provenance", withdrawn="failed")
LANDING = dict(landing_unknown="unresolved_provenance", missing_validation="unresolved_provenance",
               different_landing="wrong_artifact", requirements_unknown="missing_check")
# The only check reasons that carry a verdict, each with its one status.
RESULTS = dict(probe_passed="verified", probe_failed="failed", required_failure="failed")


def _token(value):
    # Short lowercase words only, so no digest or revision can pass as a reason.
    require(isinstance(value, str) and len(value) <= 64
            and re.fullmatch("[a-z]{1,24}(_[a-z]{1,24})*", value))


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


def _expected(spec, release, platform):
    """Repeat the manifest reasons of the candidate report, in its order."""
    build, measured, why = _artifact(release, platform)
    reasons = []
    if release and release["revision"] != spec["revision"]:
        reasons.append("candidate_revision_mismatch")
    if measured is not True:
        reasons.append(why)
    if build and build["withdrawn"]:
        reasons.append("withdrawn")
    return reasons


def _rows(spec, release, rows):
    """Accept candidate rows only in the shape their own manifest would produce."""
    require(isinstance(rows, list) and len(rows) == len(spec["claims"]))
    indexed = {}
    for claim, row in zip(spec["claims"], rows):
        fields(row, ("capability", "platform", "status", "reasons", "checks"))
        key = claim["capability"], claim["platform"]
        require((row["capability"], row["platform"]) == key)
        reasons, checks = row["reasons"], row["checks"]
        require(isinstance(reasons, list) and isinstance(checks, list))
        for check in checks:
            fields(check, (*CITED, "evidence", "gaps"))
            require(type(check["required_index"]) is int and check["status"] in STATUSES)
            require(all(check[k] is None or type(check[k]) is int
                        for k in ("job_id", "run_attempt")))
            _token(check["reason"])
            verdict = check["status"] if check["status"] in RESULTS.values() else None
            require(RESULTS.get(check["reason"]) == verdict)
        # The summary lists manifest and landing reasons first, then each open check.
        unverified = [check for check in checks if check["status"] != "verified"]
        cut = len(reasons) - len(unverified)
        require(cut >= 0 and reasons[cut:] == [check["reason"] for check in unverified])
        level = reasons[:cut]
        require(all(type(r) is str and (r in MANIFEST or r in LANDING) for r in level)
                and len(set(level)) == len(level))
        # A relabelled, unmeasured or withdrawn build cannot borrow another's rows.
        require([r for r in level if r in MANIFEST] == _expected(spec, release, key[1]))
        statuses = [{**MANIFEST, **LANDING}[r] for r in level] + [c["status"] for c in unverified]
        require(row["status"] == next(s for s in STATUSES if s in statuses + ["verified"]))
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


def _alternatives(request, requires, platform, held, rows):
    """List retained builds verified here and what else each would stop verifying."""
    def state(label, other):
        return label and _state(_coverage("alternative", label, platform, other["requires"], rows))

    # An alternative verifies the asked workflow, so only the others can regress.
    kept = [(w, [role for role in ROLES if state(held[role], w) == "verified"])
            for w in request["workflows"] if platform in w["platforms"]]
    found = []
    for label in rows:
        evidence = _coverage("alternative", label, platform, requires, rows)
        if _state(evidence) == "verified":
            regresses = [dict(workflow=w["name"], state=state(label, w), verified_on=roles)
                         for w, roles in kept if roles and state(label, w) != "verified"]
            found.append(dict(build=label, evidence=evidence, regresses=regresses))
    return found


def _missing(items):
    """Outstanding reasons and checks only, even beside a negative result."""
    found = []
    for item in items:
        reasons = [r for r in item["reasons"] if r not in NEGATIVE]
        checks = [c for c in item["checks"]
                  if c["status"] != "verified" and c["reason"] not in NEGATIVE]
        if reasons:
            found.append(dict(role=item["role"], build=item["build"],
                              capability=item["capability"], reasons=reasons, checks=checks))
    return found


def _row(request, workflow, platform, receipts, builds, rows):
    digests = [receipts.get((platform, role)) for role in ROLES]
    selected, running = (
        _observed(role, digest, platform, workflow["requires"], builds, rows)
        for role, digest in zip(ROLES, digests))
    held = {role: dict(build=items[0]["build"], state=_state(items))
            for role, items in zip(ROLES, (selected, running))}
    chosen, live = held["selected"]["state"], held["running"]["state"]
    alternatives = []
    if chosen == "negative":
        status, reason = "needs_different_build", "selected_build_negative"
        deciding = [item for item in selected if item["state"] == "negative"]
        labels = {role: held[role]["build"] for role in ROLES}
        alternatives = _alternatives(request, workflow["requires"], platform, labels, rows)
    elif chosen == "unknown":
        status = "insufficient_evidence"
        reason = "selected_build_unverified" if digests[0] else "selected_receipt_missing"
        deciding = [item for item in selected if item["state"] == "unknown"]
    elif live == "verified":
        status = "verified_usable"
        reason = ("running_selected_build" if digests[0] == digests[1]
                  else "running_other_verified_build")
        deciding = selected + running
    elif live == "negative":
        # Both images are reconciled, and only the running one fails the workflow.
        status, reason = "needs_reconnect", "running_image_negative"
        deciding = selected + [item for item in running if item["state"] == "negative"]
    else:
        # A differing digest alone says nothing about what the running image supports.
        status = "insufficient_evidence"
        reason = "running_image_unverified" if digests[1] else "running_receipt_missing"
        deciding = [item for item in running if item["state"] == "unknown"]
    return dict(workflow=workflow["name"], platform=platform, status=status, reason=reason,
                **held, deciding=deciding, missing_checks=_missing(selected + running),
                alternatives=alternatives)


def report(request, candidates, receipts, *, access):
    """Join retained candidate results in memory. Never install, restart or launch."""
    if access != "public-synthetic":
        raise PermissionError("upgrade evidence unavailable")
    _request(request)
    builds, rows = _candidates(request, candidates)
    indexed = _receipts(request, receipts)
    return [_row(request, workflow, platform, indexed, builds, rows)
            for workflow in request["workflows"] for platform in workflow["platforms"]]
