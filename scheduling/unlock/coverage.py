"""Local adapter for queue ownership and independent review evidence."""

from dispatcher import plan as dispatch
from providers.contract import ACCESS, FALLBACK_CAUSES, PROVIDERS


def _selection(item, request, identities):
    """Read one eligible_routes result. Never explore fallback candidates."""
    if item is None:
        return None, "missing"
    dispatch.fields(item, request, ("schema", "request", "eligible", "pause_reasons"))
    if item["schema"] != "factory.provider-eligibility/0" or item["request"] != request:
        raise ValueError("wrong eligibility schema or request")
    routes, pause = item["eligible"], item["pause_reasons"]
    if not isinstance(routes, list) or not isinstance(pause, list) or len(routes) + len(pause) != 1:
        raise ValueError("expected one selected route or one pause reason")
    if pause:
        return None, dispatch.names(pause, request)[0]

    route = routes[0]
    dispatch.fields(route, request, ("route", "provider", "model", "access", "reasons"))
    dispatch.names([route["route"], route["model"]], request)
    reasons = route["reasons"]
    if not (reasons == ["operator_primary"] or
            (isinstance(reasons, list) and len(reasons) == 2 and
             reasons[0] == "operator_alternative" and reasons[1] in FALLBACK_CAUSES)):
        raise ValueError("invalid selection reasons")
    if route["provider"] not in PROVIDERS or route["access"] not in ACCESS:
        raise ValueError("invalid provider or access")
    identity = route["provider"], route["model"], route["access"]
    if identities.setdefault(route["route"], identity) != identity:
        raise ValueError("inconsistent route identity")
    if route["access"] != "subscription":
        return None, "subscription required"
    return route["provider"], None


class Evidence:
    """One trusted projection. No holds persist between previews."""

    def __init__(self, data, minute, tasks):
        dispatch.fields(data, "review", ("observed", "queue", "prs", "builds", "reviews", "free"))
        dispatch.integer(minute, "minute")
        observed = data["observed"]
        self.age = None if observed is None else minute - dispatch.integer(observed, "observed")
        self.prs = data["prs"]
        dispatch.by_issue(self.prs, "prs", ("issue", "reads", "writes"))
        for key in ("queue", "builds", "reviews"):
            if not isinstance(data[key], dict) or not data[key].keys() <= tasks.keys():
                raise ValueError(f"{key} must map queued issue IDs")
        self.queue = data["queue"]
        if any(v not in ("approved", "held", "failed", None) for v in self.queue.values()):
            raise ValueError("invalid queue disposition")
        if not isinstance(data["free"], dict) or not data["free"].keys() <= set(PROVIDERS):
            raise ValueError("invalid review capacity map")
        self.free = dict(data["free"])
        for provider, count in self.free.items():
            if count is not None:
                dispatch.integer(count, provider)
        identities = {}
        self.builds = {i: _selection(data["builds"].get(i), "build:" + i, identities)
                       for i in tasks}
        self.reviews = {i: _selection(data["reviews"].get(i), "review:" + i, identities)
                        for i in tasks}

    def approved(self, issue):
        return self.queue.get(issue) == "approved"

    def with_ownership(self, snapshot):
        # PRs hold paths and issues but need not occupy a build worker.
        owners = {row["issue"]: dict(row) for row in snapshot["claims"]}
        for pr in self.prs:
            issue = pr["issue"]
            if issue not in owners:
                owners[issue] = pr
            else:
                for field in ("reads", "writes"):
                    owners[issue][field] = owners[issue][field] + pr[field]
        return dict(snapshot, claims=list(owners.values()))

    def refusal(self, issue):
        if self.age is None or not 0 <= self.age <= 5:
            return dispatch.reason("snapshot_unknown", "Refresh missing, future or stale evidence")
        if not self.approved(issue):
            status = self.queue.get(issue) or "unknown"
            return dispatch.reason("queue_" + status, "Queue disposition is " + status)
        author, build_error = self.builds[issue]
        reviewer, review_error = self.reviews[issue]
        for role, error in (("build", build_error), ("review", review_error)):
            if error:
                unknown = error in ("missing", "quota_unavailable", "overages_not_ruled_out")
                return dispatch.reason(role + ("_unknown" if unknown else "_denied"), error)
        if author == reviewer:
            return dispatch.reason("author_excluded", "The build provider cannot review its work")
        if self.free.get(reviewer) is None:
            return dispatch.reason("review_unknown", "Missing independent review capacity")
        if self.free[reviewer] == 0:
            return dispatch.reason("review_busy", "No independent review slot left")
        return None

    def place(self, ranked, tasks, patience, slots):
        # Probe with zero slots for a single ranked list and all static checks.
        # Rebuild dynamic holds only after knowing which issues have coverage.
        result = dispatch.plan(dict(ranked, capacity=0))
        result["slots_left"] = slots
        rows, result["deferred"] = result["deferred"], []
        result["ranking"] = [row["issue"] for row in rows]
        holders = []
        for row in rows:
            issue = row["issue"]
            task = tasks[issue]
            reasons = row["reasons"]
            codes = {r["code"] for r in reasons}
            if "already_claimed" in codes:
                result["deferred"].append(row)
                continue
            if "no_capacity" not in codes:
                for parent in task["requires"]:
                    if self.queue.get(parent) == "failed":
                        reasons.append(dispatch.reason("failed_prerequisite", "Prerequisite failed", parent))
                result["deferred"].append(row)
                continue

            reasons[:] = [r for r in reasons if r["code"] not in
                          ("no_capacity", "held_for_waiting_task", "over_budget")]
            # Path holds use the whole budget, deferrals use the balance.
            affordable = codes.isdisjoint(("unknown_estimate", "over_budget"))
            if not self.approved(issue):
                row["next_waited"] = task["waited"]
            refusal = self.refusal(issue)
            if refusal:
                reasons.append(refusal)
            for other, code in holders:
                overlap = dispatch.collision(task, tasks[other])
                if overlap:
                    reasons.append(dispatch.reason(code, overlap, other))
            if not result["slots_left"]:
                reasons.append(dispatch.reason("no_capacity", "Every worker slot is in use"))
            estimate, left = task["estimate"], result["budget_left"]
            if left is not None and estimate is not None and estimate > left:
                reasons.append(dispatch.reason("over_budget",
                                               f"estimate {estimate} exceeds the {left} left"))
            if reasons:
                if self.approved(issue) and affordable and task["waited"] >= patience:
                    holders.append((issue, "held_for_waiting_task"))
                result["deferred"].append(row)
                continue

            reviewer = self.reviews[issue][0]
            self.free[reviewer] -= 1
            result["slots_left"] -= 1
            if left is not None:
                result["budget_left"] -= estimate
            holders.append((issue, "conflicts_with_assignment"))
            result["assigned"].append(dict(issue=issue, estimate=estimate,
                                           builder=self.builds[issue][0], reviewer=reviewer))
        return result
