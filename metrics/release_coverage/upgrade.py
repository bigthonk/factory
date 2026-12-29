"""Explain which requested workflows the selected and running executables can serve."""
from collections import namedtuple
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
CITED = ("required_index", "job_id", "run_attempt", "status", "reason", "gaps")
# Reasons the candidate report derives from the manifest, then from the landing.
MANIFEST = dict(candidate_revision_mismatch="wrong_artifact",
                build_revision_mismatch="wrong_artifact", digest_mismatch="wrong_artifact",
                release_missing="unresolved_provenance", asset_missing="unresolved_provenance",
                platform_mismatch="unresolved_provenance",
                verification_missing="unresolved_provenance", withdrawn="failed")
LANDING = dict(landing_unknown="unresolved_provenance", missing_validation="unresolved_provenance",
               different_landing="wrong_artifact", requirements_unknown="missing_check")
# Every result of probing a successful job without gaps, each with its one status.
PROBE = dict(probe_passed="verified", probe_failed="failed",
             build_unknown="unresolved_provenance", attempt_missing="unresolved_provenance",
             different_case="unresolved_provenance", receipt_unverified="unresolved_provenance",
             outside_job_window="unresolved_provenance", platform_mismatch="wrong_artifact",
             receipt_revision_mismatch="wrong_artifact", receipt_digest_mismatch="wrong_artifact",
             build_mismatch="wrong_artifact", claim_mismatch="wrong_artifact")
PROBED = ("passed", "verified_rerun", "before_cancellation")
FIXED = {*MANIFEST, *LANDING, *PROBE, "required_failure"}
# Digest to label, label to rows by capability and platform, withdrawn label and platform.
Retained = namedtuple("Retained", "builds rows withdrawn")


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
    return build, reasons


def _rows(spec, release, rows):
    """Accept candidate rows only in the shape their own manifest would produce."""
    require(isinstance(rows, list) and len(rows) == len(spec["claims"]))
    indexed, landings = {}, {}
    for claim, row in zip(spec["claims"], rows):
        fields(row, ("capability", "platform", "status", "reasons", "checks"))
        key = claim["capability"], claim["platform"]
        require((row["capability"], row["platform"]) == key)
        reasons, checks = row["reasons"], row["checks"]
        require(isinstance(reasons, list) and isinstance(checks, list))
        build, expected = _expected(spec, release, key[1])
        jobs = []
        for check in checks:
            fields(check, (*CITED, "evidence"))
            require(type(check["required_index"]) is int and check["status"] in STATUSES)
            require(all(check[k] is None or type(check[k]) is int
                        for k in ("job_id", "run_attempt")))
            reason, decided = check["reason"], None
            _token(reason)
            require(isinstance(check["gaps"], list))
            for gap in check["gaps"]:
                _token(gap)
            if check["status"] == "missing_check":
                # The job's own evidence, never a manifest, landing or probe reason.
                require(reason == check["evidence"] and reason not in FIXED)
                decided = reason
            elif reason == "required_failure":
                # A failed job keeps its own evidence under the same rule.
                _token(check["evidence"])
                require(check["status"] == "failed" and check["evidence"] not in FIXED)
                decided = reason
            else:
                # Only an identified, successful job without gaps reaches the probe.
                require(PROBE.get(reason) == check["status"] and not check["gaps"]
                        and None not in (check["job_id"], check["run_attempt"])
                        and check["evidence"] in PROBED)
                require((reason == "build_unknown") == (build is None))
            # Claims of one landing share its jobs. Only a probe result is their own.
            jobs.append([check[k] for k in ("required_index", "job_id", "run_attempt",
                                            "evidence", "gaps")] + [decided])
        order = [check["required_index"] for check in checks]
        require(order == sorted(set(order)) and all(index >= 0 for index in order))
        # The summary lists manifest and landing reasons first, then each open check.
        unverified = [check for check in checks if check["status"] != "verified"]
        cut = len(reasons) - len(unverified)
        require(cut >= 0 and reasons[cut:] == [check["reason"] for check in unverified])
        level = reasons[:cut]
        # A relabelled, unmeasured or withdrawn build cannot borrow another's rows.
        landing = level[len(expected):]
        require(level[:len(expected)] == expected and len(landing) <= 1
                and all(type(r) is str and r in LANDING for r in landing))
        # Jobs are read only for a known landing with known requirements.
        require(not checks or landing in ([], ["missing_validation"]))
        shared = landings.setdefault((claim["issue"], claim["pull"]), (landing, jobs))
        require(shared == (landing, jobs))
        statuses = [{**MANIFEST, **LANDING}[r] for r in level] + [c["status"] for c in unverified]
        require(row["status"] == next(s for s in STATUSES if s in statuses + ["verified"]))
        indexed[key] = row
    return indexed


def _candidates(request, candidates):
    require(isinstance(candidates, list) and len(candidates) <= 32)
    kept = Retained({}, {}, set())
    for item in candidates:
        fields(item, ("label", "spec", "releases", "rows"))
        label, spec = item["label"], item["spec"]
        _label(label)
        require(label not in kept.rows)
        release = _manifest(spec, item["releases"])
        require((spec["project"], spec["repository"])
                == (request["project"], request["repository"]))
        kept.rows[label] = _rows(spec, release, item["rows"])
        for asset in release["assets"] if release else ():
            # Identical bytes under two labels would make every citation ambiguous.
            key = asset["platform"], asset["sha256"]
            require(key not in kept.builds)
            kept.builds[key] = label
            if asset["withdrawn"]:
                kept.withdrawn.add((label, asset["platform"]))
    return kept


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


def _cite(role, label, capability, row, withdrawn):
    if row is None:
        # Withdrawal belongs to the executable, whatever its manifest claims.
        status, checks = None, []
        reasons = ["withdrawn"] * withdrawn + ["claim_missing"]
        state = "negative" if withdrawn else "unknown"
    else:
        status, reasons = row["status"], list(row["reasons"])
        checks = [{key: check[key] for key in CITED} for check in row["checks"]]
        for check in checks:
            check["gaps"] = list(check["gaps"])
        if any(reason in NEGATIVE for reason in reasons):
            state = "negative"
        elif status == "verified" and checks:
            state = "verified"
        else:
            # A claim with no required job passed nothing on this executable.
            state, reasons = "unknown", reasons or ["probe_missing"]
    return dict(role=role, build=label, capability=capability, state=state,
                status=status, reasons=reasons, checks=checks)


def _coverage(role, label, platform, requires, kept):
    # Exact platform only. Another target's row never answers for this one.
    return [_cite(role, label, name, kept.rows[label].get((name, platform)),
                  (label, platform) in kept.withdrawn) for name in requires]


def _observed(role, digest, platform, requires, kept):
    """Cite each required capability, also when one gap hides all of them."""
    label = kept.builds.get((platform, digest))
    if label is not None:
        return _coverage(role, label, platform, requires, kept)
    gap = "receipt_missing" if digest is None else "candidate_missing"
    return [dict(role=role, build=None, capability=name, state="unknown",
                 status=None, reasons=[gap], checks=[]) for name in requires]


def _state(items):
    states = {item["state"] for item in items}
    return next(s for s in ("negative", "unknown", "verified") if s in states)


def _regresses(request, platform, target, held, kept):
    """Requested workflows a held build verifies that the target build would not."""
    def state(label, workflow):
        return label and _state(
            _coverage("alternative", label, platform, workflow["requires"], kept))

    found = []
    for workflow in request["workflows"]:
        if platform in workflow["platforms"] and state(target, workflow) != "verified":
            roles = [role for role in ROLES if state(held[role], workflow) == "verified"]
            if roles:
                found.append(dict(workflow=workflow["name"], state=state(target, workflow),
                                  verified_on=roles))
    return found


def _alternatives(request, requires, platform, held, kept):
    """List retained builds verified here and what else each would stop verifying."""
    found = []
    for label in kept.rows:
        evidence = _coverage("alternative", label, platform, requires, kept)
        if _state(evidence) == "verified":
            found.append(dict(build=label, evidence=evidence,
                              regresses=_regresses(request, platform, label, held, kept)))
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


def _row(request, workflow, platform, receipts, kept):
    digests = [receipts.get((platform, role)) for role in ROLES]
    selected, running = (_observed(role, digest, platform, workflow["requires"], kept)
                         for role, digest in zip(ROLES, digests))
    # Every citation stays with its role, whatever the recommendation turns on.
    held = {role: dict(build=items[0]["build"], state=_state(items), capabilities=items)
            for role, items in zip(ROLES, (selected, running))}
    labels = {role: held[role]["build"] for role in ROLES}
    chosen, live = held["selected"]["state"], held["running"]["state"]
    regresses, alternatives = [], []
    if chosen == "negative":
        status, reason = "needs_different_build", "selected_build_negative"
        deciding = [item for item in selected if item["state"] == "negative"]
        alternatives = _alternatives(request, workflow["requires"], platform, labels, kept)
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
        regresses = _regresses(request, platform, labels["selected"], labels, kept)
    else:
        # A differing digest alone says nothing about what the running image supports.
        status = "insufficient_evidence"
        reason = "running_image_unverified" if digests[1] else "running_receipt_missing"
        deciding = [item for item in running if item["state"] == "unknown"]
    return dict(workflow=workflow["name"], platform=platform, status=status, reason=reason,
                **held, deciding=deciding, missing_checks=_missing(selected + running),
                regresses=regresses, alternatives=alternatives)


def report(request, candidates, receipts, *, access):
    """Join retained candidate results in memory. Never install, restart or launch."""
    if access != "public-synthetic":
        raise PermissionError("upgrade evidence unavailable")
    _request(request)
    kept = _candidates(request, candidates)
    indexed = _receipts(request, receipts)
    return [_row(request, workflow, platform, indexed, kept)
            for workflow in request["workflows"] for platform in workflow["platforms"]]
