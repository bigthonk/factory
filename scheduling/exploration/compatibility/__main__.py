"""Four independent, synthetic offers. Only compatible plans reach claim."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.intake import check as intake
from experiments.repeat_guard.guard import Proposal, assess
from scheduling.exploration.__main__ import CANDIDATE, observe
from scheduling.exploration.scheduler import Allocation, Scheduler
from scheduling.pressure.gate import Policy
from scheduling.quota.planner import Pool
from scheduling.runway.replay import stamp

from .preflight import check


ROUTE = ("Quill", "codex")
START = 297


def fixture(home, expires=START + 2):
    budget = json.dumps({
        "version": 1,
        "grants": {"plan": {"kind": "allowance", "unit": "tokens", "amount": 5,
                            "expires": stamp(expires), "routes": ["codex"]}},
        "routes": {"codex": {"access": "subscription", "funding": {"plan": 3}}},
    })
    trial = Scheduler(Path(home) / "trial.sqlite", budget,
                      {"shared": Pool("tokens", 1, review_reserve=2, priority_reserve=1)},
                      {"codex": "shared"}, {"Quill": 1}, Policy(cap=3),
                      {ROUTE: Allocation("reserved", "plan", 1, 5, 120)})
    observe(trial, START)
    return trial, budget


def offer(trial, budget, envelope, policy=POLICY):
    plan = check(trial, ROUTE, envelope, policy=policy, budget_json=budget)
    if plan["status"] == "compatible":
        plan["claim"] = trial.claim(trial.now, *ROUTE, envelope)
    return plan


def public_offer(trial, budget, *, policy=POLICY, current=SOURCES, history=()):
    decision = intake(OFFER, policy=policy, premise=PREMISE, current=current)
    if decision.status != "candidate":
        return dict(status=decision.status)
    envelope = decision.candidate.envelope
    proposal = Proposal(ROUTE[0], envelope, "duplicate-save", "simulation-v1",
                        "set-v1", {s.ref: s.revision for s in PREMISE.sources})
    guard = assess(ROUTE[0], proposal, history)
    if guard.status not in ("new", "repeat"):
        return dict(status=guard.status)
    return offer(trial, budget, envelope, policy)


def replay():
    results = {}
    for case in ("public", "control", "expired", "interrupted"):
        with TemporaryDirectory() as home:
            trial, budget = fixture(home, START if case == "expired" else START + 2)
            # The scheduler's separate control is pre-approved in this fixture.
            first = (public_offer(trial, budget) if case == "public"
                     else offer(trial, budget, CANDIDATE))
            plans = [first]
            if case in ("control", "interrupted") and first.get("claim") == "started":
                interrupted = case == "interrupted"
                if interrupted:
                    trial.demand(START * 60 + 15)
                observe(trial, START + 1, priority=interrupted)
                plans.append(offer(trial, budget, CANDIDATE))
                observe(trial, START + 2)
                if interrupted:
                    plans.append(offer(trial, budget, CANDIDATE))
            results[case] = dict(plans=plans, attempts=trial.history,
                                 committed=trial.ledger.summary()["grants"]["plan"]["committed"],
                                 worker_seconds=trial.seconds[ROUTE])
    return results


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
