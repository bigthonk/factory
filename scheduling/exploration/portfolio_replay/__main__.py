"""Three fictional readers commission the same duplicate-save measurement."""
from dataclasses import replace
import json

from examples.proposal_roundtrip.roundtrip import NOTE_APPEND
from experiments.proposal_intake.intake import Policy, Source
from scheduling.exploration.__main__ import CANDIDATE

from .replay import Grant, Question, SET, compare


SOURCES = (Source("decision-a", "blue", "r1"), Source("report-a", "blue", "r1"),
           Source("report-b", "red", "r2"))
POLICY = Policy(True, frozenset({"blue", "red"}), frozenset({"retry_after_ack_loss"}), 2)


def envelope(key, wording):
    item = json.loads(CANDIDATE)
    item["request"].update(id=key, question=wording)
    return json.dumps(item)


SHARED = envelope("measurement", "Does a retry duplicate a decision in the set?")
PORTFOLIO = (
    Question("editor", SET, envelope("edit", "Can a retried edit duplicate the save?"),
             SHARED, SOURCES),
    Question("reviewer", SET, envelope("review", "Can review see a duplicate after retry?"),
             SHARED, SOURCES),
    Question("auditor", SET, envelope("audit", "Can the set count a retried save twice?"),
             SHARED, SOURCES),
)

# Separate retained approvals. Never construct grants from the incoming portfolio.
GRANTS = tuple(Grant(q, POLICY, SOURCES, expires=10, share=True) for q in PORTFOLIO)


def replay():
    other = replace(PORTFOLIO[2], scope=NOTE_APPEND,
                    shared=envelope("append", "Does retry duplicate an appended note?"),
                    separate=envelope("audit", "Does retry duplicate an appended note?"))
    divergent = PORTFOLIO[:2] + (other,)
    approved = GRANTS[:2] + (replace(GRANTS[2], question=other),)
    withdrawn = (replace(GRANTS[0], withdrawn=1),) + GRANTS[1:]
    return dict(matching=compare(PORTFOLIO, GRANTS),
                divergent=compare(divergent, approved),
                withdrawn=compare(PORTFOLIO, withdrawn),
                priority=compare(PORTFOLIO, GRANTS, arrival=135))


if __name__ == "__main__":
    print(json.dumps(replay(), indent=2))
