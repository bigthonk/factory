"""Bulk quota preflight for unclaimed work. No attempts, leases or reservations."""

from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from scheduling.pressure.gate import Work
from scheduling.quota.planner import Offer

from .gate import Reading, Scope, _Holds, _label, _route_pause


@dataclass(frozen=True)
class Candidate:
    work: Work
    scope: Optional[Scope]
    offer: Optional[Offer]
    unclaimed: Optional[bool]
    authorized: Optional[bool]
    independent: Optional[bool] = None

    def __post_init__(self):
        if not isinstance(self.work, Work):
            raise ValueError("expected pinned work")
        if self.scope is not None and not isinstance(self.scope, Scope):
            raise ValueError("expected a quota scope")
        if self.offer is not None and not isinstance(self.offer, Offer):
            raise ValueError("expected a pinned offer")

    def pause(self):
        if self.unclaimed is not True:
            return "claimed" if self.unclaimed is False else "unknown"
        reason = _route_pause(self.work, self.offer, self.authorized, self.independent)
        if reason:
            return reason
        if self.scope is None:
            return "unknown"
        if self.scope.provider != self.work.provider or self.scope.role != self.work.kind:
            return "scope_mismatch"
        return None


@dataclass(frozen=True)
class Admission:
    candidate: Candidate
    reason: str
    checked: bool = False
    retry_at: Optional[int] = None

    @property
    def saved(self):
        return self.reason == "held" and not self.checked


class UnclaimedGate(_Holds):
    """One serialized reader per access boundary, separate from the resume gate."""

    def __init__(self):
        super().__init__()
        self._revision = None

    def scan(self, minute: int, candidates: Iterable[Candidate],
             check: Callable[[Scope], Optional[Reading]], *,
             policy_revision: Optional[str],
             unchanged: Optional[Iterable[Scope]] = None) -> list[Admission]:
        """Carry refusals only with affirmative evidence of unchanged quota."""
        self._advance(minute)
        known_policy = _label(policy_revision)
        if not known_policy or policy_revision != self._revision or unchanged is None:
            self._holds.clear()
        else:
            stable = set(unchanged)
            self._holds = {key: hold for key, hold in self._holds.items() if key in stable}
        self._revision = policy_revision

        decisions = []
        for candidate in candidates:
            if not isinstance(candidate, Candidate):
                raise ValueError("expected an unclaimed candidate")
            reason = candidate.pause()
            if not known_policy:
                reason = "unknown"
            if reason:
                decisions.append(Admission(candidate, reason))
            else:
                decisions.append(Admission(candidate, *self._lookup(candidate.scope, check)))
        return decisions
