"""Choose a route from operator policy, and pause when no route is authorized."""
import copy
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional

from clients import client_type
from contract import FALLBACK_CAUSES, Outcome

OBSERVED = ("available", "auth_required", "quota_exhausted", "quota_unavailable")


@dataclass
class Result:
    request: str
    state: str = "paused"  # succeeded, paused, cancelled or selected (plan only)
    route: Optional[str] = None
    reason: Optional[str] = None
    why: Optional[str] = None
    outcome: Optional[Outcome] = None
    log: List[Dict[str, Any]] = field(default_factory=list)


def _block(config, request, route, spend_left):
    """Why this route may not take this request, whatever its current capacity."""
    if route.provider in request.exclude_providers:
        return "provider_excluded"
    if not request.capabilities <= client_type(route).capabilities:
        return "capability_missing"
    if request.permission == "workspace-write" and route.permission != "workspace-write":
        return "permission_not_granted"
    if route.access == "metered_api":
        if not config.allow_metered_api:
            return "metered_not_authorized"
        if spend_left < route.reserve_cents:
            return "spend_not_authorized"
    return None


def _observe(observations, route):
    """Return (state, overages_off). A missing observation is not capacity."""
    row = observations.get(route.name, {"state": "quota_unavailable"})
    if row.get("state") not in OBSERVED:
        raise ValueError("unknown observation for " + route.name)
    return row["state"], row.get("overages_off") is True


def _tokens(usage):
    """Return (count, exact). Without a total, known parts give a lower bound."""
    usage = usage or {}
    parts = (usage.get("input_tokens") or 0) + (usage.get("output_tokens") or 0)
    total = usage.get("total_tokens")
    return max(parts, total or 0), total is not None


def run(config, request, observations, clients=None, cancel_at=None):
    """Follow the operator's policy for one request.

    Without `clients` this only plans: it stops at the route that would run.
    `cancel_at` is simulated seconds since the request began.
    """
    if request.policy not in config.policies:
        raise ValueError("unknown policy")
    policy, budget = config.policies[request.policy], request.budget
    result = Result(request.id)
    seconds, tokens, spend = budget.total_seconds, budget.total_tokens, budget.spend_cents
    elapsed, attempt = 0, 0
    left = cause = None  # the route we last gave up on, and why

    def note(event, **details):
        result.log.append(dict(event=event, **details))

    def pause(route, reason, why):
        result.reason, result.why = reason, why
        note("paused", route=route.name, reason=reason, why=why)
        return result

    def cancelled(route):
        result.state, result.reason = "cancelled", "cancelled"
        note("cancelled", route=route.name)
        return result

    for name in (policy.primary,) + policy.alternatives:
        route = config.routes[name]
        if cancel_at is not None and cancel_at <= elapsed:
            return cancelled(route)
        blocked = _block(config, request, route, spend)
        state, overages_off = _observe(observations, route)
        if not blocked and state == "available" and route.access == "subscription" and not overages_off:
            blocked = "overages_not_ruled_out"
        if blocked:
            # No capacity problem has occurred on the primary, so nothing here
            # authorizes a switch. An alternative is passed over on the record.
            if cause is None:
                return pause(route, blocked, "primary_ineligible")
            note("passed_over", route=name, reason=blocked)
            continue

        if state == "available":
            if seconds < budget.attempt_seconds or tokens < budget.attempt_tokens:
                return pause(route, "budget_exhausted", "needs_operator")
            if cause:
                note("switched", source=left, route=name, reason=cause)
            else:
                note("selected", route=name, reason="operator_primary")
            result.route = name
            if clients is None:
                result.state, result.reason = "selected", cause
                return result
            attempt += 1
            outcome = clients[name].invoke(
                route, request, attempt, None if cancel_at is None else cancel_at - elapsed
            )
            elapsed += outcome.seconds
            seconds -= outcome.seconds
            used, exact = _tokens(outcome.usage)
            # Unknown usage is charged at the full reservation or more.
            tokens -= used if exact else max(used, budget.attempt_tokens)
            cost = outcome.cost_cents
            spend -= route.reserve_cents if cost is None else cost
            note("attempted", route=name, attempt=attempt, status=outcome.status)
            over = used > budget.attempt_tokens or (cost or 0) > route.reserve_cents
            if over and outcome.status in ("succeeded",) + FALLBACK_CAUSES:
                # Any output is kept for the operator, but it is not a success.
                outcome = replace(outcome, status="budget_exceeded")
            result.outcome, state = outcome, outcome.status
            if state == "succeeded":
                result.state = "succeeded"
                return result
            if state == "cancelled":
                return cancelled(route)
            result.route = None
            if state not in FALLBACK_CAUSES:
                return pause(route, state, "needs_operator")
            if cancel_at is not None and cancel_at <= elapsed:
                return cancelled(route)
        else:
            note("unavailable", route=name, reason=state)

        left, cause = name, state
        if not policy.alternatives:
            return pause(route, cause, "no_alternative_authorized")
        if cause not in policy.fallback_on:
            return pause(route, cause, "cause_not_authorized")
    return pause(config.routes[left], cause, "alternatives_used_up")


def eligible_routes(config, request, observations):
    """The handoff for quota scheduling (#14): usable routes and reason codes only."""
    plan = run(config, request, observations)
    eligible = []
    if plan.state == "selected":
        route = config.routes[plan.route]
        reasons = ["operator_alternative", plan.reason] if plan.reason else ["operator_primary"]
        eligible.append(
            {
                "route": route.name,
                "provider": route.provider,
                "model": route.model,
                "access": route.access,
                "reasons": reasons,
            }
        )
    return {
        "schema": "factory.provider-eligibility/0",
        "request": request.id,
        "eligible": eligible,
        "pause_reasons": [] if eligible else [plan.reason],
    }


def run_all(config, requests, observations, clients):
    """Run independent requests in order. One pause does not hold up the rest.

    A route that reports missing authentication or quota is not called again in
    this batch, and neither is a subscription route that reported a charge.
    Only a new observation from the caller makes it available.
    """
    observations = copy.deepcopy(observations)
    results = []
    for request in requests:
        result = run(config, request, observations, clients)
        for entry in result.log:
            if entry["event"] != "attempted":
                continue
            if entry["status"] in OBSERVED:
                observations[entry["route"]] = {"state": entry["status"]}
            elif entry["status"] == "unexpected_billing":
                observations[entry["route"]] = {"state": "available", "overages_off": False}
        results.append(result)
    return results
