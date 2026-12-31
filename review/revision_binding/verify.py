"""Verify review and deterministic check artifacts against exact Git revision bindings.

This module is strictly read-only and advisory: it never approves, merges, or modifies
Git refs, configuration, or branch protection.
"""

from .git_snapshot import GitUnavailable, ReadOnlyGitContext, valid_oid
from .inputs import normalize_generated_inputs

REVIEW_VERDICTS = ("approved", "clean", "changes_requested", "commented")
POSITIVE_VERDICTS = ("approved", "clean")
FINDING_SEVERITIES = ("nit", "should-fix", "blocker")
FINDING_SCOPES = ("in", "out")
CHECK_OUTCOMES = ("passed", "failed", "inconclusive", "missing", "pending", "unknown")
CHECK_SCOPES = ("candidate_tree", "revision", "head_tree")


def _nonempty_str(value):
    return isinstance(value, str) and bool(value.strip())


def _identity(value):
    return value.strip().casefold()


def _boundary_check(artifact, target_boundary):
    """Require an independently established target boundary matching the artifact boundary."""
    if target_boundary is None:
        return "missing_data", "missing_target_access_boundary"
    art_boundary = artifact.get("access_boundary")
    if art_boundary is None:
        return "missing_data", "missing_access_boundary"
    if not _nonempty_str(art_boundary):
        return "missing_data", "invalid_access_boundary"
    if art_boundary != target_boundary:
        return "boundary_rejected", "access_boundary_mismatch"
    return None


def _applicable_target_inputs(target_inputs, artifact_kind):
    """Return current target inputs that apply to this artifact kind ('review' or 'checks')."""
    return {
        name: spec["sha256"]
        for name, spec in target_inputs.items()
        if spec["applies_to"] in ("all", artifact_kind)
    }


def _compare_generated_inputs(artifact, target_inputs, artifact_kind):
    """Compare artifact generated_inputs against current target generated_inputs.

    Missing current observations always surface status='missing_data' while still
    preserving any changed/unbound input lists and reasons.
    """
    applicable = _applicable_target_inputs(target_inputs, artifact_kind)
    raw = artifact.get("generated_inputs")
    if raw is None:
        if applicable:
            return {
                "status": "missing_data",
                "changed": [],
                "unbound": sorted(applicable),
                "missing_current": [],
                "reasons": ["missing_artifact_generated_inputs"],
            }
        return {
            "status": "match",
            "changed": [],
            "unbound": [],
            "missing_current": [],
            "reasons": [],
        }

    try:
        bound = normalize_generated_inputs(raw, allow_scope=False)
    except ValueError:
        return {
            "status": "missing_data",
            "changed": [],
            "unbound": [],
            "missing_current": [],
            "reasons": ["invalid_artifact_generated_inputs"],
        }

    changed = []
    missing_current = []
    unbound = []
    for name, expected_sha in sorted(bound.items()):
        if name not in target_inputs:
            missing_current.append(name)
        elif target_inputs[name]["sha256"] != expected_sha:
            changed.append(name)
    for name in sorted(applicable):
        if name not in bound:
            unbound.append(name)

    reasons = []
    if changed:
        reasons.append("generated_input_changed")
    if unbound:
        reasons.append("generated_input_unbound")
    if missing_current:
        reasons.append("missing_current_generated_input")

    if missing_current or unbound:
        status = "missing_data"
    elif changed:
        status = "stale"
    else:
        status = "match"
    return {
        "status": status,
        "changed": changed,
        "unbound": unbound,
        "missing_current": missing_current,
        "reasons": reasons,
    }


def _validate_evidence(ev, *, required):
    if ev is None:
        return not required
    if not isinstance(ev, dict):
        return False
    return _nonempty_str(ev.get("command")) and _nonempty_str(ev.get("observed"))


def _validate_review_findings(artifact):
    """Validate optional findings and fixed lists against the review/route.py schema.

    Returns (findings_list_or_None, fixed_list_or_None, blocking_ids, error_reasons).
    """
    errors = []
    findings = None
    fixed = None
    finding_ids = set()
    blocking_ids = []

    if "findings" in artifact:
        raw_findings = artifact["findings"]
        if not isinstance(raw_findings, list):
            errors.append("invalid_findings")
        else:
            valid_list = []
            for item in raw_findings:
                if not isinstance(item, dict):
                    errors.append("invalid_findings")
                    break
                fid = item.get("id")
                sev = item.get("severity")
                scope = item.get("scope")
                claim = item.get("claim")
                if (
                    not _nonempty_str(fid)
                    or fid in finding_ids
                    or sev not in FINDING_SEVERITIES
                    or scope not in FINDING_SCOPES
                    or not _nonempty_str(claim)
                    or not _validate_evidence(item.get("evidence"), required=False)
                ):
                    errors.append("invalid_findings")
                    break
                finding_ids.add(fid)
                if scope == "in" and sev in ("should-fix", "blocker"):
                    blocking_ids.append(fid)
                valid_list.append(item)
            else:
                findings = valid_list

    if "fixed" in artifact:
        raw_fixed = artifact["fixed"]
        if not isinstance(raw_fixed, list):
            errors.append("invalid_fixed")
        else:
            fixed_ids = set()
            valid_fixed = []
            for item in raw_fixed:
                if not isinstance(item, dict):
                    errors.append("invalid_fixed")
                    break
                fid = item.get("id")
                if (
                    not _nonempty_str(fid)
                    or fid in fixed_ids
                    or fid in finding_ids
                    or not _validate_evidence(item.get("evidence"), required=True)
                ):
                    errors.append("invalid_fixed")
                    break
                fixed_ids.add(fid)
                valid_fixed.append(item)
            else:
                fixed = valid_fixed

    return findings, fixed, blocking_ids, errors


def _collect_dismissals(dismissals, target_boundary):
    """Index boundary-verified dismissal records by review_id.

    Foreign-boundary dismissals are rejected into ``boundary_rejected`` and never
    suppress local reviews. Dismissals lacking an access_boundary (or when target_boundary
    is absent) are recorded in ``missing_data`` and never suppress local negative reviews.
    """
    if not isinstance(dismissals, (list, tuple)):
        raise ValueError("dismissals must be a list")
    active = {}
    boundary_rejected = []
    missing_data = []
    seen_all = set()
    for entry in dismissals:
        if not isinstance(entry, dict) or not _nonempty_str(entry.get("review_id")):
            raise ValueError("each dismissal must be an object with non-empty 'review_id'")
        review_id = entry["review_id"]
        if review_id in seen_all:
            raise ValueError(f"duplicate dismissal for review_id {review_id!r}")
        seen_all.add(review_id)
        boundary_err = _boundary_check(entry, target_boundary)
        if boundary_err is not None:
            status, reason = boundary_err
            record = {"review_id": review_id, "reasons": [reason]}
            if status == "boundary_rejected":
                boundary_rejected.append(record)
            else:
                missing_data.append(record)
            continue
        active[review_id] = {
            "by": entry.get("by") if _nonempty_str(entry.get("by")) else None,
            "reason": entry.get("reason") if _nonempty_str(entry.get("reason")) else "dismissed",
            "access_boundary": target_boundary,
        }
    return active, boundary_rejected, missing_data


def _safe_diff_tree_paths(ctx, tree_a, tree_b):
    try:
        return ctx.diff_tree_paths(tree_a, tree_b), None
    except GitUnavailable as exc:
        return None, exc.code


def _compute_git_changes(ctx, target, reviewed_base, reviewed_head, reviewed_candidate_tree):
    """Describe exactly what changed in Git since an artifact's recorded coordinates.

    Isolates historical diff failures (e.g. diff_too_large) per artifact instead of
    aborting the overall verification pass.
    """
    object_format = target["object_format"]
    base_changed = reviewed_base != target["base"] if reviewed_base is not None else None
    head_changed = reviewed_head != target["head"] if reviewed_head is not None else None
    candidate_tree_changed = (
        reviewed_candidate_tree != target["candidate_tree"]
        if reviewed_candidate_tree is not None and target["candidate_tree"] is not None
        else None
    )

    base_relation = None
    reviewed_base_in_repo = None
    if reviewed_base is not None and valid_oid(reviewed_base, object_format):
        try:
            base_relation, reviewed_base_in_repo = ctx.classify_commit_change(
                reviewed_base, target["base"]
            )
        except GitUnavailable:
            base_relation, reviewed_base_in_repo = "classification_unavailable", None

    head_relation = None
    reviewed_head_in_repo = None
    if reviewed_head is not None and valid_oid(reviewed_head, object_format):
        try:
            head_relation, reviewed_head_in_repo = ctx.classify_commit_change(
                reviewed_head, target["head"]
            )
        except GitUnavailable:
            head_relation, reviewed_head_in_repo = "classification_unavailable", None

    base_changed_paths = None
    if base_changed is False:
        base_changed_paths = []
    elif base_changed and reviewed_base_in_repo:
        try:
            old_base_tree = ctx.tree_of(reviewed_base)
            base_changed_paths, _ = _safe_diff_tree_paths(ctx, old_base_tree, target["base_tree"])
        except GitUnavailable:
            base_changed_paths = None

    reconstructed_match = None
    changed_paths_since = None
    diff_unavailable_reason = None

    if target["candidate_tree"] is not None and reviewed_candidate_tree is not None:
        if reviewed_candidate_tree == target["candidate_tree"]:
            changed_paths_since = []
        else:
            tree_available = ctx.tree_exists(reviewed_candidate_tree)
            if not tree_available and reviewed_base_in_repo and reviewed_head_in_repo:
                try:
                    m_status, reconstructed, _ = ctx.merge_tree(reviewed_base, reviewed_head)
                except GitUnavailable:
                    m_status, reconstructed = "unavailable", None
                if m_status == "ok" and reconstructed is not None:
                    reconstructed_match = reconstructed == reviewed_candidate_tree
                    if reconstructed_match:
                        tree_available = True
            if tree_available:
                changed_paths_since, diff_err = _safe_diff_tree_paths(
                    ctx, reviewed_candidate_tree, target["candidate_tree"]
                )
                if diff_err is not None:
                    diff_unavailable_reason = diff_err
            else:
                diff_unavailable_reason = (
                    "claimed_candidate_tree_does_not_match_reviewed_revisions"
                    if reconstructed_match is False
                    else "reviewed_tree_not_in_repo"
                )

        if (
            reconstructed_match is None
            and reviewed_base_in_repo
            and reviewed_head_in_repo
            and reviewed_base is not None
            and reviewed_head is not None
        ):
            try:
                m_status, reconstructed, _ = ctx.merge_tree(reviewed_base, reviewed_head)
                if m_status == "ok":
                    reconstructed_match = reconstructed == reviewed_candidate_tree
                elif m_status == "conflict":
                    reconstructed_match = False
            except GitUnavailable:
                reconstructed_match = None

    tree_repeated = bool(head_changed) and candidate_tree_changed is False
    return {
        "base_changed": base_changed,
        "base_relation": base_relation,
        "reviewed_base_in_repo": reviewed_base_in_repo,
        "base_changed_paths": base_changed_paths,
        "head_changed": head_changed,
        "head_relation": head_relation,
        "reviewed_head_in_repo": reviewed_head_in_repo,
        "candidate_tree_changed": candidate_tree_changed,
        "tree_repeated": tree_repeated,
        "changed_paths_since_review": changed_paths_since,
        "diff_unavailable_reason": diff_unavailable_reason,
        "claimed_tree_matches_revisions": reconstructed_match,
    }


def _evaluate_review(ctx, artifact, target, dismissal_map, author_ids, independence_verified):
    if not isinstance(artifact, dict):
        raise ValueError("each review artifact must be a JSON object")
    art_id = artifact.get("id")
    if not _nonempty_str(art_id):
        raise ValueError("each review artifact must have a non-empty 'id'")

    base_entry = {
        "id": art_id,
        "kind": artifact.get("kind", "review"),
        "reviewer": artifact.get("reviewer") if _nonempty_str(artifact.get("reviewer")) else None,
        "verdict": artifact.get("verdict"),
        "dismissed": False,
        "dismissal": None,
        "status": None,
        "counts_as_current": False,
        "must_repeat": True,
        "invalidation_reasons": [],
        "changes_since": None,
        "generated_inputs_check": None,
        "superseded_by": None,
        "findings": None,
        "fixed": None,
        "blocking_finding_ids": [],
    }

    boundary_err = _boundary_check(artifact, target["access_boundary"])
    if boundary_err is not None:
        base_entry["status"] = boundary_err[0]
        base_entry["invalidation_reasons"] = [boundary_err[1]]
        return base_entry

    if "dismissed" in artifact and type(artifact["dismissed"]) is not bool:
        base_entry["status"] = "missing_data"
        base_entry["invalidation_reasons"] = ["invalid_dismissed_flag"]
        return base_entry
    if "state" in artifact and artifact["state"] not in ("active", "dismissed"):
        base_entry["status"] = "missing_data"
        base_entry["invalidation_reasons"] = ["invalid_review_state"]
        return base_entry

    inline_dismissed = artifact.get("dismissed") is True or artifact.get("state") == "dismissed"
    external_dismissal = dismissal_map.get(art_id)
    if inline_dismissed or external_dismissal is not None:
        dismissal_detail = external_dismissal or {
            "by": artifact.get("dismissed_by") if _nonempty_str(artifact.get("dismissed_by")) else None,
            "reason": (
                artifact.get("dismissed_reason")
                if _nonempty_str(artifact.get("dismissed_reason"))
                else "dismissed"
            ),
        }
        base_entry["dismissed"] = True
        base_entry["dismissal"] = dismissal_detail
        base_entry["status"] = "dismissed"
        base_entry["invalidation_reasons"] = ["review_dismissed"]
        if (
            target["git_status"] == "ok"
            and valid_oid(artifact.get("base"), target["object_format"])
            and valid_oid(artifact.get("head"), target["object_format"])
            and valid_oid(artifact.get("candidate_tree"), target["object_format"])
        ):
            base_entry["changes_since"] = _compute_git_changes(
                ctx, target, artifact["base"], artifact["head"], artifact["candidate_tree"]
            )
        return base_entry

    if target["git_status"] == "missing_data":
        base_entry["status"] = "missing_data"
        base_entry["invalidation_reasons"] = [target.get("reason", "git_unavailable")]
        return base_entry

    if target["git_status"] == "conflict":
        base_entry["status"] = "stale"
        base_entry["invalidation_reasons"] = ["merge_conflict"]
        if (
            valid_oid(artifact.get("base"), target["object_format"])
            and valid_oid(artifact.get("head"), target["object_format"])
        ):
            base_entry["changes_since"] = _compute_git_changes(
                ctx, target, artifact["base"], artifact["head"], artifact.get("candidate_tree")
            )
        return base_entry

    fmt = target["object_format"]
    missing_reasons = []
    if not _nonempty_str(artifact.get("reviewer")):
        missing_reasons.append("missing_reviewer")
    verdict = artifact.get("verdict")
    if verdict not in REVIEW_VERDICTS:
        missing_reasons.append("missing_or_invalid_verdict")
    for field in ("base", "head", "candidate_tree"):
        val = artifact.get(field)
        if val is None:
            missing_reasons.append(f"missing_{field}")
        elif not valid_oid(val, fmt):
            missing_reasons.append(f"non_exact_{field}")

    findings, fixed, blocking_ids, finding_errors = _validate_review_findings(artifact)
    missing_reasons.extend(finding_errors)

    unresolved_explicit = None
    if "unresolved_findings" in artifact:
        uf = artifact["unresolved_findings"]
        if type(uf) is not int or uf < 0:
            missing_reasons.append("invalid_unresolved_findings")
        else:
            unresolved_explicit = uf

    if (
        findings is not None
        and unresolved_explicit is not None
        and unresolved_explicit != len(blocking_ids)
    ):
        missing_reasons.append("contradictory_unresolved_findings_count")

    if missing_reasons:
        base_entry["status"] = "missing_data"
        base_entry["invalidation_reasons"] = missing_reasons
        return base_entry

    base_entry["findings"] = findings
    base_entry["fixed"] = fixed
    base_entry["blocking_finding_ids"] = blocking_ids

    unresolved_count = max(len(blocking_ids), unresolved_explicit or 0)
    is_negative_review = verdict == "changes_requested" or unresolved_count > 0

    if _identity(artifact["reviewer"]) in author_ids and not is_negative_review:
        base_entry["status"] = "boundary_rejected"
        base_entry["invalidation_reasons"] = ["non_independent_reviewer"]
        return base_entry

    changes = _compute_git_changes(
        ctx, target, artifact["base"], artifact["head"], artifact["candidate_tree"]
    )
    inputs_check = _compare_generated_inputs(artifact, target["generated_inputs"], "review")
    base_entry["changes_since"] = changes
    base_entry["generated_inputs_check"] = inputs_check

    reasons = []
    if changes["claimed_tree_matches_revisions"] is False:
        reasons.append("candidate_tree_mismatch_for_claimed_revisions")
    if changes["base_changed"]:
        reasons.append("base_changed")
    if changes["head_changed"]:
        reasons.append("head_changed")
        if changes["head_relation"] in ("rewritten_or_diverged", "rewound"):
            reasons.append("head_rewritten")
    if changes["candidate_tree_changed"]:
        reasons.append("candidate_tree_changed")
    if changes["tree_repeated"]:
        reasons.append("repeated_tree_with_new_head")
    reasons.extend(inputs_check["reasons"])

    if inputs_check["status"] == "missing_data":
        base_entry["status"] = "missing_data"
        base_entry["invalidation_reasons"] = reasons
        return base_entry

    if (
        changes["claimed_tree_matches_revisions"] is False
        or changes["base_changed"]
        or changes["head_changed"]
        or changes["candidate_tree_changed"]
        or inputs_check["status"] == "stale"
    ):
        base_entry["status"] = "stale"
        base_entry["invalidation_reasons"] = reasons
        return base_entry

    if is_negative_review:
        base_entry["status"] = "current_negative"
        base_entry["counts_as_current"] = True
        base_entry["must_repeat"] = False
        neg_reasons = []
        if verdict in POSITIVE_VERDICTS and unresolved_count > 0:
            neg_reasons.append("blocking_findings_present")
        if _identity(artifact["reviewer"]) in author_ids:
            neg_reasons.append("non_independent_reviewer")
            # The router sees only one author per revision. A co-author may
            # report findings, but cannot independently verify a repair.
            base_entry["fixed"] = []
        base_entry["invalidation_reasons"] = neg_reasons
        return base_entry

    if verdict in POSITIVE_VERDICTS:
        if not independence_verified:
            base_entry["status"] = "missing_data"
            base_entry["counts_as_current"] = False
            base_entry["must_repeat"] = True
            base_entry["invalidation_reasons"] = ["missing_author_observations"]
            return base_entry
        base_entry["status"] = "current_positive"
        base_entry["counts_as_current"] = True
        base_entry["must_repeat"] = False
        base_entry["invalidation_reasons"] = []
        return base_entry

    base_entry["status"] = "current_non_approving"
    base_entry["counts_as_current"] = False
    base_entry["must_repeat"] = True
    base_entry["invalidation_reasons"] = ["non_approving_review_verdict"]
    return base_entry


def _evaluate_check(ctx, artifact, target):
    if not isinstance(artifact, dict):
        raise ValueError("each deterministic evidence artifact must be a JSON object")
    art_id = artifact.get("id")
    name = artifact.get("name")
    if not _nonempty_str(art_id) or not _nonempty_str(name):
        raise ValueError("each deterministic evidence artifact must have non-empty 'id' and 'name'")

    scope = artifact.get("binding_scope")
    deterministic = artifact.get("deterministic")
    outcome = artifact.get("outcome")

    entry = {
        "id": art_id,
        "name": name,
        "kind": artifact.get("kind", "deterministic_check"),
        "deterministic": deterministic is True,
        "binding_scope": scope,
        "outcome": outcome,
        "status": None,
        "remains_valid": False,
        "reusable": False,
        "reused_across_revision_change": False,
        "needs_refresh": True,
        "invalidation_reasons": [],
        "changes_since": None,
        "generated_inputs_check": None,
        "superseded_by": None,
    }

    boundary_err = _boundary_check(artifact, target["access_boundary"])
    if boundary_err is not None:
        entry["status"] = boundary_err[0]
        entry["invalidation_reasons"] = [boundary_err[1]]
        return entry

    if target["git_status"] == "missing_data":
        entry["status"] = "missing_data"
        entry["invalidation_reasons"] = [target.get("reason", "git_unavailable")]
        return entry

    if target["git_status"] == "conflict":
        entry["status"] = "stale"
        entry["invalidation_reasons"] = ["merge_conflict"]
        return entry

    if outcome not in CHECK_OUTCOMES:
        entry["status"] = "missing_data"
        entry["invalidation_reasons"] = ["missing_or_invalid_outcome"]
        return entry

    if outcome in ("inconclusive", "missing", "pending", "unknown"):
        entry["status"] = "missing_data"
        entry["invalidation_reasons"] = [f"check_outcome_{outcome}"]
        return entry

    if scope not in CHECK_SCOPES:
        entry["status"] = "missing_data"
        entry["invalidation_reasons"] = ["missing_or_invalid_binding_scope"]
        return entry

    if type(deterministic) is not bool:
        entry["status"] = "missing_data"
        entry["invalidation_reasons"] = ["missing_deterministic_flag"]
        return entry

    fmt = target["object_format"]
    scope_oids = {
        "candidate_tree": ("candidate_tree",),
        "revision": ("base", "head", "candidate_tree"),
        "head_tree": ("head_tree",),
    }[scope]
    if not deterministic:
        required_oids = tuple(dict.fromkeys(("base", "head", "candidate_tree", *scope_oids)))
    else:
        required_oids = scope_oids

    missing_reasons = []
    for field in required_oids:
        val = artifact.get(field)
        if val is None:
            missing_reasons.append(f"missing_{field}")
        elif not valid_oid(val, fmt):
            missing_reasons.append(f"non_exact_{field}")
    for opt_field in ("base", "head", "candidate_tree", "head_tree"):
        if opt_field not in required_oids and artifact.get(opt_field) is not None:
            if not valid_oid(artifact[opt_field], fmt):
                missing_reasons.append(f"non_exact_{opt_field}")

    if missing_reasons:
        entry["status"] = "missing_data"
        entry["invalidation_reasons"] = missing_reasons
        return entry

    reviewed_base = artifact.get("base")
    reviewed_head = artifact.get("head")
    reviewed_ctree = artifact.get("candidate_tree")
    changes = _compute_git_changes(ctx, target, reviewed_base, reviewed_head, reviewed_ctree)
    inputs_check = _compare_generated_inputs(artifact, target["generated_inputs"], "checks")
    entry["changes_since"] = changes
    entry["generated_inputs_check"] = inputs_check

    reasons = []
    if changes["claimed_tree_matches_revisions"] is False:
        reasons.append("candidate_tree_mismatch_for_claimed_revisions")

    if scope == "candidate_tree":
        if changes["candidate_tree_changed"]:
            reasons.append("candidate_tree_changed")
    elif scope == "revision":
        if changes["base_changed"]:
            reasons.append("base_changed")
        if changes["head_changed"]:
            reasons.append("head_changed")
            if changes["head_relation"] in ("rewritten_or_diverged", "rewound"):
                reasons.append("head_rewritten")
        if changes["candidate_tree_changed"]:
            reasons.append("candidate_tree_changed")
    elif scope == "head_tree":
        if reviewed_head is not None and ctx.commit_exists(reviewed_head):
            if ctx.tree_of(reviewed_head) != artifact["head_tree"]:
                reasons.append("head_tree_mismatch_for_claimed_head")
        if target["candidate_tree"] != target["head_tree"]:
            reasons.append("head_tree_does_not_match_candidate_tree")
        if artifact["head_tree"] != target["candidate_tree"]:
            reasons.append("candidate_tree_changed")

    if not deterministic:
        if changes["base_changed"] and "base_changed" not in reasons:
            reasons.append("base_changed")
        if changes["head_changed"] and "head_changed" not in reasons:
            reasons.append("head_changed")
        if changes["candidate_tree_changed"] and "candidate_tree_changed" not in reasons:
            reasons.append("candidate_tree_changed")
        if changes["base_changed"] or changes["head_changed"] or changes["candidate_tree_changed"]:
            reasons.append("non_deterministic_evidence")

    reasons.extend(inputs_check["reasons"])

    if inputs_check["status"] == "missing_data":
        entry["status"] = "missing_data"
        entry["invalidation_reasons"] = reasons
        return entry

    if reasons:
        entry["status"] = "stale"
        entry["invalidation_reasons"] = reasons
        return entry

    if not deterministic:
        entry["remains_valid"] = True
        entry["reusable"] = False
        entry["needs_refresh"] = False
        entry["status"] = "current_non_deterministic" if outcome == "passed" else "current_negative"
        return entry

    entry["remains_valid"] = True
    entry["reusable"] = True
    entry["needs_refresh"] = False
    if (
        scope in ("candidate_tree", "head_tree")
        and (changes["head_changed"] is True or changes["base_changed"] is True)
    ):
        entry["reused_across_revision_change"] = True
    entry["status"] = "current_valid" if outcome == "passed" else "current_negative"
    return entry


def _reconcile_checks(check_entries):
    """Group checks by logical name, require compatible definitions, and never mask missing_data."""
    by_name = {}
    for entry in check_entries:
        by_name.setdefault(entry["name"], []).append(entry)

    reusable = []
    current_non_deterministic = []
    to_refresh = []
    negative = []
    missing = []
    boundary_rejected = []
    contradictions = []

    for name, items in sorted(by_name.items()):
        in_boundary = [c for c in items if c["status"] != "boundary_rejected"]
        rejected_items = [c for c in items if c["status"] == "boundary_rejected"]
        for item in rejected_items:
            boundary_rejected.append({
                "id": item["id"],
                "name": name,
                "reasons": item["invalidation_reasons"],
            })

        if not in_boundary:
            continue

        definitions = {
            (c["deterministic"], c["binding_scope"])
            for c in in_boundary
            if c["binding_scope"] in CHECK_SCOPES
        }
        if len(definitions) > 1:
            for item in in_boundary:
                item["status"] = "missing_data"
                item["remains_valid"] = False
                item["reusable"] = False
                item["needs_refresh"] = True
                if "incompatible_check_definitions" not in item["invalidation_reasons"]:
                    item["invalidation_reasons"].append("incompatible_check_definitions")
            missing.append({
                "name": name,
                "ids": [i["id"] for i in in_boundary],
                "reasons": ["incompatible_check_definitions"],
            })
            to_refresh.append({
                "name": name,
                "ids": [i["id"] for i in in_boundary],
                "reasons": ["incompatible_check_definitions"],
            })
            continue

        current_valid = [c for c in in_boundary if c["status"] == "current_valid"]
        current_nondet = [c for c in in_boundary if c["status"] == "current_non_deterministic"]
        current_neg = [c for c in in_boundary if c["status"] == "current_negative"]
        missing_items = [c for c in in_boundary if c["status"] == "missing_data"]

        if (current_valid or current_nondet) and current_neg:
            for item in current_valid + current_nondet + current_neg:
                item["status"] = "missing_data"
                item["remains_valid"] = False
                item["reusable"] = False
                item["needs_refresh"] = True
                if "conflicting_deterministic_results" not in item["invalidation_reasons"]:
                    item["invalidation_reasons"].append("conflicting_deterministic_results")
            contradictions.append(name)
            missing.append({
                "name": name,
                "ids": [i["id"] for i in in_boundary],
                "reasons": ["conflicting_deterministic_results"],
            })
            to_refresh.append({
                "name": name,
                "ids": [i["id"] for i in in_boundary],
                "reasons": ["conflicting_deterministic_results"],
            })
            continue

        if current_neg:
            latest_neg = current_neg[-1]
            for item in in_boundary:
                if item["status"] == "stale":
                    item["superseded_by"] = latest_neg["id"]
                    item["needs_refresh"] = False
            negative.append({
                "name": name,
                "id": latest_neg["id"],
                "deterministic": latest_neg["deterministic"],
                "reused_across_revision_change": latest_neg["reused_across_revision_change"],
            })
            for item in missing_items:
                missing.append({"id": item["id"], "name": name, "reasons": item["invalidation_reasons"]})
            continue

        # Never let a same-name pass mask incomplete/pending/inconclusive evidence.
        if missing_items:
            for item in missing_items:
                missing.append({"id": item["id"], "name": name, "reasons": item["invalidation_reasons"]})
            for item in in_boundary:
                if item["status"] == "stale":
                    to_refresh.append({"id": item["id"], "name": name, "reasons": item["invalidation_reasons"]})
            continue

        if current_valid:
            latest_valid = current_valid[-1]
            for item in in_boundary:
                if item["status"] == "stale":
                    item["superseded_by"] = latest_valid["id"]
                    item["needs_refresh"] = False
            reusable.append({
                "name": name,
                "id": latest_valid["id"],
                "binding_scope": latest_valid["binding_scope"],
                "reused_across_revision_change": latest_valid["reused_across_revision_change"],
            })
            continue

        if current_nondet:
            latest_nondet = current_nondet[-1]
            for item in in_boundary:
                if item["status"] == "stale":
                    item["superseded_by"] = latest_nondet["id"]
                    item["needs_refresh"] = False
            current_non_deterministic.append({
                "name": name,
                "id": latest_nondet["id"],
                "binding_scope": latest_nondet["binding_scope"],
                "reusable": False,
            })
            continue

        for item in in_boundary:
            if item["status"] == "stale":
                to_refresh.append({"id": item["id"], "name": name, "reasons": item["invalidation_reasons"]})

    return {
        "reusable": reusable,
        "current_non_deterministic": current_non_deterministic,
        "to_refresh": to_refresh,
        "negative": negative,
        "missing": missing,
        "boundary_rejected": boundary_rejected,
        "contradictions": contradictions,
    }


def _reconcile_reviews(review_entries):
    """Summarize review currency and mark stale reviews superseded by a current review."""
    current_positive = [r for r in review_entries if r["status"] == "current_positive"]
    current_negative = [r for r in review_entries if r["status"] == "current_negative"]
    current_non_approving = [r for r in review_entries if r["status"] == "current_non_approving"]
    stale_or_dismissed = [r for r in review_entries if r["status"] in ("stale", "dismissed")]
    missing = [r for r in review_entries if r["status"] == "missing_data"]
    boundary_rejected = [r for r in review_entries if r["status"] == "boundary_rejected"]

    current_by_reviewer = {
        _identity(r["reviewer"]): r["id"]
        for r in current_positive + current_negative
        if r["reviewer"]
    }
    for r in stale_or_dismissed:
        if r["reviewer"] and _identity(r["reviewer"]) in current_by_reviewer:
            r["superseded_by"] = current_by_reviewer[_identity(r["reviewer"])]
            r["must_repeat"] = False

    return {
        "current_positive": current_positive,
        "current_negative": current_negative,
        "current_non_approving": current_non_approving,
        "stale_or_dismissed": stale_or_dismissed,
        "missing": missing,
        "boundary_rejected": boundary_rejected,
    }


def verify_binding(
    repo,
    base_ref,
    head_ref,
    *,
    reviews=(),
    deterministic_evidence=(),
    dismissals=(),
    generated_inputs=None,
    access_boundary=None,
    authors=None,
):
    """Verify review and deterministic check artifacts against an exact Git target.

    Returns a JSON-serializable report. Never approves, merges, or mutates Git state.
    Independent non-empty ``authors`` observations are required for any positive review
    to establish reviewer independence and satisfy ``review_status == 'current'``.
    """
    if not isinstance(reviews, (list, tuple)):
        raise ValueError("reviews must be a list")
    if not isinstance(deterministic_evidence, (list, tuple)):
        raise ValueError("deterministic_evidence must be a list")
    if not isinstance(dismissals, (list, tuple)):
        raise ValueError("dismissals must be a list")
    if authors is not None and not isinstance(authors, (list, tuple, set)):
        raise ValueError("authors must be a sequence of author identities")
    if access_boundary is not None and not _nonempty_str(access_boundary):
        raise ValueError("access_boundary must be a non-empty string when provided")

    author_ids = set()
    if authors is not None:
        for author in authors:
            if not _nonempty_str(author):
                raise ValueError("each author entry must be a non-empty string")
            author_ids.add(_identity(author))
    independence_verified = bool(author_ids)

    dismissal_map, rejected_dismissals, missing_dismissals = _collect_dismissals(
        dismissals, access_boundary
    )
    norm_inputs = normalize_generated_inputs(generated_inputs, allow_scope=True)

    seen_review_ids = set()
    for art in reviews:
        if isinstance(art, dict) and _nonempty_str(art.get("id")):
            if art["id"] in seen_review_ids:
                raise ValueError(f"duplicate review artifact id {art['id']!r}")
            seen_review_ids.add(art["id"])
    seen_check_ids = set()
    for art in deterministic_evidence:
        if isinstance(art, dict) and _nonempty_str(art.get("id")):
            if art["id"] in seen_check_ids:
                raise ValueError(f"duplicate deterministic evidence id {art['id']!r}")
            seen_check_ids.add(art["id"])

    review_entries = []
    check_entries = []

    try:
        with ReadOnlyGitContext(repo) as ctx:
            target = ctx.inspect_target(
                base_ref,
                head_ref,
                access_boundary=access_boundary,
                generated_inputs=norm_inputs,
            )
            for art in reviews:
                review_entries.append(
                    _evaluate_review(ctx, art, target, dismissal_map, author_ids, independence_verified)
                )
            for art in deterministic_evidence:
                check_entries.append(_evaluate_check(ctx, art, target))
    except GitUnavailable as exc:
        review_entries = []
        check_entries = []
        target = {
            "git_status": "missing_data",
            "reason": exc.code,
            "detail": exc.detail,
            "object_format": None,
            "access_boundary": access_boundary,
            "base": None,
            "head": None,
            "base_tree": None,
            "head_tree": None,
            "merge_bases": [],
            "candidate_tree": None,
            "conflicted_paths": [],
            "changed_paths": None,
            "generated_inputs": norm_inputs,
        }
        for art in reviews:
            review_entries.append(
                _evaluate_review(None, art, target, dismissal_map, author_ids, independence_verified)
            )
        for art in deterministic_evidence:
            check_entries.append(_evaluate_check(None, art, target))

    rev_summary = _reconcile_reviews(review_entries)
    chk_summary = _reconcile_checks(check_entries)

    git_status = target["git_status"]

    if git_status == "missing_data":
        review_status = "missing_data"
    elif git_status == "conflict":
        review_status = "conflict"
    elif rev_summary["current_negative"]:
        review_status = "negative"
    elif rev_summary["missing"] or missing_dismissals:
        review_status = "missing_data"
    elif rev_summary["current_positive"]:
        review_status = "current"
    elif rev_summary["stale_or_dismissed"] or rev_summary["current_non_approving"]:
        review_status = "refresh_required"
    else:
        review_status = "missing_data"

    if git_status == "missing_data":
        deterministic_status = "missing_data"
    elif git_status == "conflict":
        deterministic_status = "conflict"
    elif chk_summary["negative"]:
        deterministic_status = "negative"
    elif chk_summary["missing"] or not deterministic_evidence:
        deterministic_status = "missing_data"
    elif chk_summary["to_refresh"]:
        deterministic_status = "refresh_required"
    elif chk_summary["reusable"]:
        deterministic_status = "current"
    else:
        deterministic_status = "missing_data"

    # Consistent aggregate precedence: conflict/negative > missing_data > refresh_required > current.
    if git_status == "missing_data":
        overall_status = "missing_data"
        recommendation = "supply missing data"
    elif git_status == "conflict":
        overall_status = "conflict"
        recommendation = "resolve conflict"
    elif review_status == "negative" or deterministic_status == "negative":
        overall_status = "negative"
        recommendation = "fix"
    elif review_status == "missing_data" or deterministic_status == "missing_data":
        overall_status = "missing_data"
        recommendation = "supply missing data"
    elif review_status == "refresh_required":
        overall_status = "refresh_required"
        recommendation = "review"
    elif deterministic_status == "refresh_required":
        overall_status = "refresh_required"
        recommendation = "check"
    elif review_status == "current" and deterministic_status == "current":
        overall_status = "current"
        recommendation = "operator decision"
    else:
        overall_status = "missing_data"
        recommendation = "supply missing data"

    reviews_must_repeat = review_status != "current"
    dismissed_review_ids = sorted(
        set(dismissal_map.keys()) | {r["id"] for r in review_entries if r["dismissed"]}
    )
    return {
        "mode": "verification_only",
        "authority": "advisory_only_no_approval_merge_or_branch_protection_changes",
        "git_status": git_status,
        "overall_status": overall_status,
        "review_status": review_status,
        "deterministic_status": deterministic_status,
        "reviewer_independence_verified": independence_verified,
        "recommendation": recommendation,
        "dismissed_review_ids": dismissed_review_ids,
        "target": target,
        "reviews": review_entries,
        "deterministic_evidence": check_entries,
        "refresh_required": {
            "reviews_must_repeat": reviews_must_repeat,
            "current_reviews": [r["id"] for r in rev_summary["current_positive"]],
            "stale_or_dismissed_reviews": [
                {
                    "id": r["id"],
                    "status": r["status"],
                    "reasons": r["invalidation_reasons"],
                    "superseded_by": r["superseded_by"],
                }
                for r in rev_summary["stale_or_dismissed"]
            ],
            "reusable_deterministic_evidence": chk_summary["reusable"],
            "current_non_deterministic_evidence": chk_summary["current_non_deterministic"],
            "deterministic_evidence_to_refresh": chk_summary["to_refresh"],
            "negative_evidence": {
                "reviews": [r["id"] for r in rev_summary["current_negative"]],
                "deterministic": chk_summary["negative"],
            },
            "missing_data_evidence": {
                "reviews": [
                    {"id": r["id"], "reasons": r["invalidation_reasons"]}
                    for r in rev_summary["missing"]
                ],
                "deterministic": chk_summary["missing"],
                "dismissals": missing_dismissals,
            },
            "boundary_rejected_evidence": {
                "reviews": [
                    {"id": r["id"], "reasons": r["invalidation_reasons"]}
                    for r in rev_summary["boundary_rejected"]
                ],
                "deterministic": chk_summary["boundary_rejected"],
                "dismissals": rejected_dismissals,
            },
        },
    }
