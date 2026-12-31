"""Compare one bounded, authorized investigation with an off baseline."""
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from typing import Optional

from scheduling.exploration.__main__ import ROUTE, fixture
from scheduling.exploration.candidate import parse
from scheduling.exploration.scheduler import Allocation
from scheduling.pressure.gate import Snapshot, Work
from scheduling.quota.planner import Offer, Task, natural


@dataclass(frozen=True)
class Tick:
    minute: int
    rows: tuple
    held: Optional[int]
    priority: Optional[bool]

    def __post_init__(self):
        if not natural(self.minute) or not isinstance(self.rows, tuple):
            raise ValueError("expected a nonnegative minute and a reusable tuple of readings")


def _balances(trial, held):
    """Measure both limits after admission, including any live maximum."""
    windows = {}
    for name, forecast in trial.planner.forecast("shared").items():
        if forecast is None:
            windows[name] = None
            continue
        free = forecast.free - held if natural(held) else None
        windows[name] = dict(
            reset=trial.now + forecast.reset_in,
            remaining=forecast.remaining,
            committed=forecast.committed,
            free=free,
            reserve=forecast.reserve,
            shortfall=None if free is None else max(0, forecast.reserve - free),
        )
    return windows


def _probe(trial, kind, amount, held):
    """Try one foreground proposal, releasing both holds before the next probe."""
    if not natural(held) or trial.planner.unused()["shared"] is None:
        return "unknown"
    project, provider = ROUTE
    work = Work(project, "probe", provider, kind)
    decision, = trial.gate.poll(trial.now, trial.host, (work,)).decisions
    if not decision.admitted:
        return decision.reason
    try:
        # Outside holds are absent from Runway's local ledger. Require room
        # for them too, without turning them into a debit or a second worker.
        offer = Offer(provider, "tokens", amount + held)
        task = Task(work.key, project, 0, (offer,), kind=kind)
        quota, = trial.planner.poll(trial.now, (task,), trial.rows)
        if not quota.proposal:
            return quota.reason
        trial.planner.settle(work.key, cancelled=True)
        return "admitted"
    finally:
        trial.gate.cancel(work)


def _run(home, ticks, start, envelope, allocation, arrival):
    trial = fixture(home, allocations={ROUTE: allocation})
    trace, impact = [], {}
    for tick in ticks:
        minute = tick.minute
        release = arrival is not None and minute == arrival // 60 + 1
        host = Snapshot(minute, 10, 0, 0, (), (), ())
        trial.begin(minute, host, tick.rows, priority=True if release else tick.priority,
                    reservations={"shared": tick.held})
        decision = None
        if start <= minute < ticks[-1].minute:
            decision = trial.claim(minute, *ROUTE, envelope)
        trace.append(dict(minute=minute, decision=decision, windows=_balances(trial, tick.held)))

        arriving = arrival is not None and minute == arrival // 60
        if arriving:
            trial.demand(arrival)
        if not (arriving or release):
            continue
        for kind, amount in (("build", 1), ("review", 2)):
            status = _probe(trial, kind, amount, tick.held)
            if arriving:
                wait = 0 if status == "admitted" else None
                impact[kind] = dict(at_arrival=status, wait_seconds=wait)
            else:
                result = impact[kind]
                result["at_release"] = status
                if result["at_arrival"] not in ("admitted", "unknown") and status == "admitted":
                    result["wait_seconds"] = minute * 60 - arrival

    # Only settled history counts as consumption. Both windows constrain
    # the same debit, and each maximum has already been reconciled.
    attempts = [dict(minute=a["minute"], seconds=a["seconds"], tokens=a["tokens"])
                for a in trial.history]
    return dict(mode=allocation.mode, trace=trace, priority=impact, attempts=attempts,
                tokens=sum(a["tokens"] for a in attempts),
                seconds=sum(a["seconds"] for a in attempts),
                outcome=trial.history[-1]["outcome"] if attempts else "unstarted")


def compare(ticks, *, start, envelope, allocation=Allocation(), arrival=None):
    """Last tick settles only. Optional arrival is an absolute simulation second."""
    parse(envelope)
    ticks = tuple(ticks)
    if (len(ticks) < 2 or not natural(start)
            or not ticks[0].minute <= start < ticks[-1].minute
            or any(t.minute != ticks[0].minute + i for i, t in enumerate(ticks))):
        raise ValueError("expected consecutive minutes covering start through settlement")
    if arrival is not None and (
            not natural(arrival) or not arrival % 60
            or not start <= arrival // 60 < ticks[-1].minute):
        raise ValueError("expected a mid-minute arrival before settlement")
    with TemporaryDirectory() as baseline, TemporaryDirectory() as configured:
        return dict(off=_run(baseline, ticks, start, envelope, Allocation(), arrival),
                    configured=_run(configured, ticks, start, envelope, allocation, arrival))
