"""Offline worker attempts sharing a local SQLite database and a fake clock."""

import errno
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from uuid import uuid4


LEASE_MINUTES = 5
MAX_RETRIES = 2


@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    workspace: Path


class Leases:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS clock (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                minute INTEGER NOT NULL CHECK (typeof(minute) = 'integer')
            )""")
            db.execute("INSERT OR IGNORE INTO clock VALUES (1, 0)")
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                attempt_id TEXT PRIMARY KEY,
                issue TEXT NOT NULL,
                retry INTEGER NOT NULL,
                expires INTEGER NOT NULL CHECK (typeof(expires) = 'integer'),
                state TEXT NOT NULL,
                UNIQUE (issue, retry)
            )""")

    @contextmanager
    def _transaction(self):
        # Lock before reading eligibility, including across independent clients.
        with closing(sqlite3.connect(self.root / "leases.sqlite")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def advance(self, minutes: int) -> None:
        """Move the shared clock forward and fence expired attempts atomically."""
        if type(minutes) is not int or minutes < 0:
            raise ValueError("expected nonnegative whole minutes")
        with self._transaction() as db:
            db.execute("UPDATE clock SET minute = minute + ?", (minutes,))
            db.execute(
                """UPDATE attempts SET state = 'expired'
                   WHERE state = 'active' AND expires <= (SELECT minute FROM clock)"""
            )

    def claim(self, issue: str) -> Optional[Attempt]:
        """Start an issue or retry its expired lease, within the issue budget."""
        if not isinstance(issue, str) or not issue.strip():
            raise ValueError("expected a nonempty issue name")
        with self._transaction() as db:
            previous = db.execute(
                """SELECT retry, state FROM attempts
                   WHERE issue = ? ORDER BY retry DESC LIMIT 1""",
                (issue,),
            ).fetchone()
            retry = 0
            if previous:
                last, state = previous
                if state != "expired" or last >= MAX_RETRIES:
                    return None
                retry = last + 1

            attempt_id = uuid4().hex
            workspace = self.root / attempt_id
            db.execute(
                """INSERT INTO attempts (attempt_id, issue, retry, expires, state)
                   SELECT ?, ?, ?, minute + ?, 'active' FROM clock""",
                (attempt_id, issue, retry, LEASE_MINUTES),
            )
            workspace.mkdir()
            return Attempt(attempt_id, workspace)

    def heartbeat(self, attempt_id: str) -> bool:
        with self._transaction() as db:
            return db.execute(
                """UPDATE attempts SET expires = (SELECT minute FROM clock) + ?
                   WHERE attempt_id = ? AND state = 'active'""",
                (LEASE_MINUTES, attempt_id),
            ).rowcount == 1

    def complete(self, attempt_id: str) -> bool:
        return self._finish(attempt_id, "completed")

    def cancel(self, attempt_id: str) -> bool:
        return self._finish(attempt_id, "cancelled")

    def _finish(self, attempt_id: str, state: str) -> bool:
        with self._transaction() as db:
            return db.execute(
                "UPDATE attempts SET state = ? WHERE attempt_id = ? AND state = 'active'",
                (state, attempt_id),
            ).rowcount == 1

    def cleanup(self, attempt_id: str) -> bool:
        """Remove only a known, inactive, empty workspace. Keep its history."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT attempt_id FROM attempts WHERE attempt_id = ? AND state != 'active'",
                (attempt_id,),
            ).fetchone()
            if not row:
                return False
            try:
                # A single rmdir also protects files created during cleanup.
                (self.root / row[0]).rmdir()
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                    return False
                raise
            return True
