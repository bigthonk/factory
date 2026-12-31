"""Decide at the local handoff whether a worker may still act on the references it was
briefed with.

`consume` takes an explicit reader comparison and the assignment receipt. It contacts nothing,
keeps no clearance between calls and grants no permission. Five rules decide.

1. Access is asked first. Without it nothing else is read and nothing is shown.
2. The task gets the saved request only when everything is confirmed. Otherwise it gets the
   original assignment, which never held evidence, with at most one fixed notice.
3. The briefing is fixed: the delivered bytes, the first capture, and the job, target,
   command and approvals of the preflight sample. It must itself have been a confirmed
   observation, and later inputs are held to it.
4. An input counts for the second and the reader it names. An action sample older than
   `max_age` is not read. What a sample, a capture or a comparison says about a reader
   counts only for the reader that answers now. A capture keeps what it shows of that
   reader's identity, vault and release, since a running process keeps them, and loses the
   rest with age.
5. Every input that counts is checked on its own. A failure it shows outranks any gap, and
   a missing or unreadable value is never taken for a changed one.

Nothing is remembered between calls, so a result holds for one handoff.
"""
import hashlib
import re
from dataclasses import dataclass, field, fields, replace
from enum import Enum
from typing import Optional

from integrations.exograph.preflight import Status
from integrations.exograph.preflight.capabilities import Build
from integrations.exograph.runtime_status import Target, report
from integrations.exograph.runtime_status.continuity import WITHHELD, Observation, compare_use
from integrations.exograph.runtime_status.readers import (
    Assignment, Reader, _valid_build, compare_readers)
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
# A fixed well-formed target. With it the existing reader check judges the image and the
# command of a sample without needing the sample's own target to be named.
_NEUTRAL = Target("worker", "endpoint", "attempt", "repository", "vault", "identity", "0.0.0")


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
    first: object = None              # The first capture, and its second if that is readable.
    first_at: Optional[int] = None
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


def _differs(seen, pinned, readable=None):
    """Whether two readable values differ. A value that cannot be read differs from nothing."""
    readable = readable or _name
    return readable(seen) and readable(pinned) and seen != pinned


def _flag(value):
    return type(value) is bool


def _optional(value):
    return value is None or _name(value)


# How each part of a binding is read. No local executable is a value like any other.
_READ = dict(enabled=_flag, local_executable=_optional)


def _moved(seen, pinned):
    """Whether one binding names another job, command or target than the other."""
    return any(_differs(seen[name], pinned[name], _READ.get(name, _name)) for name in seen)


def _blank(binding):
    """Each binding must be readable even when the two samples agree."""
    return any(not _READ.get(name, _name)(value) for name, value in binding.items())


def _identified(sample):
    return (_name(sample.process) and _name(sample.connection)
            and _valid_build(sample.reader.image))


def _lookup(delivery):
    lookup = getattr(delivery, "lookup", None)
    return lookup.value if isinstance(lookup, Status) else None


def _wellformed(delivery):
    """Whether every field of a capture has the shape that `capture` gives it, and a
    confirmed delivery says what was delivered. Only then is the existing report asked."""
    get = delivery.__dict__.get if hasattr(delivery, "__dict__") else dict().get
    version, identity, scope, lookup = (get(name) for name in ("version", "identity", "scope",
                                                                "lookup"))
    checksum, records, delivered = get("checksum"), get("records"), get("delivered")
    return (all(_name(get(name)) for name in ("worker", "endpoint", "attempt"))
            and _seconds(get("at"))
            and (version is None or (_release(version) and version[0] != "v"))
            and (identity is None or _name(identity))
            and (scope is None or (type(scope) is tuple and len(scope) == 3
                                   and all(map(_name, scope))))
            and (lookup is None or isinstance(lookup, Status))
            and type(delivered) is bool and (checksum is None or _name(checksum))
            and type(records) is tuple and all(_seconds(item) and item for item in records)
            and len(set(records)) == len(records)
            and (not delivered or (lookup is Status.OK and _name(checksum) and bool(records))))


def compare_delivery(before, action, *, delivery, now, max_age):
    """Compare after access is confirmed. Keep malformed captures out of the diagnostic."""
    return compare_use(before, action, receipt=delivery if _wellformed(delivery) else None,
                       now=now, max_age=max_age)


def _own(sample):
    """The support inventory of a sample, if it is for the same target and second."""
    inventory = sample.inventory
    if (getattr(inventory, "target", None) != sample.assignment.target
            or getattr(inventory, "observed_at", None) != sample.reader.observed_at):
        return None
    return inventory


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
    captures = [getattr(receipt, "delivery", None), getattr(briefing, "delivery", None)]
    # A reader that refused a lookup of the receipt withdrew access as plainly.
    if any(flag is False for flag in flags) or any(_lookup(item) == "denied"
                                                     for item in captures):
        return "access_withdrawn"
    held = [action, comparison, receipt, briefing, briefed] + captures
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
    first = briefing.delivery
    first_at = getattr(first, "at", None) if _seconds(getattr(first, "at", None)) else None
    sample = briefing.sample if _sampled(briefing.sample) else None
    # Only the inventory of the sample's own target and second pins anything.
    checksum, approvals = _manifest(_own(sample)) if sample else (None, None)
    pins = _Pins(digest, first, first_at, sample, checksum, approvals)
    # The preflight sample names what it is bound to and follows the delivery it belongs to.
    if (None in (digest, first_at, sample, checksum, approvals) or not _seconds(pins.sampled)
            or first_at > pins.sampled or not _identified(sample) or _blank(_binding(sample))):
        found.need("receipt_missing", "briefing")
    return pins


def _fresh(at, pins, now, max_age):
    """Whether an observation is recent enough to be read, and not from before the briefing."""
    return (_seconds(at) and 0 <= now - at <= max_age
            and (not _seconds(pins.sampled) or at >= pins.sampled))


def _packet(found, saved, original, digest, targets, now):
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
    if any(_differs(scope["repository"], target.repository) for target in targets):
        found.fail("binding_changed")


def _labelled(found, saved, targets, delivery):
    """Whose delivery a capture is. This holds whichever reader answered it, at any age."""
    names = "worker", "endpoint", "attempt"
    if _differs(getattr(delivery, "attempt", None), saved.id) or any(
            _differs(getattr(delivery, name, None), getattr(target, name))
            for name in names for target in targets):
        found.fail("binding_changed")  # A capture for another worker, endpoint or attempt.


def _matched(found, pins, delivery):
    """A capture that names another note version or other records than the approvals of the
    briefing shows that they are not the approvals of this packet."""
    checksum, records = getattr(delivery, "checksum", None), getattr(delivery, "records", None)
    if _name(checksum) and pins.checksum is not None and checksum != pins.checksum:
        found.fail("approval_changed")
    if (type(records) is tuple and records and all(_seconds(item) and item for item in records)
            and pins.approvals is not None and set(records) != set(pins.approvals)):
        found.fail("approval_changed")


def _reader(found, targets, delivery):
    """What a capture shows to be wrong about the reader that answered it. A process keeps
    its identity, vault and release, so neither age nor a missing field makes this a gap.
    It is held to the target of the briefing and to the one of a fresh sample."""
    identity, scope = getattr(delivery, "identity", None), getattr(delivery, "scope", None)
    actual = _release(getattr(delivery, "version", None))
    reasons = []
    for target in targets:
        try:
            expected = target.endpoint, target.vault, note_path(target.repository)
        except (TypeError, ValueError):
            expected = ()
        elsewhere = (type(scope) is tuple and len(scope) == len(expected)
                     and any(_differs(seen, wanted) for seen, wanted in zip(scope, expected)))
        wanted = _release(target.expected_release)
        if (_differs(identity, target.identity) or elsewhere
                or (actual and wanted and (actual[0] != wanted[0] or actual > wanted))):
            reasons.append("runtime_incompatible")
        elif actual and wanted and actual < wanted:
            reasons.append("runtime_stale")
    for reason in sorted(set(reasons)):
        found.fail(reason)
    return bool(reasons)


def _reading(found, sample, approvals):
    """What one sample shows to be wrong about the reader it names: the revisions it served,
    its image and its command. The existing reader check is asked with a neutral target,
    so that this needs neither a named target nor a capture, inventory or time."""
    if approvals is not None and _served(sample, approvals) == "stale":
        found.fail("revision_stale")
    assignment, reader = sample.assignment, sample.reader
    if reader.target != assignment.target or assignment.authorized is not True:
        return  # That observation is not of this assignment.
    try:
        row = compare_readers(
            [replace(assignment, target=_NEUTRAL)],
            [replace(reader, target=_NEUTRAL, observed_at=0)], [], inventories=[], now=0,
            max_age=0)["assignments"][0]
    except (AttributeError, TypeError, ValueError):
        return
    if row.get("image") == "stale":
        found.fail("image_unselected")
    if "unsupported" in (row.get("probe"), row.get("capability")):
        found.fail("command_unsupported")


def _looked(found, delivery):
    """A lookup that itself says that memory is off or behind. This needs no other field."""
    reason = dict(disabled="memory_disabled", stale="runtime_stale").get(_lookup(delivery))
    if reason:
        found.fail(reason)
    return bool(reason)


def _confirmed(found, target, delivery, max_age):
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
        found.need("receipt_unconfirmed", *_CAPTURE)


def _briefed(found, saved, pins, targets, now, max_age):
    """What the briefing shows by itself, whatever is captured or sampled later."""
    first, sample = pins.first, pins.sample
    if sample is not None and _differs(sample.assignment.target.attempt, saved.id):
        found.fail("binding_changed")
    if any(target.enabled is False for target in targets):
        found.fail("memory_disabled")
    identified = sample is not None and _identified(sample)
    if identified:
        _reading(found, sample, pins.approvals)
    inventory = _own(sample) if sample is not None else None
    if pins.approvals is not None:
        _support(found, pins, inventory)
        if any(now >= expires for _, _, expires in pins.approvals.values()):
            found.fail("support_stale")
        if pins.first_at is not None and any(start > pins.first_at
                                             for _, start, _ in pins.approvals.values()):
            found.fail("approval_changed")  # Issued after the worker already had the packet.
    if first is None:
        return
    # What the first capture shows to be wrong needs neither its time nor the sample.
    _labelled(found, saved, targets, first)
    _matched(found, pins, first)
    _reader(found, targets, first)
    _looked(found, first)
    if (sample is None or pins.first_at is None or not _seconds(pins.sampled)
            or pins.first_at > pins.sampled):
        return
    if pins.sampled - pins.first_at > max_age or not _wellformed(first):
        found.need("receipt_missing", "briefing")
        return
    # The briefing was a confirmed observation only if the existing checks pass for the
    # first capture and the preflight sample, judged for the second of that sample. This
    # also rejects an inventory or a reader of another target and an unconfirmed delivery.
    try:
        row = compare_readers(
            [sample.assignment], [sample.reader], [first],
            inventories=[] if inventory is None else [inventory], now=pins.sampled,
            max_age=max_age)["assignments"][0]
    except (AttributeError, TypeError, ValueError):
        row = {}
    row = {name: row.get(name, "unknown") for name in _CHECKS}
    row["served"] = "unknown" if pins.approvals is None else _served(sample, pins.approvals)
    _checks(found, row, reader=identified, record=True)


def _captured(found, saved, pins, targets, receipt, serving, now, max_age):
    """The latest capture must confirm this packet in its scope on the serving connection.
    Returns it when it is of that connection and has a time a sample can be joined to, and
    whether it is fresh as well, so that its lookup still counts."""
    if not isinstance(receipt, Receipt):
        found.need("receipt_missing", *_CAPTURE)
        return None, False
    delivery = receipt.delivery
    if delivery is not None:
        _labelled(found, saved, targets, delivery)
    if not _name(receipt.process) or not _name(receipt.connection):
        found.need("receipt_unbound", *_CAPTURE)
        return None, False
    if (receipt.process, receipt.connection) != (serving.process, serving.connection):
        # Scope and identity were shown to another connection, even one of the same version.
        # What that capture says about its reader is not about the one that answers now.
        found.need("reader_changed", *_CAPTURE)
        return None, False
    if delivery is None:
        found.need("receipt_missing", *_CAPTURE)
        return None, False
    wrong = _reader(found, targets, delivery)
    at = getattr(delivery, "at", None)
    if not _seconds(at):
        found.need("receipt_missing", *_CAPTURE)
        return None, False
    if at > now or (pins.first_at is not None and at < pins.first_at):
        found.need("receipt_unconfirmed", *_CAPTURE)
        return None, False
    if now - at > max_age:
        found.need("receipt_expired", *_CAPTURE)  # Its lookup and note are no longer read.
        return (delivery if _wellformed(delivery) else None), False
    _matched(found, pins, delivery)
    wrong = _looked(found, delivery) or wrong
    if not _wellformed(delivery):
        # A field that cannot be read is a gap. The report is not asked, since it would take
        # an unreadable identity, scope or release for another one.
        found.need("receipt_unconfirmed", *_CAPTURE)
        return None, False
    if not targets:
        found.need("receipt_unconfirmed", *_CAPTURE)
    elif not wrong:
        _confirmed(found, targets[0], delivery, max_age)
    return delivery, True


def _observed(found, saved, pins, sample, now, max_age):
    """What a fresh action sample shows whichever reader it names: its job, scope and
    command, and its support inventory if that is fresh itself, held to the briefing."""
    target = sample.assignment.target
    seen = _binding(sample)
    pinned = _binding(pins.sample) if pins.sample is not None else seen
    if _differs(target.attempt, saved.id) or _moved(seen, pinned):
        found.fail("binding_changed")  # Another job, scope, identity or command.
    elif _blank(seen):
        found.need("unbound_sample", *_SAMPLE)
    # The inventory counts if it is fresh itself and is for this target or the briefed one.
    inventory = sample.inventory
    wanted = [target] + ([pins.sample.assignment.target] if pins.sample is not None else [])
    if (getattr(inventory, "target", None) not in wanted
            or not _fresh(getattr(inventory, "observed_at", None), pins, now, max_age)):
        return
    checksum, approvals = _manifest(inventory)
    # A reapproval after the briefing, even of the same revision, needs a new packet. A
    # manifest that cannot be read is a gap, which the checks of the serving reader report.
    if ((None not in (checksum, pins.checksum) and checksum != pins.checksum)
            or (None not in (approvals, pins.approvals) and approvals != pins.approvals)):
        found.fail("approval_changed")
    _support(found, pins, inventory)


def _support(found, pins, inventory):
    """A readable withdrawal or replacement stands even without a delivery capture."""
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
    elif not _identified(sample):
        found.need("image_unknown", "image")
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
    _reading(found, sample, pins.approvals)
    at = sample.reader.observed_at
    if delivery is not None and delivery.at >= at:
        found.need("comparison_unbound", *_SAMPLE)  # It cannot have used this receipt.
    inventory = _own(sample)  # As in the comparison, both belong to one second.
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
    _checks(found, dict(row, served=served, runtime="current"))


def _checks(found, row, *, reader=True, joined=True, record=False):
    """Sort one sample's checks into passed, failed or missing. `reader` says whether the
    sample is about the serving reader and `joined` whether the capture it was joined with
    is a fresh one of that reader. For the sample of the briefing every gap is a gap in
    that record."""
    def need(reason, *reads):
        found.need(*(("receipt_missing", "briefing") if record else (reason,) + reads))

    if row["served"] == "stale" and reader:
        found.fail("revision_stale")
    elif row["served"] != "current":
        need("revision_unknown", "revision")
    if row["data"] == "stale" and joined:
        found.fail("support_stale")
    elif row["data"] != "current":
        need("revision_unknown", "revision")
    # A comparison cannot say why a receipt is stale, so there it only counts as a gap.
    if row["runtime"] in ("incompatible", "disabled") and joined:
        found.fail("runtime_incompatible" if row["runtime"] == "incompatible"
                   else "memory_disabled")
    elif row["runtime"] == "stale" and record:
        found.fail("runtime_stale")  # The first capture is judged for its own second.
    elif row["runtime"] != "current":
        need("receipt_unconfirmed", *_CAPTURE)
    if not reader:
        return
    if row["image"] == "stale":
        found.fail("image_unselected")
    elif row["image"] != "current":
        need("image_unknown", "image")
    for name in ("probe", "capability"):
        if row[name] == "unsupported":
            found.fail("command_unsupported")
        elif row[name] != "supported":
            need("image_unknown", "image")


def _compared(found, judged, joined, pins, sample):
    """Sort every check of the comparison. Failures are kept apart from gaps. `joined` says
    whether the capture it was computed with is a fresh one of the serving connection. What
    it derived from any other capture is not about the reader that answers now."""
    if "reason" in judged:
        if judged["reason"] == "binding_changed":
            # compare_use compares whole targets, including unreadable values. Any
            # independently readable difference was already checked by _observed.
            if all(not _blank(_binding(item)) for item in (pins.sample, sample)
                   if item is not None):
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
    _checks(found, after, joined=joined)
    # The earlier reader must be identified as the same one to attribute its answers.
    same = not switched and all(changes[key] == "same"
                                for key in ("process", "connection", "image"))
    _checks(found, before, reader=same, joined=joined)
    if changes["revision"] == "changed" and same:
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
    # The target of the briefing comes first. A fresh sample names one as well, and what a
    # capture or the review shows to differ from either is a failure.
    targets = [item.assignment.target for item in (pins.sample, sample) if item is not None]

    _packet(found, saved, original, pins.digest, targets, now)
    if sample is not None:
        _observed(found, saved, pins, sample, now, max_age)
    delivery, joined = _captured(found, saved, pins, targets, receipt, serving, now, max_age)
    _briefed(found, saved, pins, targets, now, max_age)
    if attached:
        _answered(found, pins, delivery, sample, now, max_age)
        if _judged(comparison):
            _compared(found, comparison, joined, pins, sample)
        else:
            found.need("comparison_missing", *_SAMPLE)

    if found.failed:
        return _decide(original, Use.REJECTED, found.failed[0])
    if found.missing:
        return _decide(original, Use.REFRESH, found.missing[0], found.reads)
    return Decision(Use.ACTIONABLE, "confirmed", (), saved)
