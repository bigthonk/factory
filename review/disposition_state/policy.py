"""Check a trusted, case-specific exception to human-only held routing."""
from metrics.review_yield.report import label
from review import route


def check_policy(policy, events, final, decision, human):
    """Return a hold (reason, status), or None. The export cannot grant permission."""
    scope = dict(issue=decision["issue"], case=events[0]["id"], head=decision["revision"],
                 review=final["id"], disposition=decision["id"])
    required = set(scope) | {"id", "decision_class", "human_only", "verified",
                             "adjudicator", "kind", "owners"}
    if not isinstance(policy, dict) or policy.keys() - required - {"authorized"}:
        raise ValueError("expected one scoped policy")
    if any(policy.get(key) is None for key in required):
        return "incomplete policy", "missing"
    label(policy, "id")
    if any(policy[key] != value for key, value in scope.items()):
        return "policy outside held case", "refused"
    actor = route.identity(decision, "adjudicator")
    if route.identity(policy, "adjudicator") != actor:
        return "different policy adjudicator", "refused"
    if type(policy["human_only"]) is not bool or type(policy["verified"]) is not bool:
        raise ValueError("expected policy booleans")
    if not policy["verified"]:
        return "verification failed", "refused"
    if policy["decision_class"] not in ("routine", "reserved"):
        return "unknown decision class", "refused"
    if policy["decision_class"] == "reserved" and not policy["human_only"]:
        return "conflicting policy", "refused"
    kind = policy["kind"]
    if kind == "human":
        if not human:
            return "missing human confirmation", "missing"
    elif kind == "agent":
        if human:
            return "conflicting adjudicator identity", "refused"
        if policy["human_only"]:
            return "human required", "refused"
    else:
        return "unknown adjudicator kind", "refused"

    # Resolve every historical role, including earlier revisions. Actor and
    # owner IDs are separate namespaces. Never guess an owner from an alias.
    if not isinstance(policy["owners"], dict):
        raise ValueError("expected owner map")
    owners = {}
    for name, owner in policy["owners"].items():
        alias = route.identity({"name": name}, "name")
        if alias in owners:
            return "conflicting owner records", "refused"
        owners[alias] = None if owner is None else route.identity({"owner": owner}, "owner")
    authors = {route.identity(e, "author") for e in events if e["kind"] in ("started", "revised")}
    reviewers = {route.identity(e, "reviewer") for e in events if e["kind"] == "review"}
    if any(owners.get(name) is None for name in authors | reviewers | {actor}):
        return "missing owner identity", "missing"
    author_owners = {owners[name] for name in authors}
    review_owners = {owners[name] for name in reviewers}
    if owners[actor] in author_owners | review_owners or author_owners & review_owners:
        return "shared ownership", "refused"
    return None
