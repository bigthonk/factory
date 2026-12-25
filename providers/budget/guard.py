"""Put the ledger between #10 provider selection and its clients."""
from providers.budget.ledger import Decision, Proposal
from providers.contract import Outcome


class BudgetedClient:
    """A client that runs only while the ledger holds its maximum.

    `funding` is the (name, maximum) the caller chose for this route in advance,
    or None. A refusal is an outcome that no fallback policy can list as a
    cause, so selection pauses and does not try another billing mode.
    """

    def __init__(self, client, ledger, run, funding=None):
        self.client, self.ledger, self.run, self.funding = client, ledger, run, funding

    def invoke(self, route, request, attempt, cancel_after=None):
        key = "/".join((self.run, request.id, str(attempt)))
        decision = Decision(False, "funding_not_chosen")
        if self.funding:
            decision = self.ledger.reserve(Proposal(
                key, self.run, route.name, route.access, *self.funding, request.budget.attempt_seconds))
        if decision:
            decision = self.ledger.start(key)
        if not decision:
            return Outcome(
                request.id, attempt, route.name, route.provider, route.access, route.model,
                "approval_required", seconds=0, output={"budget": decision.reason},
                usage={"total_tokens": 0}, cost_cents=0)
        # If this raises, or the process dies, the hold stays.
        outcome = self.client.invoke(route, request, attempt, cancel_after)
        # A client's cost is not a bill, so this never settles the attempt.
        self.ledger.finish(key, outcome.cost_cents, outcome.status == "unexpected_billing")
        return outcome


def budgeted(config, clients, ledger, run, funding):
    """Wrap every client. `funding` maps a route to its (name, maximum) for this run."""
    if set(funding) - set(config.routes):
        raise ValueError("funding for unknown routes")
    for name, (_, maximum) in funding.items():
        route = config.routes[name]
        if route.access == "metered_api" and maximum != route.reserve_cents:
            raise ValueError(name + ": the maximum must equal reserve_cents in the operator file")
    return {name: BudgetedClient(client, ledger, run, funding.get(name)) for name, client in clients.items()}
