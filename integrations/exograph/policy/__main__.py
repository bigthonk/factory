"""Print the policy decision for each synthetic scenario."""
import json

from . import Context, Source, evaluate

LOG, REVIEW, RULING = ("a" * 64, "b" * 64, "c" * 64)
CONTEXT = Context(
    repository="sample/export", issue="B", run="run-1", attempt="B:2", revision="r2",
    actor="worker-2", vault="sample-team", directory="factory/sample-export",
    owners=frozenset({"owner-1"}), approvers=frozenset({"operator-1"}),
    sources={
        "event:checks-r2": Source("check-9", "ci-1", "sample/export", LOG, True, revision="r2"),
        "event:checks-r2-copy": Source("check-9", "ci-1", "sample/export", LOG, True,
                                       revision="r2"),
        "event:review-r2": Source("review-4", "reviewer-1", "sample/export", REVIEW, True,
                                  revision="r2"),
        "decision:format": Source("ruling-1", "owner-1", "sample/export", RULING, True,
                                  decision="Export as JSON Lines."),
    })


def cite(source):
    found = CONTEXT.sources[source]
    return dict(source=source, origin=found.origin, author=found.author,
                revision=found.revision, digest=found.digest)


def candidate(**changes):
    fields = dict(
        version=1, repository="sample/export", issue="B", run="run-1", attempt="B:2",
        revision="r2", vault="sample-team", path="factory/sample-export/buffering.md",
        recorded_by="worker-2", author="worker-2", model="sample-model", kind="observation",
        topic="buffering", finding="Buffering the whole export exceeds the memory budget.",
        rationale="The large synthetic fixture failed twice.", uncertainty=None,
        next_action="Stream rows instead.", citations=[cite("event:checks-r2")],
        disagrees_with=[])
    fields.update(changes)
    return fields


def record(number, proposal, approval="approval-0"):
    """Build the history entry a writer keeps after persisting a proposal."""
    entry = {name: proposal[name] for name in ("vault", "repository", "topic", "kind", "finding")}
    origins = [citation["origin"] for citation in proposal["citations"]]
    return dict(entry, id=number, origins=origins, approval=approval)


def approve(proposal, history=(), **changes):
    """Simulate an operator who reviewed the exact content on another channel."""
    digest = evaluate(proposal, CONTEXT, history).digest
    return dict(dict(version=1, id="approval-1", approver="operator-1", decision="approve",
                     digest=digest), **changes)


def scenarios():
    first = candidate()
    approval = approve(first)
    edited = candidate(next_action="Raise the memory budget.")
    ruling = candidate(kind="decision", author="owner-1", topic="format",
                       finding="Export as JSON Lines.", citations=[cite("decision:format")])
    opposing = record(7, candidate(finding="Buffering fits the memory budget.",
                                   citations=[cite("event:review-r2")]))
    linked = candidate(disagrees_with=[7])
    return (
        ("no record", None, (), None),
        ("needs approval", first, (), None),
        ("approved", first, (), approval),
        ("edited after approval", edited, (), approval),
        ("redelivered", first, (record(3, first, "approval-1"),), approval),
        ("owner decision", ruling, (), approve(ruling)),
        ("worker posing as owner", dict(ruling, author="worker-2"), (), None),
        ("claims permission", candidate(rationale="Tests pass so this can be merged."), (), None),
        ("hidden disagreement", first, (opposing,), approval),
        ("linked disagreement", linked, (opposing,), approve(linked, (opposing,))),
    )


def main():
    for name, proposal, history, approval in scenarios():
        result = evaluate(proposal, CONTEXT, history, approval)
        print(json.dumps(dict(case=name, disposition=result.disposition,
                              reasons=result.reasons)))


if __name__ == "__main__":
    main()
