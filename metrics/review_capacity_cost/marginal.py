"""Compare single changes in the outstanding planner's explained batch."""
from scheduling.reviewer_reserve.outstanding import preview


SCENARIOS = {"remaining": "included_turn", "state": "independent_reviewer",
             "idle": "idle_worker"}
FIXED = {"owner_conflict", "human_only", "refused", "reserved"}


def _outcome(row, wait, gains, incomplete, tested):
    if any(change["net"] > 0 for change in gains):
        return "more_coverage"
    if gains:
        return "replacement"
    if wait["evidence"] == "unknown":
        return "incomplete"
    if not row["available"] and set(row["excluded"].values()) <= FIXED:
        # Includes an explicitly empty eligibility list.
        return "policy_blocked"
    # Even an incumbent's missing alternative could free a contested owner.
    if incomplete:
        return "incomplete"
    return "no_gain" if tested else "untested"


def marginal(snapshot):
    """Take an outstanding input snapshot and compare the planner's explained trials."""
    plan = preview(snapshot, explain=True)
    capacity = plan["capacity"]
    result = dict(snapshot=plan["snapshot"], minute=plan["minute"],
                  pending=plan["pending"], covered=plan["proposed"])
    if capacity is None:
        return dict(result, reason=plan["reason"], current=None, waiting=None,
                    limit=None, review_reserve=None,
                    scenarios=None, incomplete_cases=None, unknown_pools=None,
                    deferred=None, closed=None)

    current = {}
    incomplete = []
    waits = capacity["waiting"]
    for row in plan["cases"]:
        issue = row["issue"]
        if row["reviewer"]:
            current[issue] = row["reviewer"]
        if row["unknown"] or (issue in waits and waits[issue]["evidence"] == "unknown"):
            incomplete.append(issue)
    pools = capacity["providers"]
    unknown_pools = {name: pool["unknown"] for name, pool in pools.items() if "unknown" in pool}

    scenarios = {name: {} for name in SCENARIOS.values()}
    gains = {issue: [] for issue in waits}
    for trial in capacity["trials"]:
        change = trial["change"]
        name = SCENARIOS.get(change["field"])
        if name is None:
            continue  # Ignore changes outside this comparison, including the batch limit.
        target = change["owner"] if change["field"] == "state" else change["provider"]
        scenarios[name][target] = dict(
            value=change["value"], covered=trial["proposed"], net=trial["additional"],
            newly_covered=trial["gained"], moved=trial["moved"], displaced=trial["displaced"])
        for issue in trial["gained"]:
            gains[issue].append(dict(scenario=name, target=target, net=trial["additional"]))

    waiting = {}
    gaps = bool(incomplete or unknown_pools)
    tested = any(scenarios.values())
    for row in plan["cases"]:
        issue = row["issue"]
        if issue in waits:
            wait = waits[issue]
            outcome = _outcome(row, wait, gains[issue], gaps, tested)
            waiting[issue] = dict(human_only=wait["human_only"], evidence=wait["evidence"],
                                  excluded=row["excluded"], outcome=outcome, gains=gains[issue])
    return dict(result, current=current, waiting=waiting, scenarios=scenarios,
                limit=capacity["limit"],
                review_reserve={name: pool["review_reserve"] for name, pool in pools.items()},
                incomplete_cases=sorted(incomplete), unknown_pools=unknown_pools,
                deferred={r["issue"]: r["reason"] for r in plan["deferred"]},
                closed=sorted(r["issue"] for r in plan["closed"]))
