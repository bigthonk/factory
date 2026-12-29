"""Bound first-action gain over pairs that lost their target evidence, offline."""
from collections import Counter

from metrics.decision_gain.evaluate import FIXED_TRANSITION_CATEGORY, OUTCOMES, InputError
from metrics.decision_gain.first_actions import _grade, _receipt, compare_first_actions


SCHEMA = "decision-gain-coverage/0-draft"
SIDES = ("control", "treatment")
# One arm's retained target evidence is absent or unusable. Any other reason
# leaves comparability, independence or the grading key unknown. Such a pair
# could still be excluded once resolved, so it receives no bound.
TARGET_GAPS = frozenset((
    "missing_submission", "unmatched_submission", "unverified_first_submission",
    "missing_observation", "unverified_abstention", "unverified_target_receipt",
    "reused_target_receipt", "missing_check_order",
))
UNOBSERVED = frozenset(f"missing_{side}_outcome" for side in SIDES)
QUEUE = ("count_unknown", "enqueued", "explicit_stop", "silent", "unbound_stop")
# The treatment stage trace's enqueue order. unavailable could not be joined.
STAGE_QUEUE = {"single": "enqueued", "repeated": "enqueued", "changed_on_retry": "enqueued",
               "retry_unavailable": "enqueued", "explicit_stop": "explicit_stop",
               "silent": "silent", "unavailable": None}
DIRECTION = {"correct_change": 1, "unchanged": 0, "regression": -1}
LABEL = {1: "improvement", 0: "unchanged", -1: "regression"}


def _gaps(pair, side, key, actions, receipts):
    """Repeat the scorer's checks for one arm to attribute its pair-level reasons."""
    arm = pair[side]
    if arm is None:
        return [f"missing_{side}_arm"]
    action = actions.get(arm["attempt_id"])
    gaps = {_grade(pair, arm, key, action, receipts)[1]}
    if action is None:
        gaps.add("missing_submission")
    elif action.independent is not True or action.observer_id is None:
        gaps.add("unverified_observer")
    if key is not None and (key.independent is not True or key.assessor_id is None):
        gaps.add("unverified_decision_key")
    return sorted(gaps - {None})


def _queue(observed, side):
    """Reduce one arm of the guarded trace to a fixed label, never its content."""
    audit = observed.get(side)
    audit = audit if type(audit) is dict else None
    count = audit.get("deliveries") if audit else None
    if type(count) is not int or count < 0:
        seen = "count_unknown"
    elif count:
        seen = "enqueued"
    else:
        # Zero enqueues and no stop bound to this assignment is silence.
        seen = "explicit_stop" if audit.get("first") == "abstain" else "silent"
    # The stage trace covers the treatment only and decides what it recorded.
    stages = observed.get("stages")
    order = stages.get("enqueue_order") if side == "treatment" and type(stages) is dict else None
    if order is None:
        return seen if audit else None
    if order not in STAGE_QUEUE:
        raise InputError("inconsistent observations")
    staged = STAGE_QUEUE[order]
    if staged is None:
        # A zero count the stage did not call silent holds a stop for another
        # assignment.
        return "unbound_stop" if seen == "silent" else seen
    # An audit may have lost its count or its first label. It may never show
    # an enqueue the stage lacks, or a bound stop beside recorded silence.
    if seen != "count_unknown" and ((seen == "enqueued") != (staged == "enqueued")
                                    or (seen, staged) == ("explicit_stop", "silent")):
        raise InputError("inconsistent observations")
    return staged


def _possible(row, key, treatment_queue):
    """Directions the scorer could assign once the unobserved grades exist.

    An arm the scorer left ungraded may take any grade its key allows. This
    never regrades partly retained evidence, so no pair is forced to change.
    """
    restraint_required = key.expected == "abstain"
    # An explicit stop grades as abstain, so no arm can be correct here.
    domain = ("abstain", "incorrect") if restraint_required else OUTCOMES
    control = [row["control_outcome"]] if row["control_outcome"] else domain
    treatment = [row["treatment_outcome"]] if row["treatment_outcome"] else domain
    # A confirmed silent queue holds no explicit stop to credit as restraint.
    supported = (restraint_required and row["treatment_briefing_delivered"] is True
                 and not (row["treatment_outcome"] is None and treatment_queue == "silent"))
    found = set()
    for before in control:
        for after in treatment:
            if (before, after) == ("incorrect", "abstain"):
                found.add(1 if supported else 0)
            else:
                found.add(DIRECTION[FIXED_TRANSITION_CATEGORY[before, after]])
    return found


def _scope(summary, eligible):
    """Keep the scorer's estimate intact beside bounds over the wider cohort."""
    gain = summary["metrics"]["net_directional_gain"]
    scored = summary["pair_counts"]["scored"]
    improved, regressed = gain["improved_count"], gain["regressed_count"]
    total = scored + len(eligible)
    low = improved - regressed + sum(min(d) for d in eligible)
    high = improved - regressed + sum(max(d) for d in eligible)
    # Compare exact integer numerators. Zero pairs is missing data, never 0%.
    if not total:
        status = "missing_data"
    elif low > 0:
        status = "positive"
    elif high < 0:
        status = "negative"
    else:
        status = "zero" if low == high else "undetermined"
    return {
        "observed": {
            "kind": "estimate",
            "scored": scored,
            "transitions": summary["transitions"],
            "improvements": improved,
            "regressions": regressed,
            "net_directional_gain": gain,
        },
        "bounds": {
            "kind": "bound",
            "eligible_incomplete": len(eligible),
            "denominator": total,
            "observed_share": scored / total if total else None,
            # An ungraded arm could always have matched the other arm, so a
            # missing grade never forces an improvement or a regression.
            "improvements": {"min": improved,
                             "max": improved + sum(1 in d for d in eligible)},
            "regressions": {"min": regressed,
                            "max": regressed + sum(-1 in d for d in eligible)},
            "net_directional_gain": {"lower": low / total if total else None,
                                     "upper": high / total if total else None},
            "status": status,
        },
    }


def coverage_sensitivity(pairs, keys, submissions, *, observations=None, aggregate=False):
    """Explain unobserved first actions and bound what they could change.

    Pass the arguments of compare_first_actions unchanged. Rows use the same
    sequential aliases. first_action covers every pair the first-action view
    scored. common_pairs covers the pairs both views scored and only widens
    over pairs whose written report was scored.

    * observed is the scorer's own transition matrix, estimate, interval and
      exact test for those scored pairs. Nothing here alters it.
    * bounds counts the pairs that are clean and complete except for target
      evidence, then gives outer limits on improvements and regressions. An
      arm the scorer left ungraded may take any grade its key allows, even
      if part of its submission survived, so no pair is ever forced to
      change. The limits are attained when the ungraded arms have no usable
      submission and can be wider otherwise. The net_directional_gain
      bounds divide by denominator, which is observed scored plus
      eligible_incomplete. They are neither estimates nor confidence
      intervals and carry no sampling uncertainty.
    * status is positive or negative only when every completion agrees, which
      requires observed grades. undetermined is not a negative result, and
      no pairs is missing_data.

    observations is the optional list from the guarded replay, aligned by
    alias. It adds what the queue saw for each unobserved arm. A silent queue
    stays unknown and can never earn supported restraint in a bound. Every
    observation is checked, and a treatment whose stage trace contradicts
    its audit raises InputError. No row receives an imputed outcome.
    Contaminated pairs and pairs with unknown comparability, independence
    or key stay outside the bounds, with reasons.
    """
    pairs, keys, submissions = list(pairs), list(keys), list(submissions)
    result = compare_first_actions(pairs, keys, submissions)
    rows, reports = result["first_action"]["pairs"], result["report"]["pairs"]
    if observations is not None:
        observations = list(observations)
        if len(observations) != len(rows) or any(
                type(seen) is not dict or seen.get("pair") != row["pair"]
                for seen, row in zip(observations, rows)):
            raise InputError("misaligned observations")
        # Check every trace, including scored pairs and observed arms.
        queue = [{side: _queue(seen, side) for side in SIDES} for seen in observations]
    by_pair = {key.pair_id: key for key in keys}
    actions = {action.attempt_id: action for action in submissions}
    receipts = Counter(a.target_receipt for a in submissions if _receipt(a.target_receipt))

    reasons = {side: Counter() for side in SIDES}
    queues = {side: Counter() for side in SIDES}
    blockers = Counter()
    eligible, common, detail = [], [], []
    for index, (pair, row, report) in enumerate(zip(pairs, rows, reports)):
        entry = {"pair": row["pair"], "report": report["status"], "first_action": row["status"],
                 "bounded": False, "arms": None, "possible": None, "outside_bounds_reasons": []}
        detail.append(entry)
        if row["status"] != "incomplete":
            continue
        key = by_pair.get(pair["pair_id"])
        seen = queue[index] if observations is not None else dict.fromkeys(SIDES)
        entry["arms"] = arms = {}
        attributed = set()
        for side in SIDES:
            gaps = _gaps(pair, side, key, actions, receipts)
            attributed.update(gaps)
            # Fail closed if this attribution ever drifts from the scorer.
            if pair[side] is not None and bool(gaps) != (row[f"{side}_outcome"] is None):
                raise InputError("unattributed evidence gap")
            if not gaps:
                arms[side] = {"observed": True}
                continue
            # An arm that was never retained has no queue to describe.
            arms[side] = {"observed": False, "reasons": gaps,
                          "queue": seen[side] if pair[side] is not None else None}
            reasons[side].update(gaps)
            if arms[side]["queue"]:
                queues[side][arms[side]["queue"]] += 1
        if not attributed <= set(row["missing_reasons"]):
            raise InputError("unattributed evidence gap")
        outside = sorted(set(row["missing_reasons"]) - TARGET_GAPS - UNOBSERVED)
        if outside:
            entry["outside_bounds_reasons"] = outside
            blockers.update(outside)
            continue
        possible = _possible(row, key, arms["treatment"].get("queue"))
        entry.update(bounded=True, possible=[LABEL[d] for d in sorted(possible, reverse=True)])
        eligible.append(possible)
        if report["status"] == "scored":
            common.append(possible)

    counts = result["first_action"]["overall"]["pair_counts"]
    output = {
        "schema": SCHEMA,
        "aggregate_only": bool(aggregate),
        "coverage": {
            "total": counts["total"],
            "report_scored": result["report"]["overall"]["pair_counts"]["scored"],
            "first_action_scored": counts["scored"],
            "common": result["comparison"]["comparable"],
            "contaminated": counts["contaminated"],
            "incomplete": counts["incomplete"],
            "eligible_incomplete": len(eligible),
            "outside_bounds": counts["incomplete"] - len(eligible),
        },
        "contamination_reasons": result["first_action"]["overall"]["exclusion_reasons"],
        "outside_bounds_reasons": dict(sorted(blockers.items())),
        "unobservable_arms": {
            side: {"reasons": dict(sorted(reasons[side].items())),
                   "queue": (None if observations is None
                             else {label: queues[side][label] for label in QUEUE})}
            for side in SIDES
        },
        "first_action": _scope(result["first_action"]["overall"], eligible),
        "common_pairs": _scope(result["common_pairs"]["first_action"], common),
    }
    if not aggregate:
        output["pairs"] = detail
    return output
