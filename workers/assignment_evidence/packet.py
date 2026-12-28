"""Pack independent decisions without separating explicitly linked sources."""
import json
import sys
from dataclasses import dataclass, replace
from typing import Iterable, Optional

from integrations.exograph.brief_candidates import Result
from integrations.exograph.brief_candidates.ranking import Report, Selection
from providers.contract import Request

from .briefing import _allowlist, _finish, _frame, _select


@dataclass(frozen=True, repr=False)
class Link:
    """Required source identities from the launcher, before visibility filtering."""

    approval: str
    rule: str
    counterevidence: Optional[tuple[str, ...]]  # None means inventory incomplete.


@dataclass(frozen=True, repr=False)
class Decision:
    """One independent review and visibility boundary, in public task order."""

    results: Optional[Iterable[Result]]
    eligible: Optional[dict[str, Report]]
    link: Optional[Link]  # Explicit None for an ordinary decision.


@dataclass(frozen=True, repr=False)
class Packet:
    wire: bytes
    selections: tuple[Selection, ...]  # Private, in task order.


def _required(selection, reports, link):
    """Start with linked executions, then cover every remaining outcome."""
    if selection.status not in ("selected", "no_hits"):
        return selection, set()
    required = set()
    if link is not None:
        if link.counterevidence is None:
            return Selection("unknown", "links_incomplete"), set()
        if type(link.counterevidence) is not tuple:
            raise ValueError("expected a tuple of counterevidence sources")
        sources = (link.approval, link.rule, *link.counterevidence)
        by_source = {reports[key].execution: key for key in selection.selected}
        if any(type(source) is not str or source not in by_source for source in sources):
            return Selection("unknown", "source_unavailable"), set()
        if len(set(sources)) != len(sources):
            raise ValueError("expected distinct linked sources")
        required.update(by_source[source] for source in sources)

    outcomes = {reports[key].outcome for key in required}
    # rank returns the cheapest representative of each outcome first.
    for key in selection.selected:
        if reports[key].outcome not in outcomes:
            required.add(key)
            outcomes.add(reports[key].outcome)
    return selection, required


def _cost(line):
    # The field is one JSON string, so only its outer quotes are shared.
    return len(json.dumps(line).encode("utf-8")) - 2


@dataclass(repr=False)
class _Plan:
    selection: Selection
    notice: str
    lines: dict
    costs: dict
    required: set
    chosen: set

    def extra_bytes(self):
        return sum(self.costs[k] for k in self.required) - _cost(self.notice)

    def finish(self):
        if self.selection.status != "selected":
            return self.notice, self.selection
        if not self.chosen:
            return self.notice, Selection("abstain", "insufficient_budget",
                                          unresolved=self.selection.unresolved)
        keys = tuple(k for k in self.selection.selected if k in self.chosen)
        used = sum(self.costs[k] for k in keys)
        text = "".join(self.lines[k] for k in keys)
        return text, replace(self.selection, selected=keys, bytes_used=used)


def _plan(number, decision, approvals):
    reports = _allowlist(decision.eligible)
    # Review and deduplicate the entire inventory before imposing any cut.
    ranked = _select(decision.results, reports, sys.maxsize)
    selection, required = _required(ranked, reports, decision.link)
    if any(approvals.get(reports[k].execution, number) != number for k in selection.selected):
        raise ValueError("linked approval reused in another decision")
    lines = {key: reports[key].line for key in selection.selected}
    costs = {key: _cost(line) for key, line in lines.items()}
    notice = "" if selection.status in ("no_hits", "withheld") else (
        f"Inspect decision {number} before acting.\n")
    return _Plan(selection, notice, lines, costs, required, set())


def render_packet(request: Request, decisions: Iterable[Decision], *, byte_limit: int) -> Packet:
    """Send only wire. A required inspection that cannot fit stops the launch."""
    original, framed = _frame(request, byte_limit)
    decisions = tuple(decisions)
    # An independent packet entry must never reintroduce a linked approval,
    # even through a different relay or when its own group is unavailable.
    approvals = {}
    for i, decision in enumerate(decisions, 1):
        if decision.link is not None and type(decision.link.approval) is str:
            if decision.link.approval in approvals:
                raise ValueError("linked approval reused in another decision")
            approvals[decision.link.approval] = i
    plans = [_plan(i, decision, approvals) for i, decision in enumerate(decisions, 1)]
    if not any(plan.notice for plan in plans):
        return Packet(original, tuple(plan.selection for plan in plans))

    # Reserve inspections first. Choosing the smallest incremental costs
    # fits the most complete decisions, including groups smaller than a notice.
    remaining = byte_limit - framed - sum(_cost(plan.notice) for plan in plans)
    candidates = (plan for plan in plans if plan.required)
    for plan in sorted(candidates, key=_Plan.extra_bytes):
        extra = plan.extra_bytes()
        if extra > max(0, remaining):
            break
        remaining -= extra
        plan.chosen.update(plan.required)
    if remaining < 0:
        raise ValueError("task and inspection notices exceed assignment limit")

    optional = ((cost, i, key) for i, plan in enumerate(plans) if plan.chosen
                for key, cost in plan.costs.items() if key not in plan.chosen)
    for cost, i, key in sorted(optional):
        if cost > remaining:
            break
        plans[i].chosen.add(key)
        remaining -= cost

    parts, selections = zip(*(plan.finish() for plan in plans))
    wire = _finish(request, original, "".join(parts), byte_limit, byte_limit - remaining)
    return Packet(wire, selections)
