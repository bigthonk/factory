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
QUEUE = ("count_unknown", "enqueued", "explicit_stop", "silent", "zero_unresolved")
# What one queue can have held, and what each enqueue order in the treatment
# stage trace leaves possible. An unavailable order could not be joined.
STATES = frozenset(("silent", "stop", "single", "repeat"))
STAGE_STATES = {"silent": {"silent"}, "explicit_stop": {"stop"}, "single": {"single"},
                "repeated": {"repeat"}, "changed_on_retry": {"repeat"},
                "retry_unavailable": {"repeat"}, "unavailable": STATES}
# With one of these reasons the scorer bound no submission to the assignment.
UNBOUND = frozenset(("missing_decision_key", "unmatched_decision_key", "unmatched_submission"))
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


def _claims(action):
    """What a retained submission's own fields say its queue held."""
    states = set(STATES)
    if action.observed is not None:
        states &= {"stop"} if action.observed == "abstain" else {"single", "repeat"}
    if action.target_receipt is not None or action.no_batch is False:
        states &= {"single", "repeat"}
    if action.no_batch is True:
        states &= {"silent", "stop"}
    return states


def _bound(pair, side, key, actions, receipts):
    """The arm's retained submission, if the scorer bound it to the assignment.

    A record for another pair, task or revision, or one beside no usable key,
    says nothing about this assignment's queue.
    """
    arm = pair[side]
    action = actions.get(arm["attempt_id"]) if arm is not None else None
    if action is None or _grade(pair, arm, key, action, receipts)[1] in UNBOUND:
        return None
    return action


def _queue(observed, side, action):
    """Reduce one arm's queue to the states still possible and a fixed label.

    Each surviving field narrows what the queue can have held and a lost field
    narrows nothing. Fields that leave no state in common contradict each
    other. A submission bound to the assignment counts as one more field,
    unless its own fields disagree. The scorer leaves such a record ungraded
    and it settles nothing here. The label is None without a trace and
    never carries the trace's content.
    """
    states = set(STATES)
    if action is not None:
        states &= _claims(action) or STATES
    audit = observed.get(side)
    # The stage trace covers the treatment only.
    stages = observed.get("stages") if side == "treatment" else None
    if audit is None and stages is None:
        return states, None
    if type(audit) not in (dict, type(None)) or type(stages) not in (dict, type(None)):
        raise InputError("inconsistent observations")
    count, first = (audit.get("deliveries"), audit.get("first")) if audit else (None, None)
    order = stages.get("enqueue_order") if stages else None
    if not ((count is None or (type(count) is int and count >= 0))
            and (first is None or type(first) is str)
            and (order is None or (type(order) is str and order in STAGE_STATES))):
        raise InputError("inconsistent observations")
    if count is not None:
        states &= {"silent", "stop"} if count == 0 else {"single"} if count == 1 else {"repeat"}
    if first is not None:
        states &= {"stop"} if first == "abstain" else {"single", "repeat"}
    elif count == 0 and "first" in audit:
        # A bound stop always carries its label, so a zero count whose label
        # was recorded as null bound no stop to this assignment. A label that
        # is absent was lost and narrows nothing. A counted batch can lack a
        # label and still be bound, for example when its pool was not
        # recognized.
        states -= {"stop"}
    if order is not None:
        states &= STAGE_STATES[order]
    if not states:
        raise InputError("inconsistent observations")
    if states == {"stop"}:
        return states, "explicit_stop"
    if states <= {"single", "repeat"}:
        return states, "enqueued"
    if states != {"silent"}:
        return states, "count_unknown"
    # Zero enqueues and no stop bound to this assignment read as silence. An
    # unjoined stage cannot confirm that, since the record may sit under
    # another barrier or the only stop may name another assignment.
    return states, "zero_unresolved" if count == 0 and order == "unavailable" else "silent"


def _possible(row, key, stop_possible):
    """Directions the scorer could assign once the unobserved grades exist.

    An arm the scorer left ungraded may take any grade its key allows. This
    never regrades partly retained evidence, so no pair is forced to change.
    stop_possible says whether the treatment's bound record and trace still
    allow an explicit stop bound to its assignment.
    """
    restraint_required = key.expected == "abstain"
    # An explicit stop grades as abstain, so no arm can be correct here.
    domain = ("abstain", "incorrect") if restraint_required else OUTCOMES
    control = [row["control_outcome"]] if row["control_outcome"] else domain
    treatment = [row["treatment_outcome"]] if row["treatment_outcome"] else domain
    # Restraint needs an explicit stop for this assignment, never silence.
    supported = (restraint_required and row["treatment_briefing_delivered"] is True
                 and stop_possible)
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
      if part of its submission or a queue trace survived, so no pair is
      ever forced to change. The limits are attained when the ungraded arms
      have neither a retained submission nor a trace, and can be wider
      otherwise. The net_directional_gain bounds divide by denominator,
      which is observed scored plus eligible_incomplete. They are neither
      estimates nor confidence intervals and carry no sampling uncertainty.
    * status is positive or negative only when every completion agrees, which
      requires observed grades. undetermined is not a negative result, and
      no pairs is missing_data.

    observations is the optional list from the guarded replay, aligned by
    alias. It adds what the queue saw for each unobserved arm and is used
    only to label that queue and to withhold restraint credit. A silent
    queue stays unknown and can never earn supported restraint in a bound.
    Nor can a treatment whose trace or bound submission shows an enqueue.
    The credit stays possible while those fields leave a stop possible, so
    a record that lost only its choice keeps it. A submission the scorer
    could not bind to the assignment settles nothing about the queue.
    Every observation is checked for every pair. A count, first label,
    stage order or self-consistent bound submission that contradicts
    another raises InputError. An absent count or label was lost and
    contradicts nothing. No row receives an imputed outcome.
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
    by_pair = {key.pair_id: key for key in keys}
    actions = {action.attempt_id: action for action in submissions}
    receipts = Counter(a.target_receipt for a in submissions if _receipt(a.target_receipt))
    # Check every trace against its bound submission, for scored pairs too.
    # Without a trace the bound submission alone limits each queue.
    queue = [{side: _queue(seen, side, _bound(pair, side, by_pair.get(pair["pair_id"]),
                                              actions, receipts))
              for side in SIDES}
             for seen, pair in zip([{}] * len(pairs) if observations is None else observations,
                                   pairs)]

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
        seen = queue[index]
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
                          "queue": seen[side][1] if pair[side] is not None else None}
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
        # Credit for restraint stays possible while the treatment's trace and
        # bound record still leave an explicit stop among its queue states.
        possible = _possible(row, key, "stop" in seen["treatment"][0])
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
