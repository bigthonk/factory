"""Run the coverage bounds over the synthetic guarded replay and its queue trace."""
from metrics.decision_gain.first_actions import compare_first_actions
from metrics.decision_gain.guarded_input import CASES, fixture

from . import coverage_sensitivity


# The seven guarded cases with both a written grade and a first-action grade.
COMMON = CASES[:7]
LOSSES = {"failing": "incorrect", "successful": "correct"}


def cohort(cases=CASES):
    """Capture fresh trials with the diagnostic trace, aligned by scorer alias."""
    pairs, keys, actions, observations = [], [], [], []
    for name in cases:
        pair, key, retained, audit = fixture(name, diagnostics=True)
        pairs.append(pair)
        keys.append(key)
        actions.extend(retained)
        observations.append(dict(audit, pair=f"pair-{len(pairs)}"))
    return pairs, keys, actions, observations


def without_submissions(pairs, keys, actions, grade):
    """Drop each complete treatment submission the full cohort graded this way."""
    rows = compare_first_actions(pairs, keys, actions)["first_action"]["pairs"]
    lost = {pair["treatment"]["attempt_id"] for pair, row in zip(pairs, rows)
            if pair["treatment"] is not None and row["treatment_outcome"] == grade}
    return [action for action in actions if action.attempt_id not in lost]


def replay(*, lose=None, aggregate=False):
    """Bound the whole replay, or the common cases after losing whole submissions."""
    if lose is None:
        pairs, keys, actions, observations = cohort()
        return coverage_sensitivity(pairs, keys, actions, observations=observations,
                                    aggregate=aggregate)
    # The trace still describes the dropped submissions, so it is withheld.
    pairs, keys, actions, _ = cohort(COMMON)
    kept = without_submissions(pairs, keys, actions, LOSSES[lose])
    return coverage_sensitivity(pairs, keys, kept, aggregate=aggregate)
