"""Offline replacement tests with private temporary state and synthetic notes."""
from contextlib import closing
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call

from integrations.exograph.append import Record, Snapshot
from integrations.exograph.append.test_append import APPROVED, DEST, ENTRY, Note
from workers.append_recovery import Handoff
from workers.append_recovery.checkpoint import Checkpoint
from workers.append_recovery.test_recovery import (
    AFTER, ATTEMPT, BEFORE, HOLD, PRIOR, RETRY, SAVED, SCOPE,
)
from workers.leases import LEASE_MINUTES, Leases


IDS = ENTRY.attempt, ENTRY.evidence
REPO = "sample/export"
TASK = "sample/export#7"


def _lost_reply():
    """Separate interpreter. Exit inside append, before any acknowledgement."""
    home = Path.home()
    leases = Leases(home)
    owner = leases.claim(TASK).attempt_id
    (home / "first").write_text(owner)
    note = Note()
    note.snapshot = BEFORE

    def lose(destination, record, *, expected):
        note.append(destination, record, expected=expected)
        with (home / "writes").open("a") as stream:
            stream.write(json.dumps(asdict(note.snapshot.records[-1])) + "\n")
        os._exit(17)

    tool = Mock(wraps=note)
    tool.append.side_effect = lose
    client = Handoff(home / "journal.sqlite", REPO, 7, {ENTRY.attempt: APPROVED}.get,
                     tool, scope=SCOPE)
    Checkpoint(client, owner, lambda key, repo, issue: leases.heartbeat(key)).send_once(ATTEMPT)


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.ledger = self.home / "journal.sqlite"
        self.note = Note()
        self.note.snapshot = BEFORE
        self.tool = Mock(wraps=self.note)
        self.approvals = {ENTRY.attempt: APPROVED}
        self.owns = Mock(return_value=True)

    def open(self, owner="current", *, scope=SCOPE, repository=REPO, issue=7):
        client = Handoff(self.ledger, repository, issue, self.approvals.get, self.tool,
                         scope=scope)
        return Checkpoint(client, owner, self.owns)

    def drop(self):
        self.tool.append.side_effect = TimeoutError
        checkpoint = self.open()
        self.assertEqual(checkpoint.send_once(ATTEMPT), "review")
        self.tool.append.assert_called_once_with(DEST, ENTRY, expected=BEFORE.checksum)
        self.tool.reset_mock(side_effect=True)
        return checkpoint.path

    def test_sender_exits_then_successor_reconciles_twice(self):
        child = subprocess.run([
            sys.executable, "-c",
            "from workers.append_recovery.test_checkpoint import _lost_reply; _lost_reply()",
        ], env={"HOME": str(self.home), "TMPDIR": str(self.home)}, timeout=15)
        self.assertEqual(child.returncode, 17)
        leases = Leases(self.home)
        first = (self.home / "first").read_text()
        leases.advance(LEASE_MINUTES)
        successor = leases.claim(TASK).attempt_id
        unrelated = leases.claim("other").attempt_id
        owners = {successor: TASK, first: TASK, unrelated: "other"}
        self.owns = lambda key, repo, issue: (
            owners[key] == f"{repo}#{issue}" and leases.heartbeat(key))

        writes = self.home / "writes"
        records = tuple(Record(**json.loads(line)) for line in writes.read_text().splitlines())
        self.assertEqual(records, (ENTRY,))
        self.note.snapshot = Snapshot(DEST, "2", BEFORE.records + records)
        self.assertEqual(self.open(first).restore(*IDS), HOLD)
        self.assertEqual(self.open(unrelated).restore(*IDS), HOLD)
        self.assertEqual(self.open(successor, scope=SCOPE + "-renamed").restore(*IDS), HOLD)
        self.assertEqual(self.tool.mock_calls, [])
        for _ in range(2):
            self.assertEqual(self.open(successor).restore(*IDS), SAVED)
        self.assertEqual(self.tool.mock_calls, [call.read(DEST)] * 2)
        self.assertEqual(self.note.snapshot, AFTER)
        self.assertEqual(len(writes.read_text().splitlines()), 1)

    def test_unchanged_then_late_arrival_then_stale_read(self):
        self.drop()
        self.assertEqual(self.open().restore(*IDS), RETRY)
        self.note.snapshot = AFTER
        self.assertEqual(self.open().restore(*IDS), SAVED)
        self.note.snapshot = BEFORE
        self.assertEqual(self.open().restore(*IDS), HOLD)
        self.assertEqual(self.tool.mock_calls, [call.read(DEST)] * 3)

    def test_no_proof_no_read_even_if_note_matches(self):
        self.note.snapshot = AFTER
        self.assertEqual(self.open().restore(*IDS), HOLD)
        self.assertEqual(list(self.home.iterdir()), [])
        self.note.snapshot = BEFORE
        self.drop()
        for ids in [("", IDS[1]), (IDS[0], None), (IDS[0], "wrong"), ("wrong", IDS[1])]:
            self.assertEqual(self.open().restore(*ids), HOLD)
        self.ledger.unlink()
        self.assertEqual(self.open().restore(*IDS), HOLD)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.tool.mock_calls, [])

    def test_requires_current_exact_approval_and_scope(self):
        path = self.drop()
        raw = path.read_bytes()
        for value in [ENTRY.content, PRIOR.attempt, ENTRY.author, ENTRY.evidence, SCOPE]:
            self.assertNotIn(value.encode(), raw)
        for client in [self.open(issue=8), self.open(repository="sample/other"),
                       self.open(scope=SCOPE.upper())]:
            self.assertEqual(client.restore(*IDS), HOLD)
        for approval in [None, replace(APPROVED, approved=False), replace(APPROVED, approved=1),
                         replace(APPROVED, destination=replace(DEST, vault="other")),
                         replace(APPROVED, destination=replace(DEST, path="other")),
                         replace(APPROVED, record=replace(ENTRY, author="peer")),
                         replace(APPROVED, record=replace(ENTRY, content="other")),
                         replace(APPROVED, record=replace(ENTRY, evidence="other"))]:
            self.approvals[ENTRY.attempt] = approval
            self.assertEqual(self.open().restore(*IDS), HOLD)
        self.assertEqual(self.open().restore(ENTRY.attempt, "other"), HOLD)
        self.assertEqual(self.tool.mock_calls, [])

    def test_revocation_during_read_blocks_both_decisions(self):
        self.drop()
        for fresh in (BEFORE, AFTER):
            for change in ("ownership", "approval"):
                self.owns.return_value = True
                self.approvals[ENTRY.attempt] = APPROVED

                def revoke(destination):
                    if change == "ownership":
                        self.owns.return_value = False
                    else:
                        self.approvals.clear()
                    return fresh

                self.tool.read.side_effect = revoke
                self.assertEqual(self.open().restore(*IDS), HOLD)
        self.assertEqual(self.tool.mock_calls, [call.read(DEST)] * 4)

    def test_recheck_prefix_condition_and_attribution(self):
        self.drop()
        for snapshot in [
                None, replace(BEFORE, checksum=None, records=()), replace(AFTER, checksum="1"),
                replace(BEFORE, checksum="2"), replace(AFTER, records=(ENTRY,)),
                replace(AFTER, records=(replace(PRIOR, content="edited"), ENTRY)),
                replace(AFTER, records=(PRIOR, ENTRY, ENTRY)),
                replace(AFTER, records=(PRIOR, replace(ENTRY, author="peer"))),
                replace(AFTER, records=(PRIOR, replace(ENTRY, evidence="other"))),
                replace(AFTER, records=(PRIOR, replace(ENTRY, attempt="other"))),
                replace(AFTER, destination=replace(DEST, vault="other"))]:
            self.tool.read.return_value = snapshot
            self.assertEqual(self.open().restore(*IDS), HOLD)
        self.tool.reset_mock()
        self.tool.read.side_effect = TimeoutError
        self.assertEqual(self.open().restore(*IDS), HOLD)
        self.assertEqual(self.tool.mock_calls, [call.read(DEST)])

    def test_checkpoint_failure_prevents_send(self):
        checkpoint = self.open()
        checkpoint.path.mkdir()
        self.assertEqual(checkpoint.send_once(ATTEMPT), "review")
        self.assertEqual(checkpoint.restore(*IDS), HOLD)
        self.assertEqual(self.tool.mock_calls, [call.read(DEST)])

    def test_unowned_attempt_cannot_create_or_consume_a_checkpoint(self):
        self.owns.return_value = 1
        self.assertEqual(self.open().send_once(ATTEMPT), "denied")
        self.assertEqual(list(self.home.iterdir()), [])
        self.owns.return_value = True
        self.drop()
        self.owns.side_effect = TimeoutError
        self.assertEqual(self.open().restore(*IDS), HOLD)
        self.assertEqual(self.tool.mock_calls, [])

    def test_id_collision_before_send_cannot_publish_proof(self):
        self.note.snapshot = replace(BEFORE, records=(replace(PRIOR, evidence=IDS[1]),))
        checkpoint = self.open()
        attempt = replace(ATTEMPT, before=self.note.snapshot)
        self.assertEqual(checkpoint.send_once(attempt), "review")
        self.assertFalse(checkpoint.path.exists())
        self.assertEqual(checkpoint.restore(*IDS), HOLD)
        self.assertEqual(self.tool.mock_calls, [])

    def test_replay_cannot_rebase_or_resend(self):
        self.drop()
        self.assertEqual(self.open().send_once(ATTEMPT), "review")
        self.note.snapshot = replace(BEFORE, checksum="later")
        self.assertEqual(self.open().send_once(replace(ATTEMPT, before=self.note.snapshot)),
                         "review")
        self.assertEqual(self.open().restore(*IDS), HOLD)
        self.note.snapshot = BEFORE
        self.assertEqual(self.open().restore(*IDS), RETRY)
        self.tool.append.assert_not_called()

    def test_damaged_and_truncated_checkpoint(self):
        path = self.drop()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE baselines SET expected = 'later'")
        self.note.snapshot = replace(BEFORE, checksum="later")
        self.assertEqual(self.open().restore(*IDS), HOLD)
        path.write_bytes(path.read_bytes()[:128])
        self.assertEqual(self.open().restore(*IDS), HOLD)
        self.assertEqual(self.tool.mock_calls, [])
