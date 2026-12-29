"""Decide at the local handoff whether a worker may still act on the references it was
briefed with.

`consume` takes an explicit reader comparison and the assignment receipt. It contacts nothing,
keeps no clearance between calls and grants no permission. Five rules decide.

1. Access is asked first. Without it nothing else is read and nothing is shown.
2. The task gets the saved request only when everything is confirmed. Otherwise it gets the
   original assignment, which never held evidence, with at most one fixed notice.
3. The briefing is fixed: the delivered bytes, the first capture, and the job, target,
   command and approvals of the preflight sample. Later inputs are held to them.
4. An input counts for the second and the reader it names. An action sample older than
   `max_age` is not read. What a sample or a capture says about a reader counts only for the
   reader that answers now. A capture keeps what it shows of that reader's identity, vault
   and release, since a running process keeps them, and loses the rest with age.
5. Every input that counts is checked on its own. A failure it shows outranks any gap, and
   a missing or unreadable value is never taken for a changed one.
"""
import hashlib
import re
from dataclasses import dataclass, field, fields, replace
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
    REJECTED = "rejected"      # A check came back negative. Repeating a read does not help.
    WITHHELD = "withheld"      # Access is withdrawn or unconfirmed. Nothing is shown.


@dataclass(frozen=True, repr=False)
class Briefing:
    """What the launcher recorded when the worker received the packet. Nothing replaces it."""

    digest: Optional[str]  # The recipient's SHA-256 of the whole serialized assignment.
    delivery: object       # `capture` of that first delivery, or None.
    sample: object         # The preflight sample that followed it, or None.


@dataclass(frozen=True, repr=False)
class Receipt:
    """The assignment receipt: the briefing, and the latest capture of the delivery with the
    reader connection that answered it. Until a refresh that is the capture of the briefing."""

    briefing: object
    delivery: object           # `capture` with the saved request as `received`, or None.
    process: Optional[str]     # Launch and connection IDs, as in a sample.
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
    """What stands in the way. The first failure gives the reason, else the first gap."""

    def __init__(self):
        self.failed, self.missing, self.reads = [], [], set()

    def fail(self, reason):
        self.failed.append(reason)

    def need(self, reason, *reads):
        self.missing.append(reason)
        self.reads.update(reads)


@dataclass(frozen=True)
class _Pins:
    """The readable parts of a briefing. None marks a part that is missing or unreadable."""

    digest: Optional[str] = None
    first: object = None              # The first capture.
    sample: Optional[Observation] = None
    checksum: Optional[str] = None    # Of the approved note.
    approvals: Optional[dict] = None  # (revision, approved_at, expires_at) by record.

    @property
    def sampled(self):
        return self.sample.reader.observed_at if self.sample else None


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


def _binding(sample):
    """The job, command and target fields that a sample is bound to, by name."""
    target = sample.assignment.target
    return dict({item.name: getattr(target, item.name) for item in fields(Target)},
                job=sample.assignment_id, command=sample.assignment.command)


def _differs(seen, pinned):
    """Whether two readable values differ. A value that cannot be read differs from nothing."""
    readable = all(_name(value) or type(value) is bool for value in (seen, pinned))
    return readable and seen != pinned


def _release(value):
    part = "(0|[1-9][0-9]{0,5})"
    found = re.fullmatch(f"v?{part}[.]{part}[.]{part}", value) if type(value) is str else None
    return tuple(map(int, found.groups())) if found else None


def _manifest(inventory):
    """The approved note checksum and the approvals of an inventory, each None if unreadable."""
    checksum = getattr(inventory, "checksum", None)
    approvals = getattr(inventory, "approvals", None)
    try:
        rows = {item.record_id: (item.revision, item.approved_at, item.expires_at)
                for item in approvals}
    except (AttributeError, TypeError):
        rows = None
    if (type(approvals) is not tuple or not rows or len(rows) != len(approvals)
            or not all(_seconds(record) and record and _name(revision) and _seconds(start)
                       and _seconds(end) and start < end
                       for record, (revision, start, end) in rows.items())):
        rows = None
    return (checksum if _name(checksum) else None), rows


def _access(serving, receipt, comparison, action):
    """Asked before anything else is read, for now and for every private record that would
    be read. Only a plain False is a withdrawal."""
    briefing = receipt.briefing if isinstance(receipt, Receipt) else None
    briefed = briefing.sample if isinstance(briefing, Briefing) else None
    flags = [serving.authorized if isinstance(serving, Serving) else None]
    for sample in (action, briefed):
        if isinstance(sample, Observation):
            flags.append(getattr(sample.assignment, "authorized", None))
            if sample.inventory is not None:
                flags.append(getattr(sample.inventory, "authorized", None))
    if any(flag is False for flag in flags):
        return "access_withdrawn"
    held = [action, comparison, receipt, briefing, briefed,
            getattr(receipt, "delivery", None), getattr(briefing, "delivery", None)]
    if (any(flag is not True for flag in flags) or any(item is WITHHELD for item in held)
            or (type(comparison) is dict and comparison.get("reason") == "access_unconfirmed")):
        return "access_unconfirmed"
    return None


def _pins(found, receipt):
    """Read the briefing part by part. A part that cannot be read is a gap in the record."""
    briefing = receipt.briefing if isinstance(receipt, Receipt) else None
    if not isinstance(briefing, Briefing):
        found.need("receipt_missing", "briefing")
        return _Pins()
    digest = briefing.digest
    if type(digest) is not str or not re.fullmatch("[0-9a-f]{64}", digest):
        digest = None
    first = briefing.delivery if _seconds(getattr(briefing.delivery, "at", None)) else None
    sample = briefing.sample if _sampled(briefing.sample) else None
    checksum, approvals = _manifest(sample.inventory) if sample else (None, None)
    pins = _Pins(digest, first, sample, checksum, approvals)
    # The preflight sample names what it is bound to and follows the delivery it belongs to.
    if (None in (digest, first, sample, checksum, approvals) or not _seconds(pins.sampled)
            or first.at > pins.sampled
            or not all(_name(value) for name, value in _binding(sample).items()
                       if name not in ("enabled", "local_executable"))):
        found.need("receipt_missing", "briefing")
    return pins


def _fresh(at, pins, now, max_age):
    """Whether an observation is recent enough to be read, and not from before the briefing."""
    return (_seconds(at) and 0 <= now - at <= max_age
            and (not _seconds(pins.sampled) or at >= pins.sampled))


def _packet(found, saved, original, digest, target, now):
    """The saved request must be the bytes the recipient confirmed, the original with the
    two fields `prepare` adds, and carry a review that still runs."""
    if digest is not None:
        try:
            sent = hashlib.sha256(serialize(saved)).hexdigest()
        except (TypeError, ValueError):
            sent = None  # What cannot be serialized was never delivered.
        if digest != sent:
            found.fail("packet_changed")
    kept = len(original.untrusted)
    scope = None
    try:
        added = saved.untrusted[kept:]
        if (replace(saved, untrusted=saved.untrusted[:kept]) == original
                and [label for label, _ in added] == ["memory_brief", "memory_review"]):
            scope = strict_json(added[1][1])
    except (TypeError, ValueError):
        pass
    if (type(scope) is not dict or set(scope) != {"repository", "revision", "expires_at"}
            or not _name(scope["repository"]) or not _name(scope["revision"])
            or not _seconds(scope["expires_at"])):
        found.fail("packet_unsupported")
        return
    if now >= scope["expires_at"]:
        found.fail("review_expired")
    if target is not None and _differs(scope["repository"], target.repository):
        found.fail("binding_changed")


def _labelled(found, saved, target, delivery):
    """Whose delivery a capture is. This holds whichever reader answered it, at any age."""
    names = "worker", "endpoint", "attempt"
    if _differs(getattr(delivery, "attempt", None), saved.id) or any(
            _differs(getattr(delivery, name, None), getattr(target, name, None))
            for name in names):
        found.fail("binding_changed")  # A capture for another worker, endpoint or attempt.


def _matched(found, pins, delivery):
    """A capture that names another note version or other records than the approvals of the
    briefing shows that they are not the approvals of this packet."""
    checksum, records = getattr(delivery, "checksum", None), getattr(delivery, "records", None)
    if _name(checksum) and pins.checksum is not None and checksum != pins.checksum:
        found.fail("approval_changed")
    if (type(records) is tuple and records and all(map(_seconds, records))
            and pins.approvals is not None and set(records) != set(pins.approvals)):
        found.fail("approval_changed")


def _reader(found, target, delivery):
    """What a capture shows to be wrong about the reader that answered it. A process keeps
    its identity, vault and release, so neither age nor a missing field makes this a gap."""
    identity, scope = getattr(delivery, "identity", None), getattr(delivery, "scope", None)
    try:
        expected = target.endpoint, target.vault, note_path(target.repository)
    except (TypeError, ValueError):
        expected = ()
    elsewhere = (type(scope) is tuple and len(scope) == len(expected)
                 and any(_differs(seen, wanted) for seen, wanted in zip(scope, expected)))
    actual = _release(getattr(delivery, "version", None))
    wanted = _release(target.expected_release)
    if (_differs(identity, target.identity) or elsewhere
            or (actual and wanted and (actual[0] != wanted[0] or actual > wanted))):
        found.fail("runtime_incompatible")
    elif actual and wanted and actual < wanted:
        found.fail("runtime_stale")
    else:
        return False
    return True


def _confirmed(found, target, delivery, max_age, reason, *reads):
    """Only the existing report confirms a capture. It is asked for the second of the capture,
    because the age is judged by the caller."""
    try:
        state = report([target], [delivery], now=delivery.at,
                       max_age=max_age)["workers"][0]["state"]
    except (AttributeError, TypeError, ValueError):
        state = "unknown"
    if state in ("incompatible", "disabled", "stale"):
        found.fail(dict(incompatible="runtime_incompatible", disabled="memory_disabled",
                        stale="runtime_stale")[state])
    elif state != "current":
        found.need(reason, *reads)


def _pinned(found, saved, pins, target, now):
    """What the briefing shows by itself, whatever is captured or sampled later."""
    if target is not None:
        if _differs(target.attempt, saved.id):
            found.fail("binding_changed")
        if target.enabled is False:
            found.fail("memory_disabled")
    first = pins.first
    if pins.approvals is not None:
        if any(now >= expires for _, _, expires in pins.approvals.values()):
            found.fail("support_stale")
        if first is not None and any(start > first.at for _, start, _ in pins.approvals.values()):
            found.fail("approval_changed")  # Issued after the worker already had the packet.
    if first is None:
        return
    _labelled(found, saved, target, first)
    _matched(found, pins, first)
    if target is not None and not _reader(found, target, first):
        _confirmed(found, target, first, 0, "receipt_missing", "briefing")


def _captured(found, saved, pins, target, receipt, serving, now, max_age):
    """The latest capture must confirm this packet in its scope on the serving connection.
    Returns it when it has a time that a sample can be joined to."""
    if not isinstance(receipt, Receipt):
        found.need("receipt_missing", *_CAPTURE)
        return None
    delivery = receipt.delivery
    if delivery is not None:
        _labelled(found, saved, target, delivery)
    if not _name(receipt.process) or not _name(receipt.connection):
        found.need("receipt_unbound", *_CAPTURE)
        return None
    if (receipt.process, receipt.connection) != (serving.process, serving.connection):
        # Scope and identity were shown to another connection, even one of the same version.
        # What that capture says about its reader is not about the one that answers now.
        found.need("reader_changed", *_CAPTURE)
        return None
    if delivery is None:
        found.need("receipt_missing", *_CAPTURE)
        return None
    wrong = target is not None and _reader(found, target, delivery)
    at = getattr(delivery, "at", None)
    if not _seconds(at):
        found.need("receipt_missing", *_CAPTURE)
        return None
    if at > now or (pins.first is not None and at < pins.first.at):
        found.need("receipt_unconfirmed", *_CAPTURE)
        return None
    if now - at > max_age:
        found.need("receipt_expired", *_CAPTURE)  # Its lookup and note are no longer read.
        return delivery
    _matched(found, pins, delivery)
    if target is None:
        found.need("receipt_unconfirmed", *_CAPTURE)
    elif not wrong:
        _confirmed(found, target, delivery, max_age, "receipt_unconfirmed", *_CAPTURE)
    return delivery


def _observed(found, saved, pins, sample, now, max_age):
    """What a fresh action sample shows whichever reader it names: its job, scope and
    command, and its support inventory if that is fresh itself, held to the briefing."""
    target = sample.assignment.target
    seen = _binding(sample)
    pinned = _binding(pins.sample) if pins.sample is not None else seen
    if _differs(target.attempt, saved.id) or any(
            _differs(seen[name], pinned[name]) for name in seen):
        found.fail("binding_changed")  # Another job, scope, identity or command.
    elif seen != pinned:
        found.need("unbound_sample", *_SAMPLE)  # A name is missing, which is not a change.
    inventory = sample.inventory
    if (getattr(inventory, "target", None) != target
            or not _fresh(getattr(inventory, "observed_at", None), pins, now, max_age)):
        return
    checksum, approvals = _manifest(inventory)
    # A reapproval after the briefing, even of the same revision, needs a new packet. A
    # manifest that cannot be read is a gap, which the checks of the serving reader report.
    if ((None not in (checksum, pins.checksum) and checksum != pins.checksum)
            or (None not in (approvals, pins.approvals) and approvals != pins.approvals)):
        found.fail("approval_changed")
    heads = getattr(inventory, "revisions", None)
    for record, pin in (pins.approvals or {}).items() if type(heads) is tuple else ():
        head = [item for item in heads if getattr(item, "record_id", None) == record]
        if len(head) != 1 or not _name(getattr(head[0], "revision", None)):
            continue
        state = getattr(head[0], "state", None)
        if state == "withdrawn" or (state == "verified" and head[0].revision != pin[0]):
            found.fail("support_stale")


def _attached(found, sample, serving):
    """Whether the action sample is about the reader that answers now."""
    if not _name(serving.process) or not _name(serving.connection):
        found.need("session_unknown", "session")
    elif ((sample.process, sample.connection, sample.reader.image)
          != (serving.process, serving.connection, serving.image)):
        # A clearance belongs to one process and connection. A matching version proves nothing.
        found.need("comparison_unbound", *_SAMPLE)
    else:
        return True
    return False


def _served(sample, approvals):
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
    if any(record in approvals and approvals[record][0] != revision
           for record, revision in seen.items()):
        return "stale"  # Known for that record, even if another entry is unreadable.
    return "current" if complete and seen.keys() == approvals.keys() else "unknown"


def _answered(found, pins, delivery, sample, now, max_age):
    """Check the sample of the serving reader on its own, so that what it shows does not
    depend on a comparison that could be joined."""
    at = sample.reader.observed_at
    if delivery is not None and delivery.at >= at:
        found.need("comparison_unbound", *_SAMPLE)  # It cannot have used this receipt.
    inventory = sample.inventory
    if (getattr(inventory, "target", None) != sample.assignment.target
            or getattr(inventory, "observed_at", None) != at):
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
    # pins are already a gap in the briefing.
    served = "current" if pins.approvals is None else _served(sample, pins.approvals)
    _checks(found, dict(row, served=served, runtime="current"), True)


def _checks(found, row, attached):
    """Sort one sample's checks into passed, failed or missing."""
    for name, reason in (("served", "revision_stale"), ("data", "support_stale")):
        if row[name] == "stale":
            found.fail(reason)
        elif row[name] != "current":
            found.need("revision_unknown", "revision")
    # A comparison cannot say why a receipt is stale, so there it only counts as a gap.
    if row["runtime"] in ("incompatible", "disabled"):
        found.fail("runtime_incompatible" if row["runtime"] == "incompatible"
                   else "memory_disabled")
    elif row["runtime"] != "current":
        found.need("receipt_unconfirmed", *_CAPTURE)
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
    if judged["continuity"] != "confirmed" and not (found.failed or found.missing):
        found.need("comparison_missing", *_SAMPLE)  # It contradicts its own checks.


def _decide(original, state, reason, reads=()):
    notice = {Use.REFRESH: INCOMPLETE, Use.REJECTED: REJECTED}.get(state)
    request = original
    if notice:
        request = replace(original, untrusted=original.untrusted + ((NOTICE, notice),))
    return Decision(state, reason, tuple(read for read in READS if read in reads), request)


def consume(saved: Request, *, original: Request, receipt: Optional[Receipt], comparison,
            action, serving: Serving, now: int, max_age: int) -> Decision:
    """Check one saved assignment at one handoff. Every argument is private to the launcher.

    `original` is the assignment as it was before `prepare` added the references, kept by
    the launcher. It alone is returned when the references are held back. `comparison` is the
    result of `compare_use` and `action` the action sample it judged. Pass None for what is
    missing and `WITHHELD` for a record that access rules kept back.
    """
    if not isinstance(saved, Request) or not isinstance(original, Request):
        raise ValueError("expected the saved and the original assignment")
    if (type(original.untrusted) is not tuple
            or any(label in _EVIDENCE for label, _ in original.untrusted)):
        raise ValueError("expected the original assignment without evidence")
    if not _seconds(now) or not _seconds(max_age):
        raise ValueError("expected nonnegative seconds")
    denied = _access(serving, receipt, comparison, action)
    if denied:
        return _decide(original, Use.WITHHELD, denied)

    found = _Found()
    pins = _pins(found, receipt)
    sample = action if _sampled(action) else None
    attached = False
    if sample is None:
        found.need("comparison_missing", *_SAMPLE)
    elif not _fresh(sample.reader.observed_at, pins, now, max_age):
        found.need("comparison_expired", *_SAMPLE)  # Every handoff needs its own sample.
        sample = None
    else:
        attached = _attached(found, sample, serving)
    # Without the sample of the briefing, a fresh sample still says which target is meant.
    target = None
    if pins.sample is not None or sample is not None:
        target = (pins.sample or sample).assignment.target

    _packet(found, saved, original, pins.digest, target, now)
    if sample is not None:
        _observed(found, saved, pins, sample, now, max_age)
    _pinned(found, saved, pins, target, now)
    delivery = _captured(found, saved, pins, target, receipt, serving, now, max_age)
    if attached:
        _answered(found, pins, delivery, sample, now, max_age)
        if _judged(comparison):
            _compared(found, comparison)
        else:
            found.need("comparison_missing", *_SAMPLE)

    if found.failed:
        return _decide(original, Use.REJECTED, found.failed[0])
    if found.missing:
        return _decide(original, Use.REFRESH, found.missing[0], found.reads)
    return Decision(Use.ACTIONABLE, "confirmed", (), saved)
