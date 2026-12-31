"""Replay the first proposal from the public #958 sample."""
from dataclasses import replace
import json
from pathlib import Path

from .intake import Policy, Premise, Source, check


OFFER = Path(__file__).with_name("retry.json").read_text(encoding="utf-8")
SOURCES = (Source("a1", "Quill", "r1"), Source("b1", "Atlas", "r1"),
           Source("c1", "Loft", "r1"))
PREMISE = Premise(OFFER, SOURCES)
POLICY = Policy(True, frozenset({"Quill", "Atlas", "Loft"}),
                frozenset({"retry_after_ack_loss"}), 6)


def replay():
    cases = {
        "full_grants": (POLICY, SOURCES),
        "one_inaccessible": (replace(POLICY, granted_projects=frozenset({"Quill", "Atlas"})),
                             SOURCES[:2]),
        "changed_premise": (POLICY, SOURCES[:2] + (replace(SOURCES[2], revision="r2"),)),
        "over_ceiling": (replace(POLICY, max_minutes=5), SOURCES),
        "missing_input": (POLICY, SOURCES[:2]),
        "missing_policy": (None, SOURCES),
    }
    return {name: check(OFFER, policy=policy, premise=PREMISE, current=current)
            for name, (policy, current) in cases.items()}


if __name__ == "__main__":
    print(json.dumps({case: result.status for case, result in replay().items()}, indent=2))
