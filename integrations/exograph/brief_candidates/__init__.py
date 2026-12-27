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
    by_evidence, disputed, topics = {}, set(), {}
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
        topics.setdefault(note["topic"], set()).add(note["finding"])
        targets = disputes(note)
        if targets:
            disputed.update(targets)
            disputed.add(record_id(saved))
    # Policy can stop at an unresolved citation before comparing history.
    # Index competing answers independently, including undeclared disputes.
    for saved in by_evidence.values():
        if len(topics[saved.candidate["topic"]]) > 1:
            disputed.add(record_id(saved))
    return by_evidence, disputed


def _digest(value):
    return type(value) is str and re.fullmatch(policy.DIGEST, value) is not None


def _review(preview, context, review):
    content, digest = canonical(preview), sha256(preview)
    if review is None:
        return Result("pending", "review_required", content, digest)
    if (type(review) is not Review or type(review.reviewer) is not str
            or not _digest(review.digest) or review.reviewer not in context.approvers
            or review.reviewer.casefold() == context.actor.casefold()
            or type(review.decision) is not str or review.decision not in ("approve", "reject")):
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


def _handoff(pair, bundle):
    """Identify even excluded handoffs from the same audit snapshot as the decision."""
    n = pair["audit_row"]
    if n is not None:
        row = bundle["audit"][n - 1]
        return row["evidence"], row
    if pair["evidence"] is not None:
        # A snapshot alone can identify an exclusion, never a verified use.
        m, position = pair["evidence"]
        return bundle["memory"][m - 1]["evidence"][position - 1], None
    return None, None


def _candidate(snapshot, issue, pair, name, row, support, rules, decisions):
    if issue["reopened"]:
        return Result("withheld", "reopened")
    if pair["verified"] is False:
        return Result("withheld", "not_verified")
    if name is None:
        return Result("unknown", "verification_missing")
    if name in snapshot.superseded:
        return Result("withheld", "superseded")
    access = snapshot.access
    saved, facts = snapshot.records.get(name), support.get(name)
    if type(facts) is Support and (facts.control is True or facts.current is False
                                   or facts.conflicted is True):
        return Result("withheld", "ineligible_support")
    if saved is None:
        return Result("unknown", "support_missing")
    note = saved.candidate
    if row is not None and opaque(access.project, saved.record.author) != row["writer"]:
        return Result("withheld", "evidence_changed")
    if opaque(access.project, note["issue"]) in snapshot.reopened:
        return Result("withheld", "reopened")
    if record_id(saved) in snapshot.disputed:
        return Result("withheld", "disputed")
    scope = rules.get(note["topic"])
    if scope is not None and (type(scope) is not Scope or not scope.valid()
                              or snapshot.now >= scope.expires):
        return Result("withheld", "invalid_or_expired_scope")
    if note["kind"] != "observation" or not COMMIT.fullmatch(note["revision"]):
        return Result("withheld", "policy")
    if type(facts) is not Support:
        return Result("unknown", "support_missing")
    if _digest(facts.at_use) and sha256(asdict(saved)) != facts.at_use:
        return Result("withheld", "evidence_changed")
    if type(facts.context) is not policy.Context:
        return Result("unknown", "support_incomplete")

    # Exclude only this exact record from duplicate detection. No disagreement
    # (even one acknowledged at write time) can be settled by a sharing vote.
    history = [other.history() for other in snapshot.records.values() if other is not saved]
    gate = policy.evaluate(note, facts.context, history)
    # Missing citations can short-circuit the policy's own revision check.
    if note["revision"] != facts.context.revision:
        return Result("withheld", "policy")
    if gate.reasons in (("unverified_citation",), ("history_unavailable",)):
        return Result("unknown", "support_incomplete")
    if (gate.disposition != policy.Disposition.HUMAN_REVIEW
            or gate.reasons[0] != "approval_required"):
        return Result("withheld", "policy")
    if row is None or pair["verified"] is not True:
        return Result("unknown", "verification_missing")
    if pair["stale_action"] is not False:
        return Result("unknown", "currency_missing")
    if (facts.control is not False or facts.current is not True
            or facts.conflicted is not False or not _digest(facts.at_use)):
        return Result("unknown", "support_incomplete")
    if scope is None:
        return Result("unknown", "scope_missing")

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
    return tuple(result for _, result in _evaluate(
        path, access=access, now=now, records=records, support=support,
        rules=rules, decisions=decisions))


def _evaluate(path, *, access, now, records, support, rules, decisions):
    """Pair each result with its private evidence ID for local reconciliation."""
    def failure(status, reason):
        return ((None, Result(status, reason)),)

    if type(access) is not Access or type(access.authorized) is not bool:
        return failure("unknown", "access_unknown")
    if access.authorized is not True:
        return failure("withheld", "denied")
    if access.project == "p0":
        return failure("withheld", "fixture")
    if type(access.repository) is str and not re.fullmatch(SLUG + "/" + SLUG, access.repository):
        return failure("withheld", "invalid_repository")
    if any(value is None for value in (records, support, rules, decisions)):
        return failure("unknown", "inventory_missing")
    try:
        check_project(access.project)
        if type(access.repository) is not str or not access.server.strip() or not access.vault.strip():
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
                    name, row = _handoff(pair, bundle)
                    result = _candidate(snapshot, issue, pair, name, row, support, rules, decisions)
                    results.append((name, result))
        return tuple(results) or failure("unknown", "no_linked_handoffs")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError,
            RecursionError, OverflowError):
        return failure("unknown", "unavailable")
