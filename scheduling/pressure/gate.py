"""Offline admission of planner proposals. All times are integer simulation minutes."""
from collections import Counter
from dataclasses import dataclass
from threading import Lock
from typing import Optional


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a nonnegative integer")


@dataclass(frozen=True)
class Threshold:
    low: int
    high: int

    def __post_init__(self):
        _count(self.low)
        _count(self.high)
        if self.low >= self.high:
            raise ValueError("low must be below high")


@dataclass(frozen=True)
class Policy:
    cap: int
    review_slots: int = 1
    recovery_slots: int = 1
    host_percent: Threshold = Threshold(60, 85)
    ci_wait: Threshold = Threshold(3, 10)
    pending_reviews: Threshold = Threshold(1, 4)
    max_age: int = 3
    cooldown: int = 4
    poll_interval: int = 2

    def __post_init__(self):
        for value in (self.cap, self.review_slots, self.recovery_slots,
                      self.max_age, self.cooldown, self.poll_interval):
            _count(value)
        if self.review_slots + self.recovery_slots > self.cap:
            raise ValueError("reserves exceed capacity")
        if not self.max_age or not self.poll_interval:
            raise ValueError("max_age and poll_interval must be positive")
        if not all(isinstance(t, Threshold) for t in
                   (self.host_percent, self.ci_wait, self.pending_reviews)):
            raise ValueError("expected pressure thresholds")
        if self.host_percent.high > 100:
            raise ValueError("host threshold exceeds 100 percent")

    def protects_other_slots(self, kind, counts, free):
        reserves = {"review": self.review_slots, "recovery": self.recovery_slots}
        if counts[kind] < reserves.get(kind, 0):
            return False  # Use this class's reserve even if legacy work crowded out another.
        return free <= sum(max(0, limit - counts[k]) for k, limit in reserves.items())


@dataclass(frozen=True)
class Work:
    repo: str
    key: str
    provider: str
    kind: str

    def __post_init__(self):
        if not all(isinstance(s, str) and s.strip() for s in (self.repo, self.key, self.provider)):
            raise ValueError("work needs a repository, key and provider")
        if self.kind not in ("build", "light", "review", "recovery"):
            raise ValueError("unknown work kind")

    @property
    def identity(self):
        return self.repo, self.key


@dataclass(frozen=True)
class Snapshot:
    observed: int
    host_percent: int
    ci_wait: int
    pending_reviews: int
    running: tuple[Work, ...]
    reserved: tuple[Work, ...]
    claims: tuple[tuple[str, str], ...]

    def __post_init__(self):
        for value in (self.observed, self.host_percent, self.ci_wait, self.pending_reviews):
            _count(value)
        if self.host_percent > 100:
            raise ValueError("host pressure exceeds 100 percent")
        for rows in (self.running, self.reserved):
            if not isinstance(rows, tuple) or not all(isinstance(w, Work) for w in rows):
                raise ValueError("expected a tuple of work")
            if len({w.identity for w in rows}) != len(rows):
                raise ValueError("each process or reservation needs a distinct key")
        if not isinstance(self.claims, tuple) or not all(
            isinstance(pair, tuple) and len(pair) == 2
            and all(isinstance(s, str) and s.strip() for s in pair) for pair in self.claims
        ):
            raise ValueError("claims must be (repo, key) pairs")


@dataclass(frozen=True)
class Decision:
    work: Work
    reason: str

    @property
    def admitted(self):
        return self.reason == "admitted"


@dataclass(frozen=True)
class Result:
    decisions: tuple[Decision, ...]
    next_evaluation: int


class Gate:
    """One gate per simulation. Accepted proposals hold slots between polls."""

    def __init__(self, policy: Policy):
        self._policy = policy
        self._lock = Lock()
        self._holds = {}
        self._now = -1
        self._last: Optional[Snapshot] = None
        self._rejected_through = -1
        self._blocked = False
        self._recovery_from = 0
        self._low_since = None

    def cancel(self, work: Work):
        """Release a local hold that ended before any snapshot reported it."""
        with self._lock:
            if self._holds.get(work.identity) != work:
                raise ValueError("no matching local proposal")
            del self._holds[work.identity]

    def _pressure(self, sample):
        """Latch on any high. Require all signals low for the entire cooldown."""
        p = self._policy
        signals = (("host_pressure", sample.host_percent, p.host_percent),
                   ("ci_pressure", sample.ci_wait, p.ci_wait),
                   ("review_pressure", sample.pending_reviews, p.pending_reviews))
        high = next((code for code, value, limit in signals if value >= limit.high), None)
        if high:
            self._blocked = True
            self._low_since = None
            return high
        if not self._blocked:
            return None
        if any(value > limit.low for _, value, limit in signals):
            self._low_since = None
            return "above_low"
        if sample.observed < self._recovery_from:
            return "cooldown"
        if self._low_since is None:
            self._low_since = sample.observed
        if sample.observed - self._low_since < p.cooldown:
            return "cooldown"
        self._blocked = False
        self._low_since = None
        return None

    def _sample_error(self, now, sample, occupied):
        last = self._last
        if sample.observed > now:
            return "future_sample"
        if now - sample.observed > self._policy.max_age:
            return "stale_sample"
        if last and sample.observed < last.observed:
            return "older_sample"
        if sample.observed <= self._rejected_through:
            return "conflicting_sample"
        if last and sample.observed == last.observed and sample != last:
            self._rejected_through = sample.observed
            return "conflicting_sample"
        for work in sample.running + sample.reserved:
            key = work.identity
            if occupied.setdefault(key, work) != work or self._holds.get(key, work) != work:
                self._rejected_through = sample.observed
                return "conflicting_work"
        return None

    def poll(self, now: int, sample: Snapshot, proposals: tuple[Work, ...]) -> Result:
        """Decide in planner order and reserve each success before the next decision."""
        _count(now)
        proposals = tuple(proposals)
        if not all(isinstance(w, Work) for w in proposals):
            raise ValueError("expected work proposals")
        with self._lock:
            if now < self._now:
                raise ValueError("clock moved backwards")
            self._now = now
            occupied = {}
            error = self._sample_error(now, sample, occupied)
            if error:
                self._low_since = None
                # Replaying an earlier low sample must not undo this reset.
                self._recovery_from = now
                return Result(tuple(Decision(w, error) for w in proposals), now + 1)

            p = self._policy
            if self._last and sample.observed - self._last.observed > p.max_age:
                self._low_since = None
            self._last = sample
            pressure = self._pressure(sample)
            retry = min(now + p.poll_interval, sample.observed + p.max_age)
            if self._low_since is not None:
                retry = min(retry, self._low_since + p.cooldown)

            # Transfer observed holds to the snapshot. A reservation that has
            # started may appear in both lists for one poll but costs one slot.
            for key in occupied:
                self._holds.pop(key, None)
            occupied.update(self._holds)
            counts = Counter(w.kind for w in occupied.values())
            claims = set(sample.claims)
            decisions = []
            for work in proposals:
                key = work.identity
                if key in occupied:
                    reason = "already_occupied"
                elif key in claims:
                    reason = "already_claimed"
                elif len(occupied) >= p.cap:
                    reason = "global_cap"
                elif work.kind == "build" and pressure:
                    reason = pressure
                elif p.protects_other_slots(work.kind, counts, p.cap - len(occupied)):
                    reason = "reserved_slots"
                else:
                    reason = "admitted"
                    self._holds[key] = occupied[key] = work
                    counts[work.kind] += 1
                decisions.append(Decision(work, reason))
            return Result(tuple(decisions), max(now + 1, retry))
