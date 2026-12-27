"""Review one selected reversal in a private, authorized retention inventory."""
import hashlib
import json

from examples.retained_finding import follow

from . import DISALLOWED, Attempt, Draft, Reproduction, Status, draft


def _candidate(original, writer, slot, revision):
    # A maintenance run per pinned claim, one attempt per reversal. Never
    # attribute the correction to the original writer or reopen a landed run.
    pin = json.dumps([writer, original], sort_keys=True, separators=(",", ":"))
    run = "retention-" + hashlib.sha256(pin.encode("ascii")).hexdigest()
    issue = original["issue"]
    if DISALLOWED.search(issue) or DISALLOWED.search(original["repository"]):
        return Draft(Status.INVALID, ("disallowed_text:scope",))
    attempt = Attempt(original["repository"], issue, run, "check-" + revision,
                      revision, "service:retention")
    started = dict(version=1, id=attempt.attempt, seq=slot, kind="started", event_ms=0,
                   issue=issue, attempt=attempt.attempt)
    # The one failed observation at this revision, regardless of how many
    # times the range has been replayed. Resolve the rule in the pinned plan.
    proof = Reproduction(f"predicate-slot-{slot}", issue, revision, 1, 1)
    result = dict(
        outcome="succeeded", basis="reported_observation",
        finding=f"The check supporting finding {original['evidence']} at slot 1 now fails.",
        rationale=(f"The first observed failure in this reversal was at slot {slot} "
                   f"for the {original['op']} predicate on {original['artifact']}."),
        evidence=[f"reproduction:{proof.id}"],
        uncertainty="The check cannot establish intent or locate changes inside gaps.",
        next_action="Review the original finding and the failed comparison before correcting it.")
    return draft(result, attempt, [json.dumps(started).encode("ascii")], [proof])


def _review(root, plan, snapshots, writer, original, selected):
    revisions = plan["revisions"]
    first = plan["rules"][revisions[0]]
    # Equality alone conflates JSON true and 1. Compare the typed, approved
    # original independently of the range's own internal consistency.
    if (type(original) is not dict or plan["writer"] != writer or first != original
            or any(type(v) is not type(first[k]) for k, v in original.items())):
        return Draft(Status.INVALID, ("wrong_claim",))

    result = follow(root, plan, snapshots, project=original["project"],
                    repository=original["repository"], vault=original["vault"])
    if result["review_request"] is None:
        current = result["current"]
        if current in ("unknown", "reverted_at_landing"):
            return Draft(Status.UNSUPPORTED, (current,))
        return Draft(Status.NO_RECORD, (current,))

    # The request points at the tip. Walk back to the first verified failure
    # of the active reversal, skipping unknowns but never crossing a repair.
    active = []
    for row in reversed(result["report"]["window"]["history"]):
        if row["state"] == "unknown":
            continue
        if row["state"] != "reversal":
            break
        active.append(row["slot"])
    if selected is None:
        return Draft(Status.NO_RECORD, ("not_selected",))
    if not any(revisions[slot - 1] == selected for slot in active):
        return Draft(Status.INVALID, ("wrong_reversal",))
    slot = active[-1]
    return _candidate(original, writer, slot, revisions[slot - 1])


def _allowed(authorized):
    try:
        return callable(authorized) and authorized() is True
    except Exception:
        # An unavailable access check must withhold even the review status.
        return False


def propose(root, plan, snapshots, *, writer, original, selected, authorized) -> Draft:
    """Recheck a selected commit against a pinned original rule. Never save.

    The trusted caller binds authorized() to this reader and frozen inventory.
    Only explicit current permission permits a Git read or release of results.
    """
    denied = Draft(Status.INVALID, ("access_unconfirmed",))
    if not _allowed(authorized):
        return denied
    try:
        proposal = _review(root, plan, snapshots, writer, original, selected)
    except (ValueError, KeyError, TypeError, IndexError, OSError, OverflowError, RuntimeError):
        proposal = Draft(Status.INVALID, ("invalid_evidence",))
    return proposal if _allowed(authorized) else denied
