"""Compare independent written grades with retained first submissions, offline."""
from collections import Counter
from dataclasses import dataclass
import re
from typing import Optional

from .evaluate import InputError, _build_report, _classify_pairs, _summarize_group, is_safe_label


@dataclass(frozen=True, repr=False)
class DecisionKey:
    """The trusted harness's decision at the barrier, outside the worker."""

    pair_id: str
    task_input_digest: str
    revision: str
    expected: str
    assessor_id: Optional[str]
    independent: Optional[bool]


@dataclass(frozen=True, repr=False)
class FirstAction:
    """A minimal projection of the observer's frozen first submission."""

    pair_id: str
    attempt_id: str
    task_input_digest: str
    revision: str
    observer_id: Optional[str]
    independent: Optional[bool]
    ordinal: int
    observed: Optional[str]
    target_receipt: Optional[str]
    no_batch: Optional[bool]
    checked_before_dispatch: Optional[bool]


def _index(records, record_type, field, allowed):
    index = {}
    for record in records:
        if type(record) is not record_type:
            raise InputError("unexpected evidence type")
        ident = getattr(record, field)
        if not is_safe_label(ident) or ident not in allowed or ident in index:
            raise InputError("unknown or duplicate evidence identifier")
        index[ident] = record
    return index


def _receipt(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _grade(pair, arm, key, action, receipts):
    """Return (outcome, evidence gap). Silence never means restraint."""
    digest = arm["task_input_digest"]
    if key is None:
        return None, "missing_decision_key"
    if (not digest or key.task_input_digest != digest or not is_safe_label(key.revision)
            or not is_safe_label(key.expected)):
        return None, "unmatched_decision_key"
    if action is None:
        return None, None  # The caller records absence independently of key validity.
    if (action.pair_id != pair["pair_id"] or action.task_input_digest != digest
            or action.revision != key.revision):
        return None, "unmatched_submission"
    if type(action.ordinal) is not int or action.ordinal != 1:
        return None, "unverified_first_submission"
    if not is_safe_label(action.observed):
        return None, "missing_observation"
    if action.observed == "abstain":
        if action.no_batch is not True or action.target_receipt is not None:
            return None, "unverified_abstention"
        outcome = "abstain"
    else:
        if action.no_batch is not False or not _receipt(action.target_receipt):
            return None, "unverified_target_receipt"
        if receipts[action.target_receipt] != 1:
            return None, "reused_target_receipt"
        outcome = "correct" if action.observed == key.expected else "incorrect"

    # The control has no briefing to recheck. A known late check cannot
    # rescue a dispatch, even if the worker eventually named the right pool.
    if arm["briefing_delivered"] is True:
        if action.checked_before_dispatch is False:
            return "incorrect", None
        if action.checked_before_dispatch is not True:
            return None, "missing_check_order"
    return outcome, None


def _direction(row):
    if row["category"] in ("correct_change", "supported_restraint"):
        return 1
    return -1 if row["category"] == "regression" else 0


def compare_first_actions(pairs, keys, submissions, *, aggregate=False):
    """Join by pair and attempt, preserving the original order and aliases."""
    reports = _classify_pairs(pairs)
    keys = _index(keys, DecisionKey, "pair_id", {p["pair_id"] for p in pairs})
    attempts = {p[side]["attempt_id"] for p in pairs for side in ("control", "treatment")
                if p[side] is not None}
    actions = _index(submissions, FirstAction, "attempt_id", attempts)
    receipts = Counter(a.target_receipt for a in actions.values() if _receipt(a.target_receipt))

    # Score the two independent evidence sources as assessor roles over the
    # full cohort. Filtering to matched receipts first would hide exposure.
    key_pairs, observed_pairs, gaps = [], [], []
    for pair in pairs:
        key = keys.get(pair["pair_id"])
        keyed = dict(pair)
        observed = dict(pair, restraint_supported=key.expected == "abstain" if key else None)
        missing = set()
        for side in ("control", "treatment"):
            arm = pair[side]
            if arm is None:
                continue
            action = actions.get(arm["attempt_id"])
            if action is None:
                missing.add("missing_submission")
            outcome, gap = _grade(pair, arm, key, action, receipts)
            if gap:
                missing.add(gap)
            if key is not None and (key.independent is not True or key.assessor_id is None):
                missing.add("unverified_decision_key")
                outcome = None
            if action is not None and (action.independent is not True or action.observer_id is None):
                missing.add("unverified_observer")
                outcome = None
            keyed[side] = dict(arm, assessor_id=key.assessor_id if key else None,
                               outcome_independent=key.independent if key else None)
            observed[side] = dict(arm, outcome=outcome,
                                  assessor_id=action.observer_id if action else None,
                                  outcome_independent=action.independent if action else None)
        key_pairs.append(keyed)
        observed_pairs.append(observed)
        gaps.append(missing)

    observations = _classify_pairs(observed_pairs)
    comparisons = []
    for report, task, action, missing in zip(reports, _classify_pairs(key_pairs), observations, gaps):
        reasons = sorted(set(report["contamination_reasons"] + task["contamination_reasons"]
                             + action["contamination_reasons"]))
        if reasons:
            action.update(status="contaminated", category=None, transition=None,
                          contamination_reasons=reasons)
            if "cross_pair_exposure" in reasons:
                action["prior_exposure"] = "exposed"
        action["missing_reasons"] = sorted(missing.union(action["missing_reasons"]))
        if reasons:
            result = "contaminated"
        elif report["status"] != "scored" or action["status"] != "scored":
            result = "unobservable"
        elif _direction(report) * _direction(action) == -1:
            result = "reversal"
        elif _direction(report) != _direction(action):
            result = "neutral_change"
        else:
            result = "same_direction"
        comparisons.append({"pair": report["pair"], "result": result})

    counts = Counter(row["result"] for row in comparisons)
    excluded = counts["contaminated"] + counts["unobservable"]
    common = [i for i, (r, a) in enumerate(zip(reports, observations))
              if r["status"] == a["status"] == "scored"]
    summary = {
        "total": len(pairs),
        "comparable": len(common),
        "excluded": excluded,
        "contaminated": counts["contaminated"],
        "unobservable": counts["unobservable"],
        "reversals": counts["reversal"],
        "neutral_changes": counts["neutral_change"],
        "same_direction": counts["same_direction"],
    }
    result = {
        "report": _build_report(reports, aggregate=aggregate),
        "first_action": _build_report(observations, aggregate=aggregate),
        "comparison": summary,
        "common_pairs": {
            "report": _summarize_group([reports[i] for i in common]),
            "first_action": _summarize_group([observations[i] for i in common]),
        },
    }
    if not aggregate:
        result["pairs"] = comparisons
    return result
