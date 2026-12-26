"""Propose private, review-only briefings from an authorized handoff audit."""
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Optional

from integrations.exograph import policy
from integrations.exograph.audit_export import check_project, opaque
from integrations.exograph.reconciliation.reader import disputes, locator, record_id
from integrations.exograph.worker_write.record import canonical, sha256
from integrations.exograph.worker_write.settings import SLUG
from integrations.exograph.worker_write.task import COMMIT, ISSUE
from metrics.handoff_audit import audit, inputs


@dataclass(frozen=True, repr=False)
class Access:
    """Trusted authorization for one complete export and approved record set."""
    authorized: Optional[bool]
    project: str
    repository: str
    server: str
    vault: str


@dataclass(frozen=True, repr=False)
class Support:
    """Independent inventory, keyed by the evidence name in the export."""
    at_use: str  # sha256(asdict(located_record)) pinned when evidence was used
    context: policy.Context
    control: Optional[bool]
    current: Optional[bool]
    conflicted: Optional[bool]


@dataclass(frozen=True)
class Scope:
    """An operator's routing rule for one topic within its own repository."""
    requires: tuple
    expires: int
    issue: Optional[str] = None
    capability: Optional[str] = None

    def valid(self) -> bool:
        tag = policy.FIELDS["topic"]
        if self.issue is not None and (type(self.issue) is not str or not ISSUE.fullmatch(self.issue)):
            return False
        return (type(self.requires) is tuple and 1 <= len(self.requires) <= 8
                and all(map(tag, self.requires)) and len(set(self.requires)) == len(self.requires)
                and type(self.expires) is int and 0 < self.expires <= policy.MAX_INT
                and (self.capability is None or (self.issue is None and tag(self.capability))))


@dataclass(frozen=True, repr=False)
class Review:
    """Latest authenticated decision from the separate briefing review store."""
    reviewer: str
    decision: str
    digest: str


@dataclass(frozen=True)
class Result:
    status: str
    reason: str
    preview: Optional[str] = field(default=None, repr=False)
    digest: Optional[str] = field(default=None, repr=False)
    permissions: tuple = field(default=(), init=False)


def _index(access, records):
    by_evidence, disputed = {}, set()
    for saved in records:
        note = saved.candidate
        if (saved.server != access.server or note["vault"] != access.vault
                or note["repository"] != access.repository
                or saved.record.author != note["recorded_by"]
                or canonical(json.loads(saved.record.content)["candidate"]) != canonical(note)):
            raise ValueError
        name = opaque(access.project, locator(saved))
        if name in by_evidence:
            raise ValueError
        by_evidence[name] = saved
        targets = disputes(note)
        if targets:
            disputed.update(targets)
            disputed.add(record_id(saved))
    return by_evidence, disputed


def _review(preview, context, review):
    content, digest = canonical(preview), sha256(preview)
    if review is None:
        return Result("pending", "review_required", content, digest)
    if (type(review) is not Review or review.reviewer not in context.approvers
            or review.reviewer.casefold() == context.actor.casefold()
            or review.decision not in ("approve", "reject")):
        return Result("withheld", "invalid_review")
    if review.digest != digest:
        return Result("pending", "review_mismatch", content, digest)
    if review.decision == "reject":
        return Result("withheld", "rejected")
    return Result("approved", "exact_scope", content, digest)


@dataclass(frozen=True, repr=False)
class _Snapshot:
    access: Access
    now: int
    digest: str
    records: dict
    disputed: set
    superseded: set
    reopened: set


def _candidate(snapshot, issue, pair, row, support, rules, decisions):
    if issue["reopened"]:
        return Result("withheld", "reopened")
    if pair["verified"] is None or row is None:
        return Result("unknown", "verification_missing")
    if not pair["verified"]:
        return Result("withheld", "not_verified")
    name = row["evidence"]
    if name in snapshot.superseded:
        return Result("withheld", "superseded")
    if pair["stale_action"] is not False:
        return Result("unknown", "currency_missing")

    access = snapshot.access
    saved, facts = snapshot.records.get(name), support.get(name)
    if saved is None or type(facts) is not Support:
        return Result("unknown", "support_missing")
    if facts.control is True or facts.current is False or facts.conflicted is True:
        return Result("withheld", "ineligible_support")
    if (facts.control is not False or facts.current is not True
            or facts.conflicted is not False or not facts.at_use
            or type(facts.context) is not policy.Context):
        return Result("unknown", "support_incomplete")
    note = saved.candidate
    if (opaque(access.project, saved.record.author) != row["writer"]
            or sha256(asdict(saved)) != facts.at_use):
        return Result("withheld", "evidence_changed")
    if opaque(access.project, note["issue"]) in snapshot.reopened:
        return Result("withheld", "reopened")
    if record_id(saved) in snapshot.disputed:
        return Result("withheld", "disputed")

    # Exclude only this exact record from duplicate detection. No disagreement
    # (even one acknowledged at write time) can be settled by a sharing vote.
    history = [other.history() for other in snapshot.records.values() if other is not saved]
    gate = policy.evaluate(note, facts.context, history)
    # Missing citations can short-circuit the policy's own revision check.
    if (note["kind"] != "observation" or note["revision"] != facts.context.revision
            or not COMMIT.fullmatch(note["revision"])):
        return Result("withheld", "policy")
    if gate.reasons in (("unverified_citation",), ("history_unavailable",)):
        return Result("unknown", "support_incomplete")
    if (gate.disposition != policy.Disposition.HUMAN_REVIEW
            or gate.reasons[0] != "approval_required"):
        return Result("withheld", "policy")
    scope = rules.get(note["topic"])
    if scope is None:
        return Result("unknown", "scope_missing")
    if type(scope) is not Scope or not scope.valid() or snapshot.now >= scope.expires:
        return Result("withheld", "invalid_or_expired_scope")

    preview = dict(kind="brief-proposal-v1", project=access.project,
                   service_digest=sha256(access.server), vault=access.vault,
                   repository=access.repository, revision=note["revision"],
                   scope=asdict(scope), handoff=locator(saved), content=note,
                   evidence=name, record_digest=facts.at_use, export_digest=snapshot.digest,
                   assessment=row["id"], accepted_issue=row["issue"], attempt=row["attempt"])
    return _review(preview, facts.context, decisions.get(name))


def propose(path, *, access, now, records, support, rules, decisions):
    """Rebuild proposals on every call. Only the trusted reviewer sees previews.

    Use minutes from the export's origin. Inspect completed acceptances before
    now and include all captures through now, including reopens.
    """
    if type(access) is not Access or access.authorized is None:
        return (Result("unknown", "access_unknown"),)
    if access.authorized is not True:
        return (Result("withheld", "denied"),)
    if access.project == "p0":
        return (Result("withheld", "fixture"),)
    if any(value is None for value in (records, support, rules, decisions)):
        return (Result("unknown", "inventory_missing"),)
    try:
        check_project(access.project)
        if not re.fullmatch(SLUG + "/" + SLUG, access.repository):
            return (Result("withheld", "invalid_repository"),)
        if not access.server.strip() or not access.vault.strip():
            raise ValueError
        by_name, disputed = _index(access, records)
        bundle = inputs.load(path, access.project)
        report = audit.build(bundle, 0, now, now)
        # Never ignore a later correction present in a supplied snapshot.
        if any(row.get("captured", row["minute"]) > now
               for stream in bundle.values() for row in stream):
            raise ValueError
        reopened = {e["issue"] for e in bundle["events"] if e["kind"] == "reopened"}
        rows = bundle.get("audit", [])
        superseded = {r["evidence"] for r in rows
                      if any(a.get("superseded") for a in r.get("actions", []))}
        snapshot = _Snapshot(access, now, sha256(bundle), by_name, disputed, superseded, reopened)
        results = []
        for issue in report["issues"]:
            for attempt in issue["attempts"]:
                for pair in attempt["handoffs"]:
                    n = pair["audit_row"]
                    row = rows[n - 1] if n is not None else None
                    results.append(_candidate(snapshot, issue, pair, row, support, rules, decisions))
        return tuple(results) or (Result("unknown", "no_linked_handoffs"),)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError,
            RecursionError, OverflowError):
        return (Result("unknown", "unavailable"),)
