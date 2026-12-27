"""Rank already eligible references for one decision. No retrieval or grants."""
import re
from dataclasses import dataclass, field
from typing import Optional

from integrations.exograph.policy import DIGEST, ID

from . import Result


@dataclass(frozen=True, repr=False)
class Report:
    """Trusted task-local annotation and exact rendered reference, including LF."""
    execution: Optional[str]
    outcome: str
    line: str

    def __post_init__(self):
        if type(self.outcome) is not str or not re.fullmatch(ID, self.outcome):
            raise ValueError("invalid outcome")
        if self.execution is not None and (
                type(self.execution) is not str or not re.fullmatch(ID, self.execution)):
            raise ValueError("invalid execution")
        if (type(self.line) is not str or not self.line.endswith("\n")
                or not self.line.strip() or len(self.line.splitlines()) != 1):
            raise ValueError("expected one rendered reference")


@dataclass(frozen=True)
class Selection:
    status: str
    reason: str
    selected: tuple = field(default=(), repr=False)
    bytes_used: int = 0
    unresolved: tuple = field(default=(), repr=False)
    permissions: tuple = field(default=(), init=False)


def rank(results, *, eligible, byte_budget):
    """Intersect fresh proposals with the launcher's digest -> Report allowlist.

    Each outcome denotes a materially different finding. Return proposal digests
    only. An execution identifies the underlying measurement across all relays.
    """
    if type(byte_budget) is not int or byte_budget < 0:
        raise ValueError("expected a nonnegative integer byte budget")
    if results is None or eligible is None:
        return Selection("unknown", "inventory_missing")
    if type(eligible) is not dict:
        raise ValueError("expected a digest allowlist")
    if not eligible:
        return Selection("no_hits", "none_eligible")
    approved = {row.digest for row in results
                if type(row) is Result and row.status == "approved"
                and type(row.digest) is str and re.fullmatch(DIGEST, row.digest)}
    if not approved.issuperset(eligible):
        # Dropping a stale row could silently drop the only counterexample.
        return Selection("abstain", "approval_mismatch")

    unresolved = []
    outcomes = set()
    by_run = {}
    for digest, report in eligible.items():
        if type(report) is not Report:
            raise ValueError("expected a report for every eligible proposal")
        outcomes.add(report.outcome)
        if report.execution is None:
            unresolved.append(digest)
            continue
        cost = len(report.line.encode("utf-8"))
        by_run.setdefault(report.execution, []).append((cost, digest))

    missing = tuple(sorted(unresolved))
    if not by_run:
        return Selection("unknown", "no_resolved_execution", unresolved=missing)

    # A copy cannot add weight. Prefer the smallest intact representative and
    # use the reviewed digest to break ties independently of retrieval order.
    representatives = []
    for copies in by_run.values():
        if len({eligible[digest].outcome for _, digest in copies}) != 1:
            return Selection("abstain", "inconsistent_execution", unresolved=missing)
        representatives.append(min(copies))

    mandatory, optional = {}, []
    for cost, digest in sorted(representatives):
        outcome = eligible[digest].outcome
        if outcome in mandatory:
            optional.append((cost, digest))
        else:
            mandatory[outcome] = (cost, digest)
    if mandatory.keys() != outcomes:
        return Selection("abstain", "unresolved_outcome", unresolved=missing)

    used = sum(cost for cost, _ in mandatory.values())
    if used > byte_budget:
        return Selection("abstain", "insufficient_budget", unresolved=missing)
    chosen = [digest for _, digest in mandatory.values()]
    for cost, digest in optional:
        if used + cost > byte_budget:
            break
        chosen.append(digest)
        used += cost
    return Selection("selected", "partial" if missing else "resolved",
                     tuple(chosen), used, missing)
