"""Replay 35 held proposals and an independent tail in two fictional projects."""
import json
from dataclasses import replace

from scheduling.refill.quota_replay import fixture
from scheduling.resume_gate.gate import Reading
from scheduling.resume_gate.unclaimed import Candidate

from .replay import Alternative, Poll, replay


def example(minute):
    snapshot = fixture(minute)
    projects = snapshot.bundle["projects"]
    apple, berry = "demo/apple", "demo/berry"
    projects[apple]["assignments"]["data"] = []
    projects[apple]["prs"]["data"] = []
    projects[apple]["queue"]["data"].update({"work-12": "approved", "work-13": "approved"})
    limited, healthy = snapshot.backlog

    def proposal(repo, n, route=limited):
        return replace(route, attempt_id=f"proposal-{repo}-{n}",
                       work=replace(route.work, repo=repo, key=f"work-{n:02}"))

    backlog = (tuple(proposal(apple, n) for n in range(18))
               + tuple(proposal(berry, n) for n in range(1, 18))
               + (proposal(berry, 0, healthy),))
    snapshot = replace(snapshot, resumes=(), backlog=backlog, build_slots=2, review_slots=0)
    alternatives = {}
    for n in (0, 1):
        primary = backlog[n]
        work = replace(primary.work, provider="claude")
        scope = replace(primary.scope, account="alternate", provider=work.provider)
        offer = replace(primary.offer, provider=work.provider)
        candidate = Candidate(work, scope, offer, unclaimed=True, authorized=True)
        alternatives[primary.attempt_id] = Alternative(pinned=n == 1, candidate=candidate)

    state = "quota_exhausted" if minute < 62 else "available"
    readings = {limited.scope: Reading(limited.scope, minute, "quota_exhausted", True),
                scope: Reading(scope, minute, state, True, reset=70),
                healthy.scope: Reading(healthy.scope, minute, "available", True)}
    return Poll(minute, snapshot, readings, alternatives)


if __name__ == "__main__":
    polls = [example(m) for m in range(60, 65)]
    print(json.dumps(replay(polls, row_limit=8, lookup_limit=4), indent=2))
