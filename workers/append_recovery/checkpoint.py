"""Optional one-shot delivery and read-only reconciliation across processes."""
import asyncio
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3

from integrations.exograph.append import Approval, Coordinator, Record

from . import Attempt, Decision, Handoff, _prefix


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def _fields(record):
    return record.attempt, record.evidence, record.author, record.content


def _history(records):
    return _digest([_fields(item) for item in records])


class Checkpoint:
    """Use a private sibling of the coordinator journal for immutable baselines."""

    def __init__(self, client: Handoff, owner: str, owns):
        self.client = client
        self.owner, self.owns = owner, owns
        self.ledger = Path(client.ledger).absolute()
        self.path = self.ledger.with_name(self.ledger.name + ".recovery.sqlite")

    def _check(self):
        if (type(self.owner) is not str or not self.owner.strip()
                or self.owns(self.owner, self.client.repository, self.client.issue) is not True):
            raise PermissionError

    def _lookup(self, attempt_id):
        self._check()
        approval = self.client.lookup(attempt_id)
        self._check()
        return approval

    def _authorize(self, destination, record):
        approval = self._lookup(record.attempt)
        if (type(approval) is not Approval or approval.approved is not True
                or approval != Approval(destination, record, True)):
            raise PermissionError

    def _binding(self, destination, record, expected, history):
        # Fail closed on a missing/replaced journal before Coordinator can create one.
        journal = self.ledger.stat()
        if not journal.st_size:
            raise ValueError
        return _digest(["v1", journal.st_dev, journal.st_ino, self.client.scope,
                        destination.vault, destination.path, _fields(record), expected, history])

    def send_once(self, attempt: Attempt) -> str:
        """Initial delivery only. Publish before crossing the tool write boundary."""
        client = self.client
        delivery = _FirstDelivery(self, attempt)
        return Handoff(self.ledger, client.repository, client.issue, self._lookup,
                       delivery, scope=client.scope).send_once(attempt)

    def restore(self, attempt_id: str, evidence_id: str) -> Decision:
        """Reconcile under current policy without exporting the record or authority."""
        hold = Decision("hold")
        if not all(type(value) is str and value.strip() for value in (attempt_id, evidence_id)):
            return hold
        try:
            approval = self._lookup(attempt_id)
            if (type(approval) is not Approval or approval.approved is not True
                    or type(approval.record) is not Record
                    or approval.record.attempt != attempt_id
                    or approval.record.evidence != evidence_id):
                return hold
            record = approval.record
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute(
                    "SELECT expected, history, binding FROM baselines WHERE attempt = ?",
                    (attempt_id,)).fetchone()
            if row is None:
                return hold
            expected, history, binding = row
            if (type(expected) is not str or not expected.strip()
                    or binding != self._binding(approval.destination, record, expected, history)):
                return hold

            probe = _Probe(self, approval, expected, history)
            client = self.client
            coordinator = Coordinator(self.ledger, client.repository, self._lookup, probe)
            status = coordinator.commit("team", client.issue, record)
            self._authorize(approval.destination, record)
            if status == "verified":
                return Decision("already_recorded")
            if status == "review" and probe.retryable:
                return Decision("retry_original", expected)
        except (Exception, asyncio.CancelledError):
            # Missing, incomplete and inaccessible data are all unknown.
            pass
        return hold


class _FirstDelivery:
    def __init__(self, checkpoint, attempt):
        self.checkpoint = checkpoint
        self.attempt = attempt

    def read(self, destination):
        self.checkpoint._check()
        return self.checkpoint.client.tool.read(destination)

    def append(self, destination, record, *, expected):
        # Handoff has checked the complete pre-send snapshot under the journal
        # lock. A second delivery cannot replace even an identical baseline.
        checkpoint = self.checkpoint
        history = _history(self.attempt.before.records)
        binding = checkpoint._binding(destination, record, expected, history)
        with closing(sqlite3.connect(checkpoint.path)) as db, db:
            db.execute("PRAGMA synchronous = FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS baselines (
                attempt TEXT PRIMARY KEY, expected TEXT NOT NULL,
                history TEXT NOT NULL, binding TEXT NOT NULL)""")
            db.execute("INSERT INTO baselines VALUES (?, ?, ?, ?)",
                       (record.attempt, expected, history, binding))
        checkpoint._authorize(destination, record)
        checkpoint.client.tool.append(destination, record, expected=expected)


class _Probe:
    """Coordinator tool with a single read and no write capability."""

    def __init__(self, checkpoint, approval, expected, history):
        self.checkpoint = checkpoint
        self.approval, self.expected, self.history = approval, expected, history
        self.used = self.retryable = False

    def read(self, destination):
        if self.used or destination != self.approval.destination:
            raise ValueError
        self.used = True
        self.checkpoint._check()
        fresh = self.checkpoint.client.tool.read(destination)
        record = self.approval.record
        prefix = _prefix(fresh, destination, self.expected, record)
        if _history(prefix) != self.history:
            raise ValueError
        self.checkpoint._authorize(destination, record)
        return fresh

    def append(self, destination, record, *, expected):
        # Only the unverified, unchanged and reauthorized branch reaches here.
        self.retryable = expected == self.expected
