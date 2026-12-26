"""End-to-end checks with real loopback HTTP and disposable child homes."""
import json
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from integrations.exograph.client.fixture_server import FixtureServer
from workers.outage_drill import AFTER, BEFORE, LIMITS, NOTE, TTL, Drill


class OutageTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.server = FixtureServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)
        self.server.memory.notes[NOTE] = [BEFORE]
        self.worker = Drill(self.server, Path(directory.name))

    def tearDown(self):
        self.assertEqual(self.server.memory.writes, 0)
        for _, _, _, msg in self.server.seen:
            if msg and msg["method"] == "tools/call":
                self.assertIn(msg["params"]["name"], ("status", "read"))

    def test_drill(self):
        with patch("subprocess.run", wraps=subprocess.run) as launch:
            rows = self.worker.rehearse()
        self.assertEqual(launch.call_count, 6)
        self.assertEqual(sum(row["requests"] for row in rows), len(self.server.seen))
        self.assertTrue(all(row.keys() == rows[0].keys() for row in rows))
        self.assertEqual([r["reason"] for r in rows],
                         ["ok", "cached", "unavailable", "cooldown", "ok", "duplicate", "disabled"])
        healthy, warm, outage, cooling, recovered, duplicate, disabled = rows
        self.assertEqual(duplicate["launches"], 0)
        self.assertEqual([r["attempt"] for r in rows].count(duplicate["attempt"]), 2)
        self.assertEqual((warm["age"], outage["age"]), (TTL - 1, TTL))
        self.assertEqual((warm["cache"], outage["cache"]), ("warm", "expired"))
        for row in (healthy, warm, outage, cooling, recovered, disabled):
            self.assertEqual((row["launches"], row["build"]), (1, "pass"))
        for row in (warm, cooling, disabled):
            self.assertEqual(row["requests"], 0)
        for row in (outage, cooling, disabled):
            self.assertFalse(row["brief"])
            self.assertIsNone(row["citation"])
        self.assertEqual(outage["requests"], 1)
        self.assertEqual((warm["coverage"], warm["citation"]), ("unknown", "handoff:1"))
        for row, source in ((healthy, "handoff:1"), (recovered, "handoff:2")):
            self.assertGreater(row["requests"], 0)
            self.assertEqual((row["coverage"], row["citation"]), ("complete", source))

    def test_stalled_refresh_cannot_hold_or_relaunch_build(self):
        entered, release = Event(), Event()

        def stall(handler, message):
            entered.set()
            release.wait(4)
            return False

        worker = self.worker
        worker.dispatch("prime")
        worker.now = TTL
        self.server.intercept = stall
        try:
            row = worker.dispatch("slow")
            self.assertTrue(entered.is_set())
            self.assertEqual((row["reason"], row["build"]), ("timeout", "pass"))
            self.assertLess(row["wait_ms"], 1000 * (LIMITS.preflight_seconds + 0.4))
            self.assertEqual(worker.launched[-1].untrusted, ())
            self.assertEqual(worker.dispatch("slow")["launches"], 0)
        finally:
            release.set()
        self.assertEqual([r.id for r in worker.launched], ["prime", "slow"])
        self.assertIsNone(worker.receipt)

    def test_restart_with_malformed_warm_file_and_revoked_reader(self):
        worker = self.worker
        worker.dispatch("prime")
        worker.cache.write_bytes(b'{"untrusted":true,\xff')
        worker.restart()
        self.server.tokens.clear()
        row = worker.dispatch("restart")
        self.assertEqual((row["cache"], row["reason"], row["build"]),
                         ("invalid", "credentials", "pass"))
        self.assertEqual(worker.launched[-1].untrusted, ())
        self.assertIsNone(worker.receipt)
        self.assertEqual(worker.dispatch("prime")["launches"], 0)

    def test_disable_bypasses_warm_cache_and_broker(self):
        worker = self.worker
        worker.dispatch("prime")
        with patch.object(worker, "broker") as broker:
            row = worker.dispatch("off", enabled=False)
            broker.assert_not_called()
        self.assertEqual((row["reason"], row["requests"], row["brief"]), ("disabled", 0, False))
        self.assertIsNone(worker.receipt)
        self.server.memory.notes[NOTE] = [AFTER]
        self.assertEqual(worker.dispatch("on")["citation"], "handoff:2")

    def test_failed_build_stays_failed_without_memory(self):
        del self.server.memory.notes[NOTE]
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, stdout="")):
            row = self.worker.dispatch("broken")
        self.assertEqual((row["reason"], row["build"]), ("not_found", "fail"))

    def test_restart_repairs_cache_only_from_new_lookup(self):
        worker = self.worker
        worker.dispatch("prime")
        worker.cache.write_text("{}", encoding="ascii")
        self.server.memory.notes[NOTE] = [AFTER]
        worker.restart()
        row = worker.dispatch("restart")
        self.assertEqual((row["cache"], row["reason"], row["citation"]),
                         ("invalid", "ok", "handoff:2"))
        self.assertEqual(json.loads(worker.cache.read_bytes())["value"], "JSON Lines")

    def test_new_launcher_ignores_untrusted_file_and_uses_new_home(self):
        self.worker.dispatch("prime")
        self.worker.cache.write_bytes(b"{")
        self.server.memory.notes[NOTE] = [AFTER]
        fresh = Drill(self.server, self.worker.cache.parent)
        self.assertNotEqual(fresh.home, self.worker.home)
        row = fresh.dispatch("fresh")
        self.assertEqual((row["cache"], row["reason"], row["citation"]),
                         ("cold", "ok", "handoff:2"))

    def test_clock_regression_invalidates_even_a_missing_file(self):
        worker = self.worker
        worker.now = 5
        worker.dispatch("prime")
        worker.cache.unlink()
        worker.now = 4
        row = worker.dispatch("earlier")
        self.assertEqual((row["cache"], row["age"], row["reason"]), ("invalid", None, "ok"))

    def test_missing_note_empty_lookup_and_partial_are_distinct(self):
        del self.server.memory.notes[NOTE]
        missing = self.worker.dispatch("missing")
        self.assertEqual((missing["coverage"], missing["reason"]), ("unknown", "not_found"))
        self.server.memory.notes[NOTE] = ["# Empty"]
        empty = self.worker.dispatch("empty")
        self.assertEqual((empty["coverage"], empty["reason"]), ("complete", "no_hits"))
        self.server.memory.notes[NOTE] = [BEFORE, "- factory-v1 incomplete"]
        partial = self.worker.dispatch("partial")
        self.assertEqual((partial["coverage"], partial["reason"]), ("partial", "partial"))
        for row in (missing, empty, partial):
            self.assertFalse(row["brief"])
            self.assertEqual(row["build"], "pass")
        self.assertIsNone(self.worker.receipt)

    def test_lease_rechecked_on_cached_and_disabled_paths(self):
        worker = self.worker
        worker.dispatch("prime")
        for enabled in (True, False):
            row = worker.dispatch("lost", enabled=enabled, owns=lambda attempt: False)
            self.assertEqual((row["reason"], row["launches"]), ("superseded", 0))
        self.assertEqual(len(worker.launched), 1)

    def test_expiry_during_last_lease_check(self):
        worker = self.worker
        worker.dispatch("prime")
        worker.now = TTL - 1

        def check(attempt):
            worker.now = TTL
            return True

        row = worker.dispatch("late", owns=check)
        self.assertEqual((row["reason"], row["build"]), ("expired", "pass"))
        self.assertEqual((row["second"], row["cache"], row["age"]), (TTL, "expired", TTL))
        self.assertEqual(worker.launched[-1].untrusted, ())

    def test_rollback_during_last_lease_check(self):
        worker = self.worker
        worker.now = 5
        worker.dispatch("prime")

        def check(attempt):
            worker.now = 4
            return True

        row = worker.dispatch("rewind", owns=check)
        self.assertEqual((row["second"], row["cache"], row["age"]), (4, "invalid", None))
        self.assertEqual((row["reason"], row["brief"], row["build"]), ("invalid", False, "pass"))
        self.assertIsNone(worker.receipt)

    def test_unknown_ownership_never_launches_or_quotes_the_error(self):
        worker = self.worker

        def failed(attempt):
            raise RuntimeError(worker.reader)

        worker.dispatch("prime")
        for attempt, enabled in (("warm", True), ("off", False), ("cold", True)):
            row = worker.dispatch(attempt, enabled=enabled, owns=failed)
            self.assertEqual((row["reason"], row["launches"]), ("ownership_unknown", 0))
            self.assertFalse(worker.reader in str(row))
        self.assertEqual(len(worker.launched), 1)

    def test_other_vault_cannot_reuse_warm_brief(self):
        worker = self.worker
        worker.dispatch("prime")
        worker.config = replace(worker.config, vault="team/other")
        row = worker.dispatch("other")
        self.assertEqual((row["cache"], row["reason"], row["brief"]), ("invalid", "denied", False))

    def test_only_public_evidence_survives_the_launcher(self):
        worker = self.worker
        self.server.memory.notes[NOTE].append(worker.reader)
        with patch("subprocess.run", wraps=subprocess.run) as launch:
            rows = [worker.dispatch("prime"), worker.dispatch("cached")]
            worker.now = TTL
            with patch.object(worker, "broker", side_effect=RuntimeError(worker.reader)):
                rows.append(worker.dispatch("failure"))
        self.assertEqual([r["reason"] for r in rows], ["ok", "cached", "denied"])
        for invocation in launch.call_args_list:
            self.assertEqual(invocation.kwargs["env"], {"HOME": str(worker.home)})
        exposed = str((rows, launch.call_args_list, worker.launched, worker.cache.read_bytes()))
        for private in (*self.server.tokens.values(), worker.config.secret_ref, self.server.url):
            self.assertFalse(private in exposed)
        self.assertTrue(all(r.permission == "read-only" for r in worker.launched))
        self.assertEqual(worker.launched[-1].untrusted, ())
