"""Coordinate conditional appends to a synthetic team handoff note."""
import asyncio
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Protocol, Tuple


@dataclass(frozen=True)
class Destination:
    vault: str
    path: str


@dataclass(frozen=True)
class Record:
    attempt: str
    evidence: str
    author: str
    content: str = field(repr=False)


@dataclass(frozen=True)
class Approval:
    destination: Destination
    record: Record
    approved: bool


@dataclass(frozen=True)
class Snapshot:
    destination: Destination
    checksum: Optional[str]  # None only for an absent note
    records: Tuple[Record, ...]


class ChecksumConflict(Exception):
    """The note changed before the conditional append."""


class Tool(Protocol):
    def read(self, destination: Destination) -> Snapshot:
        """Return a complete version with tool-attributed authors."""
        ...

    def append(self, destination: Destination, record: Record, *,
               expected: Optional[str]) -> None:
        """Atomically append if checksum matches, or create if expected is None."""
        ...


def _identifier(value):
    return type(value) is str and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value) is not None


def _valid(record):
    return (type(record) is Record and _identifier(record.attempt)
            and _identifier(record.evidence) and _identifier(record.author)
            and type(record.content) is str and bool(record.content.strip()))


def _matches(value, destination):
    return (type(value) is Destination and type(value.vault) is str
            and type(value.path) is str and value == destination)


def _reconcile(snapshot, destination, record):
    """Return True for one exact match, False for absence. Reject ambiguity."""
    if type(snapshot) is not Snapshot or not _matches(snapshot.destination, destination):
        raise ValueError
    if type(snapshot.records) is not tuple or not all(map(_valid, snapshot.records)):
        raise ValueError
    if snapshot.checksum is None:
        if snapshot.records:
            raise ValueError
    elif type(snapshot.checksum) is not str or not snapshot.checksum.strip():
        raise ValueError

    matches = [item for item in snapshot.records
               if item.attempt == record.attempt or item.evidence == record.evidence]
    if matches and matches != [record]:
        raise ValueError
    return bool(matches)


def _reserve(db, destination, record):
    """Commit the immutable ID binding before any possible remote effect."""
    binding = hashlib.sha256(json.dumps([
        destination.vault, destination.path, record.author, record.content
    ], ensure_ascii=False).encode("utf-8")).digest()
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS intents (
            attempt TEXT PRIMARY KEY, evidence TEXT UNIQUE, binding BLOB)""")
        db.execute("CREATE TABLE IF NOT EXISTS verified (attempt TEXT PRIMARY KEY)")
        db.execute("INSERT OR IGNORE INTO intents VALUES (?, ?, ?)",
                   (record.attempt, record.evidence, binding))
        row = db.execute("SELECT evidence, binding FROM intents WHERE attempt = ?",
                         (record.attempt,)).fetchone()
        if row != (record.evidence, binding):
            raise ValueError


class Coordinator:
    def __init__(self, ledger: Path, repository: str,
                 lookup: Callable[[str], Optional[Approval]], tool: Tool):
        slug = r"[a-z0-9][a-z0-9_-]{0,62}"
        if type(repository) is not str or not re.fullmatch(f"{slug}/{slug}", repository):
            raise ValueError("expected a repository slug")
        self.ledger = Path(ledger).absolute()
        self.repository = repository
        self.lookup = lookup
        self.tool = tool

    def _authorize(self, destination, record):
        approval = self.lookup(record.attempt)
        if not (type(approval) is Approval and approval.approved is True
                and _matches(approval.destination, destination)
                and _valid(approval.record) and approval.record == record):
            raise PermissionError

    def commit(self, vault: str, issue: int, record: Record) -> str:
        """Return verified, denied or review. No result confers authority."""
        if (type(vault) is not str or vault != "team" or type(issue) is not int
                or not 1 <= issue <= 2**63 - 1 or not _valid(record)):
            return "denied"
        destination = Destination(vault, f"repositories/{self.repository}/issues/{issue}.jsonl")
        try:
            self._authorize(destination, record)
            with closing(sqlite3.connect(self.ledger)) as db:
                db.execute("PRAGMA synchronous = FULL")
                _reserve(db, destination, record)
                # Hold the database writer lock across the entire read/append/
                # verify sequence, including retries, even across processes.
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    self._authorize(destination, record)
                    return self._deliver(db, destination, record)
        except PermissionError:
            return "denied"
        except (Exception, asyncio.CancelledError):
            # Adapter and storage diagnostics may contain unauthorized details.
            return "review"

    def _deliver(self, db, destination, record):
        verified = db.execute("SELECT 1 FROM verified WHERE attempt = ?",
                              (record.attempt,)).fetchone()
        writes_left = 0 if verified else 2
        for reads_left in range(4, 0, -1):
            try:
                snapshot = self.tool.read(destination)
            except (TimeoutError, ConnectionError):
                continue
            if _reconcile(snapshot, destination, record):
                db.execute("INSERT OR IGNORE INTO verified VALUES (?)", (record.attempt,))
                return "verified"
            if writes_left == 0 or reads_left == 1:
                continue

            self._authorize(destination, record)
            writes_left -= 1
            try:
                self.tool.append(destination, record, expected=snapshot.checksum)
            except PermissionError:
                raise
            except (ChecksumConflict, TimeoutError, ConnectionError):
                # Even a delayed request must still pass the atomic comparison.
                # Never repeat it without reconciling a complete snapshot first.
                continue
            except Exception:
                # Unknown outcome. Restrict recovery to reads for this delivery.
                pass
            writes_left = 0
        return "review"
