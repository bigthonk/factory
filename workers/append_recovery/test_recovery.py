"""Offline regression tests through the real SQLite coordinator and a synthetic note."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call

from integrations.exograph.append import Approval, ChecksumConflict, Record, Snapshot
from integrations.exograph.append.test_append import APPROVED, DEST, ENTRY, Note
from workers.append_recovery import Attempt, Decision, Handoff


SCOPE = "sample/team/worker-a"
PRIOR = replace(ENTRY, attempt="old", evidence="earlier")
BEFORE = Snapshot(DEST, "1", (PRIOR,))
AFTER = Snapshot(DEST, "2", (PRIOR, ENTRY))
ATTEMPT = Attempt(SCOPE, BEFORE, ENTRY)
HOLD = Decision("hold")
RETRY = Decision("retry_original", BEFORE.checksum)
SAVED = Decision("already_recorded")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ledger = Path(folder.name) / "journal.sqlite"
        self.approvals = {ENTRY.attempt: APPROVED}
        self.note = Note()
        self.note.snapshot = BEFORE
        self.tool = Mock(wraps=self.note)
        self.client = self.open()

    def open(self):
        return Handoff(self.ledger, "sample/export", 7, self.approvals.get,
                       self.tool, scope=SCOPE)

    def test_prior_identical_content_is_not_proof(self):
        self.assertEqual(self.client.recover(ATTEMPT), RETRY)
        self.assertEqual(self.tool.mock_calls, [call.read(DEST)])
        self.assertEqual(self.note.snapshot, BEFORE)

    def test_dropped_request_then_explicit_retry(self):
        self.tool.append.side_effect = TimeoutError
        self.assertEqual(self.client.send_once(ATTEMPT), "review")
        self.assertEqual(self.tool.mock_calls, [
            call.read(DEST), call.append(DEST, ENTRY, expected="1")])
        self.assertEqual(self.open().recover(ATTEMPT), RETRY)
        self.tool.append.side_effect = None
        self.assertEqual(self.open().send_once(ATTEMPT), "verified")
        self.assertEqual(self.tool.append.call_args_list, [call(DEST, ENTRY, expected="1")] * 2)
        self.assertEqual(self.note.snapshot, AFTER)

    def test_lost_reply_and_stale_redelivery_after_verification(self):
        def lose(*args, **kwargs):
            self.note.append(*args, **kwargs)
            raise ConnectionError

        self.tool.append.side_effect = lose
        self.assertEqual(self.client.send_once(ATTEMPT), "review")
        self.assertEqual(self.open().recover(ATTEMPT), SAVED)
        self.tool.read.return_value = BEFORE
        self.assertEqual(self.open().recover(ATTEMPT), HOLD)
        self.tool.append.assert_called_once()
        self.assertEqual(self.note.snapshot, AFTER)

    def test_stale_retry_advice_cannot_duplicate_a_late_arrival(self):
        self.assertEqual(self.client.recover(ATTEMPT), RETRY)
        self.note.append(DEST, ENTRY, expected="1")
        self.tool.read.return_value = BEFORE
        self.assertEqual(self.client.send_once(ATTEMPT), "review")
        self.tool.append.assert_called_once_with(DEST, ENTRY, expected="1")
        self.tool.read.return_value = AFTER
        self.assertEqual(self.client.recover(ATTEMPT), SAVED)
        self.assertEqual(self.note.snapshot, AFTER)

    def test_competitor_between_read_and_append_never_refreshes(self):
        other = replace(ENTRY, attempt="other", evidence="other", author="worker-b")

        def race(*args, **kwargs):
            self.note.snapshot = Snapshot(DEST, "2", (PRIOR, other))
            raise ChecksumConflict

        self.tool.append.side_effect = race
        self.assertEqual(self.client.send_once(ATTEMPT), "review")
        self.assertEqual(self.client.recover(ATTEMPT), HOLD)
        self.assertEqual(self.client.send_once(ATTEMPT), "review")
        self.tool.append.assert_called_once_with(DEST, ENTRY, expected="1")

    def test_ambiguous_or_conflicting_evidence(self):
        for suffix in [
            (), (ENTRY, ENTRY), (replace(ENTRY, author="worker-b"),),
            (replace(ENTRY, content="Different"),), (replace(ENTRY, evidence="other"),),
            (replace(ENTRY, attempt="other"),), (replace(PRIOR, evidence="unrelated"),),
            (ENTRY, replace(ENTRY, attempt="another", evidence="another")),
        ]:
            with self.subTest(suffix=suffix):
                self.note.snapshot = Snapshot(DEST, "2", BEFORE.records + suffix)
                self.assertEqual(self.client.recover(ATTEMPT), HOLD)
        self.tool.append.assert_not_called()

    def test_inconsistent_or_unavailable_fresh_read(self):
        for value in [None, Snapshot(DEST, None, ()), replace(BEFORE, checksum=" "),
                      replace(BEFORE, records=[]), replace(BEFORE, records=(None,)),
                      replace(BEFORE, records=(PRIOR,) * 10001),
                      replace(AFTER, checksum="1"), replace(AFTER, records=(ENTRY,)),
                      replace(AFTER, records=(ENTRY, PRIOR)),
                      replace(AFTER, destination=replace(DEST, vault="other")),
                      replace(AFTER, destination=replace(DEST, path="other"))]:
            with self.subTest(value=type(value)):
                self.tool.read.return_value = value
                self.assertEqual(self.client.recover(ATTEMPT), HOLD)
        self.tool.append.assert_not_called()

    def test_unknown_read_is_bounded_and_diagnostics_are_hidden(self):
        for error in (PermissionError, TimeoutError, ConnectionError, ValueError):
            self.tool.reset_mock()
            self.tool.read.side_effect = error("synthetic diagnostic")
            result = self.client.recover(ATTEMPT)
            self.assertEqual(result, HOLD)
            self.assertEqual(self.tool.mock_calls, [call.read(DEST)])
            self.assertNotIn("diagnostic", repr(result))
        self.assertNotIn(ENTRY.content, repr(ATTEMPT))

    def test_missing_or_conflicting_pre_send_evidence(self):
        for value in [None, Snapshot(DEST, None, ()), replace(BEFORE, checksum=""),
                      replace(BEFORE, destination=replace(DEST, path="elsewhere")),
                      replace(BEFORE, records=(ENTRY,)),
                      replace(BEFORE, records=(replace(PRIOR, attempt=ENTRY.attempt),)),
                      replace(BEFORE, records=(replace(PRIOR, evidence=ENTRY.evidence),))]:
            self.assertEqual(self.client.recover(replace(ATTEMPT, before=value)), HOLD)
        self.assertEqual(self.tool.mock_calls, [])

    def test_missing_approval_wrong_scope_and_wrong_attempt_do_no_io(self):
        for attempt in (None, replace(ATTEMPT, scope="elsewhere"),
                        replace(ATTEMPT, record=replace(ENTRY, content="changed")),
                        replace(ATTEMPT, record=Record("", "", "", ""))):
            self.assertEqual(self.client.recover(attempt), HOLD)
        self.approvals.clear()
        self.assertEqual(self.client.recover(ATTEMPT), HOLD)
        self.assertEqual(self.tool.mock_calls, [])

    def test_withdrawal_during_read_prevents_retry(self):
        def withdraw(destination):
            self.approvals.clear()
            return BEFORE

        self.tool.read.side_effect = withdraw
        self.assertEqual(self.client.recover(ATTEMPT), HOLD)
        self.assertEqual(self.client.send_once(ATTEMPT), "denied")
        self.tool.append.assert_not_called()

    def test_rebinding_approved_content_fails_journal_check(self):
        self.assertEqual(self.client.recover(ATTEMPT), RETRY)
        other = replace(ENTRY, content="different")
        self.approvals[ENTRY.attempt] = Approval(DEST, other, True)
        self.assertEqual(self.open().recover(replace(ATTEMPT, record=other)), HOLD)
        self.assertEqual(self.tool.mock_calls, [call.read(DEST)])

    def test_unverified_acknowledgement_never_authorizes_a_second_send(self):
        self.tool.append.return_value = None
        self.assertEqual(self.client.send_once(ATTEMPT), "review")
        self.assertEqual(self.tool.mock_calls, [
            call.read(DEST), call.append(DEST, ENTRY, expected="1"), call.read(DEST)])
