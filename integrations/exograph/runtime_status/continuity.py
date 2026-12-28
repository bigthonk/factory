"""Compare two private observations without contacting or changing a reader."""
from dataclasses import dataclass
from typing import Optional

from integrations.exograph.preflight.capabilities import Report

from . import Target, _Receipt, _name, _seconds
from .evidence import Inventory
from .readers import Assignment, Reader, _key, _valid_build, compare_readers

# Callers can report unconfirmed access without supplying any private fields.
WITHHELD = object()


@dataclass(frozen=True, repr=False)
class Observation:
    """One authorized sample on the connection actually handling the request."""

    assignment_id: str
    assignment: Assignment
    reader: Reader
    process: Optional[str]
    connection: Optional[str]
    inventory: Optional[Inventory]
    served: Optional[tuple[tuple[int, str], ...]]  # handoff ID and support revision


def _authorized(sample):
    return (isinstance(sample.assignment, Assignment)
            and sample.assignment.authorized is True
            and (sample.inventory is None or
                 (isinstance(sample.inventory, Inventory) and sample.inventory.authorized is True)))


def _bound(sample):
    target = sample.assignment.target
    if not isinstance(target, Target) or target.enabled is not True or not _key(target):
        return False
    if not isinstance(sample.reader, Reader) or sample.reader.command != sample.assignment.command:
        return False
    if not all(map(_name, (target.repository, target.vault, target.identity,
                           sample.assignment_id, sample.assignment.command))):
        return False
    return all(item.target == target and item.target.enabled is True
               for item in (sample.reader, sample.inventory) if item is not None)


def _selection(sample):
    report = sample.assignment.selected
    return report.build if isinstance(report, Report) else None


def _compare(left, right, valid):
    if not valid(left) or not valid(right):
        return "unknown"
    return "same" if left == right else "changed"


def _served(sample, data):
    # Only compare against a manifest already validated against the delivery.
    if data == "unknown" or type(sample.served) is not tuple:
        return None
    revisions = {}
    for entry in sample.served:
        if (type(entry) is not tuple or len(entry) != 2 or not _seconds(entry[0])
                or not entry[0] or entry[0] in revisions or not _name(entry[1])):
            return None
        revisions[entry[0]] = entry[1]
    if revisions.keys() == {a.record_id for a in sample.inventory.approvals}:
        return revisions
    return None


def _check(sample, receipt, now, max_age):
    inventory = sample.inventory
    if inventory and inventory.observed_at != sample.reader.observed_at:
        inventory = None
    result = compare_readers([sample.assignment], [sample.reader], [receipt] if receipt else [],
                             inventories=[inventory] if inventory else [], now=now, max_age=max_age)
    row, = result["assignments"]
    del row["assignment"]
    revisions = _served(sample, row["data"])
    row["served"] = "unknown"
    if revisions:
        expected = {a.record_id: a.revision for a in inventory.approvals}
        row["served"] = "current" if revisions == expected else "stale"
    return row, revisions


def compare_use(preflight, action, *, receipt, now, max_age):
    """Compare one delivery. Pass WITHHELD for access restrictions, None for missing samples."""
    if not _seconds(now) or not _seconds(max_age):
        raise ValueError("expected nonnegative seconds")
    pair = preflight, action
    if any(item is WITHHELD or (isinstance(item, Observation) and not _authorized(item))
           for item in pair):
        return dict(continuity="unknown", reason="access_unconfirmed")
    if not all(isinstance(item, Observation) for item in pair):
        return dict(continuity="unknown", reason="missing_sample")
    if not all(map(_bound, pair)):
        return dict(continuity="unknown", reason="unbound_sample")
    if (preflight.assignment_id != action.assignment_id
            or preflight.assignment.target != action.assignment.target
            or preflight.assignment.command != action.assignment.command):
        return dict(continuity="broken", reason="binding_changed")

    start, end = (item.reader.observed_at for item in pair)
    if not (_seconds(start) and _seconds(end) and now - max_age <= start < end <= now):
        return dict(continuity="unknown", reason="invalid_sample_time")
    if not isinstance(receipt, _Receipt) or not _seconds(receipt.at) or receipt.at > start:
        receipt = None

    changes = dict(
        process=_compare(preflight.process, action.process, _name),
        connection=_compare(preflight.connection, action.connection, _name),
        selection=_compare(_selection(preflight), _selection(action), _valid_build),
        image=_compare(preflight.reader.image, action.reader.image, _valid_build),
    )
    before, original = _check(preflight, receipt, now, max_age)
    after, latest = _check(action, receipt, now, max_age)
    changes["revision"] = _compare(original, latest, bool)
    # Never silently rebase on an intervening reapproval, even if both pass.
    if "unknown" not in (before["data"], after["data"]):
        changes["approvals"] = ("same" if preflight.inventory.approvals == action.inventory.approvals
                                else "changed")
    else:
        changes["approvals"] = "unknown"

    states = set(changes.values()) | set(before.values()) | set(after.values())
    if states <= {"same", "supported", "current"}:
        continuity = "confirmed"
    elif states & {"changed", "unsupported", "stale", "incompatible", "disabled"}:
        continuity = "broken"
    else:
        continuity = "unknown"
    return dict(continuity=continuity, changes=changes, preflight=before, action=after)
