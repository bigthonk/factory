"""Suppress redundant local quota checks. Never dispatch or release a claim."""

import json
from dataclasses import asdict, dataclass
from typing import Callable, Iterable, Optional

from providers.contract import is_count, strict_json
from scheduling.pressure.gate import Work
from scheduling.quota.planner import Offer


RECHECK_MINUTES = 5


def _label(value):
    return isinstance(value, str) and value.strip() == value and bool(value)


@dataclass(frozen=True)
class Scope:
    account: str
    provider: str
    role: str
    window: str

    def __post_init__(self):
        if not all(map(_label, (self.account, self.provider, self.role, self.window))):
            raise ValueError("expected a complete quota scope")


@dataclass(frozen=True)
class Claim:
    work: Work
    attempt_id: str
    account: str
    window: str
    offer: Optional[Offer]
    active: Optional[bool]
    authorized: Optional[bool]
    independent: Optional[bool] = None

    def __post_init__(self):
        if not _label(self.attempt_id) or not isinstance(self.work, Work):
            raise ValueError("expected work and attempt identity")
        if self.offer is not None and not isinstance(self.offer, Offer):
            raise ValueError("expected a pinned offer")
        if not all(map(_label, (self.account, self.work.provider, self.window))):
            raise ValueError("expected a complete quota scope")

    @property
    def scope(self):
        return Scope(self.account, self.work.provider, self.work.kind, self.window)

    def pause(self):
        """Apply current claim-specific controls before consulting shared evidence."""
        if self.active is not True:
            return "inactive" if self.active is False else "unknown"
        return _route_pause(self.work, self.offer, self.authorized, self.independent)


def _route_pause(work, offer, authorized, independent):
    if authorized is not True:
        return "denied" if authorized is False else "unknown"
    if work.kind == "review" and independent is not True:
        return "not_independent" if independent is False else "unknown"
    if work.kind not in ("build", "review"):
        return "unsupported_role"
    if offer is None:
        return "unknown"
    if offer.provider != work.provider:
        return "provider_mismatch"
    if offer.billing != "included" or not is_count(offer.extra_cents) or offer.extra_cents:
        return "included_only"
    if not _label(offer.unit) or not is_count(offer.amount, 1):
        return "invalid_demand"
    return None


@dataclass(frozen=True)
class Reading:
    scope: Scope
    observed: int
    state: str
    authoritative: bool
    reset: Optional[int] = None

    def valid_at(self, minute):
        return (self.authoritative is True and isinstance(self.scope, Scope)
                and is_count(self.observed) and self.observed <= minute
                and self.state in ("available", "quota_exhausted")
                and (self.reset is None or (is_count(self.reset)
                     and (self.state == "quota_exhausted" or self.reset > minute))))


@dataclass(frozen=True)
class Decision:
    claim: Claim
    reason: str
    checked: bool = False
    retry_at: Optional[int] = None

    @property
    def saved(self):
        return self.reason == "held" and not self.checked


class _Holds:
    """Local quota evidence only. Each admission path owns its own cache."""

    def __init__(self):
        self._minute = 0
        self._holds = {}

    def _advance(self, minute):
        if not is_count(minute, self._minute):
            raise ValueError("expected nondecreasing whole minutes")
        self._minute = minute
        self._holds = {key: hold for key, hold in self._holds.items() if hold[1] > minute}

    def _lookup(self, scope, check):
        """Return reason, whether a comparison ran and the exclusive retry minute."""
        if scope in self._holds:
            return "held", False, self._holds[scope][1]
        minute = self._minute
        reading = check(scope)
        if (not isinstance(reading, Reading) or not reading.valid_at(minute)
                or reading.scope != scope or reading.observed != minute):
            return "unknown", True, None
        if reading.state == "available":
            return "eligible", True, None
        # A fresh refusal can carry an obsolete reset estimate.
        due = minute + RECHECK_MINUTES
        if reading.reset is not None:
            due = min(due, max(minute + 1, reading.reset))
        self._holds[scope] = (minute, due)
        return "held", True, due


class Gate(_Holds):
    """One serialized dispatcher and access domain. Only negative evidence survives."""

    def scan(self, minute: int, claims: Iterable[Claim],
             check: Callable[[Scope], Optional[Reading]], *,
             recoveries: Iterable[Reading] = ()) -> list[Decision]:
        self._advance(minute)
        for report in recoveries:
            if (report.valid_at(minute) and report.state == "available"
                    and report.scope in self._holds
                    and report.observed > self._holds[report.scope][0]):
                del self._holds[report.scope]

        decisions = []
        for claim in claims:
            reason = claim.pause()
            if reason:
                decisions.append(Decision(claim, reason))
                continue
            decisions.append(Decision(claim, *self._lookup(claim.scope, check)))
        return decisions

    def snapshot(self) -> str:
        """Caller owns private storage. Never persist positive results or claim data."""
        return json.dumps({"minute": self._minute, "holds": [
            [asdict(scope), since, due] for scope, (since, due) in self._holds.items()
        ]})

    @classmethod
    def restore(cls, text: str):
        gate = cls()
        data = strict_json(text)
        if (not isinstance(data, dict) or set(data) != {"minute", "holds"}
                or not is_count(data["minute"]) or not isinstance(data["holds"], list)):
            raise ValueError("invalid gate snapshot")
        gate._minute = data["minute"]
        for row in data["holds"]:
            if not isinstance(row, list) or len(row) != 3 or not isinstance(row[0], dict):
                raise ValueError("invalid hold")
            fields, since, due = row
            if set(fields) != {"account", "provider", "role", "window"}:
                raise ValueError("invalid scope")
            scope = Scope(**fields)
            if (scope in gate._holds or not is_count(since) or not is_count(due)
                    or not since <= gate._minute < due <= since + RECHECK_MINUTES):
                raise ValueError("invalid hold interval or duplicate scope")
            gate._holds[scope] = (since, due)
        return gate
