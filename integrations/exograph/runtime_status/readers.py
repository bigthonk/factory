"""Compare private snapshots of attached readers without launching a probe."""
import re
from collections import Counter
from dataclasses import dataclass
from typing import Optional

from integrations.exograph.preflight.capabilities import Build, Report

from . import Target, _name, _seconds, report
from .evidence import Inventory

_COMMANDS = ("call", "reconcile-append")


@dataclass(frozen=True, repr=False)
class Assignment:
    """Current launcher selection and permission to inspect this assignment."""

    target: Target
    authorized: Optional[bool]
    command: str
    selected: Optional[Report]


@dataclass(frozen=True, repr=False)
class Reader:
    """One observation on the attached session, including its retained image."""

    target: Target
    observed_at: int
    image: Optional[Build]
    command: str
    supported: Optional[bool]


def _valid_build(value):
    return (isinstance(value, Build) and _name(value.system) and _name(value.machine)
            and type(value.sha256) is str
            and re.fullmatch("[0-9a-f]{64}", value.sha256) is not None)


def _probe(selection, command):
    """Check the required command and reject contradictory command groups."""
    groups = selection.supported, selection.unsupported, selection.incomplete
    if not all(type(group) is tuple for group in groups):
        return "unknown"
    names = selection.supported + selection.unsupported + selection.incomplete
    if (any(name not in _COMMANDS for name in names) or len(set(names)) != len(names)
            or selection.incomplete):
        return "unknown"
    if (selection.status == "supported" and command in selection.supported
            and not selection.unsupported):
        return "supported"
    if selection.status == "unsupported" and command in selection.unsupported:
        return "unsupported"
    return "unknown"


def _key(target):
    key = target.worker, target.endpoint, target.attempt
    return key if all(map(_name, key)) else None


def compare_readers(assignments, readers, receipts, *, inventories, now, max_age):
    """Project one local diagnostic per expected assignment, in input order."""
    if not _seconds(now) or not _seconds(max_age):
        raise ValueError("expected nonnegative seconds")
    assignments = tuple(assignments)
    # A receipt is keyed by these three fields. Never count it for two assignments.
    counts = Counter(_key(item.target) for item in assignments)
    readers = tuple(readers)
    receipts = tuple(receipts)
    inventories = tuple(inventories) if inventories is not None else ()
    rows = []
    for index, assignment in enumerate(assignments, 1):
        row = dict(assignment=index, probe="unknown", image="unknown", capability="unknown",
                   runtime="unknown", data="unknown")
        rows.append(row)
        target = assignment.target
        key = _key(target)
        if (assignment.authorized is not True or not key or counts[key] != 1
                or not all(map(_name, (target.repository, target.vault, target.identity)))):
            continue
        scoped = [item for item in inventories if isinstance(item, Inventory)
                  and item.target == target]
        if any(item.authorized is not True for item in scoped):
            continue
        if target.enabled is not True:
            if target.enabled is False:
                row["runtime"] = "disabled"
            continue

        # Keep the existing lookup, ingress, scope and approval checks intact.
        result = report([target], receipts, now=now, max_age=max_age, inventories=scoped)
        row["runtime"] = result["workers"][0]["state"]
        evidence = result["evidence"][0]
        if evidence["state"] in ("expired_approval", "pending_reapproval"):
            row["data"] = "stale"
        elif evidence["transport"] == "fresh" and evidence["state"] == "current":
            row["data"] = "current"

        selected = assignment.selected
        command = assignment.command
        known = command in _COMMANDS
        approved = (isinstance(selected, Report) and _valid_build(selected.build)
                    and selected.status in ("supported", "unsupported", "incomplete"))
        if approved and known:
            row["probe"] = _probe(selected, command)

        matches = [r for r in readers if isinstance(r, Reader) and r.target == target]
        if len(matches) != 1:
            continue
        reader, = matches
        if not _seconds(reader.observed_at) or not 0 <= now - reader.observed_at <= max_age:
            continue
        if approved and _valid_build(reader.image):
            row["image"] = "current" if reader.image == selected.build else "stale"
        if known and reader.command == command and type(reader.supported) is bool:
            row["capability"] = "supported" if reader.supported else "unsupported"

    return dict(all_current=bool(rows) and all(
        row["image"] == row["runtime"] == row["data"] == "current"
        and row["probe"] == row["capability"] == "supported" for row in rows
    ), assignments=rows)
