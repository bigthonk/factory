"""Decide at the local handoff whether a worker may still act on the references it was
briefed with.

`consume` takes an explicit reader comparison and the assignment receipt. It contacts nothing,
keeps no clearance between calls and grants no permission. Only a confirmed comparison of the
reader that answers now, with a receipt taken on that same connection, returns the references.
What the briefing fixed stays fixed, whatever is captured or sampled later.
"""
import hashlib
import re
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Optional

from integrations.exograph.preflight.capabilities import Build
from integrations.exograph.runtime_status import Target, report
from integrations.exograph.runtime_status.continuity import WITHHELD, Observation
from integrations.exograph.runtime_status.readers import Assignment, Reader, compare_readers
from integrations.exograph.worker_read.snapshot import note_path
from providers.contract import Request, strict_json
from workers.assignment_evidence import serialize
from workers.assignment_evidence.briefing import FIELD, INCOMPLETE

REJECTED = "Evidence rejected."
NOTICE = "memory_notice"  # Local proposal. The only field this module ever adds.
# In the order a launcher collects them. See the guide for what each one repeats.
READS = ("briefing", "session", "image", "identity", "scope", "revision")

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
    """The assignment receipt. Its first two parts are fixed at the briefing for the life of
    the packet. The other three describe the latest capture of its delivery."""

    digest: Optional[str]      # The recipient's SHA-256 of the whole serialized assignment.
    briefed: object            # The preflight sample taken at the briefing, or None.
    delivery: object           # `capture` with the saved request as `received`, or None.
    process: Optional[str]     # Launch and connection IDs of the reader that answered it.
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
    """What stands in the way. Every check adds to it on its own, so a gap in one input never
    hides a failure that another input already shows. The first failure gives the reason."""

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


def _pins(receipt):
    """The sample of the briefing, and its approvals as (revision, expiry) by record."""
    briefed = receipt.briefed if isinstance(receipt, Receipt) else None
    if not _sampled(briefed):
        return None, None
    approvals = getattr(briefed.inventory, "approvals", None)
    try:
        rows = {item.record_id: (item.revision, item.expires_at) for item in approvals}
    except (AttributeError, TypeError):
        return briefed, None
    if (type(approvals) is not tuple or not rows or len(rows) != len(approvals)
            or not all(_name(row[0]) for row in rows.values())):
        return briefed, None
    return briefed, rows


def _release(value):
    part = "(0|[1-9][0-9]{0,5})"
    found = re.fullmatch(f"v?{part}[.]{part}[.]{part}", value) if type(value) is str else None
    return tuple(map(int, found.groups())) if found else None


def _reviewed(found, saved, target, now):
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
        return
    if now >= scope["expires_at"]:
        found.fail("review_expired")
    if target is not None and scope["repository"] != target.repository:
        found.fail("binding_changed")


def _packet(found, saved, receipt):
    """The saved request must be the bytes the recipient confirmed at the briefing."""
    if type(receipt.digest) is not str or not re.fullmatch("[0-9a-f]{64}", receipt.digest):
        found.need("receipt_missing", "briefing")
        return
    try:
        digest = hashlib.sha256(serialize(saved)).hexdigest()
    except (TypeError, ValueError):
        digest = None  # What cannot be serialized was never delivered.
    if receipt.digest != digest:
        found.fail("packet_changed")


def _pinned(found, saved, briefed, pins, sample, now):
    """Hold every later sample to the assignment, scope and approvals of the briefing."""
    if briefed.assignment.target.attempt != saved.id:
        found.fail("binding_changed")
    if sample is not None and (
            (sample.assignment_id, sample.assignment.target, sample.assignment.command)
            != (briefed.assignment_id, briefed.assignment.target, briefed.assignment.command)):
        found.fail("binding_changed")  # Another job, scope, identity or command.
    if pins is None:
        found.need("receipt_missing", "briefing")
        return
    if any(_seconds(expires) and now >= expires for _, expires in pins.values()):
        found.fail("support_stale")  # Known from the pin alone, whatever else is missing.
    inventory = sample.inventory if sample is not None else None
    if inventory is None or getattr(inventory, "target", None) != sample.assignment.target:
        return
    # A reapproval after the briefing, even of the same revision, needs a new packet.
    if (getattr(inventory, "approvals", None) != briefed.inventory.approvals
            or getattr(inventory, "checksum", None) != briefed.inventory.checksum):
        found.fail("approval_changed")
    heads = getattr(inventory, "revisions", None)
    for record, (revision, _) in pins.items() if type(heads) is tuple else ():
        head = [item for item in heads if getattr(item, "record_id", None) == record]
        if len(head) != 1 or not _name(getattr(head[0], "revision", None)):
            continue
        state = getattr(head[0], "state", None)
        if state == "withdrawn" or (state == "verified" and head[0].revision != revision):
            found.fail("support_stale")


def _mismatch(delivery, target):
    """What a capture shows to be wrong by itself, in the order of the runtime report. It
    needs no other field, so a missing release or time never turns it into a gap."""
    lookup = getattr(getattr(delivery, "lookup", None), "value", None)
    if target.enabled is False or lookup == "disabled":
        return "memory_disabled"
    identity, scope = getattr(delivery, "identity", None), getattr(delivery, "scope", None)
    try:
        expected = target.endpoint, target.vault, note_path(target.repository)
    except (TypeError, ValueError):
        expected = None
    if ((_name(identity) and _name(target.identity) and identity != target.identity)
            or (type(scope) is tuple and expected is not None and scope != expected)):
        return "runtime_incompatible"
    actual = _release(getattr(delivery, "version", None))
    wanted = _release(target.expected_release)
    if actual and wanted and (actual[0] != wanted[0] or actual > wanted):
        return "runtime_incompatible"
    if (actual and wanted and actual < wanted) or lookup == "stale":
        return "runtime_stale"  # An older release or a stale lookup, at any age.
    return None


def _captured(found, saved, receipt, target, sample, serving, now, max_age):
    """The capture must confirm this packet in its scope, on the serving connection."""
    if not _name(receipt.process) or not _name(receipt.connection):
        found.need("receipt_unbound", *_CAPTURE)
    elif (receipt.process, receipt.connection) != (serving.process, serving.connection):
        # Scope and identity were shown to another connection, even one of the same version.
        found.need("reader_changed", *_CAPTURE)
    delivery = receipt.delivery
    if delivery is None:
        found.need("receipt_missing", *_CAPTURE)
        return
    attempt = getattr(delivery, "attempt", None)
    if _name(attempt) and attempt != saved.id:
        found.fail("binding_changed")
    wrong = _mismatch(delivery, target) if target is not None else None
    if wrong:
        found.fail(wrong)
    at = getattr(delivery, "at", None)
    if not _seconds(at):
        found.need("receipt_missing", *_CAPTURE)
        return
    if at > now:
        found.need("receipt_unconfirmed", *_CAPTURE)
    elif now - at > max_age:
        found.need("receipt_expired", *_CAPTURE)
    sampled = sample.reader.observed_at if sample is not None else None
    if _seconds(sampled) and at >= sampled:
        found.need("comparison_unbound", *_SAMPLE)  # It cannot have used this receipt.
    if target is None or wrong:
        return
    # Only the existing report confirms a capture. It is asked for the second of the capture,
    # because the age is already judged above.
    try:
        state = report([target], [delivery], now=at, max_age=max_age)["workers"][0]["state"]
    except (AttributeError, TypeError, ValueError):
        state = "unknown"
    if state == "stale":
        found.fail("runtime_stale")
    else:
        _runtime(found, state)


def _runtime(found, state):
    """A comparison cannot say why a receipt is stale, so there it only counts as a gap."""
    if state in ("incompatible", "disabled"):
        found.fail("runtime_incompatible" if state == "incompatible" else "memory_disabled")
    elif state != "current":
        found.need("receipt_unconfirmed", *_CAPTURE)


def _bound(found, saved, sample, serving, now, max_age):
    """The comparison must have judged this assignment on the reader that answers now."""
    at = sample.reader.observed_at
    if sample.assignment.target.attempt != saved.id:
        found.fail("binding_changed")
    if not _name(serving.process) or not _name(serving.connection):
        found.need("session_unknown", "session")
    elif ((sample.process, sample.connection, sample.reader.image)
          != (serving.process, serving.connection, serving.image)):
        # A clearance belongs to one process and connection. A matching version proves nothing.
        found.need("comparison_unbound", *_SAMPLE)
    elif not _seconds(at) or not 0 <= now - at <= max_age:
        found.need("comparison_expired", *_SAMPLE)  # Every handoff needs its own sample.


def _served(sample, pins):
    """What the comparison checks for one sample, here against the pins of the briefing."""
    if type(sample.served) is not tuple:
        return "unknown"
    seen, complete = {}, True
    for entry in sample.served:
        if (type(entry) is not tuple or len(entry) != 2 or not _seconds(entry[0])
                or entry[0] in seen or not _name(entry[1])):
            complete = False
        else:
            seen[entry[0]] = entry[1]
    if any(record in pins and pins[record][0] != revision for record, revision in seen.items()):
        return "stale"  # Known for that record, even if another entry is unreadable.
    return "current" if complete and seen.keys() == pins.keys() else "unknown"


def _observed(found, receipt, sample, pins, now, max_age):
    """Check the action sample on its own, so its failures show without a joined comparison."""
    delivery = receipt.delivery if isinstance(receipt, Receipt) else None
    if not _seconds(getattr(delivery, "at", None)):
        delivery = None  # Already counted as a missing capture.
    inventory = sample.inventory
    if getattr(inventory, "observed_at", None) != sample.reader.observed_at:
        inventory = None  # As in the comparison, both belong to one second.
    try:
        row = compare_readers(
            [sample.assignment], [sample.reader], [] if delivery is None else [delivery],
            inventories=[] if inventory is None else [inventory], now=now,
            max_age=max_age)["assignments"][0]
    except (AttributeError, TypeError, ValueError):
        row = {}
    row = {name: row.get(name, "unknown") for name in _CHECKS}
    # The capture is judged where its age and its release can be told apart, and missing
    # pins are already counted as a gap in the briefing.
    served = "current" if pins is None else _served(sample, pins)
    _checks(found, dict(row, served=served, runtime="current"), True)


def _checks(found, row, attached):
    """Sort one sample's checks into passed, failed or missing."""
    for name, reason in (("served", "revision_stale"), ("data", "support_stale")):
        if row[name] == "stale":
            found.fail(reason)
        elif row[name] != "current":
            found.need("revision_unknown", "revision")
    _runtime(found, row["runtime"])
    if not attached:
        return
    if row["image"] == "stale":
        found.fail("image_unselected")
    elif row["image"] != "current":
        found.need("image_unknown", "image")
    for name in ("probe", "capability"):
        if row[name] == "unsupported":
            found.fail("command_unsupported")
        elif row[name] != "supported":
            found.need("image_unknown", "image")


def _compared(found, judged):
    """Sort every check of the comparison. Failures are kept apart from gaps."""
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
        found.fail("approval_changed")
    session = [changes[name] for name in ("process", "connection", "selection", "image")]
    switched = "changed" in session
    if switched:
        found.need("reader_changed", *_CAPTURE)
    if any(value not in ("same", "changed") for value in session[:2]):
        found.need("session_unknown", "session")
    if any(value not in ("same", "changed") for value in session[2:]):
        found.need("image_unknown", "image")
    _checks(found, after, True)
    # After a switch the earlier sample describes another reader, so only its data counts.
    _checks(found, before, not switched)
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
    judged = comparison if _judged(comparison) else None
    briefed, pins = _pins(receipt)
    # The scope of the briefing counts. A later sample only stands in while that is missing.
    target = (briefed or sample).assignment.target if briefed or sample else None
    _reviewed(found, saved, target, now)
    if not isinstance(receipt, Receipt):
        found.need("receipt_missing", "briefing", *_CAPTURE)
    else:
        _packet(found, saved, receipt)
        if briefed is None:
            found.need("receipt_missing", "briefing")
        else:
            _pinned(found, saved, briefed, pins, sample, now)
    if sample is None or judged is None:
        found.need("comparison_missing", *_SAMPLE)
    if sample is not None:
        _bound(found, saved, sample, serving, now, max_age)
    if isinstance(receipt, Receipt):
        _captured(found, saved, receipt, target, sample, serving, now, max_age)
    if sample is not None:
        _observed(found, receipt, sample, pins, now, max_age)
    if judged is not None:
        _compared(found, judged)
        if judged["continuity"] != "confirmed" and not (found.failed or found.missing):
            found.need("comparison_missing", *_SAMPLE)  # It contradicts its own checks.

    if found.failed:
        return _decide(saved, Use.REJECTED, found.failed[0])
    if found.missing:
        return _decide(saved, Use.REFRESH, found.missing[0], found.reads)
    return Decision(Use.ACTIONABLE, "confirmed", (), saved)
