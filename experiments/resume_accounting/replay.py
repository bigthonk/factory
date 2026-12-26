"""Rebuild one synthetic exploration trial from a lease-bound journal."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
import re
import stat
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Optional

from scheduling.exploration.__main__ import CANDIDATE, ROUTE, fixture, observe
from scheduling.exploration.candidate import parse
from scheduling.exploration.scheduler import Allocation
from scheduling.pressure.gate import Work
from scheduling.quota.planner import natural
from scheduling.runway.replay import samples
from workers.checkpoints import handoff, save


@dataclass(frozen=True)
class Tick:
    """Outside readings and trusted controls at one scheduling boundary."""
    minute: int
    short: Optional[int]
    weekly: Optional[int]
    reset: int
    held: Optional[int]
    priority: bool
    mode: str
    tokens: int
    seconds: int
    offer: bool = True
    arrival: Optional[int] = None  # seconds into this minute
    completions: tuple = ()  # scheduler attempt IDs within this trial

    def __post_init__(self):
        if (not all(map(natural, (self.minute, self.reset)))
                or not all(v is None or natural(v) for v in
                           (self.short, self.weekly, self.held, self.arrival))
                or type(self.offer) is not bool or type(self.priority) is not bool
                or (self.arrival is not None and self.arrival >= 60)
                or not isinstance(self.completions, tuple)
                or not all(isinstance(key, str) and re.fullmatch(r"explore-[1-9][0-9]*", key)
                           for key in self.completions)):
            raise ValueError("invalid simulation tick")
        self.allocation()  # Validate trusted controls before touching the scheduler.

    def allocation(self):
        return Allocation(self.mode, "plan", 1, self.tokens, self.seconds)


PRIORITY = Work("blue", "priority", "codex", "build")


def _journal_label(data):
    return "journal-" + sha256(data).hexdigest()[:32]


def _read_journal(directory, label):
    if not re.fullmatch(r"journal-[a-f0-9]{32}", label):
        raise ValueError("unexpected journal label")
    fd = os.open(directory / label, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise PermissionError("unsafe journal file")
        data = stream.read()
    if label != _journal_label(data):
        raise ValueError("journal damaged")
    return json.loads(data)


class Replay:
    def __init__(self, leases, attempt, checkpoint, scratch, text, paid_only):
        self.leases = leases
        self.attempt = attempt
        self.directory = leases.root / "accounting"
        self.tree = checkpoint["tree"]
        self.version = checkpoint["version"]
        self.paid = paid_only
        self.scheduler = fixture(scratch, grant=5, paid=paid_only)
        self.candidate = parse(text)
        self.hypothesis = sha256(self.candidate.envelope.encode()).hexdigest()
        self.failed = False
        self.ticks = []
        self.arrived = None
        self.waits = []
        self.results = []
        self.decisions = []

    def _apply(self, tick):
        s = self.scheduler
        now = tick.minute
        if self.arrived is not None and now != s.now + 1:
            raise ValueError("observe the priority release boundary")
        # begin settles the preceding slice against its original observations.
        balances = {"5h": tick.short, "week": tick.weekly}
        rows = [dict(row, units="tokens")
                for row in samples(now, tick.short, tick.weekly, tick.reset)
                if balances[row["window"]] is not None]
        observe(s, now, rows=rows, held=tick.held,
                priority=tick.priority or self.arrived is not None)
        s.allocations[ROUTE] = tick.allocation()
        if self.arrived is not None:
            self._try_priority(now * 60)
        decision = s.claim(now, *ROUTE, self.candidate.envelope) if tick.offer else "idle"
        if tick.arrival is not None:
            if self.arrived is not None:
                raise ValueError("only one pending priority build")
            self.arrived = now * 60 + tick.arrival
            s.demand(self.arrived)
            self._try_priority(self.arrived)

        # A notification cannot supply an outcome. Only measured terminal work
        # in this lease's scheduler history can produce a disposition.
        if s.history and not self.results:
            last = s.history[-1]
            if (last["attempt_id"] in tick.completions
                    and last["outcome"] in ("supported", "refuted")):
                self.results.append(dict(last))
        self.decisions.append(decision)
        self.ticks.append(tick)

    def _try_priority(self, second):
        s = self.scheduler
        decision, = s.gate.poll(s.now, s.host, (PRIORITY,)).decisions
        if decision.admitted:
            self.waits.append(second - self.arrived)
            self.arrived = None
            s.gate.cancel(PRIORITY)

    def report(self):
        if self.failed:
            raise RuntimeError("reopen after a failed update")
        return self._balances() if self.ticks else None

    def _balances(self):
        s = self.scheduler
        totals = s.ledger.summary()
        measured = sum(row["tokens"] for row in s.history)
        seconds = sum(row["seconds"] for row in s.history)
        held = sum(a.job.candidate.budget.attempt_tokens for a in s.active.values())
        committed = totals["grants"]["plan"]["committed"]
        windows = s.planner.forecast("shared")
        if (committed != measured + held or s.tokens[ROUTE] != committed
                or s.seconds[ROUTE] != seconds + len(s.active) * 60
                or any(f and f.committed != held for f in windows.values())):
            raise RuntimeError("inconsistent reservation or measured debit")
        return dict(last_minute=s.now, decisions=list(self.decisions),
                    history=[dict(r) for r in s.history],
                    active_attempts=[a.task.key for a in s.active.values()],
                    measured_tokens=measured, measured_seconds=seconds, held_tokens=held,
                    held_seconds=len(s.active) * 60, committed_tokens=committed,
                    remaining={k: f.free if f else None for k, f in windows.items()},
                    priority_wait_seconds=list(self.waits), pending_since=self.arrived,
                    paid_cents=totals["cash"]["committed"] + totals["credit"]["committed"],
                    dispositions=[dict(r) for r in self.results])

    def advance(self, tick):
        """Return a decision only after publishing its checkpoint."""
        if self.failed:
            raise RuntimeError("reopen after a failed update")
        self.failed = True
        self._apply(tick)
        self._publish()
        self.failed = False
        return self.decisions[-1]

    def _record(self):
        return json.dumps(dict(
            attempt=self.attempt, route=ROUTE, paid_only=self.paid,
            request=self.candidate.identity, hypothesis=self.hypothesis,
            ticks=[asdict(tick) for tick in self.ticks],
            report=self._balances() if self.ticks else None,
        ), sort_keys=True).encode()

    def _publish(self):
        # Stage an immutable companion before publishing its pointer. A failed
        # or stale save cannot overwrite the record of another checkpoint.
        data = self._record()
        label = _journal_label(data)
        with NamedTemporaryFile(dir=self.directory, delete=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, self.directory / label)
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        progress = dict(completed=[label], next="observe", checks={})
        self.version = save(self.leases, self.attempt, version=self.version,
                            tree=self.tree, progress=progress)

    def _load(self, progress):
        label, = progress["completed"]
        record = _read_journal(self.directory, label)
        if (record["attempt"] != self.attempt or len(record["ticks"]) + 1 != self.version
                or record["hypothesis"] != self.hypothesis
                or record["paid_only"] != self.paid):
            raise ValueError("trial identity changed")
        for row in record["ticks"]:
            row["completions"] = tuple(row["completions"])
            self._apply(Tick(**row))
        if _journal_label(self._record()) != label:
            raise ValueError("replayed accounting differs from checkpoint")


@contextmanager
def trial(leases, attempt, *, create=False, text=CANDIDATE, paid_only=False):
    """One private lease root per trial. Stop the old writer before resuming."""
    if type(create) is not bool or type(paid_only) is not bool:
        raise ValueError("expected explicit trial and access flags")
    checkpoint = handoff(leases, attempt)
    tree = checkpoint["tree"]
    expected = "missing" if create else "reusable"
    if checkpoint["status"] != expected or not tree or tree["dirty"]:
        raise ValueError("missing, invalidated or unexpected checkpoint")
    with TemporaryDirectory(dir=leases.root) as scratch:
        replay = Replay(leases, attempt, checkpoint, scratch, text, paid_only)
        if create:
            replay.directory.mkdir(mode=0o700)
        info = replay.directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077):
            raise PermissionError("expected private journal directory")
        if create:
            replay._publish()
        else:
            replay._load(checkpoint["checkpoint"]["progress"])
        yield replay
