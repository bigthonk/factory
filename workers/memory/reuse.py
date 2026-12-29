"""Decide at the local handoff whether a worker may still act on the references it was
briefed with.

`consume` takes an explicit reader comparison and the assignment receipt. It contacts nothing,
keeps no clearance between calls and grants no permission. Only a confirmed comparison of the
reader that answers now, with a receipt taken on that same connection, returns the references.
"""
import hashlib
import re
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Optional

from integrations.exograph.preflight.capabilities import Build
from integrations.exograph.runtime_status import Target, report
from integrations.exograph.runtime_status.continuity import WITHHELD, Observation
from integrations.exograph.runtime_status.readers import Assignment, Reader
from providers.contract import Request, strict_json
from workers.assignment_evidence import serialize
from workers.assignment_evidence.briefing import FIELD, INCOMPLETE

REJECTED = "Evidence rejected."
NOTICE = "memory_notice"  # Local proposal. The only field this module ever adds.
# In the order a launcher collects them. See the guide for what each one repeats.
READS = ("delivery", "session", "image", "identity", "scope", "revision")

_EVIDENCE = ("memory_brief", "memory_review", FIELD, NOTICE)
_SAMPLE = ("session", "image", "revision")       # One observation of the serving reader.
_CAPTURE = ("identity", "scope", "revision")     # A capture, and the samples that follow it.
_CHANGES = ("process", "connection", "selection", "image", "revision", "approvals")
_CHECKS = ("probe", "image", "capability", "runtime", "data", "served")
_UNJOINED = ("missing_sample", "unbound_sample", "invalid_sample_time")


class Use(str, Enum):
    ACTIONABLE = "actionable"  # The saved references are returned unchanged.
    REFRESH = "refresh"        # Data is missing. Repeat the named reads, then ask again.
    REJECTED = "rejected"      # A check failed. No read brings this packet back.
    WITHHELD = "withheld"      # Access is withdrawn or unconfirmed. Nothing is shown.


@dataclass(frozen=True, repr=False)
class Receipt:
    """The assignment receipt, and the reader connection that answered when it was taken."""

    digest: Optional[str]      # The recipient's SHA-256 of the whole serialized assignment.
    approvals: Optional[tuple]  # Pinned at the briefing, as in its support inventory.
    delivery: object           # The latest `capture` of that delivery, or None.
    process: Optional[str]     # Launch and connection IDs of that capture, as in a sample.
    connection: Optional[str]


@dataclass(frozen=True, repr=False)
class Serving:
    """The reader that answers at this handoff, named by the launcher, and access right now."""

    authorized: Optional[bool]  # False once access was withdrawn. None while it is unknown.
    process: Optional[str]
    connection: Optional[str]
    image: Optional[Build]      # The retained build. None while it is unknown.


@dataclass(frozen=True)
class Decision:
    """What one handoff may use. Give the task `request` and nothing else."""

    state: Use
    reason: str  # A fixed word, never text from memory.
    refresh: tuple[str, ...]  # Reads to repeat on the serving connection, in `READS` order.
    request: Request = field(repr=False)

    @property
    def text(self):
        """The references the task may act on, as untrusted evidence. Empty unless actionable."""
        if self.state is not Use.ACTIONABLE:
            return ""
        return dict(self.request.untrusted).get("memory_brief", "")

    def summary(self):
        """Fields that are safe to log."""
        return dict(state=self.state.value, reason=self.reason, refresh=list(self.refresh))


class _Found:
    """What stands in the way. The first entry of the stronger kind gives the reason."""

    def __init__(self):
        self.failed, self.missing, self.reads = [], [], set()

    def fail(self, reason):
        self.failed.append(reason)

    def need(self, reason, *reads):
        self.missing.append(reason)
        self.reads.update(reads)


def _seconds(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def _name(value):
    return type(value) is str and bool(value.strip())


def _row(value, names):
    return (type(value) is dict and set(value) == set(names)
            and all(type(item) is str for item in value.values()))


def _judged(value):
    """Whether this has the shape `compare_use` returns. Anything else counts as missing."""
    if type(value) is not dict or value.get("continuity") not in ("confirmed", "broken",
                                                                  "unknown"):
        return False
    if "reason" in value:
        return set(value) == {"continuity", "reason"} and type(value["reason"]) is str
    return (set(value) == {"continuity", "changes", "preflight", "action"}
            and _row(value["changes"], _CHANGES)
            and _row(value["preflight"], _CHECKS) and _row(value["action"], _CHECKS))


def _sampled(value):
    return (isinstance(value, Observation) and isinstance(value.assignment, Assignment)
            and isinstance(value.assignment.target, Target) and isinstance(value.reader, Reader))


def _access(serving, comparison, action):
    """Asked before anything else is looked at. Only a plain False is a withdrawal."""
    flags = [serving.authorized if isinstance(serving, Serving) else None]
    if isinstance(action, Observation):
        flags.append(getattr(action.assignment, "authorized", None))
        if action.inventory is not None:
            flags.append(getattr(action.inventory, "authorized", None))
    if any(flag is False for flag in flags):
        return "access_withdrawn"
    if (any(flag is not True for flag in flags) or action is WITHHELD or comparison is WITHHELD
            or (type(comparison) is dict and comparison.get("reason") == "access_unconfirmed")):
        return "access_unconfirmed"
    return None


def _bound(found, saved, sample, serving, now, max_age):
    """The comparison must have judged this assignment on the reader that answers now."""
    at = sample.reader.observed_at
    if sample.assignment.target.attempt != saved.id:
        found.fail("binding_changed")
    if not _name(serving.process) or not _name(serving.connection):
        found.need("session_unknown", "session")
    elif ((sample.process, sample.connection, sample.reader.image)
          != (serving.process, serving.connection, serving.image)):
        # A clearance belongs to one process and connection. The version says nothing.
        found.need("comparison_unbound", *_SAMPLE)
    elif not _seconds(at) or not 0 <= now - at <= max_age:
        found.need("comparison_expired", *_SAMPLE)  # Every handoff needs its own sample.


def _reviewed(found, saved, sample, now):
    """The packet must be one that `prepare` approved, and its own review must still run."""
    fields = dict(saved.untrusted)
    try:
        scope = strict_json(fields["memory_review"])
        fields["memory_brief"]
    except (KeyError, TypeError, ValueError):
        scope = None
    if (FIELD in fields or type(scope) is not dict
            or set(scope) != {"repository", "revision", "expires_at"}
            or not _name(scope["repository"]) or not _name(scope["revision"])
            or not _seconds(scope["expires_at"])):
        found.fail("packet_unsupported")  # The receipt confirms the single brief field only.
    elif now >= scope["expires_at"]:
        found.fail("review_expired")
    elif sample is not None and scope["repository"] != sample.assignment.target.repository:
        found.fail("binding_changed")


def _delivered(found, saved, receipt, sample, serving, now, max_age):
    """The receipt must cover exactly this packet and come from the serving connection.

    Each part is checked as far as it is there, so a gap never hides a failure next to it.
    """
    if not isinstance(receipt, Receipt):
        found.need("receipt_missing", "delivery", *_CAPTURE)
        return
    if type(receipt.digest) is not str or not re.fullmatch("[0-9a-f]{64}", receipt.digest):
        found.need("receipt_missing", "delivery")
    else:
        try:
            digest = hashlib.sha256(serialize(saved)).hexdigest()
        except (TypeError, ValueError):
            digest = None  # What cannot be serialized was never delivered.
        if receipt.digest != digest:
            found.fail("packet_changed")
    if type(receipt.approvals) is not tuple or not receipt.approvals:
        found.need("receipt_missing", "delivery")
    elif sample is not None and sample.inventory is not None:
        # The pins of the briefing outlive every later capture. A reapproval, even of the
        # same revision, needs a new packet.
        if getattr(sample.inventory, "approvals", None) != receipt.approvals:
            found.fail("approval_changed")
    if not _name(receipt.process) or not _name(receipt.connection):
        found.need("receipt_unbound", *_CAPTURE)
    elif (receipt.process, receipt.connection) != (serving.process, serving.connection):
        # Scope and identity were shown to another connection, even one of the same version.
        found.need("reader_changed", *_CAPTURE)

    delivery = receipt.delivery
    at = getattr(delivery, "at", None)
    if delivery is None or not _seconds(at):
        found.need("receipt_missing", *_CAPTURE)
        return
    if getattr(delivery, "attempt", None) != saved.id:
        found.fail("binding_changed")
    if sample is None:
        return
    if _seconds(sample.reader.observed_at) and at >= sample.reader.observed_at:
        found.need("comparison_unbound", *_SAMPLE)  # It cannot have used this receipt.
    # The comparison may be a little older than this handoff, so ask the same checks again
    # for this receipt and the support inventory of the action sample. The first report is
    # made for the second of the capture, where age cannot hide an older release.
    target = sample.assignment.target
    inventories = [] if sample.inventory is None else [sample.inventory]
    try:
        state = report([target], [delivery], now=at, max_age=max_age)["workers"][0]["state"]
        support = report([target], [delivery], now=now, max_age=max_age,
                         inventories=inventories)["evidence"][0]
    except (AttributeError, TypeError, ValueError):
        state, support = "unknown", dict(state="unknown", transport="unknown")
    if state == "stale":
        found.fail("runtime_stale")  # An older release or a stale lookup.
    else:
        _runtime(found, state)
    if at > now:
        found.need("receipt_unconfirmed", *_CAPTURE)
    elif now - at > max_age:
        found.need("receipt_expired", *_CAPTURE)
    if support["state"] in ("expired_approval", "pending_reapproval"):
        found.fail("support_stale")
    elif support["state"] != "current" or support["transport"] != "fresh":
        found.need("revision_unknown", "revision")


def _runtime(found, state):
    """A comparison cannot say why a receipt is stale, so there it only counts as a gap."""
    if state in ("incompatible", "disabled"):
        found.fail("runtime_incompatible" if state == "incompatible" else "memory_disabled")
    elif state != "current":
        found.need("receipt_unconfirmed", *_CAPTURE)


def _compared(found, judged):
    """Sort every check into passed, failed or missing. Failures are kept apart from gaps."""
    if "reason" in judged:
        if judged["reason"] == "binding_changed":
            found.fail("binding_changed")
        elif judged["reason"] in _UNJOINED:
            found.need(judged["reason"], *_SAMPLE)
        else:
            found.need("comparison_missing", *_SAMPLE)
        return
    changes, before, after = judged["changes"], judged["preflight"], judged["action"]
    if changes["approvals"] == "changed":
        found.fail("approval_changed")  # A reapproval after the briefing needs a new packet.
    session = [changes[name] for name in ("process", "connection", "selection", "image")]
    switched = "changed" in session
    if switched:
        found.need("reader_changed", *_CAPTURE)
    if any(value not in ("same", "changed") for value in session[:2]):
        found.need("session_unknown", "session")
    if any(value not in ("same", "changed") for value in session[2:]):
        found.need("image_unknown", "image")
    # After a switch the earlier sample describes another reader, so only its data counts.
    for row, attached in ((after, True), (before, not switched)):
        for name, reason in (("served", "revision_stale"), ("data", "support_stale")):
            if row[name] == "stale":
                found.fail(reason)
            elif row[name] != "current":
                found.need("revision_unknown", "revision")
        _runtime(found, row["runtime"])
        if not attached:
            continue
        if row["image"] == "stale":
            found.fail("image_unselected")
        elif row["image"] != "current":
            found.need("image_unknown", "image")
        for name in ("probe", "capability"):
            if row[name] == "unsupported":
                found.fail("command_unsupported")
            elif row[name] != "supported":
                found.need("image_unknown", "image")
    if changes["revision"] == "changed":
        found.fail("revision_changed")
    if any(changes[name] not in ("same", "changed") for name in ("revision", "approvals")):
        found.need("revision_unknown", "revision")


def _decide(saved, state, reason, reads=()):
    kept = tuple(pair for pair in saved.untrusted if pair[0] not in _EVIDENCE)
    notice = {Use.REFRESH: INCOMPLETE, Use.REJECTED: REJECTED}.get(state)
    if notice:
        kept += ((NOTICE, notice),)
    return Decision(state, reason, tuple(read for read in READS if read in reads),
                    replace(saved, untrusted=kept))


def consume(saved: Request, *, receipt: Optional[Receipt], comparison, action,
            serving: Serving, now: int, max_age: int) -> Decision:
    """Check one saved assignment at one handoff. Every argument is private to the launcher.

    `comparison` is the result of `compare_use` and `action` the action sample it judged. Pass
    None for what is missing and `WITHHELD` for a sample that access rules kept back.
    """
    if not isinstance(saved, Request):
        raise ValueError("expected the saved assignment")
    if not _seconds(now) or not _seconds(max_age):
        raise ValueError("expected nonnegative seconds")
    denied = _access(serving, comparison, action)
    if denied:
        return _decide(saved, Use.WITHHELD, denied)

    found = _Found()
    sample = action if _sampled(action) else None
    _reviewed(found, saved, sample, now)
    judged = comparison if _judged(comparison) else None
    if sample is None or judged is None:
        found.need("comparison_missing", *_SAMPLE)
    if sample is not None:
        _bound(found, saved, sample, serving, now, max_age)
    _delivered(found, saved, receipt, sample, serving, now, max_age)
    if judged is not None:
        _compared(found, judged)
        if judged["continuity"] != "confirmed" and not (found.failed or found.missing):
            found.need("comparison_missing", *_SAMPLE)  # It contradicts its own checks.

    if found.failed:
        return _decide(saved, Use.REJECTED, found.failed[0])
    if found.missing:
        return _decide(saved, Use.REFRESH, found.missing[0], found.reads)
    return Decision(Use.ACTIONABLE, "confirmed", (), saved)
