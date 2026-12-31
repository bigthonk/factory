"""Compare the same synthetic arrivals with exploration disabled and enabled."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from scheduling.pressure.gate import Policy, Snapshot, Work
from scheduling.quota.planner import Pool
from scheduling.runway.replay import samples, stamp

from .scheduler import Allocation, Scheduler


CANDIDATE = Path(__file__).with_name("candidate.json").read_text(encoding="utf-8")
ROUTE = ("blue", "codex")


def fixture(home, mode="spare-only", *, workers=2, cap=3, grant=24,
            allocations=None, paid=False, maximum=3, credit=False, separate=False,
            history=None):
    # The extra grant is a fixed operator ceiling over the simulation.
    budget = {
        "version": 1,
        "grants": {"plan": {"kind": "allowance", "unit": "tokens", "amount": grant,
                            "expires": stamp(10080), "routes": ["codex", "gemini"]}},
        "routes": {name: {"access": "subscription", "funding": {"plan": maximum}}
                   for name in ("codex", "gemini")},
    }
    if paid:
        budget["allow_paid_routes"] = True
        budget["limits"] = {"cash": {"per_run_cents": 10, "monthly_cents": 20}}
        budget["routes"]["codex"] = {"access": "metered_api", "funding": {"cash": 10}}
    if credit:
        budget["grants"]["bonus"] = {"kind": "credit", "amount": 10,
                                     "expires": stamp(10080), "routes": ["codex"]}
    if allocations is None:
        allocations = {ROUTE: Allocation(mode, "plan", 2, 12, 240)}
    pools = {"shared": Pool("tokens", workers, review_reserve=2, priority_reserve=1)}
    routes = {"codex": "shared", "gemini": "shared"}
    if separate:
        pools["other"] = pools["shared"]
        routes["gemini"] = "other"
        budget["grants"]["second"] = dict(budget["grants"]["plan"], routes=["gemini"])
        budget["routes"]["gemini"]["funding"] = {"second": maximum}
    return Scheduler(Path(home) / "trial.sqlite", json.dumps(budget), pools, routes,
                     {"blue": 2, "red": 2}, Policy(cap=cap), allocations, history=history)


def observe(scheduler, minute, short=12, weekly=30, *, priority=False, held=0,
            reset=300, reviews=0, rows=None, running=()):
    host = Snapshot(minute, 10, 0, reviews, running, (), ())
    if rows is None:
        rows = [dict(row, units="tokens") for row in samples(minute, short, weekly, reset)]
    scheduler.begin(minute, host, rows, priority=priority, reservations={"shared": held})


def race(scheduler, minute):
    with ThreadPoolExecutor(2) as workers:
        return sorted(workers.map(
            lambda _: scheduler.claim(minute, *ROUTE, CANDIDATE), range(2)))


def replay(mode):
    with TemporaryDirectory() as home:
        trial = fixture(home, mode)
        observe(trial, 296)
        observe(trial, 297)
        simultaneous = race(trial, 297)
        # One general slot. A priority build arrives 15 seconds into the
        # slice. With no occupant it starts immediately, otherwise at release.
        arrival = 297 * 60 + 15
        predicted_wait = trial.demand(arrival)
        build = Work("blue", "priority", "codex", "build")
        decision, = trial.gate.poll(297, trial.host, (build,)).decisions
        wait = 0
        observe(trial, 298, priority=True, held=1)
        if not decision.admitted:
            decision, = trial.gate.poll(298, trial.host, (build,)).decisions
            wait = 298 * 60 - arrival
        if not decision.admitted or wait != predicted_wait:
            raise RuntimeError("priority admission missed its expected boundary")
        spike = trial.claim(298, *ROUTE, CANDIDATE)
        trial.gate.cancel(build)
        # The build used one token. The same outside use applies to both arms.
        observe(trial, 299, short=11, weekly=29)
        retry = trial.claim(299, *ROUTE, CANDIDATE)
        # New outside demand can make a retry unsafe. Sample the closing
        # balance before reset, then require two fresh readings for a new rate.
        closing = trial.planner.forecast("shared")["5h"].remaining
        observe(trial, 300, short=12, weekly=29, reset=600)
        reset = trial.claim(300, *ROUTE, CANDIDATE)
        observe(trial, 596, short=12, weekly=29, reset=600)
        observe(trial, 597, short=12, weekly=29, reset=600)
        resume = trial.claim(597, *ROUTE, CANDIDATE)
        observe(trial, 598, short=12, weekly=29, reset=600)
        totals = trial.ledger.summary()
        report = dict(mode=mode, simultaneous=simultaneous, priority=spike, retry=retry,
                      reset=reset, resume=resume, attempts=trial.history,
                      unused_5h_tokens=[closing, trial.planner.forecast("shared")["5h"].remaining],
                      priority_wait_seconds=wait,
                      paid_cents=totals["cash"]["committed"] + totals["credit"]["committed"],
                      completed=sum(job.outcome in ("supported", "refuted")
                                    for job in trial.jobs.values()))

    for case in ("exhausted", "saturated_review", "paid_only", "paid_after_exhaustion"):
        with TemporaryDirectory() as home:
            trial = fixture(home, mode, paid=case.startswith("paid"))
            short = 0 if case in ("exhausted", "paid_after_exhaustion") else 12
            observe(trial, 296, short)
            observe(trial, 297, short, reviews=4 if case == "saturated_review" else 0)
            report[case] = trial.claim(297, *ROUTE, CANDIDATE)
            totals = trial.ledger.summary()
            report["paid_cents"] += totals["cash"]["committed"] + totals["credit"]["committed"]
    return report


if __name__ == "__main__":
    print(json.dumps([replay(mode) for mode in ("off", "spare-only")], indent=2))
