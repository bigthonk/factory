"""Offline proof against an in-memory, conditional append tool."""
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from unittest.mock import Mock, call

from integrations.exograph.append import (
    Approval, ChecksumConflict, Coordinator, Destination, Record, Snapshot,
)

DEST = Destination("team", "repositories/sample/export/issues/7.jsonl")
MISSING = Snapshot(DEST, None, ())
ENTRY = Record("attempt-1", "proof-1", "worker-a", "Keep input order.")
OTHER = Record("attempt-2", "proof-2", "worker-b", "Use JSON Lines.")
APPROVED = Approval(DEST, ENTRY, True)


class Note:
    """One append-only note. Its version number uniquely identifies its contents."""

    def __init__(self):
        self.lock = Lock()
        self.snapshot = MISSING
        self.author = "worker-a"

    def read(self, destination):
        with self.lock:
            if destination != DEST:
                raise PermissionError
            return self.snapshot

    def append(self, destination, record, *, expected):
        with self.lock:
            if destination != DEST or record.author != self.author:
                raise PermissionError
            if expected != self.snapshot.checksum:
                raise ChecksumConflict
            records = self.snapshot.records + (replace(record, author=self.author),)
            self.snapshot = Snapshot(DEST, str(len(records)), records)


class ProcessCrash(BaseException):
    pass


class AppendTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ledger = Path(temp.name) / "journal.sqlite"
        self.note = Note()
        self.tool = Mock(wraps=self.note)
        self.approvals = {ENTRY.attempt: APPROVED}

    def deliver(self, record=ENTRY, vault="team", issue=7):
        coordinator = Coordinator(self.ledger, "sample/export", self.approvals.get, self.tool)
        return coordinator.commit(vault, issue, record)

    def test_scope_and_exact_policy_binding_before_io(self):
        for repo in ("", "../export", "sample/export/nested", "sample/%2e", "a/b\\c"):
            with self.assertRaises(ValueError):
                Coordinator(self.ledger, repo, self.approvals.get, self.tool)
        for vault, issue in (("other", 7), ("team", True), ("team", "../7"), ("team", 8)):
            self.assertEqual(self.deliver(vault=vault, issue=issue), "denied")
        for field in ("author", "content", "attempt", "evidence"):
            self.assertEqual(self.deliver(replace(ENTRY, **{field: "changed"})), "denied")
        for approval in (None, replace(APPROVED, approved=1), replace(APPROVED, approved=False),
                         replace(APPROVED, destination=replace(DEST, vault="other"))):
            self.approvals[ENTRY.attempt] = approval
            self.assertEqual(self.deliver(), "denied")
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.tool.mock_calls, [])

    def test_create_then_redeliver_with_delayed_reads(self):
        self.assertEqual(self.deliver(), "verified")
        self.assertEqual(self.tool.mock_calls, [
            call.read(DEST), call.append(DEST, ENTRY, expected=None), call.read(DEST)])
        self.tool.read.side_effect = [MISSING, TimeoutError(), self.note.snapshot]
        self.assertEqual(self.deliver(), "verified")
        self.tool.append.assert_called_once()
        self.assertEqual(self.note.snapshot.records, (ENTRY,))

    def test_racing_creator(self):
        def competing_append(destination, record, *, expected):
            self.note.author = OTHER.author
            self.note.append(DEST, OTHER, expected=None)
            self.note.author = ENTRY.author
            self.tool.append.side_effect = None
            self.note.append(destination, record, expected=expected)

        self.tool.append.side_effect = competing_append
        self.assertEqual(self.deliver(), "verified")
        self.assertEqual(self.tool.mock_calls, [
            call.read(DEST), call.append(DEST, ENTRY, expected=None), call.read(DEST),
            call.append(DEST, ENTRY, expected="1"), call.read(DEST)])
        self.assertEqual(self.note.snapshot.records, (OTHER, ENTRY))

    def test_existing_note_changes_during_append(self):
        earlier = Record("attempt-0", "proof-0", OTHER.author, "Preserve empty lines.")
        self.note.author = OTHER.author
        self.note.append(DEST, earlier, expected=None)

        def competing_append(destination, record, *, expected):
            self.note.append(DEST, OTHER, expected="1")
            self.note.author = ENTRY.author
            self.tool.append.side_effect = None
            self.note.append(destination, record, expected=expected)

        self.tool.append.side_effect = competing_append
        self.assertEqual(self.deliver(), "verified")
        self.assertEqual(self.tool.mock_calls, [
            call.read(DEST), call.append(DEST, ENTRY, expected="1"), call.read(DEST),
            call.append(DEST, ENTRY, expected="2"), call.read(DEST)])
        self.assertEqual(self.note.snapshot.records, (earlier, OTHER, ENTRY))

    def test_concurrent_local_writers_and_redeliveries(self):
        second = replace(OTHER, author=ENTRY.author)
        self.approvals[second.attempt] = Approval(DEST, second, True)
        start = Barrier(4)

        def run(record):
            start.wait(timeout=5)
            return self.deliver(record)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(run, (ENTRY, second, ENTRY, second)))
        self.assertEqual(results, ["verified"] * 4)
        self.assertCountEqual(self.note.snapshot.records, [ENTRY, second])
        self.assertEqual(self.tool.append.call_count, 2)
        self.assertEqual([c.kwargs["expected"] for c in self.tool.append.call_args_list],
                         [None, "1"])

    def test_durable_intent_and_local_lock_during_remote_call(self):
        observations = []

        def inspect(destination, record, *, expected):
            with closing(sqlite3.connect(self.ledger, timeout=0)) as db:
                observations.extend(db.execute("SELECT attempt, evidence FROM intents"))
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    db.execute("BEGIN IMMEDIATE")
            self.note.append(destination, record, expected=expected)

        self.tool.append.side_effect = inspect
        self.assertEqual(self.deliver(), "verified")
        self.assertEqual(observations, [(ENTRY.attempt, ENTRY.evidence)])

    def test_crash_after_append_and_stale_snapshot_on_restart(self):
        def crash(*args, **kwargs):
            self.note.append(*args, **kwargs)
            raise ProcessCrash

        self.tool.append.side_effect = crash
        with self.assertRaises(ProcessCrash):
            self.deliver()
        self.tool.append.side_effect = None
        self.tool.read.side_effect = [MISSING, self.note.snapshot]
        self.assertEqual(self.deliver(), "verified")
        self.assertEqual(self.note.snapshot.records, (ENTRY,))

    def test_crash_before_append_cannot_rebind_either_id(self):
        self.tool.append.side_effect = ProcessCrash
        with self.assertRaises(ProcessCrash):
            self.deliver()
        self.tool.reset_mock(side_effect=True)
        for field in ("content", "author", "attempt", "evidence"):
            changed = replace(ENTRY, **{field: "new"})
            self.approvals[changed.attempt] = Approval(DEST, changed, True)
            self.assertEqual(self.deliver(changed), "review")
        self.approvals[ENTRY.attempt] = Approval(replace(DEST, path=DEST.path.replace("7", "8")),
                                                 ENTRY, True)
        self.assertEqual(self.deliver(issue=8), "review")
        self.assertEqual(self.tool.mock_calls, [])
        self.approvals[ENTRY.attempt] = APPROVED
        self.assertEqual(self.deliver(), "verified")

    def test_lost_reply_reconciles_before_retry(self):
        def lost_reply(*args, **kwargs):
            self.note.append(*args, **kwargs)
            raise TimeoutError

        self.tool.append.side_effect = lost_reply
        self.tool.read.side_effect = [MISSING, TimeoutError(), Snapshot(DEST, "1", (ENTRY,))]
        self.assertEqual(self.deliver(), "verified")
        self.tool.append.assert_called_once()
        self.assertEqual(self.note.snapshot.records, (ENTRY,))

    def test_timeout_before_effect_reuses_ids(self):
        self.tool.append.side_effect = [TimeoutError(), TimeoutError()]
        self.assertEqual(self.deliver(), "review")
        self.assertEqual(self.tool.mock_calls, [
            call.read(DEST), call.append(DEST, ENTRY, expected=None), call.read(DEST),
            call.append(DEST, ENTRY, expected=None), call.read(DEST), call.read(DEST)])

    def test_original_request_arrives_after_successful_retry(self):
        delayed = []

        def delay(*args, **kwargs):
            delayed.append((args, kwargs))
            self.tool.append.side_effect = None
            raise TimeoutError

        self.tool.append.side_effect = delay
        self.assertEqual(self.deliver(), "verified")
        [(args, kwargs)] = delayed
        with self.assertRaises(ChecksumConflict):
            self.note.append(*args, **kwargs)
        self.assertEqual(self.note.snapshot.records, (ENTRY,))

    def test_no_success_from_ack_or_indefinite_conflict(self):
        self.tool.append.return_value = None
        self.assertEqual(self.deliver(), "review")
        self.assertEqual(self.tool.append.call_count, 1)
        self.assertEqual(self.tool.read.call_count, 4)
        self.tool.reset_mock()
        self.tool.append.side_effect = ChecksumConflict
        self.assertEqual(self.deliver(), "review")
        self.assertEqual(self.tool.append.call_count, 2)
        self.assertEqual(self.tool.read.call_count, 4)

    def test_revocation_on_retry_and_redelivery(self):
        def revoke(*args, **kwargs):
            self.approvals.clear()
            raise ChecksumConflict

        self.tool.append.side_effect = revoke
        self.assertEqual(self.deliver(), "denied")
        self.assertEqual(self.deliver(), "denied")
        self.tool.append.assert_called_once()
        self.assertEqual(self.note.snapshot, MISSING)

    def test_revoked_tool_access(self):
        self.tool.append.side_effect = PermissionError
        self.assertEqual(self.deliver(), "denied")
        self.tool.append.assert_called_once()
        self.tool.append.side_effect = None
        self.tool.read.side_effect = [MISSING, PermissionError()]
        self.assertEqual(self.deliver(), "denied")
        self.assertEqual(self.note.snapshot.records, (ENTRY,))
        self.tool.read.side_effect = None
        self.assertEqual(self.deliver(), "verified")
        self.assertEqual(self.tool.append.call_count, 2)

    def test_malformed_wrong_scope_or_conflicting_snapshots_stop_writes(self):
        for snapshot in (None, replace(MISSING, checksum=" "),
                         replace(MISSING, destination=replace(DEST, path="elsewhere")),
                         replace(MISSING, records=(ENTRY,)), Snapshot(DEST, "1", (None,)),
                         Snapshot(DEST, "2", (ENTRY, ENTRY)),
                         Snapshot(DEST, "1", (replace(ENTRY, attempt="different"),)),
                         Snapshot(DEST, "1", (replace(ENTRY, evidence="different"),))):
            self.tool.read.return_value = snapshot
            self.assertEqual(self.deliver(), "review")
        self.tool.append.assert_not_called()

    def test_post_write_verification_requires_author_and_content(self):
        for field in ("author", "content"):
            wrong = replace(ENTRY, **{field: "different"})
            self.tool.read.side_effect = [MISSING, Snapshot(DEST, "1", (wrong,))]
            self.tool.append.return_value = None
            self.assertEqual(self.deliver(), "review")
        self.assertEqual(self.tool.append.call_count, 2)

    def test_only_ids_binding_and_status_survive(self):
        self.tool.append.side_effect = RuntimeError("synthetic diagnostic")
        self.assertEqual(self.deliver(), "review")
        self.tool.append.side_effect = None
        self.assertEqual(self.deliver(), "verified")
        with closing(sqlite3.connect(self.ledger)) as db:
            [(attempt, evidence, binding)] = db.execute("SELECT * FROM intents")
            self.assertEqual((attempt, evidence), (ENTRY.attempt, ENTRY.evidence))
            self.assertEqual(len(binding), 32)
            self.assertEqual(list(db.execute("SELECT * FROM verified")), [(ENTRY.attempt,)])
        for private in (ENTRY.content, ENTRY.author, DEST.path, "synthetic diagnostic"):
            self.assertNotIn(private.encode(), self.ledger.read_bytes())
