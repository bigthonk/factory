"""Generate post-limit adjudication packets and validate structured decisions.

Consumes review/route.py event streams and local authorized round context.
Never approves, modifies branches, invokes commands from review text, or merges.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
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
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path}: invalid UTF-8: {exc}") from exc
    events = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line, object_pairs_hook=_unique_keys)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"{path}:{lineno}: {exc}") from exc
        if not isinstance(row, dict):
            raise ValueError(f"{path}:{lineno}: expected JSON object")
        events.append(row)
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
    authors = set()
    review_events = []
    review_by_id = {}
    issue_events = []
    for event in unique_events:
        if event.get("issue") != issue:
            continue
        issue_events.append(event)
        kind = event.get("kind")
        if kind in ("started", "revised"):
            revisions.append(event["revision"])
            authors.add(_identity(event["author"]))
        elif kind == "review":
            review_events.append(event)
            review_by_id[event["id"]] = event
    return {
        "issue_events": issue_events,
        "revisions": revisions,
        "authors": authors,
        "review_events": review_events,
        "review_by_id": review_by_id,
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


def _parse_authorized_rounds(context, facts, route_row, reviewed_revision, reviewed_base):
    if "authorized_rounds" not in context or context["authorized_rounds"] is None:
        raise ValueError("expected a list in 'authorized_rounds'")
    raw_rounds = context["authorized_rounds"]
    if not isinstance(raw_rounds, list):
        raise ValueError("expected a list in 'authorized_rounds'")

    review_summary_by_id = {row["event"]: row for row in route_row["reviews"]}
    review_order = [event["id"] for event in facts["review_events"]]
    known_revisions = set(facts["revisions"])

    parsed = []
    seen_event_ids = []
    reviewers = set()
    missing_identities = []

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
            if event_id in seen_event_ids:
                raise ValueError(f"authorized_rounds[{round_no}]: duplicate event_id {event_id!r}")
            seen_event_ids.append(event_id)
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
            reviewers.add(event_reviewer)
            summary = review_summary_by_id[event_id]
            parsed.append({
                "round": round_no,
                "status": "completed",
                "data_status": "recorded",
                "event_id": event_id,
                "reviewer": event_reviewer,
                "revision": event_revision,
                "base_revision": base_rev,
                "findings_reported": [f["id"] for f in event.get("findings", [])],
                "fixed_claimed": [f["id"] for f in event.get("fixed", [])],
                "newly_reproduced_blockers": list(summary["newly_reproduced_blockers"]),
                "other_new": list(summary["other_new"]),
                "duplicates": list(summary["duplicates"]),
                "already_closed": list(summary["already_closed"]),
                "out_of_scope": list(summary["out_of_scope"]),
                "reason": _optional_utf8_text(item, "reason", f"authorized_rounds[{round_no}].reason"),
                "note": note,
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
            parsed.append({
                "round": round_no,
                "status": "missing_verdict",
                "data_status": "missing_data",
                "event_id": None,
                "reviewer": reviewer_norm,
                "revision": supplied_revision,
                "base_revision": base_rev,
                "findings_reported": [],
                "fixed_claimed": [],
                "newly_reproduced_blockers": [],
                "other_new": [],
                "duplicates": [],
                "already_closed": [],
                "out_of_scope": [],
                "reason": reason,
                "note": note,
            })

    if reviewed_base is not None:
        latest_on_reviewed = [
            rnd for rnd in parsed
            if rnd["revision"] == reviewed_revision and rnd["base_revision"] is not None
        ]
        if latest_on_reviewed and latest_on_reviewed[-1]["base_revision"] != reviewed_base:
            rnd = latest_on_reviewed[-1]
            raise ValueError(
                f"authorized_rounds[{rnd['round']}]: latest base_revision {rnd['base_revision']!r} "
                f"for reviewed_revision {reviewed_revision!r} conflicts with reviewed_base {reviewed_base!r}"
            )

    if seen_event_ids != review_order:
        unauthorized = [eid for eid in review_order if eid not in seen_event_ids]
        if unauthorized:
            raise ValueError(
                f"review event(s) in stream are not in authorized_rounds: {', '.join(unauthorized)}"
            )
        raise ValueError("authorized_rounds completed event_ids must match event stream order")

    return parsed, reviewers, missing_identities


def _all_findings_by_id(route_row):
    findings = {}
    for bucket in ("unresolved", "nits", "out_of_scope", "closed"):
        for finding in route_row[bucket]:
            findings[finding["id"]] = finding
    return findings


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


def _collect_prior_responses(context, facts, route_row, all_findings, round_count):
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
                matched_reject = [
                    r for r in rejected_reasons if r.startswith(f"{fid}:")
                ]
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
            if fid not in all_findings:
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


def _format_finding(finding, criteria_map, responses_by_finding, head_revision, *, is_unresolved):
    reports = []
    commands = []
    seen_commands = set()
    has_any_evidence = False
    for report in finding["reports"]:
        ev = report.get("evidence")
        if ev is not None:
            has_any_evidence = True
            inert_ev = _inert_evidence(ev)
            cmd_key = (ev["command"], ev.get("revision"))
            if cmd_key not in seen_commands:
                seen_commands.add(cmd_key)
                commands.append({
                    "text": ev["command"],
                    "revision": ev.get("revision"),
                    "inert": True,
                    "executable": False,
                })
            reports.append({
                "severity": report["severity"],
                "scope": report["scope"],
                "claim": report["claim"],
                "evidence_status": "recorded",
                "evidence": inert_ev,
            })
        else:
            reports.append({
                "severity": report["severity"],
                "scope": report["scope"],
                "claim": report["claim"],
                "evidence_status": "missing",
                "evidence": None,
            })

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
        "evidence_status": "recorded" if has_any_evidence else "missing",
        "first_seen": finding["first_seen"],
        "last_seen": finding["last_seen"],
        "repeats": finding["repeats"],
        "upheld": finding["upheld"],
        "criteria_status": "mapped" if linked_criteria else "unmapped",
        "criteria": linked_criteria,
        "reports": reports,
        "reproduction_commands": commands,
        "prior_responses": responses_by_finding.get(finding["id"], []),
        "closed": closed_detail,
    }
    if is_unresolved:
        formatted["disposition_needed"] = {
            "required": True,
            "allowed_decisions": list(ALLOWED_FINDING_DECISIONS),
            "evidence_required_for": ["fixed"],
            "reason_required": True,
            "currently_undecided_on_head": finding["upheld"] != head_revision,
        }
    return formatted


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


def _compute_digest(packet_body):
    canonical = json.dumps(
        packet_body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def build_packet(events, context):
    """Build a deterministic adjudication packet from route events and local context."""
    if not isinstance(context, dict):
        raise ValueError("expected a JSON object for context")
    extra_ctx = set(context.keys()) - ALLOWED_CONTEXT_KEYS
    if extra_ctx:
        raise ValueError(f"unexpected context field(s): {', '.join(sorted(extra_ctx))}")

    issue = _require_utf8_text(context.get("issue"), "'issue'")
    limit = context.get("limit", DEFAULT_LIMIT)
    _require_pos_int(limit, "'limit'")

    unique_events = _dedupe_events(events)
    routed = ROUTE.route(unique_events, limit=limit)
    if issue not in routed["issues"]:
        raise ValueError(f"issue {issue!r} not found in event stream")
    route_row = routed["issues"][issue]
    facts = _issue_stream_facts(unique_events, issue)

    head_revision = route_row["revision"]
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
    rounds, round_reviewers, missing_identities = _parse_authorized_rounds(
        context, facts, route_row, reviewed_revision, reviewed_base
    )

    all_findings = _all_findings_by_id(route_row)
    criteria_map = _parse_finding_criteria(context, all_findings, criteria_by_id)
    responses_by_finding = _collect_prior_responses(context, facts, route_row, all_findings, len(rounds))

    unresolved = [
        _format_finding(f, criteria_map, responses_by_finding, head_revision, is_unresolved=True)
        for f in route_row["unresolved"]
    ]
    nits = [
        _format_finding(f, criteria_map, responses_by_finding, head_revision, is_unresolved=False)
        for f in route_row["nits"]
    ]
    out_of_scope = [
        _format_finding(f, criteria_map, responses_by_finding, head_revision, is_unresolved=False)
        for f in route_row["out_of_scope"]
    ]
    closed = [
        _format_finding(f, criteria_map, responses_by_finding, head_revision, is_unresolved=False)
        for f in route_row["closed"]
    ]

    existing_finding_ids = set(all_findings.keys())
    missing_verdicts = []
    for rnd in rounds:
        if rnd["status"] == "missing_verdict":
            tracking_id = _allocate_tracking_id(rnd["round"], existing_finding_ids)
            missing_verdicts.append({
                "round": rnd["round"],
                "tracking_id": tracking_id,
                "reviewer": rnd["reviewer"],
                "revision": rnd["revision"],
                "base_revision": rnd["base_revision"],
                "reason": rnd["reason"],
                "data_status": "missing_data",
                "disposition_needed": {
                    "required": True,
                    "allowed_decisions": list(ALLOWED_MISSING_VERDICT_DECISIONS),
                    "reason_required": True,
                },
            })

    attempted = len(rounds)
    completed = sum(1 for r in rounds if r["status"] == "completed")
    missing_verdict_count = len(missing_verdicts)
    limit_reached = attempted >= limit

    if missing_verdict_count > 0:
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
            "detail": "Access boundary label not supplied; keep packet within source repository boundary.",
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

    authors = sorted(facts["authors"])
    reviewers = sorted(round_reviewers)
    ineligible = sorted(facts["authors"] | round_reviewers)
    independence_complete = len(missing_identities) == 0

    landed = route_row["recommendation"] == "none"
    already_adjudicated_on_head = (
        route_row["recommendation"] != "adjudicate"
        and any(a["revision"] == head_revision for a in route_row["adjudications"])
        and not any(f["disposition_needed"]["currently_undecided_on_head"] for f in unresolved)
        and missing_verdict_count == 0
    )

    reasons = []
    if landed:
        status = "landed"
        adjudication_required = False
        reasons.append("Landing event already observed; adjudication packet is informational only.")
    elif not revision_matches_head:
        status = "stale_revision"
        adjudication_required = True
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
        if missing_verdict_count:
            reasons.append(
                f"{missing_verdict_count} authorized round(s) have missing verdicts (missing data, not clean reviews) and require explicit disposition."
            )
        if not unresolved and missing_verdict_count == 0:
            reasons.append(
                "All completed rounds reported no unresolved blockers or should-fix findings (nits/out-of-scope only); explicit limit closure decision is required."
            )
        if base_status == "changed":
            reasons.append(
                f"Target base changed from {reviewed_base!r} to {current_base!r}; clearing to operator decision is blocked until rebased and re-verified."
            )

    can_clear = (
        adjudication_required
        and not landed
        and revision_matches_head
        and limit_reached
        and base_status == "unchanged"
        and independence_complete
        and ac_status == "present"
        and all(mv["revision"] is not None for mv in missing_verdicts)
    )
    allowed_verdicts = []
    if adjudication_required and not landed and revision_matches_head:
        if can_clear:
            allowed_verdicts.append("clear_findings")
        if unresolved or missing_verdicts:
            allowed_verdicts.extend(["uphold_fixes_required", "reject_change"])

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
            "review_rounds_in_stream": route_row["review_rounds"],
            "checks": route_row["checks"],
            "adjudications": route_row["adjudications"],
            "rejected": route_row["rejected"],
        },
        "review_rounds": {
            "limit": limit,
            "attempted": attempted,
            "completed": completed,
            "missing_verdict_count": missing_verdict_count,
            "over_limit_rounds": max(0, attempted - limit),
            "limit_reached": limit_reached,
            "verdict_completeness": verdict_completeness,
            "rounds": rounds,
        },
        "unresolved_findings": unresolved,
        "missing_verdicts": missing_verdicts,
        "non_blocking_context": {
            "nits": nits,
            "out_of_scope": out_of_scope,
            "closed_findings": closed,
            "rejected_attempts": route_row["rejected"],
        },
        "owner_independence": {
            "authors": authors,
            "reviewers": reviewers,
            "ineligible_adjudicators": ineligible,
            "independence_complete": independence_complete,
            "missing_identities": missing_identities,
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
            "required_finding_ids": [f["id"] for f in unresolved],
            "required_missing_verdict_rounds": [mv["round"] for mv in missing_verdicts],
            "can_clear_findings": can_clear,
            "allowed_verdicts": allowed_verdicts,
            "prohibited_actions": list(PROHIBITED_ACTIONS),
        },
        "missing_data": missing_data,
    }
    packet = dict(packet_body, packet_digest=_compute_digest(packet_body))
    return packet


def _allocate_event_id(prefix, existing_ids):
    idx = 1
    while f"{prefix}-{idx}" in existing_ids:
        idx += 1
    eid = f"{prefix}-{idx}"
    existing_ids.add(eid)
    return eid


def _reject_result(packet, route_before, errors):
    return {
        "status": "rejected",
        "pending": True,
        "mode": "translation_only",
        "issue": packet["issue"],
        "packet_digest": packet["packet_digest"],
        "errors": errors,
        "events": [],
        "route_before": route_before,
        "route_after": route_before,
    }


def validate_and_translate(events, context, decision_artifact):
    """Validate a structured decision artifact and translate into route.py events.

    Returns a structured dict with status 'accepted' (with translated events and
    verified route_after) or 'rejected' (with errors, empty events, and pending=True).
    Never approves, modifies branches, invokes review commands, or auto-merges.
    """
    unique_events = _dedupe_events(events)
    packet = build_packet(unique_events, context)
    limit = packet["review_rounds"]["limit"]
    route_before = ROUTE.route(unique_events, limit=limit)["issues"][packet["issue"]]

    errors = []

    def add_error(code, message):
        errors.append({"code": code, "message": message})

    if not isinstance(decision_artifact, dict):
        add_error("invalid_artifact", "decision artifact must be a JSON object")
        return _reject_result(packet, route_before, errors)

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

    # Access boundary check.
    packet_boundary = packet["access_boundary"]
    decision_boundary = decision_artifact.get("access_boundary")
    if packet_boundary is not None:
        if not isinstance(decision_boundary, str) or not decision_boundary.strip():
            add_error(
                "missing_access_boundary",
                f"decision artifact must preserve packet access_boundary {packet_boundary!r}",
            )
        elif decision_boundary != packet_boundary:
            add_error(
                "access_boundary_mismatch",
                f"decision access_boundary {decision_boundary!r} does not match packet {packet_boundary!r}",
            )
    elif decision_boundary is not None:
        add_error(
            "access_boundary_mismatch",
            "decision artifact specifies an access_boundary when the packet has none",
        )

    # Optional packet digest pinning.
    pinned_digest = decision_artifact.get("packet_digest")
    if pinned_digest is not None:
        if not isinstance(pinned_digest, str) or pinned_digest != packet["packet_digest"]:
            add_error(
                "packet_digest_mismatch",
                "decision packet_digest does not match the current adjudication packet",
            )

    # Packet eligibility checks.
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
    if not packet["owner_independence"]["independence_complete"]:
        add_error(
            "incomplete_independence_data",
            "cannot verify adjudicator independence because reviewer identities are missing: "
            + ", ".join(packet["owner_independence"]["missing_identities"]),
        )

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

    # Parse and validate per-finding decisions.
    all_findings = _all_findings_by_id(route_before)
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
            if fid not in all_findings:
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
                add_error("missing_fix_evidence" if dec == "fixed" else "invalid_evidence", f"finding {fid!r}: {exc}")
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

        uncovered_rounds = sorted(set(missing_by_round.keys()) - seen_mv_rounds)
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
            d["decision"] == "uphold" and ROUTE.holds(all_findings[d["id"]])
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

    if errors:
        return _reject_result(packet, route_before, errors)

    # Translate into existing review/route.py events.
    existing_ids = {event["id"] for event in unique_events}
    next_minute = max((event["minute"] for event in unique_events), default=0)
    translated_events = []

    for mv_dec in sorted(parsed_mv_decisions, key=lambda d: d["round"]):
        mv_info = missing_by_round[mv_dec["round"]]
        rev_event_id = _allocate_event_id(f"missing-round-{mv_dec['round']}", existing_ids)
        translated_events.append({
            "id": rev_event_id,
            "minute": next_minute,
            "issue": packet["issue"],
            "kind": "review",
            "reviewer": mv_info["reviewer"],
            "revision": mv_info["revision"],
            "findings": [{
                "id": mv_dec["tracking_id"],
                "severity": "blocker",
                "scope": "in",
                "claim": (
                    f"Authorized review round {mv_dec['round']} ended without a verdict "
                    f"(missing data, not a negative result): {mv_info['reason']}"
                ),
            }],
        })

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
    translated_events.append({
        "id": adj_event_id,
        "minute": next_minute,
        "issue": packet["issue"],
        "kind": "adjudication",
        "adjudicator": adjudicator_raw.strip(),
        "revision": head_revision,
        "decisions": route_decisions,
    })

    # Verify translated events cleanly through review/route.py.
    combined = unique_events + translated_events
    route_after = ROUTE.route(combined, limit=limit)["issues"][packet["issue"]]
    prior_rejected_count = len(route_before["rejected"])
    if len(route_after["rejected"]) != prior_rejected_count:
        new_rejections = route_after["rejected"][prior_rejected_count:]
        add_error(
            "route_rejected_translation",
            f"review/route.py rejected translated event(s): {new_rejections}",
        )
        return _reject_result(packet, route_before, errors)
    if verdict in ("uphold_fixes_required", "reject_change") and route_after["recommendation"] != "fix":
        add_error(
            "unexpected_post_adjudication_state",
            f"expected review/route.py recommendation 'fix' after {verdict!r}, got {route_after['recommendation']!r}",
        )
        return _reject_result(packet, route_before, errors)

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
        "access_boundary": packet_boundary,
        "packet_digest": packet["packet_digest"],
        "errors": [],
        "events": translated_events,
        "route_before": route_before,
        "route_after": route_after,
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


def render_markdown(packet):
    """Render an adjudication packet as human-readable Markdown with inert commands."""
    rev = packet["revision_state"]
    rounds = packet["review_rounds"]
    disp = packet["disposition_needed"]
    indep = packet["owner_independence"]

    lines = [
        f"# Adjudication Packet: `{packet['issue']}`",
        "",
        f"- **Mode:** `{packet['mode']}` (never approves, modifies branches, runs commands, or auto-merges)",
        f"- **Packet digest:** `{packet['packet_digest']}`",
        f"- **Access boundary:** `{packet['access_boundary']}` (`{packet['access_boundary_status']}`)",
        f"- **Reviewed / head revision:** `{rev['reviewed_revision']}` / `{rev['head_revision']}` (`{rev['revision_status']}`)",
        f"- **Reviewed / current base:** `{rev['reviewed_base']}` / `{rev['current_base']}` (`{rev['base_status']}`)",
        f"- **Checks on head:** `{rev['checks_on_head']}`",
        f"- **Authorized rounds:** {rounds['attempted']}/{rounds['limit']} attempted ({rounds['completed']} completed, {rounds['missing_verdict_count']} missing verdict; `{rounds['verdict_completeness']}`)",
        f"- **Disposition status:** `{disp['status']}`",
        "",
        "## Issue Acceptance Criteria",
        "",
    ]
    if packet["acceptance_criteria"]:
        for ac in packet["acceptance_criteria"]:
            lines.append(f"- **{ac['id']}:** {ac['text']}")
    else:
        lines.append(f"- _None ({packet['acceptance_criteria_status']})._")

    lines.extend(["", "## Exact Disposition Needed", ""])
    for reason in disp["reasons"]:
        lines.append(f"- {reason}")
    lines.append(
        f"- **Required finding IDs:** {', '.join(disp['required_finding_ids']) or 'none'}"
    )
    lines.append(
        f"- **Required missing-verdict rounds:** {', '.join(map(str, disp['required_missing_verdict_rounds'])) or 'none'}"
    )
    lines.append(
        f"- **Allowed verdicts:** {', '.join(disp['allowed_verdicts']) or 'none (refresh packet or rebase first)'}"
    )

    lines.extend(["", "## Owner Independence", ""])
    lines.append(f"- **Authors:** {', '.join(indep['authors']) or 'none'}")
    lines.append(f"- **Reviewers:** {', '.join(indep['reviewers']) or 'none'}")
    lines.append(f"- **Ineligible adjudicators:** {', '.join(indep['ineligible_adjudicators']) or 'none'}")
    lines.append(f"- **Independence complete:** `{indep['independence_complete']}`")
    if indep["missing_identities"]:
        lines.append(f"- **Missing identities:** {', '.join(indep['missing_identities'])}")

    lines.extend(["", "## Unresolved Findings", ""])
    if not packet["unresolved_findings"]:
        lines.append("_No unresolved blockers or should-fix findings._")
    else:
        for finding in packet["unresolved_findings"]:
            crit_ids = ", ".join(c["id"] for c in finding["criteria"]) or "unmapped"
            lines.extend([
                f"### `{finding['id']}` ({finding['severity']}, scope={finding['scope']}, reproduced={finding['reproduced']})",
                "",
                f"- **Criteria:** {crit_ids} (`{finding['criteria_status']}`)",
                f"- **Seen:** first `{finding['first_seen']}`, last `{finding['last_seen']}`, repeats {finding['repeats']}, evidence `{finding['evidence_status']}`",
            ])
            for rep in finding["reports"]:
                lines.append(f"- **Claim ({rep['severity']}):** {rep['claim']}")
                if rep["evidence"] is not None:
                    cmd = rep["evidence"]["reproduction_command"]["text"]
                    lines.append(
                        f"  - **Reproduction command (inert text, do not auto-execute):** {_md_code_span(cmd)}"
                    )
                    lines.append(f"  - **Observed:** {rep['evidence']['observed']}")
                else:
                    lines.append("  - **Evidence:** _missing_")
            if finding["prior_responses"]:
                lines.append("- **Prior responses:**")
                for resp in finding["prior_responses"]:
                    lines.append(
                        f"  - `{resp['by']}` on `{resp['revision']}` (`{resp['action']}`, {resp['source']}): {resp['message']}"
                    )
            else:
                lines.append("- **Prior responses:** _none_")
            lines.append("")

    if packet["missing_verdicts"]:
        lines.extend(["## Missing Verdicts (Missing Data, Not Negative Results)", ""])
        for mv in packet["missing_verdicts"]:
            lines.append(
                f"- **Round {mv['round']}** (`{mv['tracking_id']}`): reviewer=`{mv['reviewer']}`, "
                f"revision=`{mv['revision']}`, reason: {mv['reason']}"
            )
        lines.append("")

    if packet["missing_data"]:
        lines.extend(["## Missing Data", ""])
        for gap in packet["missing_data"]:
            lines.append(f"- `{gap['field']}`: {gap['detail']}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def replay_verification_scenarios(fixtures_dir=FIXTURES_DIR):
    """Replay all bundled synthetic scenarios offline and report measured outcomes."""
    root = Path(fixtures_dir)
    scenarios = {}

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
        "incomplete_attempt_status": r2_incomplete["status"],
        "incomplete_error_codes": [e["code"] for e in r2_incomplete["errors"]],
        "valid_status": r2_valid["status"],
        "route_before": r2_valid["route_before"]["recommendation"],
        "route_after": r2_valid["route_after"]["recommendation"],
    }

    # 3. Repeated nits
    s3 = root / "repeated_nits"
    e3 = load_events(s3 / "events.jsonl")
    c3 = load_json(s3 / "context.json")
    p3 = build_packet(e3, c3)
    r3_valid = validate_and_translate(e3, c3, load_json(s3 / "decision_valid.json"))
    scenarios["repeated_nits"] = {
        "packet_status": p3["disposition_needed"]["status"],
        "verdict_completeness": p3["review_rounds"]["verdict_completeness"],
        "unresolved_ids": p3["disposition_needed"]["required_finding_ids"],
        "nit_count": len(p3["non_blocking_context"]["nits"]),
        "valid_status": r3_valid["status"],
        "route_before": r3_valid["route_before"]["recommendation"],
        "route_after": r3_valid["route_after"]["recommendation"],
    }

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

    return {"mode": "synthetic_offline_replay", "scenarios": scenarios}


def _check_not_input_path(target, inputs):
    resolved = Path(target).resolve()
    for src in inputs:
        if resolved == Path(src).resolve():
            raise ValueError(f"refusing to overwrite input file {target}")


def _write_jsonl(path, events):
    content = "".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events)
    Path(path).write_text(content, encoding="utf-8")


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
    val.add_argument("--emit-events", help="optional JSONL output path for translated events only")
    val.add_argument("--emit-stream", help="optional JSONL output path for combined original + translated stream")

    rep = sub.add_parser("replay", help="replay the four bundled synthetic verification scenarios")
    rep.add_argument("--format", choices=("text", "json"), default="text")

    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            events = load_events(args.events)
            context = load_json(args.context)
            packet = build_packet(events, context)
            rendered = render_markdown(packet) if args.format == "markdown" else json.dumps(packet, indent=2) + "\n"
            if args.out:
                _check_not_input_path(args.out, (args.events, args.context))
                Path(args.out).write_text(rendered, encoding="utf-8")
            else:
                sys.stdout.write(rendered)
            return 0

        if args.command == "validate":
            events = load_events(args.events)
            context = load_json(args.context)
            decision = load_json(args.decision)
            result = validate_and_translate(events, context, decision)
            if result["status"] == "accepted":
                inputs = (args.events, args.context, args.decision)
                if args.emit_events:
                    _check_not_input_path(args.emit_events, inputs)
                    _write_jsonl(args.emit_events, result["events"])
                if args.emit_stream:
                    _check_not_input_path(args.emit_stream, inputs)
                    _write_jsonl(args.emit_stream, _dedupe_events(events) + result["events"])
            sys.stdout.write(json.dumps(result, indent=2) + "\n")
            return 0 if result["status"] == "accepted" else 1

        if args.command == "replay":
            report = replay_verification_scenarios()
            if args.format == "json":
                sys.stdout.write(json.dumps(report, indent=2) + "\n")
            else:
                for name, row in report["scenarios"].items():
                    sys.stdout.write(f"{name}: {json.dumps(row, sort_keys=True)}\n")
            return 0
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
