"""Two simultaneous limits on one included pool. All clocks are synthetic."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from math import ceil
from typing import Optional

from metrics.usage.quota import assess
from metrics.usage.usage import instant
from scheduling.quota.planner import Balance, Planner, Signal, natural


EPOCH = datetime(2026, 1, 1)
WINDOWS = {"5h": 300, "week": 10080}


def _minute(row, field):
    stamp = instant(row, field, False)
    if stamp is None or stamp.second:
        return None
    return (stamp - EPOCH) // timedelta(minutes=1)


@dataclass(frozen=True)
class Forecast:
    reset_in: int
    remaining: int  # After local completions, before outstanding holds.
    committed: int
    reserve: int
    rate: Optional[Fraction]
    age: int

    @property
    def free(self):
        return self.remaining - self.committed

    @property
    def depletion_in(self):
        """Minutes until the reserve is reached, measured from the poll."""
        if self.free <= self.reserve:
            return 0
        if not self.rate:
            return None
        return max(0, (self.free - self.reserve) / self.rate - self.age)

    @property
    def outlook(self):
        if self.depletion_in is None:
            return "unknown" if self.rate is None else "idle"
        if self.depletion_in == self.reset_in:
            return "at reset"
        return "before reset" if self.depletion_in < self.reset_in else "after reset"

    @property
    def projected_unused(self):
        """Whole units left at expiry assuming all commitments settle."""
        if self.rate is None:
            return None
        draw = ceil(self.rate * (self.age + self.reset_in))
        return max(0, self.free - draw)


@dataclass(frozen=True)
class _Reading:
    pool: str
    window: Optional[str]
    row: dict


def _signal(row, duration, previous):
    """Turn an incomplete or unsupported sample into a dated rejection."""
    observed = _minute(row, "observed_at")
    invalid = Signal(row["pool"], "", None, observed)
    reset = _minute(row, "resets_at")
    if (row["usable"] is None or observed is None or reset is None
            or reset - observed > duration or row["units"] == "percent"
            or (previous and (reset - previous.reset) % duration)):
        return invalid
    amount = Decimal(row["usable"])
    if amount != int(amount):
        return invalid
    return Signal(row["pool"], row["units"], int(amount), observed, reset)


@dataclass(frozen=True)
class _Backing:
    """An optional #14 hold depends on both windows, including the later reset."""
    signals: tuple[Signal, ...]
    measured: bool

    @property
    def reset(self):
        return min(s.reset for s in self.signals)

    def agrees_with(self, other):
        return other.measured and all(a.agrees_with(b) for a, b in zip(
            self.signals, other.signals))


class _Ledger:
    """Pool-level adapter for Planner's observation, hold and settlement protocol."""

    def __init__(self):
        self.windows = {name: Balance() for name in WINDOWS}
        self.rates = dict.fromkeys(WINDOWS)
        self.usage = Counter()  # Planner.settle records each completion here once.
        self.other = ()
        self.last = None
        self.unknown = "missing observations"

    def observe(self, now, readings, unit, max_age):
        groups = {name: [] for name in WINDOWS}
        other = []
        for reading in readings:
            row = reading.row
            if row["funding"] in ("credits", "api"):
                other.append(row)
                continue
            name = reading.window
            if name in groups:
                groups[name].append(_signal(row, WINDOWS[name], self.windows[name].last))
            else:
                # An unclassified included report could contradict either limit.
                for group in groups.values():
                    group.append(Signal(reading.pool, "", None, now))
        self.other = tuple(other)
        for name, balance in self.windows.items():
            previous = balance.last
            balance.observe(now, groups[name], unit, max_age)
            current = balance.last
            if balance.unknown or current == previous:
                continue
            rate = None
            if previous and previous.reset == current.reset:
                elapsed = current.observed - previous.observed
                if elapsed <= max_age:
                    rate = Fraction(previous.remaining - current.remaining, elapsed)
            self.rates[name] = rate

        self.unknown = ", ".join(f"{k}: {v.unknown}" for k, v in self.windows.items()
                                 if v.unknown)
        if not self.unknown:
            self.last = _Backing(tuple(b.last for b in self.windows.values()),
                                  None not in self.rates.values())

    def forecast(self, now, committed, reserve):
        result = {}
        for name, balance in self.windows.items():
            if balance.unknown:
                result[name] = None
                continue
            s = balance.last
            start = s.reset - WINDOWS[name]
            used = sum(n for minute, n in self.usage.items() if minute >= start)
            result[name] = Forecast(s.reset - now, s.remaining - used, committed,
                                    reserve, self.rates[name], now - s.observed)
        return result


class Runway(Planner):
    """One planner and one lock across all routes, tasks and windows."""

    def __init__(self, pools, permitted, repo_slots, *, max_age=5, near_reset=3):
        super().__init__(pools, permitted, repo_slots, max_age=max_age, near_reset=near_reset)
        if not max_age:
            raise ValueError("expected a positive observation lifetime")
        self._balances = {name: _Ledger() for name in pools}

    def poll(self, now, tasks, snapshots):
        """Accept raw #7 snapshots plus the local included window label."""
        if not natural(now):
            raise ValueError("expected a nonnegative minute")
        clock = EPOCH + timedelta(minutes=now)
        age = timedelta(minutes=self.max_age)
        readings = []
        for row in snapshots:
            checked = assess(row, clock, age)
            window = row.get("window")
            if window is not None and not isinstance(window, str):
                raise ValueError("expected a window label")
            if checked["pool"] is None and checked["funding"] not in ("credits", "api"):
                # An unscoped allowance could contradict any configured pool.
                readings.extend(_Reading(pool, None, checked) for pool in self.pools)
            else:
                readings.append(_Reading(checked["pool"], window, checked))
        return super().poll(now, tasks, readings)

    def other_funding(self, pool):
        """Display-only #7 credit and metered reports, never added to capacity."""
        with self._lock:
            return self._balances[pool].other

    def forecast(self, pool):
        with self._lock:
            return self._forecast(pool)

    def _forecast(self, pool):
        policy = self.pools[pool]
        reserve = policy.review_reserve + policy.priority_reserve
        committed = sum(h.amount for h in self._held.values() if h.pool == pool)
        return self._balances[pool].forecast(self._now, committed, reserve)

    def _free(self, pool):
        if self._balances[pool].unknown:
            return None
        return min(f.free for f in self._forecast(pool).values())

    def _capacity(self, task, offer):
        fits, reason = super()._capacity(task, offer)
        if not fits or not task.backlog:
            return fits, reason
        # Also protect predicted outside demand through *each* reset.
        for name, f in self._forecast(self.permitted[offer.provider]).items():
            if f.projected_unused is None:
                return 0, f"{name} rate unknown"
            fits = min(fits, (f.projected_unused - f.reserve) // offer.amount)
            if fits <= 0:
                return 0, f"{name} forecast protects reserve"
        return fits, f"{fits} task(s) fit after projected demand"
