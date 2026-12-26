"""A fixed, fictional minimal reproducer for each observed failure class."""


def scenario(failure):
    events, memory, audit = [], [], []

    def add(stream, minute, kind, **extra):
        row = dict(id="row" + str(len(stream) + 1), issue="sample", minute=minute, kind=kind, **extra)
        if stream is not events:
            row["attempt"] = "second"
        stream.append(row)
        return row

    add(events, 0, "started", attempt="first")
    add(events, 1, "failed", change="abandoned")
    add(events, 2, "stopped", attempt="first")
    add(events, 3, "started", attempt="second")
    add(events, 7, "review", change="replacement")
    add(events, 8, "stopped", attempt="second")
    add(events, 9, "landed", change="replacement")
    add(events, 10, "accepted", changes=["replacement"])
    if failure == "reopened":
        add(events, 11, "reopened")

    add(memory, 3, "assigned", memory="on", worker="reader", task="fix",
        model="sample", size="small", risk="low")
    recorded = failure != "writer_omission"
    add(memory, 3, "available", evidence=["old"] if recorded else [])
    status = {"access_denied": "denied", "lookup_outage": "timeout",
              "retrieval_miss": "no_hits", "degraded_lookup": "degraded", "stale_lookup": "stale"}.get(failure, "ok")
    requested = recorded and failure not in ("never_asked", "connection_failed")
    delivered = requested and status == "ok" and failure != "delivery_miss"
    opened = delivered and failure != "unopened"
    used = opened and failure != "unused"
    facts = add(audit, 11, "handoff", evidence="old", writer="author",
                delivered=delivered, recorded=recorded, actions=[])
    if requested:
        hits = {"ok": ["old"], "stale": ["other"]}
        lookup = add(memory, 4, "lookup", status=status, evidence=hits.get(status, []),
                     ms=None, tokens=None)
        facts["request"] = lookup["id"]
    elif failure in ("never_asked", "connection_failed"):
        facts["request"] = False
    add(memory, 4, "read", evidence=["old"] if opened else [])
    add(memory, 5, "cited", evidence=["old"] if opened else [])
    if used:
        action = dict(id="edit", minute=6, change="replacement", superseded=False,
                      check=dict(by="checker", minute=10, retained=True))
        if failure in ("stale_action", "stale_after_read"):
            action["superseded"] = dict(minute=4, correction="new")
        if failure == "stale_after_read":
            add(memory, 5, "read", evidence=["new"])
        facts["actions"].append(action)
    if failure == "failed":
        add(audit, 2, "outcome", failed=True)["attempt"] = "first"
    add(audit, 11, "outcome", failed=False, connected=failure != "connection_failed",
        repeat_investigations=int(failure == "repeat_investigations"),
        repeat_questions=int(failure == "repeat_questions"), review_rework=int(failure == "review_rework"))
    return {"demo": dict(events=events, memory=memory, audit=audit)}
