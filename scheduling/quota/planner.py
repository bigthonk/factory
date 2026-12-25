"""Offline proposals for a single synthetic dispatcher. All times are fake minutes."""
from collections import Counter
from dataclasses import dataclass
from threading import Lock
from typing import Optional


def natural(value):
    return type(value) is int and value >= 0


@dataclass(frozen=True)
class Pool:
    unit: str
    workers: int
    review_reserve: int
    priority_reserve: int

    def __post_init__(self):
        if not self.unit or not all(map(natural, (
            self.workers, self.review_reserve, self.priority_reserve
        ))):
            raise ValueError("invalid pool policy")


@dataclass(frozen=True)
class Signal:
    pool: str
    unit: str
    remaining: Optional[int]
    observed: Optional[int]
    reset: Optional[int] = None

    def valid_for(self, unit):
        return (self.unit == unit and natural(self.remaining)
                and (self.reset is None or
                     (natural(self.reset) and self.reset > self.observed)))

    def agrees_with(self, other):
        return (self.unit == other.unit and self.remaining == other.remaining
                and self.reset == other.reset)

    def consistent_with(self, previous):
        if previous is None:
            return True
        if self.observed <= previous.observed:
            return self.agrees_with(previous)
        if previous.reset is not None and self.observed >= previous.reset:
            return True
        return (self.remaining <= previous.remaining and
                (previous.reset is None or self.reset == previous.reset))


@dataclass(frozen=True)
class Offer:
    provider: str
    unit: str
    amount: int
    billing: str = "included"
    extra_cents: int = 0


@dataclass(frozen=True)
class Task:
    key: str
    repo: str
    priority: int
    offers: tuple[Offer, ...]
    dependencies: tuple[str, ...] = ()
    kind: str = "build"
    backlog: bool = False
    approved: bool = False


@dataclass(frozen=True)
class Decision:
    key: str
    reason: str
    proposal: Optional[Offer] = None


@dataclass(frozen=True)
class Hold:
    repo: str
    pool: str
    amount: int
    # Optional proposals are valid only against this particular allowance.
    backing: Optional[Signal] = None


class Balance:
    """A verified outside allowance, less this simulation's separate usage."""

    def __init__(self):
        self.last = None
        self.valid_from = 0
        self.rejected_through = -1
        self.usage = Counter()
        self.unknown = "missing signal"

    def observe(self, now, signals, unit, max_age):
        self.unknown = "missing signal"
        if not signals:
            return
        self.unknown = "invalid or conflicting signals"
        # Keep a separate cutoff even if only part of the batch was dated.
        dated = [s for s in signals if natural(s.observed) and s.observed <= now]
        if not dated:
            return
        new = max(dated, key=lambda s: s.observed)
        old = self.last
        if len(dated) != len(signals):
            self.unknown = "invalid timestamp"
        elif old and new.observed < old.observed:
            self.unknown = "out of order signal"
        elif any(now - s.observed > max_age for s in dated):
            self.unknown = "stale signal"
        elif any(s.observed < self.valid_from or s.observed <= self.rejected_through
                 or not s.valid_for(unit)
                 or not s.agrees_with(new) or not s.consistent_with(old)
                 for s in dated):
            self.unknown = "invalid or conflicting signals"
        elif new.reset is not None and now >= new.reset:
            self.unknown = "awaiting confirmed refill"
        else:
            self.unknown = ""

        if self.unknown:
            self.rejected_through = max(self.rejected_through, new.observed)
            return

        # All reports must agree, so a single lower bound rules out backdating
        # the new values across any earlier window or different verified balance.
        if old and old.reset is not None and new.observed >= old.reset:
            self.valid_from = old.reset
            # Keep completions during the wait for confirmation.
            for minute in list(self.usage):
                if minute < old.reset:
                    del self.usage[minute]
        elif old and not new.agrees_with(old):
            self.valid_from = old.observed + 1
        self.last = new


class Planner:
    def __init__(self, pools, permitted, repo_slots, *, max_age=5, near_reset=3,
                 fixed=False):
        """permitted maps each authorized included route to one shared pool."""
        self.pools = dict(pools)
        self.permitted = dict(permitted)
        self.repo_slots = dict(repo_slots)
        if (not all(map(natural, [max_age, near_reset, *repo_slots.values()]))
                or not set(permitted.values()) <= self.pools.keys()):
            raise ValueError("invalid limits or pool mapping")
        self.max_age = max_age
        self.near_reset = near_reset
        self.fixed = fixed
        self._lock = Lock()
        self._now = 0
        self._balances = {name: Balance() for name in pools}
        self._held = {}
        self.expired = ()
        self._done = set()

    def settle(self, key, *, cancelled=False):
        """Simulate either a completion at the reserved amount or a pre-use cancel."""
        with self._lock:
            if key not in self._held:
                return False
            hold = self._held.pop(key)
            if not cancelled:
                self._balances[hold.pool].usage[self._now] += hold.amount
                self._done.add(key)
            return True

    def _free(self, pool):
        balance = self._balances[pool]
        if balance.unknown:
            return None
        reserved = sum(h.amount for h in self._held.values() if h.pool == pool)
        return balance.last.remaining - sum(balance.usage.values()) - reserved

    def unused(self):
        """Signed balances after holds and usage. Unknown pools report None."""
        with self._lock:
            return {p: self._free(p) for p in self.pools}

    def _expire_backlog(self):
        expired = []
        for key, hold in self._held.items():
            balance = self._balances[hold.pool]
            if hold.backing and (balance.unknown or not hold.backing.agrees_with(balance.last)):
                expired.append(key)
        for key in expired:
            del self._held[key]
        self.expired = tuple(expired)

    def poll(self, now, tasks, signals):
        """Serialize observation, ranking and reservation for simultaneous offers."""
        with self._lock:
            if not natural(now) or now < self._now:
                raise ValueError("expected ordered nonnegative minutes")
            self._now = now
            by_pool = {p: [] for p in self.pools}
            for signal in signals:
                if signal.pool in by_pool:
                    by_pool[signal.pool].append(signal)
            for pool, balance in self._balances.items():
                balance.observe(now, by_pool[pool], self.pools[pool].unit, self.max_age)

            self._expire_backlog()
            order = sorted(tasks, key=lambda t: (t.backlog, t.priority, t.key))
            return [self._decide(t) for t in order]

    def _decide(self, task):
        if task.key in self._done:
            return Decision(task.key, "already completed")
        if task.key in self._held:
            return Decision(task.key, "already reserved")
        if not self._done.issuperset(task.dependencies):
            return Decision(task.key, "waiting for dependencies")
        if task.backlog:
            if self.fixed:
                return Decision(task.key, "fixed assignment skips backlog")
            if task.approved is not True or task.kind not in ("review", "regression"):
                return Decision(task.key, "no approved backlog work")
        active = sum(h.repo == task.repo for h in self._held.values())
        if active >= self.repo_slots.get(task.repo, 0):
            return Decision(task.key, "repository share full")

        choices = []
        reasons = []
        for offer in task.offers[:1] if self.fixed else task.offers:
            fits, reason = self._capacity(task, offer)
            reasons.append(f"{offer.provider}: {reason}")
            if fits:
                choices.append((fits, offer))
        detail = ", ".join(reasons) or "no offers"
        if not choices:
            return Decision(task.key, detail)

        # Dimensionless whole task counts, with ties in authorized input order.
        _, best = max(choices, key=lambda pair: pair[0])
        pool = self.permitted[best.provider]
        backing = self._balances[pool].last if task.backlog else None
        self._held[task.key] = Hold(task.repo, pool, best.amount, backing)
        return Decision(task.key, f"priority {task.priority}, chose {best.provider} ({detail})", best)

    def _capacity(self, task, offer):
        if offer.provider not in self.permitted:
            return 0, "unauthorized provider"
        if offer.billing != "included" or not natural(offer.extra_cents) or offer.extra_cents:
            return 0, "included only, zero extra spend"
        pool = self.permitted[offer.provider]
        policy = self.pools[pool]
        if offer.unit != policy.unit or not natural(offer.amount) or not offer.amount:
            return 0, "invalid demand or unit"
        balance = self._balances[pool]
        if balance.unknown:
            return 0, f"unknown ({balance.unknown})"
        workers = sum(h.pool == pool for h in self._held.values())
        if workers >= policy.workers:
            return 0, "worker limit"
        floor = 0 if task.kind == "review" else policy.review_reserve
        if task.backlog:
            reset = balance.last.reset
            if reset is None or reset - self._now > self.near_reset:
                return 0, "no imminent verified reset"
            floor = policy.review_reserve + policy.priority_reserve
        free = self._free(pool)
        if free < offer.amount:
            return 0, "insufficient allowance"
        if free - offer.amount < floor:
            return 0, "protected reserve"
        fits = (free - floor) // offer.amount
        return fits, f"{fits} task(s) fit above reserve"
