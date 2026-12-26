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
_RESERVED_COMPOSE_EXITS = (124, 126, 127)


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
    """Hash the exact base branch, ordered composed branches, and distinct pinned OIDs."""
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
    if len(set(pinned.values())) != len(ordered_names):
        raise ValueError("composition base and branches must have distinct commit OIDs")

    payload = {
        "base": base_branch,
        "branches": list(branches),
        "revisions": pinned,
    }
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def capture_composition_input(repo, base_branch, branches, *, name="composition-check"):
    """Resolve current local non-symbolic branch tips in repo into a generated_input map.

    Matches review/composition/compose.py by resolving strictly under refs/heads/,
    rejecting symbolic branches, and requiring distinct tips.
    """
    if not isinstance(base_branch, str) or not base_branch.strip():
        raise ValueError("base_branch must be a non-empty string")
    if not isinstance(branches, (list, tuple)) or len(branches) < 2:
        raise ValueError("branches must be an ordered list of at least two branch names")
    try:
        with ReadOnlyGitContext(repo) as ctx:
            revisions = {base_branch: ctx.resolve_local_branch(base_branch)}
            for branch in branches:
                revisions[branch] = ctx.resolve_local_branch(branch)
    except GitUnavailable as exc:
        raise ValueError(f"cannot capture composition input: {exc.detail}") from exc
    digest = composition_manifest_digest(base_branch, branches, revisions)
    return {f"compose_manifest:{name}": {"sha256": digest, "applies_to": "checks"}}


def _validate_compose_status_contract(compose_report, branches):
    """Validate compose_report status and exit/at/reason fields against compose.py's contract."""
    status = compose_report.get("status")
    exit_code = compose_report.get("exit")
    at_branch = compose_report.get("at")
    reason = compose_report.get("reason")

    if status == "clean":
        if type(exit_code) is not int or exit_code != 0:
            raise ValueError("clean composition report must have integer exit == 0")
        if at_branch is not None:
            raise ValueError("clean composition report must not set 'at'")
        return "passed"
    if status == "failed":
        if type(exit_code) is not int or exit_code <= 0 or exit_code in _RESERVED_COMPOSE_EXITS:
            raise ValueError("failed composition report must have positive non-reserved integer exit")
        return "failed"
    if status == "conflict":
        if not isinstance(at_branch, str) or at_branch not in branches:
            raise ValueError("conflict composition report must name a branch in 'at'")
        if exit_code is not None:
            raise ValueError("conflict composition report must not set 'exit'")
        return "failed"
    if status == "inconclusive":
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("inconclusive composition report must provide a non-empty 'reason'")
        return "inconclusive"
    raise ValueError(f"unsupported composition report status: {status!r}")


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

    Validates compose.py's output contract (including exit codes), verifies every pinned branch
    commit exists in ``repo``, derives candidate_tree independently, requires an explicit bool
    ``deterministic`` declaration, and binds the full ordered composition manifest digest.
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

    outcome = _validate_compose_status_contract(compose_report, branches)
    manifest_digest = composition_manifest_digest(base_branch, branches, revisions)
    base_oid = revisions[base_branch]
    head_oid = revisions[head_branch]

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


def _bound_revision_token(target):
    rev_id = f"{target['base']}:{target['head']}:{target['candidate_tree']}"
    if target["generated_inputs"]:
        inputs_digest = sha256(
            json.dumps(target["generated_inputs"], sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        rev_id = f"{rev_id}:inputs={inputs_digest}"
    return rev_id


def _strip_occurrence(rev_id):
    return rev_id.split("#occ=", 1)[0]


def _review_event_source_id(event_id, issue):
    """Extract source review artifact ID from a projected rb-review event ID, or None."""
    if not isinstance(event_id, str):
        return None
    prefix = f"rb-review:{issue}:"
    if not event_id.startswith(prefix):
        return None
    rest = event_id[len(prefix):]
    if "::" not in rest:
        return None
    _, review_id = rest.rsplit("::", 1)
    return review_id or None


def evaluate_for_route(issue, author, verification_report, *, prior_events, limit=5):
    """Project verified current evidence onto existing review/route.py history and run its router.

    - Preserves prior route.py events (unresolved findings, review rounds, adjudications).
    - Idempotent across repeated evaluations of the same report via stable provenance event IDs.
    - Supports returning to an earlier revision coordinate (A -> B -> A) via occurrence tokens.
    - Revokes 'fixed' clearances from any previously projected review now marked dismissed.
    - Exposes a single authoritative ``route_recommendation``; raw router output is labeled
      ``raw_route_output`` with ``raw_route_output_overridden`` when binding overrides it.
    """
    if not isinstance(prior_events, (list, tuple)):
        raise ValueError(
            "prior_events must be a list of existing review/route.py events (use [] for a new issue)"
        )

    target = verification_report["target"]
    if verification_report["git_status"] != "ok":
        return {
            "issue": issue,
            "bound_revision_id": None,
            "history_preserved": True,
            "route_recommendation": verification_report["recommendation"],
            "route_reason": "target Git state unavailable or conflicted",
            "binding_override_reason": "target Git state unavailable or conflicted",
            "revoked_clearance_reviews": [],
            "events": [dict(ev) for ev in prior_events],
            "raw_route_output": None,
            "raw_route_output_overridden": True,
        }

    dismissed_ids = {
        rev["id"] for rev in verification_report["reviews"] if rev.get("status") == "dismissed"
    }

    # Reconstruct prior events, revoking 'fixed' clearances from any dismissed review artifact
    # while preserving its review-round count and reported findings.
    events = []
    revoked_clearance_reviews = []
    for raw_ev in prior_events:
        ev = dict(raw_ev)
        src_review_id = _review_event_source_id(ev.get("id"), issue)
        if src_review_id in dismissed_ids and ev.get("kind") == "review" and ev.get("fixed"):
            ev.pop("fixed", None)
            if src_review_id not in revoked_clearance_reviews:
                revoked_clearance_reviews.append(src_review_id)
        events.append(ev)

    seen_ids = {ev.get("id") for ev in events if isinstance(ev, dict)}
    minute = max((ev.get("minute", 0) for ev in events if isinstance(ev, dict)), default=0)

    issue_events = [ev for ev in events if isinstance(ev, dict) and ev.get("issue") == issue]
    prior_revs = [
        ev["revision"] for ev in issue_events
        if ev.get("kind") in ("started", "revised") and "revision" in ev
    ]

    base_token = _bound_revision_token(target)
    if not prior_revs:
        active_rev_id = base_token
        start_id = f"rb-start:{issue}:{active_rev_id}"
        if start_id not in seen_ids:
            events.append({
                "id": start_id,
                "minute": minute,
                "issue": issue,
                "kind": "started",
                "author": author,
                "revision": active_rev_id,
            })
            seen_ids.add(start_id)
            minute += 1
    elif _strip_occurrence(prior_revs[-1]) == base_token:
        # Same active revision coordinate -> reuse existing occurrence ID for idempotency.
        active_rev_id = prior_revs[-1]
    else:
        prior_count = sum(1 for r in prior_revs if _strip_occurrence(r) == base_token)
        active_rev_id = base_token if prior_count == 0 else f"{base_token}#occ={prior_count + 1}"
        revise_id = f"rb-revise:{issue}:{active_rev_id}"
        if revise_id not in seen_ids:
            minute += 1
            events.append({
                "id": revise_id,
                "minute": minute,
                "issue": issue,
                "kind": "revised",
                "author": author,
                "revision": active_rev_id,
            })
            seen_ids.add(revise_id)
            minute += 1

    # Emit check outcome for the bound revision only when verified, idempotently.
    det_status = verification_report["deterministic_status"]
    if det_status in ("negative", "current"):
        check_kind = "failed" if det_status == "negative" else "passed"
        check_id = f"rb-check:{issue}:{active_rev_id}:{check_kind}"
        if check_id not in seen_ids:
            minute += 1
            events.append({
                "id": check_id,
                "minute": minute,
                "issue": issue,
                "kind": check_kind,
                "revision": active_rev_id,
            })
            seen_ids.add(check_id)

    # Emit current bound reviews idempotently using stable provenance event IDs.
    allow_positive_reviews = verification_report["review_status"] in ("current", "negative")
    for rev in verification_report["reviews"]:
        ev_id = f"rb-review:{issue}:{active_rev_id}::{rev['id']}"
        if ev_id in seen_ids:
            continue
        if rev["status"] == "current_positive" and allow_positive_reviews:
            minute += 1
            event = {
                "id": ev_id,
                "minute": minute,
                "issue": issue,
                "kind": "review",
                "reviewer": rev["reviewer"],
                "revision": active_rev_id,
                "findings": list(rev["findings"]) if rev.get("findings") else [],
            }
            if rev.get("fixed"):
                event["fixed"] = list(rev["fixed"])
            events.append(event)
            seen_ids.add(ev_id)
        elif rev["status"] == "current_negative":
            minute += 1
            findings = list(rev["findings"]) if rev.get("findings") else [{
                "id": f"review-{rev['id']}-changes-requested",
                "severity": "blocker",
                "scope": "in",
                "claim": "Current bound review requested changes",
            }]
            event = {
                "id": ev_id,
                "minute": minute,
                "issue": issue,
                "kind": "review",
                "reviewer": rev["reviewer"],
                "revision": active_rev_id,
                "findings": findings,
            }
            if rev.get("fixed"):
                event["fixed"] = list(rev["fixed"])
            events.append(event)
            seen_ids.add(ev_id)

    route_mod = _load_route_module()
    raw_routed = route_mod.route(events, limit=limit)
    issue_summary = raw_routed["issues"][issue]
    recommendation = issue_summary["recommendation"]
    reason = issue_summary["reason"]
    binding_override_reason = None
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
        "bound_revision_id": active_rev_id,
        "history_preserved": True,
        "route_recommendation": recommendation,
        "route_reason": reason,
        "binding_override_reason": binding_override_reason,
        "revoked_clearance_reviews": revoked_clearance_reviews,
        "events": events,
        "raw_route_output": raw_routed,
        "raw_route_output_overridden": binding_override_reason is not None,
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
