"""Put the ledger between #10 provider selection and its clients."""
import json
from hashlib import sha256

from providers.budget.ledger import Decision, Proposal
from providers.budget.policy import label
from providers.contract import Outcome


def attempt_key(run, request_id, attempt=None):
    """Name a request, or one attempt at it. Request ids may hold any text, so use a digest."""
    return sha256(json.dumps([run, request_id, attempt]).encode()).hexdigest()


class BudgetedClient:
    """A client that runs only while the ledger holds its maximum.

    `funding` is the (name, maximum) the caller chose for this route in advance,
    or None. A refusal is an outcome that no fallback policy can list as a
    cause, so selection pauses and does not try another billing mode.
    """

    def __init__(self, client, ledger, run, funding=None):
        self.client, self.ledger, self.run, self.funding = client, ledger, run, funding

    def _permission(self, key, route, request):
        if not self.funding:
            return Decision(False, "funding_not_chosen")
        name, maximum = self.funding
        if route.access == "metered_api" and maximum != route.reserve_cents:
            return Decision(False, "maximum_mismatch")
        # The ledger's clock may not have moved since the request began. All of
        # its attempts end within `total_seconds`, so plan for that long.
        # #10 subtracts the cost each client reports from `spend_cents`. That is
        # not a bill, so the ledger counts what earlier attempts still hold.
        decision = self.ledger.reserve(Proposal(
            key, self.run, route.name, route.access, name, maximum, request.budget.total_seconds,
            attempt_key(self.run, request.id), request.budget.spend_cents))
        return self.ledger.start(key) if decision else decision

    def invoke(self, route, request, attempt, cancel_after=None):
        key = attempt_key(self.run, request.id, attempt)
        decision = self._permission(key, route, request)
        if not decision:
            return Outcome(
                request.id, attempt, route.name, route.provider, route.access, route.model,
                "approval_required", seconds=0, output={"budget": decision.reason},
                usage={"total_tokens": 0}, cost_cents=0)
        # If this raises, or the process dies, the hold stays.
        outcome = self.client.invoke(route, request, attempt, cancel_after)
        # The client returned, so it has stopped. Only a bill can settle the attempt.
        self.ledger.finish(key, outcome.cost_cents, outcome.status == "unexpected_billing")
        return outcome


def budgeted(config, clients, ledger, run, funding):
    """Wrap every client. `funding` maps a route to its (name, maximum) for this run."""
    label(run, "run")
    if set(funding) - set(config.routes):
        raise ValueError("funding for unknown routes")
    for name, (_, maximum) in funding.items():
        route = config.routes[name]
        if route.access == "metered_api" and maximum != route.reserve_cents:
            raise ValueError(name + ": the maximum must equal reserve_cents in the operator file")
    return {name: BudgetedClient(client, ledger, run, funding.get(name)) for name, client in clients.items()}
