"""Bridge existing review/route.py and review/composition/compose.py interfaces.

Consumes review/route.py read-only without modifying any shared files or schemas.
"""

from hashlib import sha256
import importlib.util
import json
from pathlib import Path

from .git_snapshot import GitUnavailable, ReadOnlyGitContext, capture_target, valid_oid
from .inputs import normalize_generated_inputs

_ROUTE_MODULE = None


def _load_route_module():
    global _ROUTE_MODULE
    if _ROUTE_MODULE is None:
        route_path = Path(__file__).resolve().parents[1] / "route.py"
        spec = importlib.util.spec_from_file_location("factory_review_route", route_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("could not load review/route.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _ROUTE_MODULE = module
    return _ROUTE_MODULE


def composition_manifest_digest(base_branch, branches, revisions):
    """Hash the exact base branch, ordered composed branches, and all pinned OIDs."""
    if not isinstance(base_branch, str) or not base_branch.strip():
        raise ValueError("base_branch must be a non-empty string")
    if not isinstance(branches, (list, tuple)) or len(branches) < 2:
        raise ValueError("branches must be an ordered list of at least two branch names")
    if not isinstance(revisions, dict):
        raise ValueError("revisions must be a mapping of branch name to commit OID")

    ordered_names = [base_branch, *branches]
    if len(set(ordered_names)) != len(ordered_names):
        raise ValueError("composition base and branches must be distinct names")
    if set(revisions.keys()) != set(ordered_names):
        raise ValueError("revisions must match the exact base and composed branch names")
    pinned = {}
    for name in ordered_names:
        oid = revisions[name]
        if not (valid_oid(oid, "sha1") or valid_oid(oid, "sha256")):
            raise ValueError(f"invalid commit OID for composition branch {name!r}")
        pinned[name] = oid

    payload = {
        "base": base_branch,
        "branches": list(branches),
        "revisions": pinned,
    }
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def capture_composition_input(repo, base_branch, branches, *, name="composition-check"):
    """Resolve current tips of base_branch and ordered branches in repo into a generated_input map.

    Pass the returned dict in ``verify_binding(..., generated_inputs=...)`` so any sibling
    branch movement or merge-order change invalidates the bound composition report.
    """
    if not isinstance(base_branch, str) or not base_branch.strip():
        raise ValueError("base_branch must be a non-empty string")
    if not isinstance(branches, (list, tuple)) or len(branches) < 2:
        raise ValueError("branches must be an ordered list of at least two branch names")
    with ReadOnlyGitContext(repo) as ctx:
        revisions = {base_branch: ctx.resolve_commit(base_branch)}
        for branch in branches:
            revisions[branch] = ctx.resolve_commit(branch)
    digest = composition_manifest_digest(base_branch, branches, revisions)
    return {f"compose_manifest:{name}": {"sha256": digest, "applies_to": "checks"}}


def bind_compose_report(
    compose_report,
    *,
    repo,
    artifact_id,
    base_branch,
    head_branch,
    deterministic,
    access_boundary=None,
    generated_inputs=None,
    name="composition-check",
):
    """Convert a review/composition/compose.py JSON report into a revision-bound check artifact.

    Independently computes the candidate tree for the report's pinned base/head in ``repo``,
    requires an explicit boolean ``deterministic`` declaration for the operator-selected command,
    and binds the full ordered branch composition manifest as a required check input so sibling
    branch movement or merge-order changes invalidate the artifact.
    """
    if not isinstance(compose_report, dict):
        raise ValueError("compose_report must be a JSON object")
    if type(deterministic) is not bool:
        raise ValueError("deterministic must be an explicit bool (True or False)")
    if compose_report.get("base") != base_branch:
        raise ValueError(
            f"compose_report base {compose_report.get('base')!r} does not match {base_branch!r}"
        )
    branches = compose_report.get("branches")
    if not isinstance(branches, list) or len(branches) < 2 or head_branch not in branches:
        raise ValueError(f"head_branch {head_branch!r} not present in compose_report['branches']")
    revisions = compose_report.get("revisions")
    if not isinstance(revisions, dict):
        raise ValueError("compose_report['revisions'] must be a JSON object")

    manifest_digest = composition_manifest_digest(base_branch, branches, revisions)
    base_oid = revisions[base_branch]
    head_oid = revisions[head_branch]

    # Independently verify all pinned commits exist in repo and derive candidate_tree for (base, head).
    try:
        with ReadOnlyGitContext(repo) as ctx:
            for branch_name in (base_branch, *branches):
                if not ctx.commit_exists(revisions[branch_name]):
                    raise ValueError(
                        f"compose_report commit for {branch_name!r} not found in repo"
                    )
            merge_status, candidate_tree, _ = ctx.merge_tree(base_oid, head_oid)
            if merge_status != "ok" or candidate_tree is None:
                candidate_tree = None
    except GitUnavailable as exc:
        raise ValueError(f"cannot bind compose report: {exc.detail}") from exc

    status = compose_report.get("status")
    outcome_map = {
        "clean": "passed",
        "failed": "failed",
        "conflict": "failed",
        "inconclusive": "inconclusive",
    }
    outcome = outcome_map.get(status, "unknown")

    bound_inputs = normalize_generated_inputs(generated_inputs, allow_scope=False)
    manifest_key = f"compose_manifest:{name}"
    if manifest_key in bound_inputs and bound_inputs[manifest_key] != manifest_digest:
        raise ValueError(f"conflicting {manifest_key!r} in generated_inputs")
    bound_inputs[manifest_key] = manifest_digest

    artifact = {
        "id": artifact_id,
        "name": name,
        "kind": "deterministic_check",
        "deterministic": deterministic,
        "binding_scope": "revision",
        "outcome": outcome,
        "base": base_oid,
        "head": head_oid,
        "candidate_tree": candidate_tree,
        "generated_inputs": bound_inputs,
    }
    if access_boundary is not None:
        artifact["access_boundary"] = access_boundary
    return artifact


def _bound_revision_id(target):
    rev_id = f"{target['base']}:{target['head']}:{target['candidate_tree']}"
    if target["generated_inputs"]:
        inputs_digest = sha256(
            json.dumps(target["generated_inputs"], sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        rev_id = f"{rev_id}:inputs={inputs_digest}"
    return rev_id


def evaluate_for_route(issue, author, verification_report, *, prior_events, limit=5):
    """Project verified current evidence onto existing review/route.py history and run its router.

    ``prior_events`` must be supplied (pass ``[]`` only for a new issue with no prior history)
    so unresolved findings, previous review rounds, and adjudication history are preserved.
    Stale, dismissed, missing-data, and boundary-rejected artifacts are never emitted as current
    review or check events for the active bound revision.
    """
    if not isinstance(prior_events, (list, tuple)):
        raise ValueError("prior_events must be a list of existing review/route.py events (use [] for a new issue)")

    target = verification_report["target"]
    if verification_report["git_status"] != "ok":
        return {
            "issue": issue,
            "bound_revision_id": None,
            "history_preserved": True,
            "route_recommendation": None,
            "route_reason": "target Git state unavailable or conflicted",
            "events": list(prior_events),
            "route_output": None,
        }

    rev_id = _bound_revision_id(target)
    events = [dict(ev) for ev in prior_events]
    used_ids = {ev.get("id") for ev in events if isinstance(ev, dict)}
    minute = max((ev.get("minute", 0) for ev in events if isinstance(ev, dict)), default=0)

    def next_id(prefix):
        n = 1
        while f"{prefix}-{n}" in used_ids:
            n += 1
        eid = f"{prefix}-{n}"
        used_ids.add(eid)
        return eid

    issue_events = [ev for ev in events if isinstance(ev, dict) and ev.get("issue") == issue]
    started = any(ev.get("kind") == "started" for ev in issue_events)
    if not started:
        events.append({
            "id": next_id("rb-start"),
            "minute": minute,
            "issue": issue,
            "kind": "started",
            "author": author,
            "revision": rev_id,
        })
        minute += 1
    else:
        prior_revs = [
            ev["revision"] for ev in issue_events
            if ev.get("kind") in ("started", "revised") and "revision" in ev
        ]
        if not prior_revs or prior_revs[-1] != rev_id:
            minute += 1
            events.append({
                "id": next_id("rb-revise"),
                "minute": minute,
                "issue": issue,
                "kind": "revised",
                "author": author,
                "revision": rev_id,
            })
            minute += 1

    # Emit check outcome for the bound revision only when verified.
    det_status = verification_report["deterministic_status"]
    if det_status == "negative":
        events.append({
            "id": next_id("rb-check"),
            "minute": minute,
            "issue": issue,
            "kind": "failed",
            "revision": rev_id,
        })
        minute += 1
    elif det_status == "current":
        events.append({
            "id": next_id("rb-check"),
            "minute": minute,
            "issue": issue,
            "kind": "passed",
            "revision": rev_id,
        })
        minute += 1

    # Only emit current positive reviews if review_status itself is not missing_data.
    allow_positive_reviews = verification_report["review_status"] in ("current", "negative")
    for rev in verification_report["reviews"]:
        if rev["status"] == "current_positive" and allow_positive_reviews:
            event = {
                "id": next_id(f"rb-rev-{rev['id']}"),
                "minute": minute,
                "issue": issue,
                "kind": "review",
                "reviewer": rev["reviewer"],
                "revision": rev_id,
                "findings": list(rev["findings"]) if rev.get("findings") else [],
            }
            if rev.get("fixed"):
                event["fixed"] = list(rev["fixed"])
            events.append(event)
            minute += 1
        elif rev["status"] == "current_negative":
            findings = list(rev["findings"]) if rev.get("findings") else [{
                "id": f"review-{rev['id']}-changes-requested",
                "severity": "blocker",
                "scope": "in",
                "claim": "Current bound review requested changes",
            }]
            event = {
                "id": next_id(f"rb-rev-{rev['id']}"),
                "minute": minute,
                "issue": issue,
                "kind": "review",
                "reviewer": rev["reviewer"],
                "revision": rev_id,
                "findings": findings,
            }
            if rev.get("fixed"):
                event["fixed"] = list(rev["fixed"])
            events.append(event)
            minute += 1

    route_mod = _load_route_module()
    routed = route_mod.route(events, limit=limit)
    issue_summary = routed["issues"][issue]
    recommendation = issue_summary["recommendation"]
    reason = issue_summary["reason"]
    binding_override_reason = None
    # route.py has no event kind to revoke a previously recorded review or check on the
    # same revision (for example, a dismissed review). Never allow 'operator decision'
    # unless both revision-binding verification and route.py history agree.
    if (
        recommendation == "operator decision"
        and verification_report["overall_status"] != "current"
    ):
        recommendation = verification_report["recommendation"]
        binding_override_reason = (
            f"verification overall_status is {verification_report['overall_status']}; "
            "prior route.py events on the same revision cannot override binding status"
        )
        reason = binding_override_reason
    return {
        "issue": issue,
        "bound_revision_id": rev_id,
        "history_preserved": True,
        "route_recommendation": recommendation,
        "route_reason": reason,
        "binding_override_reason": binding_override_reason,
        "events": events,
        "route_output": routed,
    }


def demonstrate_route_gap(
    repo,
    base_ref,
    old_head_ref,
    new_head_ref,
    *,
    issue="patch-1",
    author="worker-a",
    reviewer="reviewer-1",
    access_boundary="synthetic/repo",
):
    """Demonstrate the exact gap in unbound review/route.py vs revision-bound projection.

    In unbound route.py, if a repair replaces the commit under the same logical revision
    label ('r1'), route.py still recommends 'operator decision' using the old-head approval.
    With revision binding, the old-head approval is rejected as stale and route.py
    recommends 'review' instead.
    """
    from .verify import verify_binding

    old_target = capture_target(repo, base_ref, old_head_ref, access_boundary=access_boundary)
    old_review = {
        "id": "rev-old-head",
        "reviewer": reviewer,
        "verdict": "approved",
        "access_boundary": access_boundary,
        "base": old_target["base"],
        "head": old_target["head"],
        "candidate_tree": old_target["candidate_tree"],
        "generated_inputs": {},
    }
    old_check = {
        "id": "chk-old-head",
        "name": "unit-tests",
        "deterministic": True,
        "binding_scope": "candidate_tree",
        "outcome": "passed",
        "access_boundary": access_boundary,
        "base": old_target["base"],
        "head": old_target["head"],
        "candidate_tree": old_target["candidate_tree"],
        "generated_inputs": {},
    }

    route_mod = _load_route_module()
    unbound_events = [
        {"id": "u1", "minute": 0, "issue": issue, "kind": "started", "author": author, "revision": "r1"},
        {"id": "u2", "minute": 1, "issue": issue, "kind": "passed", "revision": "r1"},
        {"id": "u3", "minute": 2, "issue": issue, "kind": "review", "reviewer": reviewer, "revision": "r1"},
    ]
    unbound_routed = route_mod.route(unbound_events)

    report = verify_binding(
        repo,
        base_ref,
        new_head_ref,
        reviews=[old_review],
        deterministic_evidence=[old_check],
        access_boundary=access_boundary,
        authors=[author],
    )
    bound_routed = evaluate_for_route(issue, author, report, prior_events=[])
    return {
        "unbound_route_recommendation": unbound_routed["issues"][issue]["recommendation"],
        "bound_route_recommendation": bound_routed["route_recommendation"],
        "verification": report,
    }
