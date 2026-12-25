"""Turn what happened to an earlier handoff into one more handoff for the operator.

The output is a task and a result for `save`, which hands them to `worker_write` if they are
for its vault. They go through the same preview, approval and duplicate checks as every other
handoff, and nothing here can skip them.
"""
from dataclasses import dataclass, field
from typing import Optional

from integrations.exograph.reconciliation.reader import (
    OBSERVER, RUN, Located, locator, record_id)
from integrations.exograph.reconciliation.save import destination
from integrations.exograph.worker_write.record import sha256
from integrations.github.outcomes import reconstruct

VERDICTS = {
    "rejected": "Review rejected the finding behind pull request %d.",
    "disputed": "Reviewers disagreed about the finding behind pull request %d.",
    "accepted": "Review accepted the finding behind pull request %d.",
    "unresolved": "No independent review settled the finding behind pull request %d.",
}


@dataclass(frozen=True)
class Correction:
    """`status` is `proposed`, `routine` (memory is still right), `unsettled` (nothing has
    landed as far as anybody can tell) or `ambiguous` (several reversals of one landing)."""
    status: str
    revision: Optional[str] = None  # The commit on the default branch that settled it.
    task: Optional[dict] = field(default=None, repr=False)
    result: Optional[dict] = field(default=None, repr=False)


def link(saved, pull, finding):
    """The reference that `outcomes.reconcile` takes. The author is the one the service
    stamped on the record. `finding` is the reviewers' name for what the record claims."""
    candidate = saved.candidate
    return dict({name: candidate[name] for name in (
        "repository", "issue", "run", "attempt", "revision")}, author=saved.record.author,
        record=record_id(saved), pull=pull, finding=finding, position="reported")


def reviews(outcome, pull, revision, finding=None):
    """The independent decisions about exactly this revision, by event."""
    return {row["event"]: row["position"] for row in outcome["observations"]
            if row.get("independent") and row["pull"] == pull and row["revision"] == revision
            and row.get("position") in ("accepted", "rejected")
            and finding in (None, row["finding"])}


def verified_landing(outcome):
    """The pull request that landed with passing checks and an independent review that accepted
    this very revision and rejected nothing. None if any of that is missing."""
    last = (outcome["github"]["pulls"] or [None])[-1]
    if last is None or last["outcome"] != "landed" or last["checks"] != "passed":
        return None
    decisions = set(reviews(outcome, last["pull"], last["revision"]).values())
    return last["pull"] if decisions == {"accepted"} else None


def _settled(outcome, github):
    """The last pull request of the chain, the one that reversed it and the settling commit.
    None if nothing has landed for certain. The commit is None if several claim a reversal."""
    last = (outcome["github"]["pulls"] or [dict(outcome="unknown")])[-1]
    if last["outcome"] not in ("landed", "reverted"):
        return None
    pull, by = last["pull"], None
    if last["outcome"] == "reverted":
        reversals = {row["by_pull"] for row in last["reverts"]}
        if len(reversals) > 1:
            return pull, reversals, None
        [by] = reversals
    # A stacked merge reaches the default branch with the pull request that carries it.
    via = reconstruct(github.snapshot)["pulls"][by or pull]["landing"]["via"]
    if via is None:  # It landed, but nobody can say with which commit.
        return None
    return pull, by, github.snapshot["pulls"]["items"][str(via)]["merge_commit"]


def correct(saved, outcome, github, actor, settings, anchor=None):
    """Propose what memory should say after `outcome`, the answer of `outcomes.reconcile`
    for this record and this snapshot.

    `saved` comes from `reader`, which notes the service that holds it. `actor` is the
    identity that will save the correction, and the operator's `settings` say where. The task
    is bound to that service and vault, and `save` refuses it for any other. The policy
    refuses the author of the record, and a record from another service or vault. `anchor` is
    a line that the launcher found in the settling commit, with `path`, `line`, `origin`,
    `author` and `shared`, which says whether everyone who reads the vault may see that line.
    The policy refuses one that is not shared. Without one the record is only a hypothesis.
    """
    linked = outcome["linked"]
    if linked != link(saved, linked["pull"], linked["finding"]):
        raise ValueError("the outcome belongs to another record")
    if outcome["github"]["source"] != (github.source if github else None):
        raise ValueError("the outcome belongs to another snapshot")
    if not isinstance(saved, Located):
        raise ValueError("the record does not say which service holds it")
    target = destination(settings, actor)
    if target is None:
        raise ValueError("the settings do not name this worker")
    settled = _settled(outcome, github)
    if settled is None:
        return Correction("unsettled")
    pull, reversed_by, revision = settled
    if revision is None:
        return Correction("ambiguous")
    verdict = outcome["finding_decision"]
    if reversed_by is None and verdict in ("accepted", "unresolved"):
        return Correction("routine", revision)

    finding = [VERDICTS[verdict] % linked["pull"],
               "That pull request landed." if pull == linked["pull"]
               else "Pull request %d landed in its place." % pull]
    if reversed_by is not None:
        finding.append("Pull request %d reversed it later." % reversed_by)
    events = sorted(reviews(outcome, linked["pull"], linked["revision"], linked["finding"]))
    sources = sorted(row["source"] for row in outcome["github"]["pulls"][-1].get("reverts", ()))
    basis = "the merges on the default branch"
    if events:
        # The names stay in the landing event below. As text they might read like a permission.
        basis = "%d review decision%s and %s" % (len(events), "s" if len(events) > 1 else "", basis)
    result = dict(
        outcome="succeeded", basis="reported_observation" if anchor else "agent_hypothesis",
        finding=" ".join(finding), rationale="Taken from %s." % basis,
        evidence=["event:handoff", "event:landing"],
        uncertainty="A merge or a reversal does not say why it was made.",
        next_action="Compare the earlier record with the default branch before using it.")

    # The same facts give the same attempt, however often and from whichever snapshot.
    facts = [actor, record_id(saved), revision, result["finding"], events, sources, anchor and [
        anchor[name] for name in ("path", "line", "origin", "author")]]
    attempt = "outcome-" + sha256(facts)[:32]
    row = dict(version=1, issue=linked["issue"], attempt=attempt, event_ms=0)
    seen = dict(x_handoff=locator(saved), x_author=linked["author"], x_attempt=linked["attempt"],
                x_server=saved.source["server"], x_vault=saved.source["vault"])
    task = dict(
        version=1, destination=target, topic=saved.candidate["topic"], decisions=[],
        reproductions=[], anchors=[],
        attempt=dict(repository=linked["repository"], issue=linked["issue"], run=RUN,
                     attempt=attempt, revision=revision, actor=actor),
        events=[dict(row, id="handoff", seq=1, kind="started", **seen),
                dict(row, id="landing", seq=2, kind="landed", revision=revision,
                     x_pull=str(reversed_by or pull), x_reviews=" ".join(events),
                     x_reversals=" ".join(sources))],
        sources={"event:handoff": dict(origin=locator(saved), author=linked["author"],
                                       shared=saved.source == target),
                 # A merge on the default branch of the repository that the note is about.
                 "event:landing": dict(origin="merge:" + revision, author=OBSERVER, shared=True)})
    if anchor:
        place = "anchor:%s:%d@%s" % (anchor["path"], anchor["line"], revision)
        task["anchors"] = [dict(issue=linked["issue"], revision=revision, path=anchor["path"],
                                line=anchor["line"])]
        task["sources"][place] = dict(origin=anchor["origin"], author=anchor["author"],
                                      shared=anchor.get("shared", False))
        result["evidence"].append(place)
    return Correction("proposed", revision, task, result)
