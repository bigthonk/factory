"""Read once per recipient, then replay only unanswered synthetic questions."""
from dataclasses import replace
import json
from tempfile import TemporaryDirectory

from scheduling.exploration.__main__ import ROUTE, observe
from scheduling.exploration.candidate import parse
from scheduling.exploration.portfolio_replay import replay as portfolio

from . import evidence


def _groups(questions, approvals, status, start, shared):
    groups = {}
    for key, question in questions.items():
        if status[key] in evidence.ANSWERS:
            continue
        grant = approvals.get(key)
        if not portfolio._authorized(question, grant, start):
            status[key] = "withheld"
            continue
        candidate = parse(question.shared if shared and grant.share else question.separate)
        groups.setdefault(candidate, []).append(key)
        status[key] = "pending"
    return groups


def _claim(trial, budget, questions, approvals, groups, status):
    for candidate, members in groups.items():
        eligible = []
        for key in members:
            status[key] = portfolio._preflight(trial, budget, candidate, questions[key],
                                               approvals[key])
            if status[key] == "compatible":
                eligible.append(key)
        if not eligible:
            continue
        decision = trial.claim(trial.now, *ROUTE, candidate.envelope)
        for key in eligible:
            status[key] = decision
        if decision == "started":
            groups[candidate] = eligible
            return candidate
    return None


def _residual(home, questions, approvals, read, arrival, allowance, *, shared):
    trial, budget = portfolio._scheduler(home)
    # The reads already settled. Debit their actuals from the route ceiling
    # and both outside readings. The scheduler accounts for its own steps.
    limit = trial.allocations[ROUTE]
    trial.allocations[ROUTE] = replace(limit, tokens=limit.tokens - read["tokens"],
                                       seconds=limit.seconds - read["seconds"])
    balance = None if allowance is None else allowance - read["tokens"]
    attempts = [dict(a, kind="read") for a in read["attempts"]]
    start = attempts[-1]["minute"] + 1 if attempts else 0
    status = read["questions"].copy()
    groups = _groups(questions, approvals, status, start, shared)

    # Only inherit a wait actually observed during the read phase.
    priority = None if arrival is None else arrival // 60
    wait = read["priority_wait_seconds"] if priority is not None and priority < start else None
    active = None
    for now in range(start, portfolio.END + 1):
        release = priority is not None and now == priority + 1
        observe(trial, now, short=balance, weekly=balance, priority=release,
                rows=() if balance is None else None)
        if active is not None:
            step = trial.history[-1]
            members = groups[active]
            attempts.append(dict(kind="trial", questions=members, minute=step["minute"],
                                 tokens=step["tokens"], seconds=step["seconds"]))
            for key in members:
                if portfolio._authorized(questions[key], approvals[key], now):
                    status[key] = step["outcome"]
                else:
                    status[key] = "withheld"
            if step["outcome"] != "checkpoint":
                del groups[active]
            active = None
        if release and wait is None and portfolio._priority(trial):
            wait = now * 60 - arrival
        if now == portfolio.END:
            break

        active = _claim(trial, budget, questions, approvals, groups, status)
        if now == priority:
            trial.demand(arrival)
            if portfolio._priority(trial):
                wait = 0

    return dict(attempts=attempts, tokens=sum(a["tokens"] for a in attempts),
                seconds=sum(a["seconds"] for a in attempts), priority_wait_seconds=wait,
                questions=status, covered=[k for k, v in status.items() if v in evidence.ANSWERS],
                unresolved=[k for k, v in status.items() if v not in evidence.ANSWERS])


def compare(questions, grants, reads, *, arrival=None, allowance=14):
    """Compare immediate trials with two continuations of the same paid read pass."""
    questions, grants = tuple(questions), tuple(grants)
    paths = evidence.compare(questions, grants, reads, arrival=arrival, allowance=allowance)["paths"]
    indexed, approvals = portfolio._index(questions, grants)
    read = paths["read"]
    for name in ("shared", "separate"):
        with TemporaryDirectory() as home:
            paths["read_then_" + name] = _residual(
                home, indexed, approvals, read, arrival, allowance, shared=name == "shared")

    remaining = evidence.ALLOCATION - read["tokens"]
    if allowance is not None:
        free = allowance - evidence.REVIEW - evidence.PRIORITY - read["tokens"]
        remaining = max(0, min(remaining, free))
    else:
        remaining = None
    return dict(simulated=True, paths=paths, realized_savings=None,
                exploration_tokens_after_reads=remaining,
                full_coverage=[name for name, path in paths.items()
                               if indexed and not path["unresolved"]])


def replay():
    from scheduling.exploration.portfolio_replay.__main__ import GRANTS, PORTFOLIO

    reads = tuple(evidence.Read(g.question, cost, 10, "refuted", 360)
                  for g, cost in zip(GRANTS, (1, 0, 1)))
    private = GRANTS[:2] + (replace(GRANTS[2], share=False),)
    failed = (replace(reads[0], outcome=None),)
    return {
        "expired": compare(PORTFOLIO, GRANTS, [replace(r, expires=10) for r in reads], arrival=75),
        "partial": compare(PORTFOLIO, private, reads, arrival=75),
        "failed": compare(PORTFOLIO, GRANTS, failed, arrival=75),
        "priority": compare(PORTFOLIO, GRANTS, [replace(failed[0], seconds=50)], arrival=15),
        "expensive": compare(PORTFOLIO, GRANTS, [replace(failed[0], tokens=11)], arrival=75),
    }


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
