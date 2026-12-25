import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from workers.leases import LEASE_MINUTES, MAX_RETRIES, Leases


class LeaseTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.leases = Leases(self.root)

    def race(self):
        start = Barrier(2, timeout=5)

        def claim():
            client = Leases(self.root)
            start.wait()
            return client.claim("A")

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim) for _ in range(2)]
            results = [future.result() for future in futures]
        self.assertEqual(results.count(None), 1)
        return next(attempt for attempt in results if attempt is not None)

    def test_one_winner_on_first_claim_and_reassignment(self):
        old = self.race()
        self.leases.advance(LEASE_MINUTES)
        new = self.race()
        self.assertNotEqual(old.attempt_id, new.attempt_id)
        self.assertNotEqual(old.workspace, new.workspace)
        self.assertCountEqual(
            [path for path in self.root.iterdir() if path.is_dir()],
            [old.workspace, new.workspace],
        )
        self.assertFalse(self.leases.complete(old.attempt_id))
        self.assertFalse(self.leases.cancel(old.attempt_id))
        self.assertFalse(self.leases.heartbeat(old.attempt_id))
        self.assertTrue(self.leases.complete(new.attempt_id))
        self.assertFalse(self.leases.complete(new.attempt_id))
        self.assertIsNone(Leases(self.root).claim("A"))

    def test_restart_preserves_clock_and_heartbeat_deadline(self):
        attempt = self.leases.claim("A")
        self.leases.advance(LEASE_MINUTES - 1)
        self.assertTrue(self.leases.heartbeat(attempt.attempt_id))
        restarted = Leases(self.root)
        restarted.advance(LEASE_MINUTES - 1)
        self.assertIsNone(restarted.claim("A"))
        restarted.advance(1)
        self.assertFalse(restarted.heartbeat(attempt.attempt_id))
        self.assertFalse(restarted.complete(attempt.attempt_id))
        self.assertIsNotNone(restarted.claim("A"))

    def test_cancel_is_terminal_and_scoped_to_one_issue(self):
        first = self.leases.claim("A")
        other = self.leases.claim("B")
        self.assertTrue(self.leases.cancel(first.attempt_id))
        self.assertFalse(self.leases.heartbeat(first.attempt_id))
        self.assertFalse(self.leases.complete(first.attempt_id))
        self.assertTrue(self.leases.complete(other.attempt_id))
        self.leases.advance(LEASE_MINUTES)
        self.assertTrue(self.leases.cleanup(first.attempt_id))
        self.assertIsNone(Leases(self.root).claim("A"))

    def test_restart_and_cleanup_do_not_reset_retry_budget(self):
        for _ in range(1 + MAX_RETRIES):
            attempt = Leases(self.root).claim("A")
            self.assertIsNotNone(attempt)
            self.leases.advance(LEASE_MINUTES)
            self.assertTrue(self.leases.cleanup(attempt.attempt_id))
        self.assertIsNone(Leases(self.root).claim("A"))
        self.assertIsNotNone(self.leases.claim("B"))

    def test_cleanup_preserves_uncommitted_files_and_live_workspaces(self):
        old = self.leases.claim("A")
        draft = old.workspace / ".draft"
        draft.write_bytes(b"unfinished edit")
        self.leases.advance(LEASE_MINUTES)
        restarted = Leases(self.root)
        new = restarted.claim("A")
        self.assertEqual(list(new.workspace.iterdir()), [])
        self.assertFalse(restarted.cleanup(old.attempt_id))
        self.assertEqual(draft.read_bytes(), b"unfinished edit")
        self.assertFalse(restarted.cleanup(new.attempt_id))
        self.assertTrue(new.workspace.is_dir())
        self.assertTrue(restarted.complete(new.attempt_id))
        self.assertTrue(restarted.cleanup(new.attempt_id))
        self.assertFalse(new.workspace.exists())
        self.assertFalse(restarted.cleanup(new.attempt_id))
        self.assertEqual(draft.read_bytes(), b"unfinished edit")

    def test_failed_workspace_creation_does_not_consume_a_claim(self):
        with patch.object(Path, "mkdir", side_effect=OSError):
            with self.assertRaises(OSError):
                self.leases.claim("A")
        self.assertIsNotNone(Leases(self.root).claim("A"))

    def test_reject_invalid_inputs_and_unknown_attempts(self):
        for invalid in (-1, 1.5, True):
            with self.assertRaises(ValueError):
                self.leases.advance(invalid)
        with self.assertRaises(ValueError):
            self.leases.claim("")
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        self.assertFalse(self.leases.cleanup("unrelated"))
        self.assertTrue(unrelated.is_dir())
        self.assertFalse(self.leases.complete("unknown"))
