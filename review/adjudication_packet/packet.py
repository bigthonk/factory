"""Generate post-limit adjudication packets and validate structured decisions.

Consumes review/route.py event streams and local authorized round context.
Never approves, modifies branches, invokes commands from review text, or merges.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

PACKET_VERSION = 1
ARTIFACT_VERSION = 1
DEFAULT_LIMIT = 5
FIXTURES_DIR = Path(__file__).with_name("fixtures")

ALLOWED_ROUND_STATUSES = ("completed", "missing_verdict")
ALLOWED_RESPONSE_ACTIONS = ("response", "fixed_claim", "declined", "deferred", "reopened", "note")
ALLOWED_FINDING_DECISIONS = ("uphold", "dismiss", "fixed")
ALLOWED_MISSING_VERDICT_DECISIONS = ("uphold", "dismiss")
ALLOWED_VERDICTS = ("clear_findings", "uphold_fixes_required", "reject_change")
FORBIDDEN_VERDICTS = frozenset({
    "approve", "approved", "merge", "merged", "auto_merge", "land", "landed",
})
FORBIDDEN_DECISION_KEYS = frozenset({
    "approve", "approved", "approval", "merge", "merged", "auto_merge",
    "land", "landed", "execute", "run_commands", "branch_action", "git_command",
})
ALLOWED_CONTEXT_KEYS = frozenset({
    "issue", "limit", "reviewed_revision", "reviewed_base", "current_base",
    "access_boundary", "acceptance_criteria", "authorized_rounds",
    "prior_responses", "finding_criteria",
})
ALLOWED_DECISION_ARTIFACT_KEYS = frozenset({
    "artifact_version", "issue", "adjudicator", "revision", "base_revision",
    "packet_digest", "access_boundary", "verdict", "summary",
    "decisions", "missing_verdict_decisions",
})
PROHIBITED_ACTIONS = (
    "approve",
    "modify_branches",
    "execute_review_commands",
    "auto_merge",
)


def _load_route_module():
    route_path = Path(__file__).resolve().parent.parent / "route.py"
    spec = importlib.util.spec_from_file_location("factory_review_route", route_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load review router from {route_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ROUTE = _load_route_module()


def _unique_keys(pairs):
    mapping = {}
    for key, value in pairs:
        if key in mapping:
            raise ValueError(f"duplicate JSON key {key!r}")
        mapping[key] = value
    return mapping


def _require_utf8_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"expected nonempty text in {label}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"invalid UTF-8 text in {label}") from exc
    return value


def _optional_utf8_text(record, key, label=None):
    value = record.get(key)
    if value is None:
        return None
    return _require_utf8_text(value, label or repr(key))


def _require_pos_int(value, label):
    if type(value) is not int or value < 1:
        raise ValueError(f"expected positive integer in {label}")
    return value


def _identity(value):
    return value.strip().casefold()


def _inert_command(command_text):
    return {"text": command_text, "inert": True, "executable": False}


def _inert_evidence(evidence):
    if evidence is None:
        return None
    if not isinstance(evidence, dict):
        raise ValueError("expected an object in 'evidence'")
    extra = set(evidence.keys()) - {"command", "observed", "revision"}
    if extra:
        raise ValueError(f"unexpected evidence field(s): {', '.join(sorted(extra))}")
    command = _require_utf8_text(evidence.get("command"), "'evidence.command'")
    observed = _require_utf8_text(evidence.get("observed"), "'evidence.observed'")
    result = {
        "reproduction_command": _inert_command(command),
        "observed": observed,
    }
    if "revision" in evidence and evidence["revision"] is not None:
        result["revision"] = _require_utf8_text(evidence["revision"], "'evidence.revision'")
    return result


def _raw_evidence(evidence, *, required=False):
    if evidence is None:
        if required:
            raise ValueError("expected an object in 'evidence'")
        return None
    if not isinstance(evidence, dict):
        raise ValueError("expected an object in 'evidence'")
    extra = set(evidence.keys()) - {"command", "observed"}
    if extra:
        raise ValueError(f"unexpected evidence field(s): {', '.join(sorted(extra))}")
    return {
        "command": _require_utf8_text(evidence.get("command"), "'evidence.command'"),
        "observed": _require_utf8_text(evidence.get("observed"), "'evidence.observed'"),
    }


def _normalize_adjudications(adjudications):
    """Ensure every historical adjudication decision uses inert command markers."""
    normalized = []
    for adj in adjudications:
        decisions = []
        for dec in adj["decisions"]:
            decisions.append({
                "id": dec["id"],
                "decision": dec["decision"],
                "reason": dec["reason"],
                "evidence": _inert_evidence(dec.get("evidence")),
            })
        normalized.append({
            "event": adj["event"],
            "by": adj["by"],
            "revision": adj["revision"],
            "decisions": decisions,
        })
    return normalized


def _normalize_route_row(route_row):
    """Return a copy of a route.py issue summary with inert evidence markers."""
    def norm_finding(f):
        out = dict(f)
        out["reports"] = [
            dict(r, evidence=_inert_evidence(r.get("evidence"))) for r in f["reports"]
        ]
        if f["closed"] is not None:
            closed = dict(f["closed"])
            if "evidence" in closed:
                closed["evidence"] = _inert_evidence(closed.get("evidence"))
            out["closed"] = closed
        return out

    return {
        "recommendation": route_row["recommendation"],
        "reason": route_row["reason"],
        "revision": route_row["revision"],
        "checks": route_row["checks"],
        "review_rounds": route_row["review_rounds"],
        "unresolved": [norm_finding(f) for f in route_row["unresolved"]],
        "nits": [norm_finding(f) for f in route_row["nits"]],
        "out_of_scope": [norm_finding(f) for f in route_row["out_of_scope"]],
        "closed": [norm_finding(f) for f in route_row["closed"]],
        "reviews": [dict(r) for r in route_row["reviews"]],
        "adjudications": _normalize_adjudications(route_row["adjudications"]),
        "rejected": [dict(r) for r in route_row["rejected"]],
    }


def _missing_verdict_claim(round_no, reason):
    return (
        f"Authorized review round {round_no} ended without a verdict "
        f"(missing data, not a negative result): {reason}"
    )


def _is_matching_placeholder_event(
    event, issue, round_no, reviewer_norm, revision, reason, expected_event_id, expected_tid
):
    """Strictly verify whether a stream review event is the deterministic placeholder for round_no."""
    if not isinstance(event, dict):
        return False
    if not set(event.keys()).issubset({"id", "minute", "issue", "kind", "reviewer", "revision", "findings", "fixed"}):
        return False
    if event.get("kind") != "review" or event.get("issue") != issue:
        return False
    if reviewer_norm is None or revision is None:
        return False
    if event.get("id") != expected_event_id:
        return False
    if _identity(event.get("reviewer", "")) != reviewer_norm:
        return False
    if event.get("revision") != revision:
        return False
    if event.get("fixed", []):
        return False
    findings = event.get("findings", [])
    if not isinstance(findings, list) or len(findings) != 1:
        return False
    finding = findings[0]
    if not isinstance(finding, dict):
        return False
    if not set(finding.keys()).issubset({"id", "severity", "scope", "claim", "evidence"}):
        return False
    if finding.get("id") != expected_tid:
        return False
    if finding.get("severity") != "blocker" or finding.get("scope") != "in":
        return False
    if finding.get("evidence") is not None:
        return False
    if finding.get("claim") != _missing_verdict_claim(round_no, reason):
        return False
    return True


def load_json(path):
    raw = Path(path).read_bytes()
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected top-level JSON object")
    return data


def load_events(path):
    events = []
    try:
        with Path(path).open("r", encoding="utf-8") as stream:
            for lineno, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line, object_pairs_hook=_unique_keys)
                except (json.JSONDecodeError, ValueError) as exc:
                    raise ValueError(f"{path}:{lineno}: {exc}") from exc
                if not isinstance(row, dict):
                    raise ValueError(f"{path}:{lineno}: expected JSON object")
                events.append(row)
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}: invalid UTF-8: {exc}") from exc
    return events


def _dedupe_events(events):
    """Deduplicate identical event IDs matching review/route.py semantics."""
    if not isinstance(events, list):
        raise ValueError("expected a list of event objects")
    seen = {}
    unique = []
    for index, event in enumerate(events, 1):
        if not isinstance(event, dict):
            raise ValueError(f"event[{index}]: expected JSON object")
        key = _require_utf8_text(event.get("id"), f"event[{index}].id")
        if key in seen:
            if event != seen[key]:
                raise ValueError(f"conflicting event ID {key!r}")
            continue
        seen[key] = event
        unique.append(event)
    return unique


def _issue_stream_facts(unique_events, issue):
    revisions = []
    rev_intro_idx = {}
    authors = set()
    review_events = []
    review_by_id = {}
    review_idx_by_id = {}
    issue_events = []
    issue_indices = []
    started_idx = None

    for idx, event in enumerate(unique_events):
        if event.get("issue") != issue:
            continue
        issue_events.append(event)
        issue_indices.append(idx)
        kind = event.get("kind")
        if kind == "started":
            started_idx = idx
            revisions.append(event["revision"])
            rev_intro_idx[event["revision"]] = idx
            authors.add(_identity(event["author"]))
        elif kind == "revised":
            revisions.append(event["revision"])
            rev_intro_idx[event["revision"]] = idx
            authors.add(_identity(event["author"]))
        elif kind == "review":
            review_events.append(event)
            review_by_id[event["id"]] = event
            review_idx_by_id[event["id"]] = idx
    return {
        "started_idx": started_idx,
        "issue_events": issue_events,
        "issue_indices": issue_indices,
        "revisions": revisions,
        "rev_intro_idx": rev_intro_idx,
        "authors": authors,
        "review_events": review_events,
        "review_by_id": review_by_id,
        "review_idx_by_id": review_idx_by_id,
    }


def _parse_acceptance_criteria(context):
    if "acceptance_criteria" not in context or context["acceptance_criteria"] is None:
        return "missing", [], {}
    raw = context["acceptance_criteria"]
    if not isinstance(raw, list):
        raise ValueError("expected a list in 'acceptance_criteria'")
    if not raw:
        return "empty", [], {}
    criteria = []
    by_id = {}
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"acceptance_criteria[{index}]: expected JSON object")
        extra = set(item.keys()) - {"id", "text"}
        if extra:
            raise ValueError(f"acceptance_criteria[{index}]: unexpected field(s): {', '.join(sorted(extra))}")
        cid = _require_utf8_text(item.get("id"), f"acceptance_criteria[{index}].id")
        ctext = _require_utf8_text(item.get("text"), f"acceptance_criteria[{index}].text")
        if cid in by_id:
            raise ValueError(f"duplicate acceptance criterion ID {cid!r}")
        entry = {"id": cid, "text": ctext}
        criteria.append(entry)
        by_id[cid] = entry
    return "present", criteria, by_id


def _allocate_tracking_id(round_no, existing_ids):
    base = f"missing-verdict-round-{round_no}"
    if base not in existing_ids:
        existing_ids.add(base)
        return base
    suffix = 2
    while f"{base}-{suffix}" in existing_ids:
        suffix += 1
    chosen = f"{base}-{suffix}"
    existing_ids.add(chosen)
    return chosen


def _allocate_event_id(prefix, existing_ids):
    idx = 1
    while f"{prefix}-{idx}" in existing_ids:
        idx += 1
    eid = f"{prefix}-{idx}"
    existing_ids.add(eid)
    return eid


def _all_findings_by_id(route_row):
    findings = {}
    for bucket in ("unresolved", "nits", "out_of_scope", "closed"):
        for finding in route_row[bucket]:
            findings[finding["id"]] = finding
    return findings


def _track_accepted_closures(reconciled_events, issue, limit):
    """Replay issue events through ROUTE.Change to capture every accepted closure transition (R4 S4)."""
    issue_events = [ev for ev in reconciled_events if ev.get("issue") == issue]
    change = None
    closures = []
    for ev in issue_events:
        if ev["kind"] == "started":
            change = ROUTE.Change(ev, limit)
            continue
        before = {
            fid: (f["status"], dict(f["closed"]) if f["closed"] is not None else None)
            for fid, f in change.findings.items()
        }
        change.apply(ev)
        for fid, f in change.findings.items():
            after_closed = dict(f["closed"]) if f["closed"] is not None else None
            if f["status"] != "open" and before.get(fid) != (f["status"], after_closed):
                closures.append({
                    "event": ev["id"],
                    "kind": ev["kind"],
                    "finding_id": fid,
                    "status": f["status"],
                    "by": after_closed["by"],
                    "revision": after_closed["revision"],
                    "report_count": len(f["reports"]),
                })
    return closures


def _parse_and_reconcile_rounds(unique_events, context, facts, raw_route_row, issue, limit,
                                reviewed_revision, reviewed_base):
    """Validate authorized_rounds and reconcile missing rounds chronologically into a router stream."""
    if "authorized_rounds" not in context or context["authorized_rounds"] is None:
        raise ValueError("expected a list in 'authorized_rounds'")
    raw_rounds = context["authorized_rounds"]
    if not isinstance(raw_rounds, list):
        raise ValueError("expected a list in 'authorized_rounds'")

    known_revisions = set(facts["revisions"])
    stream_review_ids = [ev["id"] for ev in facts["review_events"]]

    # Pass 1A: parse all authorized rounds and match completed rounds first so genuine finding IDs
    # are known completely before validating any materialized missing-verdict placeholder (B1).
    specs = []
    matched_ids = set()
    reviewers = set()
    missing_identities = []
    genuine_finding_ids = set()

    for expected_round, item in enumerate(raw_rounds, 1):
        if not isinstance(item, dict):
            raise ValueError(f"authorized_rounds[{expected_round}]: expected JSON object")
        extra = set(item.keys()) - {
            "round", "status", "event_id", "reviewer", "revision",
            "base_revision", "reason", "note",
        }
        if extra:
            raise ValueError(
                f"authorized_rounds[{expected_round}]: unexpected field(s): {', '.join(sorted(extra))}"
            )
        round_no = _require_pos_int(item.get("round"), f"authorized_rounds[{expected_round}].round")
        if round_no != expected_round:
            raise ValueError(
                f"authorized_rounds must be numbered sequentially from 1; expected {expected_round}, got {round_no}"
            )
        status = _require_utf8_text(item.get("status"), f"authorized_rounds[{round_no}].status")
        if status not in ALLOWED_ROUND_STATUSES:
            raise ValueError(
                f"authorized_rounds[{round_no}].status must be one of {', '.join(ALLOWED_ROUND_STATUSES)}"
            )
        base_rev = _optional_utf8_text(item, "base_revision", f"authorized_rounds[{round_no}].base_revision")
        note = _optional_utf8_text(item, "note", f"authorized_rounds[{round_no}].note")

        if status == "completed":
            event_id = _require_utf8_text(item.get("event_id"), f"authorized_rounds[{round_no}].event_id")
            if event_id not in facts["review_by_id"]:
                raise ValueError(
                    f"authorized_rounds[{round_no}]: event_id {event_id!r} is not a review event for issue"
                )
            if event_id in matched_ids:
                raise ValueError(f"authorized_rounds[{round_no}]: duplicate event_id {event_id!r}")
            event = facts["review_by_id"][event_id]
            event_reviewer = _identity(event["reviewer"])
            supplied_reviewer = _optional_utf8_text(item, "reviewer", f"authorized_rounds[{round_no}].reviewer")
            if supplied_reviewer is not None and _identity(supplied_reviewer) != event_reviewer:
                raise ValueError(
                    f"authorized_rounds[{round_no}]: reviewer mismatch with event {event_id!r}"
                )
            event_revision = event["revision"]
            supplied_revision = _optional_utf8_text(item, "revision", f"authorized_rounds[{round_no}].revision")
            if supplied_revision is not None and supplied_revision != event_revision:
                raise ValueError(
                    f"authorized_rounds[{round_no}]: revision mismatch with event {event_id!r}"
                )
            matched_ids.add(event_id)
            reviewers.add(event_reviewer)
            for finding_item in event.get("findings", []):
                genuine_finding_ids.add(finding_item["id"])
            for fixed_item in event.get("fixed", []):
                genuine_finding_ids.add(fixed_item["id"])
            specs.append({
                "round": round_no,
                "status": "completed",
                "event_id": event_id,
                "stream_idx": facts["review_idx_by_id"][event_id],
                "reviewer": event_reviewer,
                "revision": event_revision,
                "base_revision": base_rev,
                "reason": _optional_utf8_text(item, "reason", f"authorized_rounds[{round_no}].reason"),
                "note": note,
                "materialized_event_id": None,
                "tracking_id": None,
            })
        else:
            if item.get("event_id") is not None:
                raise ValueError(
                    f"authorized_rounds[{round_no}]: missing_verdict round must not reference a completed event_id"
                )
            reason = _require_utf8_text(item.get("reason"), f"authorized_rounds[{round_no}].reason")
            supplied_reviewer = _optional_utf8_text(item, "reviewer", f"authorized_rounds[{round_no}].reviewer")
            reviewer_norm = None
            if supplied_reviewer is not None:
                reviewer_norm = _identity(supplied_reviewer)
                reviewers.add(reviewer_norm)
            else:
                missing_identities.append(f"round {round_no} reviewer")
            supplied_revision = _optional_utf8_text(item, "revision", f"authorized_rounds[{round_no}].revision")
            if supplied_revision is not None and supplied_revision not in known_revisions:
                raise ValueError(
                    f"authorized_rounds[{round_no}]: unknown revision {supplied_revision!r}"
                )
            specs.append({
                "round": round_no,
                "status": "missing_verdict",
                "event_id": None,
                "stream_idx": None,
                "reviewer": reviewer_norm,
                "revision": supplied_revision,
                "base_revision": base_rev,
                "reason": reason,
                "note": note,
                "materialized_event_id": None,
                "tracking_id": None,
            })

    # Pass 1B: reconstruct exact collision-free event IDs and finding tracking IDs against genuine
    # stream events/findings and match materialized placeholders strictly against both IDs (B1, S5).
    allocated_finding_ids = set(genuine_finding_ids)
    allocated_event_ids = {
        ev["id"]
        for ev in unique_events
        if not (ev.get("issue") == issue and ev.get("kind") == "review" and ev["id"] not in matched_ids)
    }
    for spec in specs:
        if spec["status"] != "missing_verdict":
            continue
        expected_tid = _allocate_tracking_id(spec["round"], allocated_finding_ids)
        expected_event_id = _allocate_event_id(f"missing-{issue}-round-{spec['round']}", allocated_event_ids)
        spec["tracking_id"] = expected_tid
        spec["expected_event_id"] = expected_event_id
        for ev in facts["review_events"]:
            if ev["id"] in matched_ids:
                continue
            if _is_matching_placeholder_event(
                ev, issue, spec["round"], spec["reviewer"], spec["revision"],
                spec["reason"], expected_event_id, expected_tid,
            ):
                spec["materialized_event_id"] = ev["id"]
                spec["stream_idx"] = facts["review_idx_by_id"][ev["id"]]
                matched_ids.add(ev["id"])
                break

    matched_order = [
        spec["event_id"] if spec["status"] == "completed" else spec["materialized_event_id"]
        for spec in specs
        if (spec["event_id"] if spec["status"] == "completed" else spec["materialized_event_id"]) is not None
    ]

    if reviewed_base is not None:
        latest_on_reviewed = [
            spec for spec in specs
            if spec["revision"] == reviewed_revision and spec["base_revision"] is not None
        ]
        if latest_on_reviewed and latest_on_reviewed[-1]["base_revision"] != reviewed_base:
            spec = latest_on_reviewed[-1]
            raise ValueError(
                f"authorized_rounds[{spec['round']}]: latest base_revision {spec['base_revision']!r} "
                f"for reviewed_revision {reviewed_revision!r} conflicts with reviewed_base {reviewed_base!r}"
            )

    unauthorized = [eid for eid in stream_review_ids if eid not in matched_ids]
    if unauthorized:
        raise ValueError(
            f"review event(s) in stream are not in authorized_rounds: {', '.join(unauthorized)}"
        )
    if matched_order != stream_review_ids:
        raise ValueError("authorized_rounds event order must match event stream order")

    # Second pass: insert unmaterialized missing rounds in chronological position.
    insertions = {}  # insert_before_idx -> list of placeholder_event
    append_only_safe = True
    unmaterialized_placeholders = []
    min_target_idx = 0

    for pos, spec in enumerate(specs):
        if spec["status"] != "missing_verdict" or spec["materialized_event_id"] is not None:
            if spec["stream_idx"] is not None:
                min_target_idx = max(min_target_idx, spec["stream_idx"] + 1)
            continue

        lower_bound = facts["started_idx"]
        for prev in reversed(specs[:pos]):
            if prev["stream_idx"] is not None:
                lower_bound = max(lower_bound, prev["stream_idx"])
                break
        if spec["revision"] is not None:
            lower_bound = max(lower_bound, facts["rev_intro_idx"][spec["revision"]])

        upper_bound = len(unique_events)
        for nxt in specs[pos + 1:]:
            if nxt["stream_idx"] is not None:
                upper_bound = nxt["stream_idx"]
                break

        if lower_bound >= upper_bound or min_target_idx > upper_bound:
            raise ValueError(
                f"authorized_rounds[{spec['round']}]: missing_verdict revision cannot precede subsequent completed review"
            )

        # Place strictly before the first subsequent review, adjudication, or landed event for this issue
        # (so post-limit fixes and non-independent adjudications are properly rejected by route.py).
        search_start = max(lower_bound + 1, min_target_idx)
        target_idx = upper_bound
        for idx in range(search_start, upper_bound):
            ev = unique_events[idx]
            if ev.get("issue") == issue and ev.get("kind") in ("review", "adjudication", "landed"):
                target_idx = idx
                break
        min_target_idx = max(min_target_idx, target_idx)

        if target_idx < len(unique_events):
            append_only_safe = False
            minute = unique_events[target_idx - 1]["minute"] if target_idx > 0 else 0
        else:
            minute = max((ev["minute"] for ev in unique_events), default=0)

        # Determine revision and reviewer for internal chronological reconciliation.
        if spec["revision"] is not None:
            recon_revision = spec["revision"]
        else:
            # Latest revision introduced up to lower_bound (internal limit-counting only).
            recon_revision = facts["revisions"][0]
            for rev_name in facts["revisions"]:
                if facts["rev_intro_idx"][rev_name] <= lower_bound:
                    recon_revision = rev_name

        recon_reviewer = (
            spec["reviewer"]
            if spec["reviewer"] is not None
            else f"<missing-reviewer-round-{spec['round']}>"
        )
        placeholder_id = spec["expected_event_id"]
        placeholder = {
            "id": placeholder_id,
            "minute": minute,
            "issue": issue,
            "kind": "review",
            "reviewer": recon_reviewer,
            "revision": recon_revision,
            "findings": [{
                "id": spec["tracking_id"],
                "severity": "blocker",
                "scope": "in",
                "claim": _missing_verdict_claim(spec["round"], spec["reason"]),
            }],
        }
        spec["synthesized_event"] = placeholder
        insertions.setdefault(target_idx, []).append(placeholder)
        unmaterialized_placeholders.append(placeholder)

    reconciled_events = []
    for idx, ev in enumerate(unique_events):
        if idx in insertions:
            reconciled_events.extend(insertions[idx])
        reconciled_events.append(ev)
    if len(unique_events) in insertions:
        reconciled_events.extend(insertions[len(unique_events)])

    reconciled_route_row = ROUTE.route(reconciled_events, limit=limit)["issues"][issue]

    # B2 monotonicity guard: chronological reconciliation of unanchored missing rounds must never
    # retroactively authorize a previously rejected adjudication or close a previously open finding.
    raw_accepted_adj_ids = {adj["event"] for adj in raw_route_row["adjudications"]}
    recon_accepted_adj_ids = {adj["event"] for adj in reconciled_route_row["adjudications"]}
    retroactively_authorized = sorted(recon_accepted_adj_ids - raw_accepted_adj_ids)
    if retroactively_authorized:
        raise ValueError(
            "chronological reconciliation of missing-verdict round(s) would retroactively authorize "
            f"previously rejected adjudication event(s): {', '.join(retroactively_authorized)}"
        )
    raw_open_ids = {f["id"] for f in raw_route_row["unresolved"]}
    recon_closed_ids = {f["id"] for f in reconciled_route_row["closed"]}
    retroactively_closed = sorted(raw_open_ids & recon_closed_ids)
    if retroactively_closed:
        raise ValueError(
            "chronological reconciliation of missing-verdict round(s) cannot close previously unresolved "
            f"finding(s): {', '.join(retroactively_closed)}"
        )

    # Check historical accepted adjudications and ALL accepted historical review closures (including
    # closures that were subsequently reopened) against complete author/reviewer sets (R1 B3, R3 S1, R4 S4).
    historical_independence_errors = []
    for adj in reconciled_route_row["adjudications"]:
        if adj["by"] in reviewers or adj["by"] in facts["authors"]:
            historical_independence_errors.append(
                f"historical adjudication {adj['event']!r} by {adj['by']!r} conflicts with authorized reviewers/authors"
            )
    accepted_closures = _track_accepted_closures(reconciled_events, issue, limit)
    for closure in accepted_closures:
        if closure["kind"] == "review" and closure["by"] in facts["authors"]:
            historical_independence_errors.append(
                f"historical review {closure['event']!r} closed finding {closure['finding_id']!r} "
                f"by {closure['by']!r}, who also authored a revision of this issue"
            )
    if missing_identities and reconciled_route_row["adjudications"]:
        historical_independence_errors.append(
            "cannot verify independence of historical adjudication(s) while authorized reviewer identities are missing"
        )

    review_summary_by_id = {row["event"]: row for row in reconciled_route_row["reviews"]}
    parsed_rounds = []
    for spec in specs:
        if spec["status"] == "completed":
            event = facts["review_by_id"][spec["event_id"]]
            summary = review_summary_by_id[spec["event_id"]]
            parsed_rounds.append({
                "round": spec["round"],
                "status": "completed",
                "data_status": "recorded",
                "event_id": spec["event_id"],
                "materialized_event_id": None,
                "reviewer": spec["reviewer"],
                "revision": spec["revision"],
                "base_revision": spec["base_revision"],
                "findings_reported": [f["id"] for f in event.get("findings", [])],
                "fixed_claimed": [f["id"] for f in event.get("fixed", [])],
                "newly_reproduced_blockers": list(summary["newly_reproduced_blockers"]),
                "other_new": list(summary["other_new"]),
                "duplicates": list(summary["duplicates"]),
                "already_closed": list(summary["already_closed"]),
                "out_of_scope": list(summary["out_of_scope"]),
                "reason": spec["reason"],
                "note": spec["note"],
            })
        else:
            parsed_rounds.append({
                "round": spec["round"],
                "status": "missing_verdict",
                "data_status": "missing_data",
                "event_id": None,
                "materialized_event_id": spec["materialized_event_id"],
                "tracking_id": spec["tracking_id"],
                "reviewer": spec["reviewer"],
                "revision": spec["revision"],
                "base_revision": spec["base_revision"],
                "findings_reported": [],
                "fixed_claimed": [],
                "newly_reproduced_blockers": [],
                "other_new": [],
                "duplicates": [],
                "already_closed": [],
                "out_of_scope": [],
                "reason": spec["reason"],
                "note": spec["note"],
            })

    return {
        "specs": specs,
        "rounds": parsed_rounds,
        "reviewers": reviewers,
        "missing_identities": missing_identities,
        "reconciled_events": reconciled_events,
        "reconciled_route_row": reconciled_route_row,
        "last_fixes": {c["finding_id"]: c for c in accepted_closures if c["status"] == "fixed"},
        "append_only_safe": append_only_safe,
        "unmaterialized_placeholders": unmaterialized_placeholders,
        "historical_independence_errors": historical_independence_errors,
    }


def _parse_finding_criteria(context, all_findings, criteria_by_id):
    raw = context.get("finding_criteria")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("expected an object in 'finding_criteria'")
    mapping = {}
    for fid, cids in raw.items():
        if fid not in all_findings:
            raise ValueError(f"finding_criteria references unknown finding {fid!r}")
        if not isinstance(cids, list):
            raise ValueError(f"finding_criteria[{fid!r}]: expected a list of criterion IDs")
        seen = []
        for cid in cids:
            cid_text = _require_utf8_text(cid, f"finding_criteria[{fid!r}]")
            if cid_text not in criteria_by_id:
                raise ValueError(
                    f"finding_criteria[{fid!r}] references unknown acceptance criterion {cid_text!r}"
                )
            if cid_text in seen:
                raise ValueError(f"duplicate criterion ID {cid_text!r} for finding {fid!r}")
            seen.append(cid_text)
        mapping[fid] = [criteria_by_id[cid] for cid in seen]
    return mapping


def _collect_prior_responses(context, facts, route_row, all_findings, code_findings, round_count):
    by_finding = {fid: [] for fid in all_findings}
    known_revisions = set(facts["revisions"])

    rejected_by_event = {}
    for entry in route_row["rejected"]:
        rejected_by_event.setdefault(entry["event"], []).append(entry["reason"])

    for event in facts["issue_events"]:
        eid = event["id"]
        kind = event["kind"]
        rejected_reasons = rejected_by_event.get(eid, [])
        if kind == "review":
            reviewer = _identity(event["reviewer"])
            revision = event["revision"]
            for fixed_item in event.get("fixed", []):
                fid = fixed_item["id"]
                if fid not in by_finding:
                    continue
                # Change.review appends ": " and a fixed explanation. IDs may contain colons.
                matched_reject = [r for r in rejected_reasons if r.rpartition(": ")[0] == fid]
                by_finding[fid].append({
                    "source": "route_event",
                    "event_id": eid,
                    "round": None,
                    "by": reviewer,
                    "revision": revision,
                    "action": "fixed_claim_rejected" if matched_reject else "fixed_claim",
                    "message": matched_reject[0] if matched_reject else "Marked fixed with evidence",
                    "evidence": _inert_evidence(fixed_item.get("evidence")),
                })
        elif kind == "adjudication":
            adjudicator = _identity(event["adjudicator"])
            revision = event["revision"]
            for dec in event.get("decisions", []):
                fid = dec["id"]
                if fid not in by_finding:
                    continue
                action = (
                    f"adjudication_{dec['decision']}_rejected"
                    if rejected_reasons
                    else f"adjudication_{dec['decision']}"
                )
                msg = (
                    f"{dec['reason']} (rejected: {'; '.join(rejected_reasons)})"
                    if rejected_reasons
                    else dec["reason"]
                )
                by_finding[fid].append({
                    "source": "route_event",
                    "event_id": eid,
                    "round": None,
                    "by": adjudicator,
                    "revision": revision,
                    "action": action,
                    "message": msg,
                    "evidence": _inert_evidence(dec.get("evidence")),
                })

    raw_responses = context.get("prior_responses")
    if raw_responses is not None:
        if not isinstance(raw_responses, list):
            raise ValueError("expected a list in 'prior_responses'")
        for idx, item in enumerate(raw_responses, 1):
            if not isinstance(item, dict):
                raise ValueError(f"prior_responses[{idx}]: expected JSON object")
            extra = set(item.keys()) - {
                "finding_id", "by", "revision", "round", "action", "message", "evidence",
            }
            if extra:
                raise ValueError(
                    f"prior_responses[{idx}]: unexpected field(s): {', '.join(sorted(extra))}"
                )
            fid = _require_utf8_text(item.get("finding_id"), f"prior_responses[{idx}].finding_id")
            if fid not in code_findings:
                raise ValueError(f"prior_responses[{idx}]: unknown finding_id {fid!r}")
            actor = _identity(_require_utf8_text(item.get("by"), f"prior_responses[{idx}].by"))
            rev = _require_utf8_text(item.get("revision"), f"prior_responses[{idx}].revision")
            if rev not in known_revisions:
                raise ValueError(f"prior_responses[{idx}]: unknown revision {rev!r}")
            round_no = item.get("round")
            if round_no is not None:
                round_no = _require_pos_int(round_no, f"prior_responses[{idx}].round")
                if round_no > round_count:
                    raise ValueError(
                        f"prior_responses[{idx}]: round {round_no} exceeds authorized rounds ({round_count})"
                    )
            action = _require_utf8_text(item.get("action"), f"prior_responses[{idx}].action")
            if action not in ALLOWED_RESPONSE_ACTIONS:
                raise ValueError(
                    f"prior_responses[{idx}].action must be one of {', '.join(ALLOWED_RESPONSE_ACTIONS)}"
                )
            message = _require_utf8_text(item.get("message"), f"prior_responses[{idx}].message")
            evidence = _inert_evidence(item.get("evidence"))
            by_finding[fid].append({
                "source": "context_response",
                "event_id": None,
                "round": round_no,
                "by": actor,
                "revision": rev,
                "action": action,
                "message": message,
                "evidence": evidence,
            })

    return by_finding


def _format_finding(finding, criteria_map, responses_by_finding, head_revision, *, is_unresolved,
                    last_fix=None, revision_order=None):
    reports = []
    supporting_commands = []
    historical_commands = []
    seen_supporting = set()
    seen_historical = set()
    has_supporting_evidence = False
    has_historical_evidence = False
    current_rank = ROUTE.rank(finding)

    for index, report in enumerate(finding["reports"]):
        ev = report.get("evidence")
        supports_current = ROUTE.rank(report) >= current_rank
        # An uphold can clear the router's fixed_on marker. Keep reports from before
        # the accepted fix (including late evidence on older revisions) historical.
        if last_fix:
            if index < last_fix["report_count"]:
                supports_current = False
            elif ev and revision_order[ev["revision"]] < revision_order[last_fix["revision"]]:
                supports_current = False
        if ev is not None:
            inert_ev = _inert_evidence(ev)
            cmd_key = (ev["command"], ev.get("revision"))
            if supports_current:
                has_supporting_evidence = True
                if cmd_key not in seen_supporting:
                    seen_supporting.add(cmd_key)
                    supporting_commands.append({
                        "text": ev["command"],
                        "revision": ev.get("revision"),
                        "inert": True,
                        "executable": False,
                    })
            else:
                has_historical_evidence = True
                if cmd_key not in seen_historical:
                    seen_historical.add(cmd_key)
                    historical_commands.append({
                        "text": ev["command"],
                        "revision": ev.get("revision"),
                        "severity": report["severity"],
                        "scope": report["scope"],
                        "inert": True,
                        "executable": False,
                    })
            reports.append({
                "severity": report["severity"],
                "scope": report["scope"],
                "claim": report["claim"],
                "supports_current_rating": supports_current,
                "evidence_status": "recorded",
                "evidence": inert_ev,
            })
        else:
            reports.append({
                "severity": report["severity"],
                "scope": report["scope"],
                "claim": report["claim"],
                "supports_current_rating": supports_current,
                "evidence_status": "missing",
                "evidence": None,
            })

    if has_supporting_evidence:
        evidence_status = "recorded"
    elif has_historical_evidence:
        evidence_status = "historical_only"
    else:
        evidence_status = "missing"

    linked_criteria = criteria_map.get(finding["id"], [])
    closed_detail = None
    if finding["closed"] is not None:
        closed_detail = {
            "by": finding["closed"]["by"],
            "revision": finding["closed"]["revision"],
            "reason": finding["closed"].get("reason"),
            "evidence": _inert_evidence(finding["closed"].get("evidence")),
        }

    formatted = {
        "id": finding["id"],
        "severity": finding["severity"],
        "scope": finding["scope"],
        "status": finding["status"],
        "reproduced": finding["reproduced"],
        "evidence_status": evidence_status,
        "first_seen": finding["first_seen"],
        "last_seen": finding["last_seen"],
        "repeats": finding["repeats"],
        "upheld": finding["upheld"],
        "criteria_status": "mapped" if linked_criteria else "unmapped",
        "criteria": linked_criteria,
        "reports": reports,
        "reproduction_commands": supporting_commands,
        "historical_reproduction_commands": historical_commands,
        "prior_responses": responses_by_finding.get(finding["id"], []),
        "closed": closed_detail,
    }
    if is_unresolved:
        formatted["disposition_needed"] = {
            "required": False,  # updated once adjudication_required is computed (R4 S3)
            "allowed_decisions": list(ALLOWED_FINDING_DECISIONS),
            "evidence_required_for": ["fixed"],
            "reason_required": True,
            "currently_undecided_on_head": finding["upheld"] != head_revision,
        }
    return formatted


def _compute_digest(packet_body):
    canonical = json.dumps(
        packet_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _build_packet_with_state(events, context):
    """Internal builder returning (packet, internal_state) for shared validation logic."""
    if not isinstance(context, dict):
        raise ValueError("expected a JSON object for context")
    extra_ctx = set(context.keys()) - ALLOWED_CONTEXT_KEYS
    if extra_ctx:
        raise ValueError(f"unexpected context field(s): {', '.join(sorted(extra_ctx))}")

    issue = _require_utf8_text(context.get("issue"), "'issue'")
    limit = context.get("limit", DEFAULT_LIMIT)
    _require_pos_int(limit, "'limit'")

    unique_events = _dedupe_events(events)
    raw_routed = ROUTE.route(unique_events, limit=limit)
    if issue not in raw_routed["issues"]:
        raise ValueError(f"issue {issue!r} not found in event stream")
    raw_route_row = raw_routed["issues"][issue]
    facts = _issue_stream_facts(unique_events, issue)

    head_revision = raw_route_row["revision"]
    reviewed_revision = _require_utf8_text(context.get("reviewed_revision"), "'reviewed_revision'")
    if reviewed_revision not in facts["revisions"]:
        raise ValueError(f"reviewed_revision {reviewed_revision!r} is not a known revision for {issue!r}")
    revision_matches_head = reviewed_revision == head_revision

    reviewed_base = _optional_utf8_text(context, "reviewed_base", "'reviewed_base'")
    current_base = _optional_utf8_text(context, "current_base", "'current_base'")
    if reviewed_base is None or current_base is None:
        base_status = "missing"
        base_changed = None
    elif reviewed_base == current_base:
        base_status = "unchanged"
        base_changed = False
    else:
        base_status = "changed"
        base_changed = True

    access_boundary = _optional_utf8_text(context, "access_boundary", "'access_boundary'")
    ac_status, criteria, criteria_by_id = _parse_acceptance_criteria(context)
    recon = _parse_and_reconcile_rounds(
        unique_events, context, facts, raw_route_row, issue, limit, reviewed_revision, reviewed_base
    )
    route_row = recon["reconciled_route_row"]
    rounds = recon["rounds"]
    round_reviewers = recon["reviewers"]
    missing_identities = recon["missing_identities"]
    historical_independence_errors = recon["historical_independence_errors"]

    all_findings = _all_findings_by_id(route_row)
    mv_tracking_ids = {
        rnd["tracking_id"] for rnd in rounds if rnd["status"] == "missing_verdict"
    }
    code_findings = {fid: f for fid, f in all_findings.items() if fid not in mv_tracking_ids}
    criteria_map = _parse_finding_criteria(context, code_findings, criteria_by_id)
    responses_by_finding = _collect_prior_responses(
        context, facts, route_row, all_findings, code_findings, len(rounds)
    )

    unresolved = [
        _format_finding(f, criteria_map, responses_by_finding, head_revision, is_unresolved=True,
                        last_fix=recon["last_fixes"].get(f["id"]), revision_order=facts["rev_intro_idx"])
        for f in route_row["unresolved"]
        if f["id"] not in mv_tracking_ids
    ]
    nits = [
        _format_finding(f, criteria_map, responses_by_finding, head_revision, is_unresolved=False)
        for f in route_row["nits"]
        if f["id"] not in mv_tracking_ids
    ]
    out_of_scope = [
        _format_finding(f, criteria_map, responses_by_finding, head_revision, is_unresolved=False)
        for f in route_row["out_of_scope"]
        if f["id"] not in mv_tracking_ids
    ]
    closed = [
        _format_finding(f, criteria_map, responses_by_finding, head_revision, is_unresolved=False)
        for f in route_row["closed"]
        if f["id"] not in mv_tracking_ids
    ]

    missing_verdicts = []
    for rnd in rounds:
        if rnd["status"] != "missing_verdict":
            continue
        tid = rnd["tracking_id"]
        mv_finding = all_findings[tid]
        mv_closed = None
        if mv_finding["closed"] is not None:
            mv_closed = {
                "by": mv_finding["closed"]["by"],
                "revision": mv_finding["closed"]["revision"],
                "reason": mv_finding["closed"].get("reason"),
                "evidence": _inert_evidence(mv_finding["closed"].get("evidence")),
            }
        mv_status = mv_finding["status"]
        if mv_status == "open" and mv_finding["upheld"] == head_revision:
            effective_status = "upheld"
        else:
            effective_status = mv_status
        missing_verdicts.append({
            "round": rnd["round"],
            "tracking_id": tid,
            "materialized_event_id": rnd["materialized_event_id"],
            "reviewer": rnd["reviewer"],
            "revision": rnd["revision"],
            "base_revision": rnd["base_revision"],
            "reason": rnd["reason"],
            "data_status": "missing_data",
            "status": effective_status,
            "closed": mv_closed,
            "prior_responses": responses_by_finding.get(tid, []),
            "disposition_needed": {
                "required": False,  # updated once adjudication_required is determined (R3 B1)
                "allowed_decisions": list(ALLOWED_MISSING_VERDICT_DECISIONS),
                "reason_required": True,
                "currently_undecided_on_head": mv_status == "open" and mv_finding["upheld"] != head_revision,
            },
        })

    attempted = len(rounds)
    completed = sum(1 for r in rounds if r["status"] == "completed")
    missing_verdict_count = len(missing_verdicts)
    open_missing_verdicts = [mv for mv in missing_verdicts if mv["status"] in ("open", "upheld")]
    limit_reached = attempted >= limit

    if not completed or missing_verdict_count > 0:
        verdict_completeness = "missing_data"
    elif unresolved:
        verdict_completeness = "complete_with_unresolved"
    else:
        verdict_completeness = "complete_no_unresolved"

    # Collect missing data distinctly from negative results.
    missing_data = []
    if access_boundary is None:
        missing_data.append({
            "field": "access_boundary",
            "detail": "Access boundary label not supplied; required before validating decisions.",
        })
    if ac_status == "missing":
        missing_data.append({
            "field": "acceptance_criteria",
            "detail": "Issue acceptance criteria were not supplied.",
        })
    if base_status == "missing":
        missing_data.append({
            "field": "base_revision",
            "detail": "reviewed_base or current_base is missing; base freshness cannot be certified.",
        })
    if route_row["checks"] == "missing":
        missing_data.append({
            "field": "checks",
            "detail": f"No check result recorded on head revision {head_revision!r} (missing data, not a failure).",
        })
    if not attempted:
        missing_data.append({
            "field": "authorized_rounds",
            "detail": "No authorized review rounds or verdicts were observed.",
        })
    for mv in missing_verdicts:
        missing_data.append({
            "field": f"authorized_rounds[{mv['round']}].verdict",
            "detail": f"Review round {mv['round']} ended without a verdict: {mv['reason']} (missing data, not a negative/clean result).",
        })
        if mv["revision"] is None:
            missing_data.append({
                "field": f"authorized_rounds[{mv['round']}].revision",
                "detail": f"Review round {mv['round']} is missing its reviewed revision.",
            })
    for ident_gap in missing_identities:
        missing_data.append({
            "field": "owner_independence",
            "detail": f"Missing reviewer identity ({ident_gap}); independence cannot be fully verified.",
        })
    for finding in unresolved:
        if finding["evidence_status"] == "missing":
            missing_data.append({
                "field": f"finding:{finding['id']}.evidence",
                "detail": f"Unresolved finding {finding['id']!r} has no recorded reproduction command/observation.",
            })
        elif finding["evidence_status"] == "historical_only":
            detail = ("no supporting evidence since the last verified fix"
                      if finding["id"] in recon["last_fixes"] else "only earlier lower-rated evidence exists")
            missing_data.append({
                "field": f"finding:{finding['id']}.evidence",
                "detail": (
                    f"Unresolved finding {finding['id']!r} has no evidence supporting its current "
                    f"{finding['severity']} rating ({detail})."
                ),
            })

    authors = sorted(facts["authors"])
    reviewers = sorted(round_reviewers)
    ineligible = sorted(facts["authors"] | round_reviewers)
    independence_complete = len(missing_identities) == 0 and len(historical_independence_errors) == 0

    landed = route_row["recommendation"] == "none"
    already_adjudicated_on_head = (
        route_row["recommendation"] != "adjudicate"
        and any(a["revision"] == head_revision for a in route_row["adjudications"])
        and not any(f["disposition_needed"]["currently_undecided_on_head"] for f in unresolved)
        and not any(mv["disposition_needed"]["currently_undecided_on_head"] for mv in missing_verdicts)
        and len(historical_independence_errors) == 0
    )

    reasons = []
    if landed:
        status = "landed"
        adjudication_required = False
        reasons.append("Landing event already observed; adjudication packet is informational only.")
    elif not revision_matches_head:
        status = "stale_revision"
        adjudication_required = limit_reached
        reasons.append(
            f"Reviewed revision {reviewed_revision!r} does not match stream head {head_revision!r}; refresh packet against head."
        )
    elif not limit_reached:
        status = "not_at_limit"
        adjudication_required = False
        reasons.append(f"Review limit not reached ({attempted}/{limit} authorized rounds).")
    elif already_adjudicated_on_head and base_status != "changed":
        status = "already_adjudicated"
        adjudication_required = False
        reasons.append(f"Head revision {head_revision!r} already has an accepted adjudication covering all findings.")
    else:
        adjudication_required = True
        status = "stale_base_requires_rebase_or_uphold" if base_status == "changed" else "adjudication_required"
        reasons.append(f"Review limit reached ({attempted}/{limit} authorized rounds).")
        if unresolved:
            reasons.append(
                f"{len(unresolved)} unresolved blocking/should-fix finding(s) require explicit per-finding disposition."
            )
        if open_missing_verdicts:
            reasons.append(
                f"{len(open_missing_verdicts)} authorized round(s) have missing verdicts (missing data, not clean reviews) and require explicit disposition."
            )
        if not unresolved and not open_missing_verdicts:
            reasons.append(
                "All completed rounds reported no unresolved blockers or should-fix findings (nits/out-of-scope only); explicit limit closure decision is required."
            )
        if base_status == "changed":
            reasons.append(
                f"Target base changed from {reviewed_base!r} to {current_base!r}; clearing to operator decision is blocked until rebased and re-verified."
            )

    # Synchronize per-item required flags with packet-level adjudication_required (R3 B1, R4 S3).
    for finding in unresolved:
        finding["disposition_needed"]["required"] = adjudication_required
    for mv in missing_verdicts:
        mv["disposition_needed"]["required"] = adjudication_required and mv["status"] in ("open", "upheld")

    # Derive blocking prerequisites identically to validate_and_translate (S4).
    blocking_prerequisites = []
    if landed:
        blocking_prerequisites.append("already_landed")
    if status == "already_adjudicated":
        blocking_prerequisites.append("already_adjudicated")
    if not limit_reached:
        blocking_prerequisites.append("limit_not_reached")
    if not revision_matches_head:
        blocking_prerequisites.append("stale_packet_revision")
    if access_boundary is None:
        blocking_prerequisites.append("missing_packet_access_boundary")
    if ac_status != "present":
        blocking_prerequisites.append("missing_acceptance_criteria")
    if base_status == "missing":
        blocking_prerequisites.append("missing_base_revision")
    if missing_identities:
        blocking_prerequisites.append("incomplete_independence_data")
    if historical_independence_errors:
        blocking_prerequisites.append("historical_adjudication_not_independent")
    if any(mv["revision"] is None for mv in open_missing_verdicts):
        blocking_prerequisites.append("missing_round_revision")

    can_validate = adjudication_required and len(blocking_prerequisites) == 0
    can_clear = can_validate and base_status == "unchanged"
    reopenable_finding_ids = sorted(
        fid for fid, f in code_findings.items()
        if f["status"] != "open" and ROUTE.holds(f)
    )

    allowed_verdicts = []
    if can_validate:
        if can_clear:
            allowed_verdicts.append("clear_findings")
        if unresolved or open_missing_verdicts or reopenable_finding_ids:
            allowed_verdicts.extend(["uphold_fixes_required", "reject_change"])

    required_finding_ids = [f["id"] for f in unresolved] if adjudication_required else []
    required_mv_rounds = [mv["round"] for mv in open_missing_verdicts] if adjudication_required else []

    packet_body = {
        "packet_version": PACKET_VERSION,
        "mode": "adjudication_packet_only",
        "issue": issue,
        "access_boundary": access_boundary,
        "access_boundary_status": "present" if access_boundary is not None else "missing",
        "acceptance_criteria_status": ac_status,
        "acceptance_criteria": criteria,
        "revision_state": {
            "reviewed_revision": reviewed_revision,
            "head_revision": head_revision,
            "revision_matches_head": revision_matches_head,
            "revision_status": "current" if revision_matches_head else "stale",
            "known_revisions": facts["revisions"],
            "reviewed_base": reviewed_base,
            "current_base": current_base,
            "base_status": base_status,
            "base_changed": base_changed,
            "checks_on_head": route_row["checks"],
        },
        "route_summary": {
            "recommendation": route_row["recommendation"],
            "reason": route_row["reason"],
            "raw_stream_recommendation": raw_route_row["recommendation"],
            "review_rounds_in_stream": raw_route_row["review_rounds"],
            "reconciled_review_rounds": route_row["review_rounds"],
            "checks": route_row["checks"],
            "adjudications": _normalize_adjudications(route_row["adjudications"]),
            "rejected": [dict(r) for r in route_row["rejected"]],
        },
        "review_rounds": {
            "limit": limit,
            "attempted": attempted,
            "completed": completed,
            "missing_verdict_count": missing_verdict_count,
            "over_limit_rounds": max(0, attempted - limit),
            "limit_reached": limit_reached,
            "verdict_completeness": verdict_completeness,
            "append_only_safe": recon["append_only_safe"],
            "rounds": rounds,
        },
        "unresolved_findings": unresolved,
        "missing_verdicts": missing_verdicts,
        "non_blocking_context": {
            "nits": nits,
            "out_of_scope": out_of_scope,
            "closed_findings": closed,
            "rejected_attempts": [dict(r) for r in route_row["rejected"]],
        },
        "owner_independence": {
            "authors": authors,
            "reviewers": reviewers,
            "ineligible_adjudicators": ineligible,
            "independence_complete": independence_complete,
            "missing_identities": missing_identities,
            "historical_independence_errors": historical_independence_errors,
            "rule": (
                "Adjudicator must not appear in authors or reviewers for any revision or "
                "authorized round of this issue. Identities are compared case-insensitively "
                "after trimming whitespace and are not cryptographically authenticated."
            ),
        },
        "disposition_needed": {
            "adjudication_required": adjudication_required,
            "status": status,
            "reasons": reasons,
            "blocking_prerequisites": blocking_prerequisites,
            "required_finding_ids": required_finding_ids,
            "required_missing_verdict_rounds": required_mv_rounds,
            "reopenable_finding_ids": reopenable_finding_ids,
            "can_clear_findings": can_clear,
            "allowed_verdicts": allowed_verdicts,
            "prohibited_actions": list(PROHIBITED_ACTIONS),
        },
        "missing_data": missing_data,
    }
    packet = dict(packet_body, packet_digest=_compute_digest(packet_body))
    state = {
        "unique_events": unique_events,
        "raw_route_row": raw_route_row,
        "reconciled_events": recon["reconciled_events"],
        "reconciled_route_row": route_row,
        "append_only_safe": recon["append_only_safe"],
        "unmaterialized_placeholders": recon["unmaterialized_placeholders"],
        "all_findings": all_findings,
        "code_findings": code_findings,
        "mv_tracking_ids": mv_tracking_ids,
        "specs": recon["specs"],
        "historical_independence_errors": historical_independence_errors,
    }
    return packet, state


def build_packet(events, context):
    """Build a deterministic adjudication packet from route events and local context."""
    packet, _ = _build_packet_with_state(events, context)
    return packet


def _reject_result(packet, route_before_norm, raw_rec, errors):
    return {
        "status": "rejected",
        "pending": True,
        "mode": "translation_only",
        "issue": packet["issue"],
        "access_boundary": packet["access_boundary"],
        "access_boundary_status": packet["access_boundary_status"],
        "packet_digest": packet["packet_digest"],
        "append_only_safe": packet["review_rounds"]["append_only_safe"],
        "errors": errors,
        "events": [],
        "reconciled_stream": [],
        "raw_route_before_recommendation": raw_rec,
        "route_before": route_before_norm,
        "route_after": route_before_norm,
    }


def _boundary_rejection(context, decision_artifact):
    """Check only the two labels. Even parsing a review stream can expose evidence."""
    if not isinstance(context, dict):
        raise ValueError("expected a JSON object for context")
    boundary = _optional_utf8_text(context, "access_boundary")
    errors = []

    def add_error(code, message):
        errors.append({"code": code, "message": message})

    if boundary is None:
        add_error(
            "missing_packet_access_boundary",
            "packet is missing 'access_boundary'; supply an explicit access boundary before validating decisions",
        )
    elif not isinstance(decision_artifact, dict):
        add_error("invalid_artifact", "decision artifact must be a JSON object")
        add_error("missing_access_boundary", "cannot verify access_boundary on a non-object decision artifact")
    else:
        decision_boundary = decision_artifact.get("access_boundary")
        if not isinstance(decision_boundary, str) or not decision_boundary.strip():
            add_error("missing_access_boundary", "decision artifact must preserve packet access_boundary")
        elif decision_boundary != boundary:
            add_error("access_boundary_mismatch", "decision access_boundary does not match packet access_boundary")
    if not errors:
        return None

    # Preserve the label without deriving any other metadata from the inputs.
    metadata = {
        "issue": None,
        "access_boundary": boundary,
        "access_boundary_status": "present" if boundary is not None else "missing",
        "packet_digest": None,
        "review_rounds": {"append_only_safe": False},
    }
    redacted = {"recommendation": None, "redacted": True, "redacted_reason": "access_boundary_check_failed"}
    return _reject_result(metadata, redacted, None, errors)


def validate_and_translate(events, context, decision_artifact):
    """Validate a structured decision artifact and translate into route.py events.

    Returns a structured dict with status 'accepted' (with translated events,
    issue-scoped reconciled stream, and verified route_after) or 'rejected'
    (with errors, empty events, and pending=True).
    Never approves, modifies branches, invokes review commands, or auto-merges.
    """
    rejection = _boundary_rejection(context, decision_artifact)
    if rejection is not None:
        return rejection
    packet, state = _build_packet_with_state(events, context)
    limit = packet["review_rounds"]["limit"]
    route_before = state["reconciled_route_row"]
    route_before_norm = _normalize_route_row(route_before)
    raw_rec = state["raw_route_row"]["recommendation"]

    errors = []

    def add_error(code, message):
        errors.append({"code": code, "message": message})

    forbidden_present = sorted(FORBIDDEN_DECISION_KEYS & set(decision_artifact.keys()))
    if forbidden_present:
        add_error(
            "forbidden_action_field",
            f"decision artifact contains prohibited action field(s): {', '.join(forbidden_present)}",
        )

    unknown_keys = sorted(
        set(decision_artifact.keys()) - ALLOWED_DECISION_ARTIFACT_KEYS - FORBIDDEN_DECISION_KEYS
    )
    if unknown_keys:
        add_error(
            "unknown_field",
            f"unexpected decision artifact field(s): {', '.join(unknown_keys)}",
        )

    version = decision_artifact.get("artifact_version")
    if type(version) is not int or version != ARTIFACT_VERSION:
        add_error("invalid_version", f"artifact_version must be integer {ARTIFACT_VERSION}")

    issue = decision_artifact.get("issue")
    if not isinstance(issue, str) or not issue.strip():
        add_error("missing_issue", "decision artifact must include nonempty 'issue'")
    elif issue != packet["issue"]:
        add_error("issue_mismatch", f"decision issue {issue!r} does not match packet issue {packet['issue']!r}")

    # Optional packet digest pinning.
    pinned_digest = decision_artifact.get("packet_digest")
    if pinned_digest is not None:
        if not isinstance(pinned_digest, str) or pinned_digest != packet["packet_digest"]:
            add_error(
                "packet_digest_mismatch",
                "decision packet_digest does not match the current adjudication packet",
            )

    # Packet eligibility checks (aligned with disposition_needed.blocking_prerequisites).
    if route_before["recommendation"] == "none":
        add_error("already_landed", "cannot adjudicate an issue after a landing event")
    if packet["disposition_needed"]["status"] == "already_adjudicated":
        add_error(
            "already_adjudicated",
            f"head revision {packet['revision_state']['head_revision']!r} already has an accepted adjudication",
        )
    if not packet["review_rounds"]["limit_reached"]:
        add_error(
            "limit_not_reached",
            f"review limit not reached ({packet['review_rounds']['attempted']}/{limit})",
        )
    if not packet["revision_state"]["revision_matches_head"]:
        add_error(
            "stale_packet_revision",
            f"packet reviewed_revision {packet['revision_state']['reviewed_revision']!r} is behind stream head {packet['revision_state']['head_revision']!r}",
        )
    if packet["acceptance_criteria_status"] != "present":
        add_error(
            "missing_acceptance_criteria",
            f"cannot validate adjudication without issue acceptance criteria (status: {packet['acceptance_criteria_status']})",
        )
    if packet["owner_independence"]["missing_identities"]:
        add_error(
            "incomplete_independence_data",
            "cannot verify adjudicator independence because reviewer identities are missing: "
            + ", ".join(packet["owner_independence"]["missing_identities"]),
        )
    for hist_err in state["historical_independence_errors"]:
        add_error("historical_adjudication_not_independent", hist_err)

    # Adjudicator independence check.
    adjudicator_raw = decision_artifact.get("adjudicator")
    adjudicator_norm = None
    if not isinstance(adjudicator_raw, str) or not adjudicator_raw.strip():
        add_error("missing_adjudicator", "decision artifact must name a nonempty 'adjudicator'")
    else:
        adjudicator_norm = _identity(adjudicator_raw)
        if adjudicator_norm in set(packet["owner_independence"]["ineligible_adjudicators"]):
            if adjudicator_norm in set(packet["owner_independence"]["authors"]):
                add_error(
                    "author_cannot_adjudicate",
                    f"adjudicator {adjudicator_raw!r} authored a revision of this issue and cannot clear or decide findings",
                )
            else:
                add_error(
                    "reviewer_cannot_adjudicate",
                    f"adjudicator {adjudicator_raw!r} reviewed this issue and is not independent",
                )

    # Current revision & base revision checks.
    head_revision = packet["revision_state"]["head_revision"]
    decision_revision = decision_artifact.get("revision")
    if not isinstance(decision_revision, str) or not decision_revision.strip():
        add_error("missing_revision", "decision artifact must name the reviewed 'revision'")
    elif decision_revision != head_revision:
        add_error(
            "revision_mismatch",
            f"decision revision {decision_revision!r} does not match current head revision {head_revision!r}",
        )

    base_status = packet["revision_state"]["base_status"]
    current_base = packet["revision_state"]["current_base"]
    reviewed_base = packet["revision_state"]["reviewed_base"]
    decision_base = decision_artifact.get("base_revision")
    if base_status == "missing":
        add_error(
            "missing_base_revision",
            "packet is missing reviewed_base or current_base; base freshness cannot be verified",
        )
    elif not isinstance(decision_base, str) or not decision_base.strip():
        add_error("missing_decision_base", "decision artifact must include 'base_revision'")
    elif decision_base != current_base:
        add_error(
            "base_mismatch",
            f"decision base_revision {decision_base!r} does not match current base {current_base!r}",
        )

    # Verdict and summary checks.
    verdict = decision_artifact.get("verdict")
    if not isinstance(verdict, str) or not verdict.strip():
        add_error("missing_verdict", "decision artifact must include nonempty 'verdict'")
    elif verdict.strip().casefold() in FORBIDDEN_VERDICTS:
        add_error(
            "forbidden_verdict",
            f"verdict {verdict!r} is prohibited; adjudication never approves or merges",
        )
    elif verdict not in ALLOWED_VERDICTS:
        add_error(
            "invalid_verdict",
            f"verdict must be one of {', '.join(ALLOWED_VERDICTS)}",
        )

    summary = decision_artifact.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        add_error("missing_summary", "decision artifact must include nonempty 'summary'")

    # Parse and validate per-finding decisions (code findings only; missing verdicts use missing_verdict_decisions).
    code_findings = state["code_findings"]
    required_finding_ids = set(packet["disposition_needed"]["required_finding_ids"])
    raw_decisions = decision_artifact.get("decisions")
    parsed_decisions = []
    seen_finding_ids = set()

    if not isinstance(raw_decisions, list):
        add_error("invalid_decisions", "'decisions' must be a list")
    else:
        for idx, item in enumerate(raw_decisions, 1):
            if not isinstance(item, dict):
                add_error("invalid_decision_entry", f"decisions[{idx}] must be a JSON object")
                continue
            extra = set(item.keys()) - {"id", "decision", "reason", "evidence"}
            if extra:
                add_error(
                    "unknown_decision_field",
                    f"decisions[{idx}] has unexpected field(s): {', '.join(sorted(extra))}",
                )
            fid = item.get("id")
            if not isinstance(fid, str) or not fid.strip():
                add_error("missing_finding_id", f"decisions[{idx}] missing nonempty 'id'")
                continue
            if fid in seen_finding_ids:
                add_error("duplicate_finding_decision", f"duplicate decision for finding {fid!r}")
                continue
            seen_finding_ids.add(fid)
            if fid in state["mv_tracking_ids"]:
                add_error(
                    "missing_verdict_in_decisions",
                    f"missing-verdict tracking ID {fid!r} must be decided under 'missing_verdict_decisions'",
                )
                continue
            if fid not in code_findings:
                add_error("unknown_finding_id", f"decision references unknown finding {fid!r}")
                continue
            dec = item.get("decision")
            if not isinstance(dec, str) or dec not in ALLOWED_FINDING_DECISIONS:
                add_error(
                    "invalid_finding_decision",
                    f"finding {fid!r}: decision must be one of {', '.join(ALLOWED_FINDING_DECISIONS)}",
                )
                continue
            reason = item.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                add_error("missing_decision_reason", f"finding {fid!r}: nonempty 'reason' is required")
                continue
            try:
                ev = _raw_evidence(item.get("evidence"), required=(dec == "fixed"))
            except ValueError as exc:
                add_error(
                    "missing_fix_evidence" if dec == "fixed" else "invalid_evidence",
                    f"finding {fid!r}: {exc}",
                )
                continue
            parsed_decisions.append({"id": fid, "decision": dec, "reason": reason, "evidence": ev})

        missing_findings = sorted(required_finding_ids - seen_finding_ids)
        if missing_findings:
            add_error(
                "incomplete_coverage",
                f"missing decision(s) for unresolved finding(s): {', '.join(missing_findings)}",
            )

    # Parse and validate missing-verdict round decisions.
    missing_by_round = {mv["round"]: mv for mv in packet["missing_verdicts"]}
    required_mv_rounds = set(packet["disposition_needed"]["required_missing_verdict_rounds"])
    raw_mv_decisions = decision_artifact.get("missing_verdict_decisions", [])
    parsed_mv_decisions = []
    seen_mv_rounds = set()

    if not isinstance(raw_mv_decisions, list):
        add_error("invalid_missing_verdict_decisions", "'missing_verdict_decisions' must be a list")
    else:
        for idx, item in enumerate(raw_mv_decisions, 1):
            if not isinstance(item, dict):
                add_error(
                    "invalid_missing_verdict_entry",
                    f"missing_verdict_decisions[{idx}] must be a JSON object",
                )
                continue
            extra = set(item.keys()) - {"round", "decision", "reason"}
            if extra:
                add_error(
                    "unknown_missing_verdict_field",
                    f"missing_verdict_decisions[{idx}] has unexpected field(s): {', '.join(sorted(extra))}",
                )
            rnd_no = item.get("round")
            if type(rnd_no) is not int or rnd_no < 1:
                add_error(
                    "invalid_missing_verdict_round",
                    f"missing_verdict_decisions[{idx}] must specify a positive integer 'round'",
                )
                continue
            if rnd_no in seen_mv_rounds:
                add_error(
                    "duplicate_missing_verdict_decision",
                    f"duplicate missing-verdict decision for round {rnd_no}",
                )
                continue
            seen_mv_rounds.add(rnd_no)
            if rnd_no not in missing_by_round:
                add_error(
                    "unknown_missing_verdict_round",
                    f"round {rnd_no} is not a missing-verdict round in this packet",
                )
                continue
            if missing_by_round[rnd_no]["revision"] is None:
                add_error(
                    "missing_round_revision",
                    f"missing-verdict round {rnd_no} has no recorded revision and cannot be translated",
                )
                continue
            dec = item.get("decision")
            if not isinstance(dec, str) or dec not in ALLOWED_MISSING_VERDICT_DECISIONS:
                add_error(
                    "invalid_missing_verdict_decision",
                    f"round {rnd_no}: decision must be one of {', '.join(ALLOWED_MISSING_VERDICT_DECISIONS)}",
                )
                continue
            reason = item.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                add_error(
                    "missing_verdict_reason",
                    f"round {rnd_no}: nonempty 'reason' is required",
                )
                continue
            parsed_mv_decisions.append({
                "round": rnd_no,
                "tracking_id": missing_by_round[rnd_no]["tracking_id"],
                "decision": dec,
                "reason": reason,
            })

        uncovered_rounds = sorted(required_mv_rounds - seen_mv_rounds)
        if uncovered_rounds:
            add_error(
                "incomplete_missing_verdict_coverage",
                f"missing decision(s) for missing-verdict round(s): {', '.join(map(str, uncovered_rounds))}",
            )

    # Verdict consistency and changed-base clearing guard.
    if verdict in ALLOWED_VERDICTS and not any(
        e["code"] in ("invalid_decisions", "invalid_missing_verdict_decisions") for e in errors
    ):
        any_upheld = any(d["decision"] == "uphold" for d in parsed_decisions) or any(
            d["decision"] == "uphold" for d in parsed_mv_decisions
        )
        blocking_upheld = any(
            d["decision"] == "uphold" and ROUTE.holds(code_findings[d["id"]])
            for d in parsed_decisions
        ) or any(d["decision"] == "uphold" for d in parsed_mv_decisions)

        if verdict == "clear_findings":
            if any_upheld:
                add_error(
                    "verdict_conflict",
                    "verdict 'clear_findings' conflicts with one or more 'uphold' decisions",
                )
            if base_status == "changed":
                add_error(
                    "changed_base_blocks_clearing",
                    f"cannot clear findings when target base changed from {reviewed_base!r} to {current_base!r}; rebase and re-verify first or uphold fixes",
                )
        else:
            if not blocking_upheld:
                add_error(
                    "verdict_requires_upheld_blocker",
                    f"verdict {verdict!r} requires at least one upheld blocking/should-fix finding or missing-verdict hold",
                )
        if not errors and verdict not in packet["disposition_needed"]["allowed_verdicts"]:
            add_error(
                "verdict_not_allowed",
                f"verdict {verdict!r} is not in packet allowed_verdicts {packet['disposition_needed']['allowed_verdicts']!r}",
            )

    if errors:
        return _reject_result(packet, route_before_norm, raw_rec, errors)

    # Translate into existing review/route.py events using the chronologically reconciled stream.
    reconciled_events = list(state["reconciled_events"])
    existing_ids = {event["id"] for event in reconciled_events}
    next_minute = max((event["minute"] for event in reconciled_events), default=0)

    route_decisions = []
    for dec in parsed_decisions:
        entry = {"id": dec["id"], "decision": dec["decision"], "reason": dec["reason"]}
        if dec["evidence"] is not None:
            entry["evidence"] = dec["evidence"]
        route_decisions.append(entry)
    for mv_dec in sorted(parsed_mv_decisions, key=lambda d: d["round"]):
        route_decisions.append({
            "id": mv_dec["tracking_id"],
            "decision": mv_dec["decision"],
            "reason": mv_dec["reason"],
        })

    adj_event_id = _allocate_event_id(f"adj-{packet['issue']}", existing_ids)
    adj_event = {
        "id": adj_event_id,
        "minute": next_minute,
        "issue": packet["issue"],
        "kind": "adjudication",
        "adjudicator": adjudicator_raw.strip(),
        "revision": head_revision,
        "decisions": route_decisions,
    }

    full_stream = reconciled_events + [adj_event]
    translated_events = list(state["unmaterialized_placeholders"]) + [adj_event]

    # Build issue-scoped stream and reconcile placeholder event IDs against issue-only history so
    # isolated exports regenerate deterministically even after cross-issue collisions (R4 S1).
    issue_stream = [dict(ev) for ev in full_stream if ev.get("issue") == packet["issue"]]
    mv_specs = [spec for spec in state["specs"] if spec["status"] == "missing_verdict"]
    full_placeholder_ids = {spec["expected_event_id"] for spec in mv_specs}
    issue_non_placeholder_ids = {
        ev["id"] for ev in issue_stream if ev["id"] not in full_placeholder_ids
    }
    id_remap_to_full = {}
    for spec in mv_specs:
        full_eid = spec["expected_event_id"]
        issue_eid = _allocate_event_id(
            f"missing-{packet['issue']}-round-{spec['round']}", issue_non_placeholder_ids
        )
        if issue_eid != full_eid:
            id_remap_to_full[issue_eid] = full_eid
            for ev in issue_stream:
                if ev["id"] == full_eid:
                    ev["id"] = issue_eid
                    break

    # Verify both global multi-issue compatibility and isolated single-issue replay cleanly through review/route.py.
    route_after = ROUTE.route(full_stream, limit=limit)["issues"][packet["issue"]]
    issue_route_after = ROUTE.route(issue_stream, limit=limit)["issues"][packet["issue"]]
    comparable_issue_after = dict(
        issue_route_after,
        reviews=[
            dict(r, event=id_remap_to_full.get(r["event"], r["event"]))
            for r in issue_route_after["reviews"]
        ],
    )
    if comparable_issue_after != route_after:
        add_error(
            "stream_isolation_mismatch",
            "isolated issue stream replay diverged from full stream replay",
        )
        return _reject_result(packet, route_before_norm, raw_rec, errors)
    prior_rejected_count = len(route_before["rejected"])
    if len(route_after["rejected"]) != prior_rejected_count:
        new_rejections = route_after["rejected"][prior_rejected_count:]
        add_error(
            "route_rejected_translation",
            f"review/route.py rejected translated event(s): {new_rejections}",
        )
        return _reject_result(packet, route_before_norm, raw_rec, errors)
    if verdict in ("uphold_fixes_required", "reject_change") and route_after["recommendation"] != "fix":
        add_error(
            "unexpected_post_adjudication_state",
            f"expected review/route.py recommendation 'fix' after {verdict!r}, got {route_after['recommendation']!r}",
        )
        return _reject_result(packet, route_before_norm, raw_rec, errors)

    return {
        "status": "accepted",
        "pending": False,
        "mode": "translation_only",
        "issue": packet["issue"],
        "verdict": verdict,
        "summary": summary,
        "adjudicator": adjudicator_norm,
        "revision": head_revision,
        "base_revision": current_base,
        "access_boundary": packet["access_boundary"],
        "packet_digest": packet["packet_digest"],
        "append_only_safe": state["append_only_safe"],
        "errors": [],
        "events": translated_events,
        "reconciled_stream": issue_stream,
        "raw_route_before_recommendation": raw_rec,
        "route_before": route_before_norm,
        "route_after": _normalize_route_row(route_after),
    }


def _md_code_span(text):
    clean = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
    longest = 0
    current = 0
    for ch in clean:
        if ch == "`":
            current += 1
            if current > longest:
                longest = current
        else:
            current = 0
    fence = "`" * (longest + 1)
    if clean.startswith("`") or clean.endswith("`") or clean.startswith(" ") or clean.endswith(" "):
        return f"{fence} {clean} {fence}"
    return f"{fence}{clean}{fence}"


def _md_escape_inline(text):
    """Escape Markdown inline syntax for single-line untrusted text."""
    escaped = []
    for ch in text:
        if ch in "\\`*_[]<>#~|":
            escaped.append("\\" + ch)
        else:
            escaped.append(ch)
    return "".join(escaped)


def _md_append_text_field(lines, indent, label, text):
    """Render untrusted text safely so newlines or Markdown tokens cannot alter structure."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in normalized:
        lines.append(f"{indent}- **{label}:** {_md_escape_inline(normalized)}")
        return
    longest = 0
    current = 0
    for ch in normalized:
        if ch == "`":
            current += 1
            if current > longest:
                longest = current
        else:
            current = 0
    fence = "`" * max(3, longest + 1)
    block_indent = indent + "  "
    lines.append(f"{indent}- **{label}:**")
    lines.append(f"{block_indent}{fence}text")
    for raw_line in normalized.split("\n"):
        lines.append(f"{block_indent}{raw_line}")
    lines.append(f"{block_indent}{fence}")


def _md_append_evidence(lines, indent, evidence):
    if evidence is None:
        lines.append(f"{indent}- **Evidence:** _missing_")
        return
    cmd = evidence["reproduction_command"]["text"]
    lines.append(
        f"{indent}- **Reproduction command (inert text, do not auto-execute):** {_md_code_span(cmd)}"
    )
    if evidence.get("revision") is not None:
        lines.append(f"{indent}- **Evidence revision:** {_md_code_span(evidence['revision'])}")
    _md_append_text_field(lines, indent, "Observed", evidence["observed"])


def render_markdown(packet):
    """Render an adjudication packet as human-readable Markdown with inert text and commands."""
    rev = packet["revision_state"]
    rounds = packet["review_rounds"]
    disp = packet["disposition_needed"]
    indep = packet["owner_independence"]

    lines = [
        f"# Adjudication Packet: {_md_code_span(packet['issue'])}",
        "",
        f"- **Mode:** {_md_code_span(packet['mode'])} (never approves, modifies branches, runs commands, or auto-merges)",
        f"- **Packet digest:** {_md_code_span(packet['packet_digest'])}",
        f"- **Access boundary:** {_md_code_span(str(packet['access_boundary']))} ({_md_code_span(packet['access_boundary_status'])})",
        f"- **Reviewed / head revision:** {_md_code_span(rev['reviewed_revision'])} / {_md_code_span(rev['head_revision'])} ({_md_code_span(rev['revision_status'])})",
        f"- **Reviewed / current base:** {_md_code_span(str(rev['reviewed_base']))} / {_md_code_span(str(rev['current_base']))} ({_md_code_span(rev['base_status'])})",
        f"- **Checks on head:** {_md_code_span(rev['checks_on_head'])}",
        f"- **Authorized rounds:** {rounds['attempted']}/{rounds['limit']} attempted ({rounds['completed']} completed, {rounds['missing_verdict_count']} missing verdict; {_md_code_span(rounds['verdict_completeness'])})",
        f"- **Disposition status:** {_md_code_span(disp['status'])}",
        "",
        "## Issue Acceptance Criteria",
        "",
    ]
    if packet["acceptance_criteria"]:
        for ac in packet["acceptance_criteria"]:
            _md_append_text_field(lines, "", _md_code_span(ac["id"]), ac["text"])
    else:
        lines.append(f"- _None ({_md_code_span(packet['acceptance_criteria_status'])})._")

    lines.extend(["", "## Exact Disposition Needed", ""])
    for reason in disp["reasons"]:
        _md_append_text_field(lines, "", "Requirement", reason)
    lines.append(
        f"- **Required finding IDs:** {', '.join(_md_code_span(x) for x in disp['required_finding_ids']) or 'none'}"
    )
    lines.append(
        f"- **Required missing-verdict rounds:** {', '.join(map(str, disp['required_missing_verdict_rounds'])) or 'none'}"
    )
    if disp["reopenable_finding_ids"]:
        lines.append(
            f"- **Reopenable closed blocking findings:** {', '.join(_md_code_span(x) for x in disp['reopenable_finding_ids'])}"
        )
    lines.append(
        f"- **Allowed verdicts:** {', '.join(_md_code_span(x) for x in disp['allowed_verdicts']) or 'none (resolve prerequisites or rebase first)'}"
    )
    if disp["blocking_prerequisites"]:
        lines.append(
            f"- **Blocking prerequisites:** {', '.join(_md_code_span(x) for x in disp['blocking_prerequisites'])}"
        )

    lines.extend(["", "## Owner Independence", ""])
    lines.append(f"- **Authors:** {', '.join(_md_code_span(x) for x in indep['authors']) or 'none'}")
    lines.append(f"- **Reviewers:** {', '.join(_md_code_span(x) for x in indep['reviewers']) or 'none'}")
    lines.append(
        f"- **Ineligible adjudicators:** {', '.join(_md_code_span(x) for x in indep['ineligible_adjudicators']) or 'none'}"
    )
    lines.append(f"- **Independence complete:** `{indep['independence_complete']}`")
    if indep["missing_identities"]:
        lines.append(
            f"- **Missing identities:** {', '.join(_md_code_span(x) for x in indep['missing_identities'])}"
        )
    for err in indep["historical_independence_errors"]:
        _md_append_text_field(lines, "", "Historical independence error", err)

    lines.extend(["", "## Unresolved Findings", ""])
    if not packet["unresolved_findings"]:
        lines.append("_No unresolved blockers or should-fix findings._")
    else:
        for finding in packet["unresolved_findings"]:
            crit_ids = ", ".join(_md_code_span(c["id"]) for c in finding["criteria"]) or "unmapped"
            lines.extend([
                f"### {_md_code_span(finding['id'])} ({finding['severity']}, scope={finding['scope']}, reproduced={finding['reproduced']})",
                "",
                f"- **Criteria:** {crit_ids} ({_md_code_span(finding['criteria_status'])})",
                f"- **Seen:** first {_md_code_span(finding['first_seen'])}, last {_md_code_span(finding['last_seen'])}, repeats {finding['repeats']}, evidence {_md_code_span(finding['evidence_status'])}",
            ])
            for rep in finding["reports"]:
                support_tag = ""
                if not rep["supports_current_rating"]:
                    support_tag = ", historical/lower-rated" if ROUTE.rank(rep) < ROUTE.rank(finding) else ", historical"
                _md_append_text_field(
                    lines, "", f"Claim ({rep['severity']}, scope={rep['scope']}{support_tag})", rep["claim"]
                )
                _md_append_evidence(lines, "  ", rep["evidence"])
            if finding["prior_responses"]:
                lines.append("- **Prior responses:**")
                for resp in finding["prior_responses"]:
                    header = (
                        f"{_md_code_span(resp['by'])} on {_md_code_span(resp['revision'])} "
                        f"({_md_code_span(resp['action'])}, {resp['source']})"
                    )
                    _md_append_text_field(lines, "  ", header, resp["message"])
                    if resp.get("evidence") is not None:
                        _md_append_evidence(lines, "    ", resp["evidence"])
            else:
                lines.append("- **Prior responses:** _none_")
            lines.append("")

    if packet["missing_verdicts"]:
        lines.extend(["## Missing Verdicts (Missing Data, Not Negative Results)", ""])
        for mv in packet["missing_verdicts"]:
            header = (
                f"Round {mv['round']} ({_md_code_span(mv['tracking_id'])}, "
                f"reviewer={_md_code_span(str(mv['reviewer']))}, "
                f"revision={_md_code_span(str(mv['revision']))}, "
                f"status={_md_code_span(mv['status'])})"
            )
            _md_append_text_field(lines, "", header, mv["reason"])
            if mv.get("closed") is not None:
                closed_meta = (
                    f"by={_md_code_span(mv['closed']['by'])}, "
                    f"revision={_md_code_span(mv['closed']['revision'])}"
                )
                if mv["closed"].get("reason"):
                    _md_append_text_field(lines, "  ", f"Closed ({closed_meta})", mv["closed"]["reason"])
                else:
                    lines.append(f"  - **Closed:** {closed_meta}")
                if mv["closed"].get("evidence") is not None:
                    _md_append_evidence(lines, "    ", mv["closed"]["evidence"])
            if mv.get("prior_responses"):
                lines.append("  - **Prior dispositions:**")
                for resp in mv["prior_responses"]:
                    resp_header = (
                        f"{_md_code_span(resp['by'])} on {_md_code_span(resp['revision'])} "
                        f"({_md_code_span(resp['action'])}, {resp['source']})"
                    )
                    _md_append_text_field(lines, "    ", resp_header, resp["message"])
                    if resp.get("evidence") is not None:
                        _md_append_evidence(lines, "      ", resp["evidence"])
        lines.append("")

    # Compact authorized round history and non-blocking evidence for full human assessment (S4).
    lines.extend(["## Authorized Review Rounds", ""])
    if not rounds["rounds"]:
        lines.append("_No authorized review rounds recorded._")
    else:
        for rnd in rounds["rounds"]:
            ev_ref = rnd["event_id"] or rnd["materialized_event_id"] or "none"
            parts = [
                f"Round {rnd['round']}",
                f"status={_md_code_span(rnd['status'])}",
                f"event={_md_code_span(ev_ref)}",
                f"reviewer={_md_code_span(str(rnd['reviewer']))}",
                f"revision={_md_code_span(str(rnd['revision']))}",
            ]
            if rnd["base_revision"] is not None:
                parts.append(f"base={_md_code_span(rnd['base_revision'])}")
            if rnd["findings_reported"]:
                parts.append(
                    "reported=" + ", ".join(_md_code_span(x) for x in rnd["findings_reported"])
                )
            if rnd["fixed_claimed"]:
                parts.append(
                    "fixed=" + ", ".join(_md_code_span(x) for x in rnd["fixed_claimed"])
                )
            if rnd["duplicates"]:
                parts.append(
                    "duplicates=" + ", ".join(_md_code_span(x) for x in rnd["duplicates"])
                )
            lines.append("- " + "; ".join(parts))
            if rnd["reason"]:
                _md_append_text_field(lines, "  ", "Reason", rnd["reason"])
            if rnd["note"]:
                _md_append_text_field(lines, "  ", "Note", rnd["note"])
    lines.append("")

    non_blocking = packet["non_blocking_context"]
    if any(non_blocking[k] for k in ("nits", "out_of_scope", "closed_findings", "rejected_attempts")):
        lines.extend(["## Non-Blocking Context", ""])
        for section_title, items in (
            ("Nits", non_blocking["nits"]),
            ("Out-of-Scope Suggestions", non_blocking["out_of_scope"]),
            ("Closed Findings", non_blocking["closed_findings"]),
        ):
            if not items:
                continue
            lines.extend([f"### {section_title}", ""])
            for item in items:
                lines.append(
                    f"- {_md_code_span(item['id'])} ({item['severity']}, scope={item['scope']}, "
                    f"status={_md_code_span(item['status'])}, repeats={item['repeats']}, "
                    f"first={_md_code_span(item['first_seen'])}, last={_md_code_span(item['last_seen'])})"
                )
                for rep in item["reports"]:
                    _md_append_text_field(lines, "  ", f"Claim ({rep['severity']})", rep["claim"])
                    if rep["evidence"] is not None:
                        _md_append_evidence(lines, "    ", rep["evidence"])
                if item["closed"] is not None:
                    closed_meta = (
                        f"by={_md_code_span(item['closed']['by'])}, "
                        f"revision={_md_code_span(item['closed']['revision'])}"
                    )
                    if item["closed"].get("reason"):
                        _md_append_text_field(lines, "  ", f"Closed ({closed_meta})", item["closed"]["reason"])
                    else:
                        lines.append(f"  - **Closed:** {closed_meta}")
                    if item["closed"].get("evidence") is not None:
                        _md_append_evidence(lines, "    ", item["closed"]["evidence"])
                for resp in item["prior_responses"]:
                    header = (
                        f"Prior response ({_md_code_span(resp['by'])} on {_md_code_span(resp['revision'])}, "
                        f"{_md_code_span(resp['action'])}, {resp['source']})"
                    )
                    _md_append_text_field(lines, "  ", header, resp["message"])
                    if resp.get("evidence") is not None:
                        _md_append_evidence(lines, "    ", resp["evidence"])
            lines.append("")
        if non_blocking["rejected_attempts"]:
            lines.extend(["### Rejected Attempts", ""])
            for rej in non_blocking["rejected_attempts"]:
                _md_append_text_field(lines, "", _md_code_span(rej["event"]), rej["reason"])
            lines.append("")

    if packet["missing_data"]:
        lines.extend(["## Missing Data", ""])
        for gap in packet["missing_data"]:
            _md_append_text_field(lines, "", _md_code_span(gap["field"]), gap["detail"])
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def replay_verification_scenarios(fixtures_dir=FIXTURES_DIR):
    """Replay and verify all bundled synthetic scenarios offline."""
    root = Path(fixtures_dir)
    scenarios = {}
    failures = []

    def expect(scenario, label, actual, expected):
        if actual != expected:
            failures.append(f"{scenario}.{label}: expected {expected!r}, got {actual!r}")

    # 1. Journal discrepancy (like #118)
    s1 = root / "journal_discrepancy"
    e1 = load_events(s1 / "events.jsonl")
    c1 = load_json(s1 / "context.json")
    p1 = build_packet(e1, c1)
    r1_author = validate_and_translate(e1, c1, load_json(s1 / "decision_author.json"))
    r1_incomplete = validate_and_translate(e1, c1, load_json(s1 / "decision_incomplete.json"))
    r1_valid = validate_and_translate(e1, c1, load_json(s1 / "decision_valid.json"))
    scenarios["journal_discrepancy"] = {
        "packet_status": p1["disposition_needed"]["status"],
        "unresolved_ids": p1["disposition_needed"]["required_finding_ids"],
        "author_attempt_status": r1_author["status"],
        "author_error_codes": [e["code"] for e in r1_author["errors"]],
        "incomplete_attempt_status": r1_incomplete["status"],
        "incomplete_error_codes": [e["code"] for e in r1_incomplete["errors"]],
        "valid_status": r1_valid["status"],
        "route_before": r1_valid["route_before"]["recommendation"],
        "route_after": r1_valid["route_after"]["recommendation"],
    }
    expect("journal_discrepancy", "packet_status", scenarios["journal_discrepancy"]["packet_status"], "adjudication_required")
    expect("journal_discrepancy", "unresolved_ids", scenarios["journal_discrepancy"]["unresolved_ids"], ["final-write-journal", "partial-export-header"])
    expect("journal_discrepancy", "author_attempt_status", r1_author["status"], "rejected")
    expect("journal_discrepancy", "author_error_codes", scenarios["journal_discrepancy"]["author_error_codes"], ["author_cannot_adjudicate"])
    expect("journal_discrepancy", "incomplete_attempt_status", r1_incomplete["status"], "rejected")
    expect("journal_discrepancy", "incomplete_error_codes", scenarios["journal_discrepancy"]["incomplete_error_codes"], ["incomplete_coverage"])
    expect("journal_discrepancy", "valid_status", r1_valid["status"], "accepted")
    expect("journal_discrepancy", "route_after", r1_valid["route_after"]["recommendation"], "fix")

    # 2. Missing fifth verdict (like #109)
    s2 = root / "missing_fifth_verdict"
    e2 = load_events(s2 / "events.jsonl")
    c2 = load_json(s2 / "context.json")
    p2 = build_packet(e2, c2)
    r2_incomplete = validate_and_translate(e2, c2, load_json(s2 / "decision_incomplete.json"))
    r2_valid = validate_and_translate(e2, c2, load_json(s2 / "decision_valid.json"))
    scenarios["missing_fifth_verdict"] = {
        "packet_status": p2["disposition_needed"]["status"],
        "verdict_completeness": p2["review_rounds"]["verdict_completeness"],
        "missing_verdict_rounds": p2["disposition_needed"]["required_missing_verdict_rounds"],
        "route_stream_rounds_before": p2["route_summary"]["review_rounds_in_stream"],
        "raw_route_before": r2_valid["raw_route_before_recommendation"],
        "route_before": r2_valid["route_before"]["recommendation"],
        "incomplete_attempt_status": r2_incomplete["status"],
        "incomplete_error_codes": [e["code"] for e in r2_incomplete["errors"]],
        "valid_status": r2_valid["status"],
        "route_after": r2_valid["route_after"]["recommendation"],
    }
    expect("missing_fifth_verdict", "verdict_completeness", p2["review_rounds"]["verdict_completeness"], "missing_data")
    expect("missing_fifth_verdict", "missing_verdict_rounds", scenarios["missing_fifth_verdict"]["missing_verdict_rounds"], [5])
    expect("missing_fifth_verdict", "raw_route_before", r2_valid["raw_route_before_recommendation"], "review")
    expect("missing_fifth_verdict", "route_before", r2_valid["route_before"]["recommendation"], "adjudicate")
    expect("missing_fifth_verdict", "incomplete_attempt_status", r2_incomplete["status"], "rejected")
    expect("missing_fifth_verdict", "incomplete_error_codes", scenarios["missing_fifth_verdict"]["incomplete_error_codes"], ["incomplete_missing_verdict_coverage"])
    expect("missing_fifth_verdict", "valid_status", r2_valid["status"], "accepted")
    expect("missing_fifth_verdict", "route_after", r2_valid["route_after"]["recommendation"], "operator decision")

    # 3. Repeated nits
    s3 = root / "repeated_nits"
    e3 = load_events(s3 / "events.jsonl")
    c3 = load_json(s3 / "context.json")
    p3 = build_packet(e3, c3)
    r3_valid = validate_and_translate(e3, c3, load_json(s3 / "decision_valid.json"))
    nit_ids = [n["id"] for n in p3["non_blocking_context"]["nits"]]
    nit_repeats = {n["id"]: n["repeats"] for n in p3["non_blocking_context"]["nits"]}
    oos_ids = [o["id"] for o in p3["non_blocking_context"]["out_of_scope"]]
    scenarios["repeated_nits"] = {
        "packet_status": p3["disposition_needed"]["status"],
        "verdict_completeness": p3["review_rounds"]["verdict_completeness"],
        "unresolved_ids": p3["disposition_needed"]["required_finding_ids"],
        "nit_count": len(nit_ids),
        "nit_ids": nit_ids,
        "nit_repeats": nit_repeats,
        "out_of_scope_ids": oos_ids,
        "valid_status": r3_valid["status"],
        "route_before": r3_valid["route_before"]["recommendation"],
        "route_after": r3_valid["route_after"]["recommendation"],
    }
    expect("repeated_nits", "verdict_completeness", p3["review_rounds"]["verdict_completeness"], "complete_no_unresolved")
    expect("repeated_nits", "unresolved_ids", p3["disposition_needed"]["required_finding_ids"], [])
    expect("repeated_nits", "nit_ids", nit_ids, ["trailing-comma"])
    expect("repeated_nits", "nit_repeats", nit_repeats, {"trailing-comma": 4})
    expect("repeated_nits", "out_of_scope_ids", oos_ids, ["dark-mode"])
    expect("repeated_nits", "valid_status", r3_valid["status"], "accepted")
    expect("repeated_nits", "route_after", r3_valid["route_after"]["recommendation"], "operator decision")

    # 4. Changed base
    s4 = root / "changed_base"
    e4 = load_events(s4 / "events.jsonl")
    c4 = load_json(s4 / "context.json")
    p4 = build_packet(e4, c4)
    r4_stale_base = validate_and_translate(e4, c4, load_json(s4 / "decision_stale_base.json"))
    r4_clear = validate_and_translate(e4, c4, load_json(s4 / "decision_clear_blocked.json"))
    r4_uphold = validate_and_translate(e4, c4, load_json(s4 / "decision_uphold.json"))
    scenarios["changed_base"] = {
        "packet_status": p4["disposition_needed"]["status"],
        "base_status": p4["revision_state"]["base_status"],
        "can_clear_findings": p4["disposition_needed"]["can_clear_findings"],
        "stale_base_status": r4_stale_base["status"],
        "stale_base_error_codes": [e["code"] for e in r4_stale_base["errors"]],
        "clear_attempt_status": r4_clear["status"],
        "clear_error_codes": [e["code"] for e in r4_clear["errors"]],
        "uphold_status": r4_uphold["status"],
        "route_before": r4_uphold["route_before"]["recommendation"],
        "route_after": r4_uphold["route_after"]["recommendation"],
    }
    expect("changed_base", "base_status", p4["revision_state"]["base_status"], "changed")
    expect("changed_base", "can_clear_findings", p4["disposition_needed"]["can_clear_findings"], False)
    expect("changed_base", "stale_base_status", r4_stale_base["status"], "rejected")
    expect("changed_base", "stale_base_error_codes", scenarios["changed_base"]["stale_base_error_codes"], ["base_mismatch"])
    expect("changed_base", "clear_attempt_status", r4_clear["status"], "rejected")
    expect("changed_base", "clear_error_codes", scenarios["changed_base"]["clear_error_codes"], ["changed_base_blocks_clearing"])
    expect("changed_base", "uphold_status", r4_uphold["status"], "accepted")
    expect("changed_base", "route_after", r4_uphold["route_after"]["recommendation"], "fix")

    return {
        "mode": "synthetic_offline_replay",
        "verified": len(failures) == 0,
        "failures": failures,
        "scenarios": scenarios,
    }


def _same_path_or_file(path_a, path_b):
    pa, pb = Path(path_a), Path(path_b)
    if pa.resolve() == pb.resolve():
        return True
    if pa.exists() and pb.exists():
        try:
            return os.path.samefile(pa, pb)
        except OSError:
            return False
    return False


def _regular_output_exists(target):
    """Allow only new destinations or regular files, without following links."""
    try:
        mode = target.lstat().st_mode
    except FileNotFoundError:
        return False
    if stat.S_ISDIR(mode):
        raise ValueError(f"output destination is a directory: {target}")
    if not stat.S_ISREG(mode):
        raise ValueError(f"output destination must be a regular file, not a symlink or special file: {target}")
    return True


def _validate_output_paths(outputs, inputs):
    """Preflight all output paths against inputs (including hard links) and one another."""
    active = [p for p in outputs if p is not None]
    for target in active:
        tpath = Path(target)
        parent = tpath.parent
        if not parent.exists() or not parent.is_dir():
            raise ValueError(f"output parent is not an existing directory: {parent}")
        _regular_output_exists(tpath)
        for src in inputs:
            if _same_path_or_file(target, src):
                raise ValueError(f"refusing to overwrite input file {target}")
    for i, first in enumerate(active):
        for second in active[i + 1:]:
            if _same_path_or_file(first, second):
                raise ValueError(f"output destinations refer to the same file: {first} and {second}")


def _atomic_write_many(writes):
    """Stage all temporary files before replacing destinations, with best-effort rollback on failure."""
    staged = []
    backups = []
    replaced = []
    created_temps = []
    try:
        for path, text in writes:
            target = Path(path)
            fd, tmp_name = tempfile.mkstemp(prefix=".adjudication-tmp-", dir=str(target.parent))
            created_temps.append(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            backup_name = None
            if _regular_output_exists(target):
                bfd, backup_name = tempfile.mkstemp(prefix=".adjudication-bak-", dir=str(target.parent))
                created_temps.append(backup_name)
                with os.fdopen(bfd, "wb") as bhandle:
                    # A destination can change between preflight and open. Never
                    # wait for a FIFO writer or read from a non-regular descriptor.
                    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                    with os.fdopen(os.open(target, flags), "rb") as source:
                        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                            raise ValueError(f"output destination is not a regular file: {target}")
                        shutil.copyfileobj(source, bhandle)
                backups.append(backup_name)
            staged.append((tmp_name, target, backup_name))

        for tmp_name, target, backup_name in staged:
            _regular_output_exists(target)
            os.replace(tmp_name, target)
            replaced.append((target, backup_name))
    except Exception:
        for prev_target, backup_name in reversed(replaced):
            try:
                # A link or special file now at this name is not our output.
                _regular_output_exists(prev_target)
                if backup_name is not None:
                    os.replace(backup_name, prev_target)
                else:
                    os.unlink(prev_target)
            except (OSError, ValueError):
                pass
        for leftover in created_temps:
            try:
                os.unlink(leftover)
            except OSError:
                pass
        raise
    else:
        for backup_name in backups:
            try:
                os.unlink(backup_name)
            except OSError:
                pass


def _format_jsonl(events):
    return "".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="generate a local adjudication packet")
    gen.add_argument("--events", required=True, help="review/route.py JSONL event stream")
    gen.add_argument("--context", required=True, help="local issue context JSON file")
    gen.add_argument("--format", choices=("json", "markdown"), default="json")
    gen.add_argument("--out", help="optional output path (never overwrites inputs)")

    val = sub.add_parser("validate", help="validate a decision artifact and translate into route events")
    val.add_argument("--events", required=True, help="review/route.py JSONL event stream")
    val.add_argument("--context", required=True, help="local issue context JSON file")
    val.add_argument("--decision", required=True, help="structured decision artifact JSON file")
    val.add_argument("--emit-events", help="optional JSONL output path for translated events only (append-only safe streams)")
    val.add_argument("--emit-stream", help="optional JSONL output path for issue-scoped chronologically reconciled stream")

    rep = sub.add_parser("replay", help="replay and verify the four bundled synthetic verification scenarios")
    rep.add_argument("--format", choices=("text", "json"), default="text")

    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            _validate_output_paths((args.out,), (args.events, args.context))
            events = load_events(args.events)
            context = load_json(args.context)
            packet = build_packet(events, context)
            rendered = render_markdown(packet) if args.format == "markdown" else json.dumps(packet, indent=2) + "\n"
            if args.out:
                _atomic_write_many([(args.out, rendered)])
            else:
                sys.stdout.write(rendered)
            return 0

        if args.command == "validate":
            inputs = (args.events, args.context, args.decision)
            _validate_output_paths((args.emit_events, args.emit_stream), inputs)
            try:
                context = load_json(args.context)
                decision = load_json(args.decision)
            except ValueError:
                # Duplicate JSON keys can themselves contain restricted data.
                raise ValueError("cannot verify access boundary: invalid context or decision JSON") from None
            result = _boundary_rejection(context, decision)
            if result is None:
                result = validate_and_translate(load_events(args.events), context, decision)
            if result["status"] == "accepted":
                if args.emit_events and not result["append_only_safe"]:
                    raise ValueError(
                        "cannot use --emit-events when a missing-verdict round precedes an existing later event; use --emit-stream"
                    )
                pending_writes = []
                if args.emit_events:
                    pending_writes.append((args.emit_events, _format_jsonl(result["events"])))
                if args.emit_stream:
                    pending_writes.append((args.emit_stream, _format_jsonl(result["reconciled_stream"])))
                if pending_writes:
                    _atomic_write_many(pending_writes)
            cli_output = {k: v for k, v in result.items() if k != "reconciled_stream"}
            sys.stdout.write(json.dumps(cli_output, indent=2) + "\n")
            return 0 if result["status"] == "accepted" else 1

        if args.command == "replay":
            report = replay_verification_scenarios()
            if args.format == "json":
                sys.stdout.write(json.dumps(report, indent=2) + "\n")
            else:
                for name, row in report["scenarios"].items():
                    sys.stdout.write(f"{name}: {json.dumps(row, sort_keys=True)}\n")
                if not report["verified"]:
                    for failure in report["failures"]:
                        sys.stderr.write(f"verification failed: {failure}\n")
            return 0 if report["verified"] else 1
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
