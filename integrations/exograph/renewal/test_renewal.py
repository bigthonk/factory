"""Synthetic renewal transitions and fault injection in disposable homes."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from integrations.exograph.client.fixture_server import FixtureServer
from integrations.exograph.renewal import rehearsal, report

EXAMPLE = Path(__file__).with_name("overlap.json")


class Isolated(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name})
        env.start()
        self.addCleanup(env.stop)


class CoverageTests(Isolated):
    def setUp(self):
        super().setUp()
        self.data = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.first, self.next = self.data["credentials"]
        self.receipts = self.data["receipts"]

    def check(self, now, state, loss, warnings=(), **options):
        result = report(self.data, now=now, leads=[60, 300, 60], **options)
        self.assertEqual(result["role"], "reader_custodian")
        self.assertEqual(result["state"], state)
        self.assertEqual(result["loss_at"], loss)
        self.assertEqual(result["remaining"], None if loss is None else loss - now)
        self.assertEqual(result["warnings"], list(warnings))
        return [r["reason"] for r in result["readers"]]

    def test_overlap_and_inclusive_leads(self):
        self.data["credentials"].reverse()
        self.check(100, "covered", 800)
        self.check(400, "covered", 800)
        self.check(500, "warning", 800, [300])
        self.check(740, "warning", 800, [300, 60])
        self.check(800, "uncovered", 800, [300, 60])

    def test_touching_then_one_second_gap_then_recovery(self):
        self.next["starts"] = 400
        self.check(100, "covered", 800)
        self.next["starts"] += 1
        self.check(100, "warning", 400, [300])
        self.check(400, "uncovered", 400, [300, 60])
        self.check(401, "covered", 800)

    def test_revoked_replacement_and_scheduled_revocation(self):
        self.next["revoked"] = 100
        self.assertEqual(self.check(100, "warning", 400, [300]), ["expiry", "revocation"])
        self.check(400, "uncovered", 400, [300, 60])
        self.next["revoked"] = 410
        self.check(400, "warning", 410, [300, 60])

    def test_early_expiry_does_not_bridge_gap_or_extend_inventory(self):
        self.receipts[0]["expires"] = 350
        self.assertEqual(self.check(100, "warning", 290, [300]), ["early_expiry", "expiry"])
        self.check(290, "uncovered", 290, [300, 60])
        self.receipts[1]["expires"] = 980
        self.check(350, "covered", 800)

    def test_broker_maximum_lifetime(self):
        self.receipts[0]["expires"] = 3701
        self.check(100, "uncovered", 100, [300, 60])
        self.check(101, "covered", 800)

    def test_skew_can_break_overlap_or_leave_unknown(self):
        self.data["skew"] = None
        self.assertEqual(self.check(100, "unknown", None), [])
        self.data["skew"] = 25
        self.check(100, "covered", 775)
        self.data["skew"] = 26
        self.check(100, "warning", 374, [300])
        self.check(375, "unknown", None)
        self.check(376, "covered", 774)

    def test_missing_and_negative_results_differ(self):
        self.receipts.pop()
        self.assertIn("missing_receipt", self.check(100, "warning", 400, [300]))
        self.check(400, "unknown", None)
        self.receipts.append(dict(id=2, at=400, result="refused", expires=None))
        self.check(400, "uncovered", 400, [300, 60])
        self.data.update(credentials=[], receipts=[])
        self.check(400, "unknown", None)

    def test_future_unverified_reader_cannot_hide_a_known_gap(self):
        self.receipts[0]["expires"] = 350
        self.receipts.pop()
        self.assertIn("missing_receipt", self.check(290, "uncovered", 290, [300, 60]))
        self.receipts.append(dict(id=2, at=90, result="cached", expires=None))
        self.check(290, "uncovered", 290, [300, 60])
        self.check(350, "unknown", None)

    def test_collapsed_future_window_only_uncertain_near_activation(self):
        self.data["skew"] = 25
        self.first["expires"] = 100
        self.next.update(starts=200, expires=300)
        self.receipts[1]["expires"] = 300
        self.assertIn("no_verified_window", self.check(100, "uncovered", 100, [300, 60]))
        self.check(175, "unknown", None)
        self.check(265, "uncovered", 265, [300, 60])
        # The actual grant's maximum lifetime also limits earliest activation.
        self.next.update(starts=10, expires=4000)
        self.receipts[1]["expires"] = 3800
        self.check(100, "uncovered", 100, [300, 60], max_age=100)

    def test_empty_lifecycle_is_known_even_without_a_receipt(self):
        self.first["expires"] = 150
        self.next["revoked"] = 200
        self.receipts.pop()
        self.assertIn("revocation", self.check(100, "uncovered", 100, [300, 60]))
        self.next.update(revoked=None, expires=410)
        self.assertEqual(self.check(100, "uncovered", 100, [300, 60]), ["expiry", "expiry"])

    def test_newest_event_wins_without_fallback(self):
        event = dict(id=2, at=399, result="refused", expires=None)
        self.receipts.insert(0, event)
        self.check(400, "uncovered", 400, [300, 60])
        for value in ("cached", "unavailable"):
            event["result"] = value
            self.assertIn(value, self.check(400, "unknown", None))
        event["at"] = 90
        self.assertIn("ambiguous_receipt", self.check(400, "unknown", None))

    def test_receipt_freshness_is_a_coverage_limit(self):
        self.assertIn("receipt_age", self.check(100, "warning", 310, [300], max_age=300))
        self.check(310, "unknown", None, max_age=300)
        self.check(350, "warning", 390, [300, 60], max_age=300)
        self.assertIn("stale_receipt", self.check(400, "unknown", None, max_age=300))

    def test_reject_malformed_bounds_or_mixed_inventory(self):
        for row, changes in [
            (self.first, dict(expires=10)), (self.first, dict(id=2)),
            (self.next, dict(revoked=False)), (self.receipts[0], dict(at=101)),
            (self.receipts[0], dict(id=3)), (self.receipts[0], dict(result="other")),
            (self.data, dict(skew=-1)), (self.data, dict(path="ignored")),
        ]:
            with patch.dict(row, changes), self.assertRaises(ValueError):
                report(self.data, now=100)
        for options in [dict(now=True), dict(now=100, leads=[]), dict(now=100, max_age=0)]:
            with self.assertRaises(ValueError):
                report(self.data, **options)

    def test_cli_strict_stdin_only_and_safe_output(self):
        def run(data):
            return subprocess.run(
                [sys.executable, "-m", "integrations.exograph.renewal", "--now", "100",
                 "--lead", "700"], input=data, capture_output=True, env={"HOME": os.environ["HOME"]})

        result = run(EXAMPLE.read_bytes())
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), report(self.data, now=100, leads=[700]))
        for raw in (b'{"skew":0,"skew":1}', b'{"extra":"never-echo"}', b'\xff', b' ' * 65537):
            result = run(raw)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stderr, b"")
            self.assertEqual(json.loads(result.stdout), dict(
                state="unknown", reason="invalid_input", role="reader_custodian",
                loss_at=None, remaining=None, warnings=[], readers=[]))

    def test_rehearsal_cli(self):
        output = subprocess.check_output(
            [sys.executable, "-m", "integrations.exograph.renewal", "--rehearse"],
            env={"HOME": os.environ["HOME"]})
        self.assertEqual(json.loads(output), dict(
            state="passed", baseline="verified", staged="verified", prior="refused"))

    def test_rehearsal_rejects_monitor_flags(self):
        for flag in ("--lead", "--max-age"):
            result = subprocess.run(
                [sys.executable, "-m", "integrations.exograph.renewal", "--rehearse", flag, "60"],
                capture_output=True, env={"HOME": os.environ["HOME"]})
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b"")
            self.assertIn(b"require --now", result.stderr)


class RehearsalTests(Isolated):
    def setUp(self):
        super().setUp()
        self.server = FixtureServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)
        rehearsal._configure(self.server)
        self.memory = self.server.memory

    def tearDown(self):
        self.assertEqual(self.memory.writes, 0)
        self.assertFalse(self.server.sessions)

    def test_fresh_sessions_read_only_and_explicit_refusal(self):
        self.assertEqual(rehearsal._run(self.server), dict(
            state="passed", baseline="verified", staged="verified", prior="refused"))
        tools = [(headers["Mcp-Session-Id"], msg["params"]["name"])
                 for _, _, headers, msg in self.server.seen if msg and msg["method"] == "tools/call"]
        self.assertEqual([name for _, name in tools], ["status", "read"] * 2)
        self.assertNotEqual(tools[0][0], tools[2][0])
        self.assertEqual(self.server.seen[-1][-1]["method"], "initialize")

    def test_status_checks_before_staged_read(self):
        original = self.memory.tool_status
        for change, reason in [
            (dict(version="1.9.0"), "wrong_version"),
            (dict(chain=["agent:other"]), "wrong_access"),
            (dict(vaults=["other"]), "wrong_access"),
            (dict(write_vaults=[rehearsal.VAULT]), "wrong_access"),
        ]:
            def altered(worker, given):
                result = original(worker, given)
                if worker == rehearsal.NEW:
                    result["server"].update(change)
                return result

            self.memory.tool_status = altered
            self.server.seen.clear()
            self.assertEqual(rehearsal._run(self.server), dict(
                state="failed", baseline="verified", staged=reason, prior="pending"))
            self.assertIn(rehearsal.OLD, self.server.tokens)
            self.assertEqual(sum(1 for *_, m in self.server.seen
                                 if m and m.get("params", {}).get("name") == "read"), 1)

    def test_wrong_project_or_old_cached_success_cannot_pass(self):
        original = self.memory.tool_read
        for fault in ("wrong_project", "citation_missing"):
            def altered(worker, given):
                result = original(worker, given)
                if worker == rehearsal.NEW:
                    if fault == "wrong_project":
                        result["loc"]["note"] = "factory/sample/other/handoffs.md"
                    else:
                        result["text"] = "- factory-v1 1 B r2 result.txt format"
                return result

            self.memory.tool_read = altered
            self.assertEqual(rehearsal._run(self.server)["staged"], fault)
            self.assertIn(rehearsal.OLD, self.server.tokens)

    def test_outage_is_not_refusal(self):
        def outage(handler, message):
            if rehearsal.OLD not in self.server.tokens:
                self.server.reply(handler, 503)
                return True

        self.server.intercept = outage
        self.assertEqual(rehearsal._run(self.server), dict(
            state="unknown", reason="probe_incomplete", baseline="verified",
            staged="verified", prior="pending"))

    def test_old_identity_still_accepted(self):
        prior = self.server.tokens[rehearsal.OLD]

        def restore(handler, message):
            self.server.tokens[rehearsal.OLD] = prior

        self.server.intercept = restore
        self.assertEqual(rehearsal._run(self.server), dict(
            state="failed", baseline="verified", staged="verified", prior="still_accepted"))
