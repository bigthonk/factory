"""Example projection for the two synthetic memory-on delivery trials."""
from metrics.handoff_audit.audit import build


def summary(trial):
    # Assume a fictional acceptance of the output as captured. Leave retention
    # unknown: the experiment checks a decision, not a landed revision.
    events = [
        dict(id="start", issue="batch", kind="started", minute=1, attempt="receiver"),
        dict(id="stop", issue="batch", kind="stopped", minute=4, attempt="receiver"),
        dict(id="land", issue="batch", kind="landed", minute=5, change="selection"),
        dict(id="accept", issue="batch", kind="accepted", minute=6, changes=["selection"]),
    ]

    def row(kind, minute, **fields):
        return dict(id=kind, kind=kind, issue="batch", attempt="receiver", minute=minute, **fields)

    memory = [
        row("assigned", 1, memory="on", worker="reader", task="other",
            model="fixture", size="small", risk="low"),
        row("available", 1, evidence=["limit"]),
        row("lookup", 2, status=trial["lookup"], ms=None, tokens=None,
            evidence=["limit"] if trial["lookup"] == "ok" else []),
        row("cited", 3, evidence=["limit"] if trial["cited"] else []),
    ]
    facts = row("handoff", 6, evidence="limit", writer="writer", recorded=True,
                request="lookup", delivered=trial["delivered"])
    if trial["verified"]:
        facts["actions"] = [dict(id="choice", minute=3, change="selection")]
    elif not trial["delivered"] and not trial["cited"] and trial["pool"] == "abstain":
        facts["actions"] = []
    return build(dict(events=events, memory=memory, audit=[facts]), 0, 7, 7)["summary"]
