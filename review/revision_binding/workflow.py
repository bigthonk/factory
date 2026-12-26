"""Bridge existing review/route.py and review/composition/compose.py interfaces.

Consumes review/route.py read-only without modifying any shared files or schemas.
"""

from hashlib import sha256
import importlib.util
import json
from pathlib import Path

from .git_snapshot import capture_target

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


def bind_compose_report(
    compose_report,
    *,
    artifact_id,
    base_branch,
    head_branch,
    candidate_tree,
    access_boundary=None,
    generated_inputs=None,
    name="composition-check",
):
    """Convert a review/composition/compose.py JSON report into a revision-bound check artifact.

    Because compose.py tests branch tips in a specific merge order on a base commit,
    it is bound with ``binding_scope='revision'`` and marked deterministic.
    """
    if not isinstance(compose_report, dict):
        raise ValueError("compose_report must be a JSON object")
    if compose_report.get("base") != base_branch:
        raise ValueError(f"compose_report base {compose_report.get('base')!r} does not match {base_branch!r}")
    branches = compose_report.get("branches")
    if not isinstance(branches, list) or head_branch not in branches:
        raise ValueError(f"head_branch {head_branch!r} not present in compose_report['branches']")
    revisions = compose_report.get("revisions") or {}
    if not isinstance(revisions, dict):
        raise ValueError("compose_report['revisions'] must be a JSON object")
    status = compose_report.get("status")
    outcome_map = {
        "clean": "passed",
        "failed": "failed",
        "conflict": "failed",
        "inconclusive": "inconclusive",
    }
    outcome = outcome_map.get(status, "unknown")
    artifact = {
        "id": artifact_id,
        "name": name,
        "kind": "deterministic_check",
        "deterministic": True,
        "binding_scope": "revision",
        "outcome": outcome,
        "base": revisions.get(base_branch),
        "head": revisions.get(head_branch),
        "candidate_tree": candidate_tree,
        "generated_inputs": generated_inputs if generated_inputs is not None else {},
    }
    if access_boundary is not None:
        artifact["access_boundary"] = access_boundary
    return artifact


def evaluate_for_route(issue, author, verification_report, *, limit=5):
    """Project verified current evidence into review/route.py and run its router.

    Stale, dismissed, missing-data, and boundary-rejected artifacts are NEVER emitted
    as current review or check events for the active bound revision.
    """
    target = verification_report["target"]
    if verification_report["git_status"] != "ok":
        return {
            "issue": issue,
            "bound_revision_id": None,
            "route_recommendation": None,
            "route_reason": "target Git state unavailable or conflicted",
            "events": [],
            "route_output": None,
        }

    # Composite revision token pins exact base, head, candidate_tree, and generated inputs
    # so route.py cannot confuse revisions that share a logical name or repeated tree.
    rev_id = f"{target['base']}:{target['head']}:{target['candidate_tree']}"
    if target["generated_inputs"]:
        inputs_digest = sha256(
            json.dumps(target["generated_inputs"], sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        rev_id = f"{rev_id}:inputs={inputs_digest}"
    events = [
        {"id": "rb-start", "minute": 0, "issue": issue, "kind": "started", "author": author, "revision": rev_id}
    ]
    minute = 1

    # Emit deterministic check status for the current revision only when verified.
    det_status = verification_report["deterministic_status"]
    if det_status == "negative":
        events.append({"id": "rb-check", "minute": minute, "issue": issue, "kind": "failed", "revision": rev_id})
        minute += 1
    elif det_status == "current":
        events.append({"id": "rb-check", "minute": minute, "issue": issue, "kind": "passed", "revision": rev_id})
        minute += 1

    # Emit ONLY current (non-stale, non-dismissed, exact-bound) reviews.
    for idx, rev in enumerate(verification_report["reviews"], 1):
        if rev["status"] == "current_positive":
            events.append({
                "id": f"rb-rev-{idx}",
                "minute": minute,
                "issue": issue,
                "kind": "review",
                "reviewer": rev["reviewer"],
                "revision": rev_id,
                "findings": [],
            })
            minute += 1
        elif rev["status"] == "current_negative":
            events.append({
                "id": f"rb-rev-{idx}",
                "minute": minute,
                "issue": issue,
                "kind": "review",
                "reviewer": rev["reviewer"],
                "revision": rev_id,
                "findings": [{
                    "id": f"review-{rev['id']}-changes-requested",
                    "severity": "blocker",
                    "scope": "in",
                    "claim": "Current bound review requested changes",
                }],
            })
            minute += 1

    route_mod = _load_route_module()
    routed = route_mod.route(events, limit=limit)
    issue_summary = routed["issues"][issue]
    return {
        "issue": issue,
        "bound_revision_id": rev_id,
        "route_recommendation": issue_summary["recommendation"],
        "route_reason": issue_summary["reason"],
        "events": events,
        "route_output": routed,
    }


def demonstrate_route_gap(repo, base_ref, old_head_ref, new_head_ref, *, issue="patch-1", author="worker-a", reviewer="reviewer-1", access_boundary="synthetic/repo"):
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

    # Unbound route.py reusing logical label 'r1' after a force-push / repair:
    route_mod = _load_route_module()
    unbound_events = [
        {"id": "u1", "minute": 0, "issue": issue, "kind": "started", "author": author, "revision": "r1"},
        {"id": "u2", "minute": 1, "issue": issue, "kind": "passed", "revision": "r1"},
        {"id": "u3", "minute": 2, "issue": issue, "kind": "review", "reviewer": reviewer, "revision": "r1"},
    ]
    unbound_routed = route_mod.route(unbound_events)

    # Bound verification against new_head_ref:
    report = verify_binding(
        repo,
        base_ref,
        new_head_ref,
        reviews=[old_review],
        deterministic_evidence=[old_check],
        access_boundary=access_boundary,
        authors=[author],
    )
    bound_routed = evaluate_for_route(issue, author, report)
    return {
        "unbound_route_recommendation": unbound_routed["issues"][issue]["recommendation"],
        "bound_route_recommendation": bound_routed["route_recommendation"],
        "verification": report,
    }
