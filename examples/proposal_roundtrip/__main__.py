"""Replay six offers against one synthetic project history."""
from dataclasses import replace
import json

from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES

from .roundtrip import FIXTURE, run


def replay():
    history = []

    def submit(*, current=SOURCES, policy=POLICY, executor=FIXTURE):
        return run(OFFER, premise=PREMISE, current=current, policy=policy,
                   executor=executor, history=history)

    limited = replace(POLICY, granted_projects=POLICY.granted_projects - {"Loft"})
    return {
        "authorized": submit(),
        "replay": submit(),
        "changed_premise": submit(current=SOURCES[:2] + (replace(SOURCES[2], revision="r2"),)),
        "denied_project": submit(policy=limited),
        "two_attempts": submit(executor=replace(FIXTURE, attempts=2)),
        "missing_source": submit(current=SOURCES[:2]),
        "trials": len(history),
    }


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
