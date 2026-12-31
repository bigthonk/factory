"""Review one selected reversal in a private, authorized retention inventory."""
import hashlib
import json
from dataclasses import dataclass
from typing import Optional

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


def _review(root, plan, snapshots, writer, original, selected, *, complete=False):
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

    window = result["report"]["window"]
    # A proposal can span gaps. For export a gap could hide a repair and
    # make this a different reversal, even with a verified mismatch at tip.
    if complete and window["gaps"]:
        return Draft(Status.UNSUPPORTED, ("incomplete_history",))

    # The request points at the tip. Walk back to the first verified failure
    # of the active reversal, skipping unknowns but never crossing a repair.
    active = []
    for row in reversed(window["history"]):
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


_INPUT_ERRORS = (ValueError, KeyError, TypeError, IndexError, OSError, OverflowError, RuntimeError)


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
    except _INPUT_ERRORS:
        proposal = Draft(Status.INVALID, ("invalid_evidence",))
    return proposal if _allowed(authorized) else denied


@dataclass(frozen=True)
class Release:
    """Private evidence at the supplied tip. Only export is a local payload."""
    reason: str
    tip: Optional[str] = None
    preview: Optional[Draft] = None
    approval_id: Optional[str] = None
    export: Optional[str] = None


def _check(root, plan, snapshots, writer, original, tip, approved):
    if type(tip) is not str or tip != plan["revisions"][-1]:
        return Release("wrong_tip")
    # Select the current request so a later reversal can be shown for fresh
    # review. Never export bytes supplied by the reviewer or worker.
    proposal = _review(root, plan, snapshots, writer, original, tip, complete=True)
    if proposal.status is not Status.CANDIDATE:
        return Release(proposal.reasons[0], tip if proposal.status is not Status.INVALID else None)

    payload = proposal.to_json()
    # The draft cites the first failure. Also bind the observed tip and the
    # exact evidence reviewed, even when another sample yields identical text.
    binding = json.dumps([tip, plan, snapshots, payload], sort_keys=True,
                         separators=(",", ":"), allow_nan=False)
    approval_id = hashlib.sha256(binding.encode("ascii")).hexdigest()
    if type(approved) is str and approved == approval_id:
        return Release("exported", tip, proposal, approval_id, payload)
    reason = "approval_required" if approved is None else "approval_mismatch"
    return Release(reason, tip, proposal, approval_id)


def check_release(root, plan, snapshots, *, writer, original, tip, authorized,
                  approved=None) -> Release:
    """Preview or export a correction for this exact authorized Git inventory.

    The launcher supplies a fresh tip and, only after explicit approval, the
    reviewed approval_id. Rebuild the preview on every call, including export.
    """
    denied = Release("access_unconfirmed")
    if not _allowed(authorized):
        return denied
    try:
        result = _check(root, plan, snapshots, writer, original, tip, approved)
    except _INPUT_ERRORS:
        result = Release("invalid_evidence")
    return result if _allowed(authorized) else denied
