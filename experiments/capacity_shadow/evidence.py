"""Dispatcher-only cost comparison over a frozen synthetic exploration portfolio."""
from dataclasses import dataclass, replace
import json
from typing import Optional

from scheduling.exploration.candidate import parse
from scheduling.exploration.portfolio_replay import replay as portfolio
from scheduling.quota.planner import natural


# Match the portfolio's fixed allocation and both identical allowance windows.
ALLOCATION = 11
REVIEW = 2
PRIORITY = 1
ANSWERS = ("supported", "refuted")


@dataclass(frozen=True)
class Read:
    """Trusted, recipient-cleared lookup observation, including unsuccessful reads."""
    question: portfolio.Question
    tokens: int
    seconds: int
    outcome: Optional[str]
    expires: Optional[int]  # Exclusive result deadline in simulation seconds.

    def __post_init__(self):
        if not natural(self.tokens) or not natural(self.seconds) or not 1 <= self.seconds <= 60:
            raise ValueError("expected a measured cost and a single bounded read")
        if self.expires is not None and not natural(self.expires):
            raise ValueError("expected an exclusive deadline or None")


def _can_read(question, grant, second):
    # Reuse the portfolio's exact grant, scope, source and withdrawal checks.
    # A read also needs a separate trusted observation for this exact question.
    if not portfolio._authorized(question, grant, second // 60) or not grant.share:
        return False
    policy = grant.policy
    return (policy.exploration is True and natural(policy.max_minutes)
            and policy.max_minutes > 0 and "blue" in policy.granted_projects
            and isinstance(policy.approved_tests, frozenset)
            and "retry_after_ack_loss" in policy.approved_tests
            and all(isinstance(s, str) and s.strip()
                    for s in policy.granted_projects | policy.approved_tests))


def _result(read, end):
    if read.outcome == "disputed":
        return "disputed"
    if read.outcome not in ANSWERS or read.expires is None:
        return "missing"
    return read.outcome if end < read.expires else "expired"


def _reads(questions, approvals, reads, arrival, allowance):
    by_key = {}
    for read in reads:
        key = parse(read.question.separate).identity
        # Ambiguous access records cannot authorize a lookup.
        by_key[key] = read if key not in by_key else None

    status = dict.fromkeys(questions, "withheld")
    attempts = []
    tokens = minute = 0
    reserve = PRIORITY + REVIEW
    wait = 0 if arrival is not None and allowance is not None and allowance >= reserve else None
    for key, question in questions.items():
        if arrival is not None and minute == arrival // 60 + 1:
            minute += 1  # The priority demand owns the following minute, as in both trials.
        start = minute * 60
        grant = approvals.get(key)
        read = by_key.get(key)
        if not read or read.question != question or not _can_read(question, grant, start):
            continue
        if minute >= portfolio.END:
            status[key] = "pending"
            continue
        if allowance is None:
            status[key] = "unknown allowance"
            continue
        if tokens + read.tokens > min(ALLOCATION, allowance - reserve):
            status[key] = "insufficient headroom"
            continue

        end = start + read.seconds
        attempts.append(dict(question=key, minute=minute, tokens=read.tokens, seconds=read.seconds))
        tokens += read.tokens
        minute += 1
        if arrival is not None and start <= arrival < end:
            wait = end - arrival
        if _can_read(question, grant, end):
            status[key] = _result(read, end)

    # Different cleared views of one measurement may disagree. Never choose by order.
    views = {}
    for key, outcome in status.items():
        if outcome in ANSWERS or outcome == "disputed":
            measurement = parse(questions[key].shared).identity
            views.setdefault(measurement, []).append(key)
    for keys in views.values():
        if len({status[key] for key in keys}) > 1:
            for key in keys:
                status[key] = "disputed"

    return dict(attempts=attempts, tokens=tokens, seconds=sum(a["seconds"] for a in attempts),
                priority_wait_seconds=wait, questions=status,
                unresolved=[k for k, v in status.items() if v not in ANSWERS])


def compare(questions, grants, reads, *, arrival=None, allowance=14):
    """Replay the same demand three ways. Do not credit dropped or conflicting work."""
    questions, grants = tuple(questions), tuple(grants)
    paths = portfolio.compare(questions, grants, arrival=arrival, allowance=allowance)
    indexed, approvals = portfolio._index(questions, grants)
    read = _reads(indexed, approvals, reads, arrival, allowance)
    release = {}
    for name, trial in paths.items():
        comparable = indexed and not read["unresolved"] and trial["questions"] == read["questions"]
        release[name] = ({unit: trial[unit] - read[unit] for unit in ("tokens", "seconds")}
                         if comparable else None)
    paths["read"] = read
    for path in paths.values():
        path["covered"] = [k for k, v in path["questions"].items() if v in ANSWERS]
    return dict(simulated=True, paths=paths, simulated_release_vs=release, realized_savings=None)


def replay():
    from scheduling.exploration.portfolio_replay.__main__ import GRANTS, PORTFOLIO

    # Synthetic cleared observations. A grant to run a trial alone cannot supply these.
    reads = tuple(Read(g.question, cost, 10, "refuted", 360)
                  for g, cost in zip(GRANTS, (1, 0, 1)))
    cases = dict(all_readable=reads, restricted=reads[:2],
                 expired=tuple(replace(r, expires=10) for r in reads),
                 expensive=tuple(replace(r, tokens=cost, seconds=50)
                                 for r, cost in zip(reads, (4, 3, 2))))
    return {name: compare(PORTFOLIO, GRANTS, rows, arrival=75) for name, rows in cases.items()}


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
