"""Bridge existing review/route.py and review/composition/compose.py interfaces.

Consumes review/route.py read-only without modifying any shared files or schemas.
"""

from hashlib import sha256
import importlib.util
import json
from pathlib import Path
from urllib.parse import quote, unquote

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
            # Sequential rereads detect changed tips but cannot provide an atomic snapshot.
            for name_check, expected_oid in revisions.items():
                if ctx.resolve_local_branch(name_check) != expected_oid:
                    raise GitUnavailable(
                        "moving_refs",
                        f"composition branch ref {name_check!r} moved during capture",
                    )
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
    """Build revision token pinned to boundary, base, head, candidate_tree, and review input digests.

    Checks-only inputs (applies_to='checks') and the applies_to scope label itself are excluded
    so checks-only or scope-only ('review' <-> 'all') changes with identical digests do not
    manufacture an extra independent review round.
    """
    bnd = quote(target["access_boundary"], safe="")
    rev_id = f"bnd={bnd}:{target['base']}:{target['head']}:{target['candidate_tree']}"
    review_digests = {
        name: spec["sha256"]
        for name, spec in (target.get("generated_inputs") or {}).items()
        if spec.get("applies_to") in ("all", "review")
    }
    if review_digests:
        inputs_digest = sha256(
            json.dumps(review_digests, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        rev_id = f"{rev_id}:inputs={inputs_digest}"
    return rev_id


def _strip_occurrence(rev_id):
    return rev_id.split("#occ=", 1)[0]


def _event_provenance(ev):
    """Check all boundary representations and decode the source of a projected review."""
    if not isinstance(ev, dict):
        raise ValueError("each prior_events entry must be a JSON object")
    found = set()
    for key in ("access_boundary", "x_access_boundary"):
        if key in ev:
            val = ev.get(key)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"invalid {key!r} in prior_events")
            found.add(val)

    rev = ev.get("revision")
    if isinstance(rev, str) and rev.startswith("bnd="):
        encoded = rev[4:].split(":", 1)[0]
        if not encoded:
            raise ValueError("malformed bnd= revision token in prior_events")
        found.add(unquote(encoded))

    eid = ev.get("id")
    if not isinstance(eid, str) or not eid.startswith("rb-"):
        return found, None

    # The revision contains its own encoded boundary. Compare the complete encoded
    # coordinates before trusting the source ID for dismissal processing.
    parts = eid.split(":")
    kind = ev.get("kind")
    if (not isinstance(rev, str) or not rev.startswith("bnd=") or ":" not in rev
            or parts[1:4] != [rev.split(":", 1)[0], quote(ev["issue"], safe=""), quote(rev, safe="")]):
        raise ValueError(f"inconsistent projected event coordinates in prior_events: {eid!r}")
    if (parts[0], kind) in (("rb-start", "started"), ("rb-revise", "revised")) and len(parts) == 4:
        return found, None
    if (parts[0] == "rb-check" and len(parts) == 6 and parts[4].isdigit()
            and parts[5] == kind and kind in ("passed", "failed")):
        return found, None
    if parts[0] == "rb-review" and kind == "review" and len(parts) == 5:
        source = unquote(parts[4], errors="strict")
        if source.strip() and quote(source, safe="") == parts[4]:
            return found, source
    raise ValueError(f"malformed projected event id in prior_events: {eid!r}")


def _review_payload_signature(event):
    return (
        event.get("reviewer"),
        event.get("revision"),
        event.get("verdict"),
        event.get("findings") or [],
        event.get("fixed") or [],
        event.get("unmatched_fixed") or [],
    )


def evaluate_for_route(
    issue,
    author,
    verification_report,
    *,
    prior_events,
    legacy_history_boundary=None,
    limit=5,
):
    """Project verified current evidence onto existing review/route.py history and run its router.

    - Requires an independently established target access_boundary and validates all boundary
      representations in prior_events for consistency (rejecting foreign-issue events, mixed
      boundaries, and unattributed legacy history unless ``legacy_history_boundary`` matches).
    - Persists dismissals and revokes 'fixed' clearances even when Git is temporarily unavailable.
    - Detects conflicting reuse of immutable review artifact IDs during replay.
    - Handles unknown 'fixed' finding references gracefully as incomplete history.
    - Distinguishes missing/pending checks from a stale prior failure on the same revision
      while preserving genuine unresolved findings and adjudication limits.
    """
    if not isinstance(prior_events, (list, tuple)):
        raise ValueError(
            "prior_events must be a list of existing review/route.py events (use [] for a new issue)"
        )

    target = verification_report["target"]
    access_boundary = target.get("access_boundary")
    if not isinstance(access_boundary, str) or not access_boundary.strip():
        if prior_events:
            raise ValueError("cannot attribute prior_events without a target access_boundary")
        return {
            "issue": issue,
            "bound_revision_id": None,
            "history_preserved": True,
            "route_recommendation": "supply missing data",
            "route_reason": "missing target access_boundary",
            "binding_override_reason": "missing target access_boundary",
            "revoked_clearance_reviews": [],
            "unknown_fixed_findings": [],
            "events": [],
            "raw_route_output": None,
            "raw_route_output_overridden": True,
        }

    dismissed_ids = set(verification_report.get("dismissed_review_ids") or ()) | {
        rev["id"] for rev in verification_report["reviews"] if rev.get("status") == "dismissed"
    }
    # Validate the entire history before applying any dismissal, including on Git outages.
    history = []
    for raw_ev in prior_events:
        if not isinstance(raw_ev, dict):
            raise ValueError("each prior_events entry must be a JSON object")
        if raw_ev.get("issue") != issue:
            raise ValueError(
                f"prior_events contains foreign issue {raw_ev.get('issue')!r}; expected {issue!r}"
            )
        boundaries, source = _event_provenance(raw_ev)
        if len(boundaries) > 1:
            raise ValueError("prior_events contains inconsistent access_boundary representations")
        if not boundaries:
            if legacy_history_boundary != access_boundary:
                raise ValueError(
                    "legacy prior_events lack access_boundary attribution; "
                    "pass legacy_history_boundary matching target access_boundary"
                )
        else:
            (ev_boundary,) = tuple(boundaries)
            if ev_boundary != access_boundary:
                raise ValueError(
                    f"prior_events belong to access_boundary {ev_boundary!r}, "
                    f"expected {access_boundary!r}"
                )

        if raw_ev.get("kind") == "started" and "rb_dismissed_review_ids" in raw_ev:
            recorded = raw_ev["rb_dismissed_review_ids"]
            if not isinstance(recorded, list) or any(
                not isinstance(item, str) or not item.strip() for item in recorded
            ):
                raise ValueError("invalid rb_dismissed_review_ids in prior_events")
            dismissed_ids.update(recorded)
        if source is not None and raw_ev.get("dismissed") is True:
            dismissed_ids.add(source)
        history.append((raw_ev, source))

    # An approval can be dismissed before its first projection. Keep those
    # tombstones on the issue start without manufacturing a review round.
    unseen_dismissals = sorted(dismissed_ids.difference(source for _, source in history))
    # Process independently established dismissals BEFORE checking Git availability so
    # persisted events never retain a revoked 'fixed' clearance across a Git outage.
    events = []
    revoked_clearance_reviews = []
    for raw_ev, src_review_id in history:
        ev = dict(raw_ev)
        if ev.get("kind") == "started" and unseen_dismissals:
            ev["rb_dismissed_review_ids"] = unseen_dismissals
        if src_review_id in dismissed_ids:
            # Retain the round and any findings, but never count the approval again.
            ev["dismissed"] = True
            if ev.pop("fixed", None) and src_review_id not in revoked_clearance_reviews:
                revoked_clearance_reviews.append(src_review_id)
        events.append(ev)

    if verification_report["git_status"] != "ok":
        return {
            "issue": issue,
            "bound_revision_id": None,
            "history_preserved": True,
            "route_recommendation": verification_report["recommendation"],
            "route_reason": "target Git state unavailable or conflicted",
            "binding_override_reason": "target Git state unavailable or conflicted",
            "revoked_clearance_reviews": revoked_clearance_reviews,
            "unknown_fixed_findings": [],
            "events": events,
            "raw_route_output": None,
            "raw_route_output_overridden": True,
        }

    events_by_id = {ev["id"]: ev for ev in events if isinstance(ev, dict) and "id" in ev}
    seen_ids = set(events_by_id)
    minute = max((ev.get("minute", 0) for ev in events if isinstance(ev, dict)), default=0)

    prior_revs = [
        ev["revision"] for ev in events
        if ev.get("kind") in ("started", "revised") and "revision" in ev
    ]

    bnd_part = "bnd=" + quote(access_boundary, safe="")
    issue_enc = quote(issue, safe="")
    base_token = _bound_revision_token(target)
    if not prior_revs:
        active_rev_id = base_token
        rev_enc = quote(active_rev_id, safe="")
        start_id = f"rb-start:{bnd_part}:{issue_enc}:{rev_enc}"
        if start_id not in seen_ids:
            start_ev = {
                "id": start_id,
                "minute": minute,
                "issue": issue,
                "kind": "started",
                "author": author,
                "revision": active_rev_id,
            }
            if unseen_dismissals:
                start_ev["rb_dismissed_review_ids"] = unseen_dismissals
            events.append(start_ev)
            events_by_id[start_id] = start_ev
            seen_ids.add(start_id)
            minute += 1
    elif _strip_occurrence(prior_revs[-1]) == base_token:
        active_rev_id = prior_revs[-1]
        rev_enc = quote(active_rev_id, safe="")
    else:
        prior_count = sum(1 for r in prior_revs if _strip_occurrence(r) == base_token)
        active_rev_id = base_token if prior_count == 0 else f"{base_token}#occ={prior_count + 1}"
        rev_enc = quote(active_rev_id, safe="")
        revise_id = f"rb-revise:{bnd_part}:{issue_enc}:{rev_enc}"
        if revise_id not in seen_ids:
            minute += 1
            revise_ev = {
                "id": revise_id,
                "minute": minute,
                "issue": issue,
                "kind": "revised",
                "author": author,
                "revision": active_rev_id,
            }
            events.append(revise_ev)
            events_by_id[revise_id] = revise_ev
            seen_ids.add(revise_id)
            minute += 1

    # Emit check outcome transitions idempotently while allowing passed -> failed -> passed recovery.
    det_status = verification_report["deterministic_status"]
    if det_status in ("negative", "current"):
        check_kind = "failed" if det_status == "negative" else "passed"
        checks_on_rev = [
            ev for ev in events
            if ev.get("revision") == active_rev_id and ev.get("kind") in ("passed", "failed")
        ]
        if not checks_on_rev or checks_on_rev[-1]["kind"] != check_kind:
            seq = len(checks_on_rev) + 1
            check_id = f"rb-check:{bnd_part}:{issue_enc}:{rev_enc}:{seq}:{check_kind}"
            while check_id in seen_ids:
                seq += 1
                check_id = f"rb-check:{bnd_part}:{issue_enc}:{rev_enc}:{seq}:{check_kind}"
            minute += 1
            chk_ev = {
                "id": check_id,
                "minute": minute,
                "issue": issue,
                "kind": check_kind,
                "revision": active_rev_id,
            }
            events.append(chk_ev)
            events_by_id[check_id] = chk_ev
            seen_ids.add(check_id)

    # Track known finding IDs in history so clearances referencing missing findings do not crash route.py.
    known_finding_ids = set()
    for ev in events:
        if ev.get("kind") == "review":
            for item in ev.get("findings") or ():
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    known_finding_ids.add(item["id"])

    unknown_fixed_findings = set()
    allow_positive_reviews = verification_report["review_status"] in ("current", "negative")
    has_active_approval = False
    for rev in verification_report["reviews"]:
        if rev["id"] in dismissed_ids:
            continue
        negative = rev["status"] == "current_negative"
        if not negative and not (rev["status"] == "current_positive" and allow_positive_reviews):
            continue
        ev_id = f"rb-review:{bnd_part}:{issue_enc}:{rev_enc}:{quote(rev['id'], safe='')}"
        findings = list(rev.get("findings") or ())
        fixed = list(rev.get("fixed") or ())
        if negative and not rev["blocking_finding_ids"]:
            # route.py only blocks on in-scope non-nits. Preserve the verdict as well.
            blocker_id = f"review-{rev['id']}-changes-requested"
            occupied = {item["id"] for item in findings + fixed}
            while blocker_id in occupied:
                blocker_id += "-verdict"
            findings.append({
                "id": blocker_id,
                "severity": "blocker",
                "scope": "in",
                "claim": "Current bound review requested changes",
            })
        candidate = {
            "id": ev_id,
            "minute": minute + 1,
            "issue": issue,
            "kind": "review",
            "reviewer": rev["reviewer"],
            "revision": active_rev_id,
            "verdict": rev["verdict"],
            "findings": findings,
        }

        # Missing context invalidates this clearance only. Never drop a negative
        # review or pass unknown finding IDs to route.py, even on a mixed review.
        # Replay a clearance against the context at its original position, even
        # when a later event has since introduced the missing finding.
        previous = events_by_id.get(ev_id, {})
        unavailable = {item["id"] for item in previous.get("unmatched_fixed", ())}
        unavailable.update(item["id"] for item in fixed if item["id"] not in known_finding_ids)
        unmatched = [item for item in fixed if item["id"] in unavailable]
        if unmatched:
            unknown_fixed_findings.update(item["id"] for item in unmatched)
            candidate["unmatched_fixed"] = unmatched
            fixed = [item for item in fixed if item["id"] not in unavailable]
        if fixed:
            candidate["fixed"] = fixed
        if not negative and not unmatched:
            has_active_approval = True

        if previous:
            if _review_payload_signature(previous) != _review_payload_signature(candidate):
                raise ValueError(
                    f"conflicting review artifact content for id {rev['id']!r} on revision {active_rev_id}"
                )
            continue
        if unmatched and not negative:
            continue

        minute += 1
        candidate["minute"] = minute
        events.append(candidate)
        events_by_id[ev_id] = candidate
        seen_ids.add(ev_id)
        for item in candidate.get("findings") or ():
            known_finding_ids.add(item["id"])

    missing_list = sorted(unknown_fixed_findings)
    if missing_list and verification_report["overall_status"] != "negative":
        reason = (
            "review clearance references finding IDs absent from prior_events: "
            + ", ".join(missing_list)
        )
        return {
            "issue": issue,
            "bound_revision_id": active_rev_id,
            "history_preserved": True,
            "route_recommendation": "supply missing data",
            "route_reason": reason,
            "binding_override_reason": reason,
            "revoked_clearance_reviews": revoked_clearance_reviews,
            "unknown_fixed_findings": missing_list,
            "events": events,
            "raw_route_output": None,
            "raw_route_output_overridden": True,
        }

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
    elif recommendation == "operator decision" and not has_active_approval:
        # route.py counts historical rounds, including dismissed approvals. A cached
        # report can still label a revoked approval current if it lacks the dismissal.
        recommendation = "review"
        binding_override_reason = "no current approval remains after recorded dismissals"
        reason = binding_override_reason
    elif (
        recommendation == "fix"
        and issue_summary["checks"] == "failed"
        and not issue_summary["unresolved"]
        and verification_report["deterministic_status"] not in ("negative", "current")
        and verification_report["review_status"] != "negative"
    ):
        # route.py has no 'pending'/'missing' check event to clear a prior same-revision failure.
        # When no unresolved findings exist and current checks are missing/refresh_required, do not
        # conflate unavailable current evidence with a current negative result.
        recommendation = verification_report["recommendation"]
        binding_override_reason = (
            f"current deterministic_status is {verification_report['deterministic_status']}; "
            "prior failed check on this revision does not establish a current negative result"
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
        "unknown_fixed_findings": missing_list,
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
