"""Fictional exports from two projects sharing one review route."""
from scheduling.reviewer_reserve.replay import audit_fixture
from scheduling.unlock.review_replay import handoff


def _batch(now):
    data = audit_fixture()
    snapshot = data["snapshot"]
    snapshot["minute"] = snapshot["pressure"]["observed"] = now
    for window in snapshot["windows"].values():
        window.update(observed=now, reset=30)
    tasks = snapshot["dispatcher"]["tasks"]
    for task in tasks:
        task["issue"] = task["issue"].split("#")[0] + "#" + str(now)
        task["writes"] = [task["issue"]]
    issues = [task["issue"] for task in tasks]
    snapshot["evidence"] = dict(
        observed=now, queue=dict.fromkeys(issues, "approved"), prs=[],
        builds={i: handoff("build", i, "codex") for i in issues},
        reviews={i: handoff("review", i, "claude") for i in issues},
    )
    observations = {i: dict(ready=now + 1, events=[]) for i in issues}
    data.update(through=now + 5, idle=None, observations=observations)
    return data


def fixture():
    def signal(minute, known, kind, issue=None):
        return dict(minute=minute, known=known, kind=kind, issue=issue,
                    provider="claude", reviewer="claude-plan")

    def service(start):
        return [dict(minute=start, provider="claude", kind="started"),
                dict(minute=start + 1, provider="claude", kind="completed")]

    first = audit_fixture()
    first["observations"]["demo/grove#1"]["events"].insert(
        1, dict(minute=12, provider="claude", kind="refused", reason="quota"))
    outage = _batch(14)
    returned = _batch(15)
    returned["observations"]["demo/orchard#15"]["events"] = service(16)
    expired = _batch(20)
    expired["observations"]["demo/grove#20"]["events"] = service(21)
    return dict(
        passes=[first, outage, returned, expired],
        history=[signal(11, 11, "quota"), signal(12, 12, "quota"),
                 signal(14, 15, "recovered"), signal(15, 15, "task", "demo/grove#15")],
    )
