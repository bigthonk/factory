"""Reconcile one uncertain conditional append through the existing coordinator."""
from dataclasses import dataclass, field
from typing import Optional

from integrations.exograph.append import Coordinator, Destination, Record, Snapshot, Tool


@dataclass(frozen=True)
class Attempt:
    """Retained by the trusted caller before sending, including the physical scope."""
    scope: str
    before: Snapshot = field(repr=False)
    record: Record = field(repr=False)


@dataclass(frozen=True)
class Decision:
    status: str
    expected: Optional[str] = field(default=None, repr=False)


def _complete_shape(snapshot, destination):
    # Coordinator checks the full ID grammar and nonblank content on the
    # returned snapshot. The old records must be an exact prefix of that one.
    return (type(snapshot) is Snapshot
            and type(snapshot.destination) is Destination
            and type(snapshot.destination.vault) is str
            and type(snapshot.destination.path) is str
            and snapshot.destination == destination
            and type(snapshot.checksum) is str and bool(snapshot.checksum.strip())
            and type(snapshot.records) is tuple and len(snapshot.records) <= 10000
            and all(type(item) is Record
                    and all(type(value) is str for value in (
                        item.attempt, item.evidence, item.author, item.content))
                    for item in snapshot.records))


def _prefix(fresh, destination, expected, record):
    """The only possible old records given an unchanged or once-extended note."""
    if not _complete_shape(fresh, destination):
        raise ValueError
    if fresh.checksum == expected:
        return fresh.records
    if fresh.records[-1:] != (record,):
        raise ValueError
    return fresh.records[:-1]


class _Pinned:
    """A single Coordinator.commit, with a smaller I/O budget than the default."""

    def __init__(self, tool, attempt, *, probe):
        self.tool = tool
        self.attempt = attempt
        self.probe = probe
        self.can_read = True
        self.sent = False
        self.retryable = False

    def read(self, destination):
        if not self.can_read:
            raise ValueError
        self.can_read = False
        before, record = self.attempt.before, self.attempt.record
        if not _complete_shape(before, destination) or any(
                old.attempt == record.attempt or old.evidence == record.evidence
                for old in before.records):
            raise ValueError
        fresh = self.tool.read(destination)
        if _prefix(fresh, destination, before.checksum, record) != before.records:
            # Unattributed change, rewritten prefix or more than one addition.
            raise ValueError
        return fresh

    def append(self, destination, record, *, expected):
        before = self.attempt.before
        if (self.sent or destination != before.destination or record != self.attempt.record
                or expected != before.checksum):
            raise PermissionError
        if self.probe:
            # Only reached after validation, journal checks and reauthorization.
            # End the dry run here. No tool write or verification read.
            self.retryable = True
            return
        self.sent = True
        self.tool.append(destination, record, expected=before.checksum)
        # Only a normal return permits a single verification read. Even a
        # retryable timeout leaves the adapter closed for this delivery.
        self.can_read = True


class Handoff:
    """Bind a coordinator to one trusted service, vault, identity and issue."""

    def __init__(self, ledger, repository, issue, lookup, tool: Tool, *, scope: str):
        if type(scope) is not str or not scope.strip():
            raise ValueError("missing scope")
        self.ledger, self.repository, self.issue = ledger, repository, issue
        self.lookup, self.tool, self.scope = lookup, tool, scope

    def _run(self, attempt, *, probe):
        if (type(attempt) is not Attempt or type(attempt.scope) is not str
                or attempt.scope != self.scope):
            return "denied", False
        pinned = _Pinned(self.tool, attempt, probe=probe)
        coordinator = Coordinator(self.ledger, self.repository, self.lookup, pinned)
        status = coordinator.commit("team", self.issue, attempt.record)
        return status, pinned.retryable

    def send_once(self, attempt: Attempt) -> str:
        """Explicit initial send or approved retry. Return the coordinator status."""
        return self._run(attempt, probe=False)[0]

    def recover(self, attempt: Attempt) -> Decision:
        """At most one fresh read. Never send. A decision grants no authority."""
        status, retryable = self._run(attempt, probe=True)
        if status == "verified":
            return Decision("already_recorded")
        if status == "review" and retryable:
            return Decision("retry_original", attempt.before.checksum)
        return Decision("hold")
