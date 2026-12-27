"""Read-only compatibility check for the local, deterministic retry scheduler."""
from copy import deepcopy

from experiments.proposal_intake.intake import Policy
from providers.budget.policy import ALLOWANCE, parse_policy, seconds
from providers.contract import is_count, strict_json
from scheduling.exploration.candidate import parse
from scheduling.exploration.scheduler import Investigation
from scheduling.runway.replay import stamp


def _requirements(job):
    """Follow only the in-memory state machine. Discard its simulated outcome."""
    probe = deepcopy(job)
    budget = job.candidate.budget
    peak = 0
    # Bound the probe by the largest representable v1 plan, independently
    # of this request's ceiling. Never change the candidate to run the probe.
    for steps in range(1, 101):
        # Each claim holds a full estimate on top of all previous actuals.
        peak = max(peak, probe.tokens - job.tokens + budget.attempt_tokens)
        before = probe.tokens
        probe.step()
        if not 0 <= probe.tokens - before <= budget.attempt_tokens:
            return None
        if probe.outcome in ("supported", "refuted"):
            return steps, peak
        if probe.outcome != "checkpoint":
            break
    return None


def check(trial, route, envelope, *, policy, budget_json):
    """Check an already authorized envelope after begin and before claim.

    Use the scheduler's unchanged trusted budget JSON and one serial dispatcher.
    Access to the cited sources and approval of the exact envelope are upstream.
    """
    if route is None:
        return dict(status="incomplete", reason="missing_route")
    if (not isinstance(route, tuple) or len(route) != 2
            or not all(isinstance(name, str) and name.strip() for name in route)):
        return dict(status="invalid", reason="route")
    project, provider = route
    if (not isinstance(policy, Policy) or policy.exploration is not True
            or not is_count(policy.max_minutes, 1)
            or not all(isinstance(group, frozenset)
                       and all(isinstance(s, str) and s.strip() for s in group)
                       for group in (policy.granted_projects, policy.approved_tests))
            or project not in policy.granted_projects):
        return dict(status="denied", reason="policy")
    if not isinstance(envelope, str) or not isinstance(budget_json, str):
        return dict(status="incomplete", reason="missing_input")
    try:
        candidate = parse(envelope)
        budget = parse_policy(budget_json)
    except ValueError:
        return dict(status="invalid", reason="candidate_or_budget")
    request = strict_json(candidate.envelope)["request"]
    if request["test_id"] not in policy.approved_tests:
        return dict(status="denied", reason="test")

    with trial.lock:
        allocation = trial.allocations.get(route)
        if not allocation or allocation.mode == "off":
            return dict(status="denied", reason="off")
        grant = budget.grants.get(allocation.grant)
        access = budget.routes.get(provider)
        if (not access or access.access != "subscription" or not grant
                or grant.kind != ALLOWANCE or grant.unit != "tokens"
                or provider not in grant.routes or allocation.grant not in access.funding):
            return dict(status="denied", reason="route")
        if trial.now < 0:
            return dict(status="incomplete", reason="missing_clock")
        balance = trial.ledger.summary()["grants"].get(allocation.grant)
        if (not balance or balance["amount"] != grant.amount
                or balance["kind"] != grant.kind or balance["unit"] != grant.unit):
            return dict(status="incomplete", reason="grant_mismatch")
        window = grant.expires - seconds(stamp(trial.now))
        if balance["expired"] or window <= 0:
            return dict(status="denied", reason="grant_expired")

        key = candidate.identity
        job = trial.jobs.get(key, Investigation(route, candidate))
        if job.route != route or job.candidate != candidate:
            return dict(status="denied", reason="request_changed")
        if key in trial.active:
            return dict(status="running")
        if job.outcome in ("supported", "refuted"):
            return dict(status="completed")

        requirements = _requirements(job)
        if requirements is None:
            return dict(status="incomplete", reason="unknown_execution")
        steps, peak = requirements
        limits = candidate.budget
        duration = steps * limits.attempt_seconds
        used = job.attempts * limits.attempt_seconds
        # Pair each requirement with the balance available to this job.
        checks = {
            "attempts": (steps, candidate.attempts - job.attempts),
            "request_seconds": (duration, limits.total_seconds - used),
            "policy_seconds": (duration, policy.max_minutes * 60 - used),
            "allocation_seconds": (duration, allocation.seconds - trial.seconds[route]),
            "grant_seconds": (duration, window),
            "request_tokens": (peak, limits.total_tokens - job.tokens),
            "allocation_tokens": (peak, allocation.tokens - trial.tokens[route]),
            "grant_tokens": (peak, grant.amount - balance["committed"]),
            "per_attempt_tokens": (limits.attempt_tokens, access.funding[allocation.grant]),
            "workers": (1, allocation.workers),
        }
        shortfalls = [name for name, (need, left) in checks.items() if need > left]
        remaining = {name: left for name, (_, left) in checks.items()}
        return dict(status="incompatible" if shortfalls else "compatible",
                    steps=steps, seconds=duration, peak_tokens=peak,
                    remaining=remaining, shortfalls=shortfalls)
