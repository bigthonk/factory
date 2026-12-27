"""Private, scoped approval and support observations for the runtime report."""
from dataclasses import dataclass
from typing import Optional

from . import Target, _name, _seconds


@dataclass(frozen=True, repr=False)
class Approval:
    """One required handoff and the supporting revision its owner reviewed."""

    record_id: int
    revision: str
    approved_at: int
    expires_at: int


@dataclass(frozen=True, repr=False)
class Revision:
    """Authoritative latest support for a handoff, including withdrawals."""

    record_id: int
    revision: str
    state: str  # verified or withdrawn


@dataclass(frozen=True, repr=False)
class Inventory:
    """Trusted launcher inputs. The checksum pins the approved delivery note."""

    target: Target
    authorized: Optional[bool]
    observed_at: int
    checksum: str
    approvals: tuple[Approval, ...]
    revisions: Optional[tuple[Revision, ...]]


def _unknown(reason, action="restore_history"):
    return dict(state="insufficient_history", reason=reason, owner_action=action)


def _reference(approval, heads, at, now):
    start, end = approval.approved_at, approval.expires_at
    if (not _name(approval.revision) or not _seconds(start) or not _seconds(end)
            or not start < end or start > at):
        return _unknown("invalid_approval")
    head = heads[0] if len(heads) == 1 and _name(heads[0].revision) else None
    if head and head.state == "withdrawn":
        result = dict(state="pending_reapproval", reason="withdrawn",
                      owner_action="retire_or_replace")
    elif now >= end:
        result = dict(state="expired_approval", reason="expired", owner_action="review_expiry")
    elif not head:
        result = _unknown("missing_or_ambiguous_revision")
    elif head.state != "verified":
        result = _unknown("unverified_revision")
    elif head.revision != approval.revision:
        result = dict(state="pending_reapproval", reason="revision_changed",
                      owner_action="review_replacement")
    else:
        result = dict(state="current", reason="verified", owner_action=None)
    return dict(result, approved_at=start, expires_at=end)


def _support(target, latest, inventories, now, max_age):
    matches = [item for item in inventories if isinstance(item, Inventory) and item.target == target]
    if len(matches) != 1:
        return _unknown("missing_or_ambiguous_inventory")
    item, = matches
    if item.authorized is not True:
        return _unknown("access_denied" if item.authorized is False else "access_unknown",
                        "verify_access")
    if (not _seconds(item.observed_at) or not latest.at <= item.observed_at <= now
            or now - item.observed_at > max_age):
        return _unknown("invalid_inventory_time")
    if (not _name(item.checksum) or item.checksum != latest.checksum
            or not latest.records or type(item.approvals) is not tuple):
        return _unknown("unmatched_manifest")

    # Require exact coverage in both directions, even on multiline briefs.
    ids = []
    for approval in item.approvals:
        if (not isinstance(approval, Approval) or not _seconds(approval.record_id)
                or not approval.record_id):
            return _unknown("invalid_manifest")
        ids.append(approval.record_id)
    if len(set(ids)) != len(ids) or sorted(ids) != sorted(latest.records):
        return _unknown("unmatched_manifest")

    heads = {key: [] for key in ids}
    if item.revisions is not None:
        if type(item.revisions) is not tuple:
            return _unknown("invalid_inventory")
        for entry in item.revisions:
            if (not isinstance(entry, Revision) or not _seconds(entry.record_id)
                    or not entry.record_id):
                return _unknown("invalid_inventory")
            if entry.record_id in heads:
                heads[entry.record_id].append(entry)

    references = [
        dict(reference_id=i, **_reference(approval, heads[approval.record_id], latest.at, now))
        for i, approval in enumerate(item.approvals, 1)
    ]
    # Missing history on another record must not mask a known stale reference.
    stale = next((ref for ref in references if ref["state"] in
                  ("pending_reapproval", "expired_approval")), None)
    first = stale or next((ref for ref in references if ref["state"] != "current"), references[0])
    return dict(state=first["state"], reason=first["reason"], owner_action=first["owner_action"],
                first_stale_id=stale["reference_id"] if stale else None,
                observed_at=item.observed_at, references=references)


def assess(target, latest, row, inventories, now, max_age):
    """Check access before joining private data. Keep transport independent."""
    if (not latest or not _name(target.identity) or latest.identity != target.identity
            or not latest.scope or row["expected_scope_id"] != row["scope_id"]
            or row["last_successful_lookup"] != latest.at):
        return dict(transport="unverified", **_unknown("unconfirmed_lookup"))
    transport = "fresh" if row["receipt_age_seconds"] <= max_age else "stale"
    if not latest.delivered:
        return dict(transport=transport, **_unknown("no_delivery"))
    return dict(transport=transport, **_support(target, latest, inventories, now, max_age))
