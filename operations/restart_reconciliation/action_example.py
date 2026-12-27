"""Build a private inventory for the fictional amber to blue correction."""
from dataclasses import asdict
import hashlib
import json

from metrics.decision_gain.first_actions import FirstAction
from metrics.decision_gain.workflow import task_input_digest
from providers.contract import Budget, Request


def fixture():
    actions, reports = [], []
    # Only the first target submission and the final answer survive independently.
    for attempt, submitted, answer in (
        ("crash", "blue", None),
        ("stale", "amber", "blue"),
        ("prior", "amber", None),
        ("current", None, "blue"),
        ("match", "blue", "blue"),
    ):
        request = Request(attempt, "batch", "default", "Route the batch after the correction.",
                          Budget(60, 60, 4096, 4096))
        wire = json.dumps(asdict(request), default=sorted).encode("ascii") + b"\n"
        assignment = hashlib.sha256(wire).hexdigest()
        binding = dict(attempt_id=attempt, pair_id="correction",
                       task_input_digest=task_input_digest(request), revision="r2")
        if submitted:
            action = FirstAction(**binding, observer_id="observer", independent=True, ordinal=1,
                                 observed=submitted, no_batch=False, checked_before_dispatch=True,
                                 target_receipt=hashlib.sha256(attempt.encode()).hexdigest())
            actions.append(dict(asdict(action), assignment_receipt=assignment))
        if answer:
            reports.append(dict(binding, assignment_receipt=assignment, answer=answer))
    return dict(acknowledgements=actions, reports=reports)


if __name__ == "__main__":
    print(json.dumps(fixture(), indent=2, sort_keys=True))
