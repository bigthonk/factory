"""Replay a measured scheduler result and synthetic follow-up proposals."""
from dataclasses import asdict, replace
import json

from scheduling.exploration.__main__ import CANDIDATE, ROUTE, replay

from .guard import Proposal, Trial, assess


def example():
    project, _ = ROUTE
    original = Proposal(project, CANDIDATE, "duplicate-after-retry", "model-1",
                        "store-1", {"report-a": "r1", "report-b": "r1"})
    attempts = replay("spare-only")["attempts"]
    item = json.loads(CANDIDATE)
    if not attempts or any(row["request_id"] != item["request"]["id"] for row in attempts):
        raise ValueError("expected the exploration fixture's request history")
    history = [Trial(original, row["outcome"]) for row in attempts]

    item["request"]["id"] = "retry-2"
    reissued = replace(original, candidate=json.dumps(item))
    item["request"]["question"] = "Can one retry leave two copies?"
    renamed = replace(original, candidate=json.dumps(item))
    changed = replace(renamed, model_version="model-2")
    # An alternative history with no measurement, even after two windows.
    outages = [Trial(original, "outage"), Trial(renamed, "outage")]
    item["request"]["id"] = "retry-3"
    next_offer = replace(renamed, candidate=json.dumps(item))

    decisions = {
        "first_offer": assess(project, original, []),
        "after_negative": assess(project, reissued, history),
        "renamed": assess(project, renamed, history),
        "changed_model": assess(project, changed, history),
        "repeated_outage": assess(project, next_offer, outages),
        "independent_replication": assess(project, renamed, history, replication=True),
    }
    statuses = [decision.status for decision in decisions.values()]
    return {
        "fixture_outcomes": [trial.outcome for trial in history],
        "decisions": {case: asdict(decision) for case, decision in decisions.items()},
        "avoided_equivalents": statuses.count("equivalent"),
        "retained_for_intake": statuses.count("new") + statuses.count("repeat"),
        "held_for_review": statuses.count("review"),
    }


if __name__ == "__main__":
    print(json.dumps(example(), indent=2))
