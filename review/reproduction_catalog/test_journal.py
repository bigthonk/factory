"""Synthetic B1 model. All writes stay inside a fresh disposable directory."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from review.reproduction_catalog.plan import FIXTURES, JOURNAL_TEST


def finish(db, attempt, *, guarded):
    with db:
        updated = db.execute("UPDATE attempts SET done = 1 WHERE id = ?", (attempt,)).rowcount
    # Model the defect by acknowledging even a write that changed zero rows.
    return (updated == 1 if guarded else True), updated


def observe(fixture, *, guarded):
    with TemporaryDirectory() as home:
        path = Path(home) / "journal.sqlite"
        with closing(sqlite3.connect(path)) as db:
            with db:
                db.execute("CREATE TABLE attempts (id INTEGER PRIMARY KEY, done INTEGER)")
                db.execute("INSERT INTO attempts VALUES (?, 0)", (fixture.attempt,))
            if fixture.delete_before_finish:
                with db:
                    db.execute("DELETE FROM attempts WHERE id = ?", (fixture.attempt,))
            acknowledged, updated = finish(db, fixture.attempt, guarded=guarded)
        with closing(sqlite3.connect(path)) as reopened:
            saved = reopened.execute("SELECT id FROM attempts WHERE done = 1").fetchall()
        return acknowledged, updated, saved


class Persistence(unittest.TestCase):
    def test_deleted_attempt(self):
        fixture = FIXTURES[JOURNAL_TEST]
        self.assertEqual(observe(fixture, guarded=False), (True, 0, []))

    def test_guard_refuses_missing_row(self):
        fixture = FIXTURES[JOURNAL_TEST]
        self.assertEqual(observe(fixture, guarded=True), (False, 0, []))

    def test_ordinary_save(self):
        fixture = FIXTURES[JOURNAL_TEST]._replace(delete_before_finish=False)
        self.assertEqual(observe(fixture, guarded=False), (True, 1, [(1,)]))
