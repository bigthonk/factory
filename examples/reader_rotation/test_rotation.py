"""Offline tests for reader credential rotation while queued workers keep starting."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from integrations.exograph.client.fixture_server import FixtureServer, VAULT, WORKERS
from providers.memory.settings import MAX_SECRET_SECONDS
from workers.outage_drill import AFTER, BEFORE, NOTE, TTL

from examples.reader_rotation import RECOVERED, RotationRehearsal
from examples.reader_rotation.__main__ import main as cli_main


class RotationTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name})
        env.start()
        self.addCleanup(env.stop)

        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

        self.server = FixtureServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)
        self.server.memory.notes[NOTE] = [BEFORE]
        self.launcher = RotationRehearsal(self.server, self.root)
        self.addCleanup(self.launcher.close)

    def tearDown(self):
        self.assertEqual(self.server.memory.writes, 0)
        self.assertFalse(self.server.sessions)
        for _, _, _, msg in self.server.seen:
            if msg and msg.get("method") == "tools/call":
                self.assertIn(msg["params"]["name"], ("status", "read"))

    def test_end_to_end_rehearsal_retains_evidence_and_one_launch_per_assignment(self):
        with patch("subprocess.run", wraps=subprocess.run) as launch:
            report = self.launcher.rehearse()

        self.assertEqual(report["state"], "passed")
        self.assertEqual(launch.call_count, 6)
        self.assertEqual(report["summary"], {
            "unique_assignments": 6,
            "total_launches": 6,
            "writes": 0,
        })
        # Renewal coverage transitions from warning (loss_at=400) to covered (loss_at=800).
        self.assertEqual(report["renewal"]["baseline"]["state"], "warning")
        self.assertEqual(report["renewal"]["baseline"]["loss_at"], 400)
        self.assertEqual(report["renewal"]["before_stage"]["warnings"], [300, 60])
        self.assertEqual(report["renewal"]["after_stage"]["state"], "covered")
        self.assertEqual(report["renewal"]["after_stage"]["loss_at"], 800)
        self.assertEqual(report["renewal"]["after_retirement"]["state"], "covered")
        self.assertEqual(report["renewal"]["after_retirement"]["readers"][0]["reason"], "revocation")

        # Staged verification, cutover and retained refusal evidence.
        self.assertEqual(report["staged"]["state"], "verified")
        self.assertEqual(report["staged"]["citation"], "handoff:2")
        self.assertEqual(len(report["cutovers"]), 1)
        self.assertEqual(report["cutovers"][0]["state"], "activated")
        self.assertEqual(report["refusal_evidence"], [{
            "generation": 1,
            "at": 356,
            "state": "refused",
            "http_status": 401,
            "reason": "credential_refused",
        }])

        events = report["events"]
        self.assertEqual([e["reason"] for e in events],
                         ["ok", "cached", "ok", "cached", "duplicate", "disabled", "ok"])
        baseline, warm1, cutover, warm2, dup, disabled, after_old = events
        self.assertEqual((baseline["generation"], baseline["citation"], baseline["decision"]),
                         (1, "handoff:1", "CSV"))
        self.assertEqual((warm1["cache"], warm1["requests"], warm1["coverage"], warm1["citation"]),
                         ("warm", 4, "unknown", "handoff:1"))
        self.assertEqual((cutover["generation"], cutover["cutover"], cutover["citation"], cutover["decision"]),
                         (2, "1->2:activated", "handoff:2", "JSON Lines"))
        self.assertEqual((warm2["generation"], warm2["cache"], warm2["requests"], warm2["citation"]),
                         (2, "warm", 4, "handoff:2"))
        for hit in (warm1, warm2):
            self.assertEqual((hit["brief"], hit["reason"], hit["coverage"]),
                             (True, "cached", "unknown"))
            self.assertIsNotNone(hit["citation"])
        self.assertEqual((dup["launches"], dup["requests"]), (0, 0))
        self.assertEqual((disabled["coverage"], disabled["brief"], disabled["launches"], disabled["build"]),
                         ("disabled", False, 1, "pass"))
        self.assertEqual((after_old["generation"], after_old["coverage"], after_old["citation"], after_old["build"]),
                         (2, "complete", "handoff:2", "pass"))
        for row in (baseline, warm1, cutover, warm2, disabled, after_old):
            self.assertEqual((row["launches"], row["build"]), (1, "pass"))

        # Baseline, staged verification, and post-cutover reads each used distinct fresh sessions.
        sessions = [
            headers["Mcp-Session-Id"]
            for _, _, headers, msg in self.server.seen
            if msg and msg.get("method") == "tools/call" and msg["params"]["name"] == "read"
        ]
        self.assertEqual(len(sessions), 4)
        self.assertEqual(len(set(sessions)), len(sessions))

    def test_replacement_with_wrong_project_rejected_both_locally_and_from_server(self):
        self.launcher.dispatch("base")
        self.launcher.now = 350
        self.server.memory.notes[NOTE] = [AFTER]

        # 1. Staged candidate configured for the wrong project fails before server access.
        seen_before = len(self.server.seen)
        bad_config = self.launcher.stage(project="sample/other", expected_citation=2)
        self.assertEqual((bad_config["state"], bad_config["reason"]), ("failed", "wrong_project"))
        self.assertEqual(len(self.server.seen), seen_before)
        self.assertIsNone(self.launcher.pending_cutover)
        self.assertEqual(self.launcher.monitor()["loss_at"], 400)

        # 2. Server returns a note belonging to another project during staged read.
        original_read = self.server.memory.tool_read

        def wrong_note(worker, given):
            result = original_read(worker, given)
            if worker != "worker-b":
                result["loc"]["note"] = "factory/sample/other/handoffs.md"
            return result

        self.server.memory.tool_read = wrong_note
        bad_server = self.launcher.stage(expected_citation=2)
        self.assertEqual((bad_server["state"], bad_server["reason"]), ("failed", "wrong_project"))
        self.assertIsNone(self.launcher.pending_cutover)
        # Active reader remains intact and queued work still runs once per assignment.
        self.assertIn("worker-b", self.server.tokens)
        self.assertEqual(self.launcher.active_id, 1)
        self.server.memory.tool_read = original_read
        row = self.launcher.dispatch("still-on-reader-1")
        self.assertEqual((row["generation"], row["reason"], row["launches"], row["build"]),
                         (1, "ok", 1, "pass"))

    def test_early_revocation_and_no_memory_fallback(self):
        # The first online refusal latches the supervisor until replacement.
        self.launcher.dispatch("before-revoke")
        self.launcher.now = 120  # Cache expired (age 20 >= TTL 10), still before planned expiry 460.
        self.launcher.revoke(1, server_only=True)

        first_after = self.launcher.dispatch("revoked-online")
        self.assertEqual((first_after["reason"], first_after["brief"], first_after["launches"], first_after["build"]),
                         ("credentials", False, 1, "pass"))
        self.assertGreater(first_after["requests"], 0)
        # Renewal monitor now knows the reader was explicitly refused -> uncovered (not unknown).
        mon = self.launcher.monitor()
        self.assertEqual(mon["state"], "uncovered")
        self.assertEqual(mon["readers"][0]["reason"], "refused")

        # Subsequent queued worker proceeds without memory and without hammering the server.
        self.launcher.now = 121
        second_after = self.launcher.dispatch("revoked-latched")
        self.assertEqual((second_after["reason"], second_after["requests"], second_after["brief"],
                          second_after["launches"], second_after["build"]),
                         ("credentials", 0, False, 1, "pass"))
        self.assertEqual(len(self.launcher.launched), 3)

    def test_warm_cache_cannot_outlive_authorization(self):
        # Authorization ends before cache TTL: expires=460 -> confirmed coverage ends at 400.
        self.launcher.now = 395
        prime = self.launcher.dispatch("near-expiry")
        self.assertEqual((prime["reason"], prime["citation"]), ("ok", "handoff:1"))

        # At 399 (age=4 < TTL=10, still < 400): warm hit is still authorized.
        self.launcher.now = 399
        warm = self.launcher.dispatch("still-authorized")
        self.assertEqual((warm["cache"], warm["reason"], warm["requests"], warm["citation"]),
                         ("warm", "cached", 4, "handoff:1"))

        # At 400 (age=5 < TTL=10, but authorization ended at 400): warm cache MUST NOT be served.
        self.launcher.now = 400
        receipts = self.launcher._snapshot()["receipts"]
        expired_auth = self.launcher.dispatch("past-auth")
        self.assertEqual((expired_auth["cache"], expired_auth["reason"], expired_auth["brief"],
                          expired_auth["citation"], expired_auth["launches"], expired_auth["build"]),
                         ("auth_expired", "denied", False, None, 1, "pass"))
        self.assertIsNone(self.launcher.receipt)
        self.assertEqual(self.launcher._snapshot()["receipts"], receipts)
        self.assertEqual(self.launcher.monitor()["readers"][0]["reason"], "expiry")

    def test_lifetime_boundary_with_skew_is_uncertain_without_refusal(self):
        self.launcher.skew = 1
        self.launcher.now = 395
        self.assertEqual(self.launcher.dispatch("prime")["reason"], "ok")
        receipts = self.launcher._snapshot()["receipts"]
        self.launcher.now = 400
        row = self.launcher.dispatch("at-boundary")
        self.assertEqual((row["requests"], row["brief"], row["launches"]), (0, False, 1))
        self.assertEqual(self.launcher._snapshot()["receipts"], receipts)
        report = self.launcher.monitor()
        self.assertEqual((report["state"], report["readers"][0]["reason"]),
                         ("unknown", "skew_uncertain"))

    def test_excess_lifetime_preserves_future_window_without_refusal(self):
        with FixtureServer() as server:
            server.memory.notes[NOTE] = [BEFORE]
            launcher = RotationRehearsal(server, self.root, now=400, starts=400,
                                         expires=401 + MAX_SECRET_SECONDS)
            self.addCleanup(launcher.close)
            receipts = launcher._snapshot()["receipts"]
            row = launcher.dispatch("too-early")
            self.assertEqual((row["requests"], row["brief"], row["launches"]), (0, False, 1))
            self.assertEqual(launcher._snapshot()["receipts"], receipts)
            reader = launcher.monitor()["readers"][0]
            self.assertEqual((reader["reason"], reader["start"]), ("expiry", 401))
            launcher.now = 401
            self.assertEqual(launcher.dispatch("eligible")["reason"], "ok")

    def test_zero_ttl_reads_the_note_on_each_assignment(self):
        self.launcher.ttl = 0
        first = self.launcher.dispatch("online-1")
        self.server.memory.notes[NOTE] = [AFTER]
        second = self.launcher.dispatch("online-2")
        self.assertEqual((first["reason"], second["reason"], second["cache"]), ("ok", "ok", "cold"))
        self.assertEqual((first["citation"], second["citation"]), ("handoff:1", "handoff:2"))
        self.assertIsNone(self.launcher.receipt)
        self.assertFalse(self.launcher.cache.exists())

    def test_stage_waits_for_the_grant_start(self):
        self.launcher.now = 350
        self.server.memory.notes[NOTE] = [AFTER]
        early = self.launcher.stage(starts=360, expires=860, expected_citation=2)
        self.assertEqual((early["state"], early["reason"]), ("failed", "credential_ineligible"))
        self.assertFalse(self.server.seen)
        self.assertIsNone(self.launcher.pending_cutover)
        self.launcher.now = 360
        ready = self.launcher.stage(starts=360, expires=860, expected_citation=2)
        self.assertEqual((ready["state"], ready["citation"]), ("verified", "handoff:2"))

    def test_warm_cache_invalidated_on_early_revocation_unknown_skew_and_cutover(self):
        # 1. Early revocation while cache is warm (age < TTL).
        self.launcher.now = 100
        self.launcher.dispatch("prime")
        self.launcher.now = 103
        self.launcher.revoke(1, server_only=False)
        row = self.launcher.dispatch("after-known-revoke")
        self.assertEqual((row["cache"], row["reason"], row["brief"], row["launches"], row["build"]),
                         ("cold", "denied", False, 1, "pass"))

        # 2. Stage and activate generation 2, populate warm cache, then make skew unknown.
        self.server.memory.notes[NOTE] = [AFTER]
        staged = self.launcher.stage(starts=103, expires=600, expected_citation=2)
        self.assertEqual(staged["state"], "verified")
        self.launcher.now = 104
        recovered = self.launcher.dispatch("gen2-prime")
        self.assertEqual((recovered["generation"], recovered["reason"], recovered["citation"]),
                         (2, "ok", "handoff:2"))

        # Unknown skew while cache age=2 < TTL: warm cache must not be trusted.
        self.launcher.now = 106
        self.launcher.skew = None
        unknown_skew = self.launcher.dispatch("unknown-skew")
        self.assertEqual((unknown_skew["cache"], unknown_skew["reason"], unknown_skew["requests"],
                          unknown_skew["launches"], unknown_skew["build"]),
                         ("auth_unknown", "ok", 5, 1, "pass"))
        # Online lookup succeeded, but with unknown skew it must not populate a trusted cache receipt.
        self.assertIsNone(self.launcher.receipt)

        # 3. Restore skew, populate gen 2 warm cache, then cut over to gen 3 while age < TTL.
        self.launcher.skew = 0
        self.launcher.now = 110
        self.launcher.dispatch("gen2-warm-prime")
        self.assertIsNotNone(self.launcher.receipt)
        self.server.memory.notes[NOTE] = [RECOVERED]
        self.launcher.now = 112
        staged3 = self.launcher.stage(starts=112, expires=700, expected_citation=3)
        self.assertEqual(staged3["state"], "verified")
        self.launcher.now = 113  # Only 3s after gen2-warm-prime (< TTL 10)
        cutover3 = self.launcher.dispatch("gen3-cutover")
        self.assertEqual((cutover3["generation"], cutover3["cutover"], cutover3["cache"],
                          cutover3["reason"], cutover3["citation"], cutover3["decision"]),
                         (3, "2->3:activated", "cold", "ok", "handoff:3", "Parquet"))
        self.assertGreater(cutover3["requests"], 0)

    def test_authorization_crossed_during_final_ownership_check_drops_brief(self):
        self.launcher.now = 395
        self.launcher.dispatch("prime")
        self.launcher.now = 399
        checks = []

        def advance_past_auth(attempt):
            checks.append(attempt)
            if len(checks) == 2:  # After the supervised status check
                self.launcher.now = 400  # Crosses auth_until=400 while age=5 < TTL=10
            return True

        row = self.launcher.dispatch("crossed-at-boundary", owns=advance_past_auth)
        self.assertEqual(len(checks), 2)
        self.assertEqual((row["second"], row["cache"], row["reason"], row["brief"],
                          row["citation"], row["launches"], row["build"]),
                         (400, "auth_expired", "auth_expired", False, None, 1, "pass"))
        self.assertEqual(self.launcher.launched[-1].untrusted, ())
        self.assertIsNone(self.launcher.receipt)

    def test_online_read_crossing_authorization_deadline_drops_brief(self):
        self.launcher.now = 399

        def cross_deadline(handler, message):
            if message and message.get("method") == "tools/call":
                self.launcher.now = 400

        self.server.intercept = cross_deadline
        row = self.launcher.dispatch("late-read")
        self.assertGreater(row["requests"], 0)
        self.assertEqual((row["second"], row["reason"], row["brief"], row["launches"], row["build"]),
                         (400, "auth_expired", False, 1, "pass"))
        self.assertEqual(self.launcher.launched[-1].untrusted, ())
        self.assertIsNone(self.launcher.receipt)

    def test_unusable_identity_and_wrong_project_do_not_pollute_validation_evidence(self):
        for identity in ("bad", "", WORKERS["worker-a"]):
            self.assertEqual(self.launcher.stage(identity=identity)["reason"], "wrong_access")
        unexpected = self.server.tokens["worker-b"]
        self.assertEqual(self.launcher.stage(project=unexpected)["reason"], "wrong_project")
        self.assertNotIn(unexpected, str(self.launcher.validations))
        self.assertFalse(self.server.seen)
        self.assertIsNone(self.launcher.pending_cutover)
        row = self.launcher.dispatch("still-active")
        self.assertEqual((row["generation"], row["launches"], row["build"]), (1, 1, "pass"))

    def test_only_one_pending_reader_and_only_former_readers_can_retire(self):
        self.server.memory.notes[NOTE] = [AFTER]
        self.assertEqual(self.launcher.stage(expires=350)["state"], "verified")
        with self.assertRaises(ValueError):
            self.launcher.retire_prior(2)
        self.assertFalse(self.launcher.refusal_evidence)
        principals = set(self.server.tokens)
        self.assertEqual(self.launcher.stage(expires=1200)["reason"], "cutover_pending")
        self.assertEqual(set(self.server.tokens), principals)
        self.assertEqual(self.launcher.pending_cutover, 2)
        self.assertEqual(self.launcher.monitor()["loss_at"], 400)
        row = self.launcher.dispatch("new-reader")
        self.assertEqual((row["generation"], row["launches"], row["citation"]), (2, 1, "handoff:2"))
        self.assertEqual(self.launcher.monitor()["loss_at"], 290)
        self.assertEqual(self.launcher.retire_prior(1)["state"], "refused")

    def test_competing_or_rolled_back_evidence_is_not_delivered_after_cutover(self):
        self.launcher.dispatch("before")
        self.server.memory.notes[NOTE] = [BEFORE, AFTER]
        self.assertEqual(self.launcher.stage(expected_citation=2)["reason"], "lookup_unverified")
        self.server.memory.notes[NOTE] = [AFTER]
        self.assertEqual(self.launcher.stage(expected_citation=2)["state"], "verified")
        for notes, reason in (([BEFORE], "stale_citation"), ([AFTER, RECOVERED], "ambiguous")):
            self.server.memory.notes[NOTE] = notes
            row = self.launcher.dispatch(reason)
            self.assertEqual((row["reason"], row["brief"], row["launches"], row["build"]),
                             (reason, False, 1, "pass"))
            self.assertIsNone(self.launcher.receipt)
        self.server.memory.notes[NOTE] = [AFTER]
        recovered = self.launcher.dispatch("after")
        self.assertEqual((recovered["citation"], recovered["launches"]), ("handoff:2", 1))

    def test_failed_validations_and_full_recovery(self):
        # Start with baseline, then revoke reader 1 early on the server so workers fall back.
        self.launcher.dispatch("base")
        self.launcher.now = 120
        self.launcher.revoke(1, server_only=True)
        fallback1 = self.launcher.dispatch("fallback-1")
        self.assertEqual((fallback1["reason"], fallback1["brief"], fallback1["build"]),
                         ("credentials", False, "pass"))

        # Validation failure 1: stale citation (note still has handoff:1 from baseline).
        stale = self.launcher.stage(starts=120, expires=600)
        self.assertEqual((stale["state"], stale["reason"]), ("failed", "stale_citation"))

        # Update note with fresh citation for subsequent checks.
        self.server.memory.notes[NOTE] = [AFTER]

        # Validation failure 2: write access granted (violates read-only access boundary).
        writable = self.launcher.stage(starts=120, expires=600, expected_citation=2,
                                       write_vaults=(VAULT,))
        self.assertEqual((writable["state"], writable["reason"]), ("failed", "wrong_access"))

        # Validation failure 3: extra vault granted.
        extra_vault = self.launcher.stage(starts=120, expires=600, expected_citation=2,
                                          vaults=(VAULT, "team/private"))
        self.assertEqual((extra_vault["state"], extra_vault["reason"]), ("failed", "wrong_access"))

        # Validation failure 4: wrong server version.
        bad_ver = self.launcher.stage(starts=120, expires=600, expected_citation=2, version="1.9.0")
        self.assertEqual((bad_ver["state"], bad_ver["reason"]), ("failed", "wrong_version"))

        # Validation failure 5: reusing existing identity or principal is rejected without harming it.
        reused = self.launcher.stage(starts=120, expires=600, expected_citation=2,
                                     identity=WORKERS["worker-b"])
        self.assertEqual((reused["state"], reused["reason"]), ("failed", "wrong_access"))

        # Validation failure 6: credential too short-lived or too long-lived.
        short = self.launcher.stage(starts=120, expires=180, expected_citation=2)
        self.assertEqual((short["state"], short["reason"]), ("failed", "credential_ineligible"))

        # Validation failure 7: 503 outage during validation -> unknown (NOT negative refusal).
        def outage(handler, message):
            self.server.reply(handler, 503)
            return True

        self.server.intercept = outage
        unavailable = self.launcher.stage(starts=120, expires=600, expected_citation=2)
        self.assertEqual((unavailable["state"], unavailable["reason"]),
                         ("unknown", "validation_unavailable"))
        self.server.intercept = None

        # None of the failed validations activated a cutover; queued work still proceeds without memory.
        self.assertIsNone(self.launcher.pending_cutover)
        fallback2 = self.launcher.dispatch("fallback-2")
        self.assertEqual((fallback2["generation"], fallback2["reason"], fallback2["brief"],
                          fallback2["launches"], fallback2["build"]),
                         (1, "credentials", False, 1, "pass"))

        # Recovery: stage a valid read-only replacement with fresh citation handoff:2.
        self.launcher.now = 125
        good = self.launcher.stage(starts=125, expires=700, expected_citation=2)
        self.assertEqual((good["state"], good["citation"]), ("verified", "handoff:2"))
        self.assertEqual(self.launcher.pending_cutover, good["generation"])

        # Next queued assignment activates cutover, calls credentials_replaced(), and recovers evidence.
        self.launcher.now = 126
        recovered = self.launcher.dispatch("recovered")
        self.assertEqual((recovered["generation"], recovered["reason"], recovered["coverage"],
                          recovered["citation"], recovered["decision"], recovered["launches"],
                          recovered["build"]),
                         (good["generation"], "ok", "complete", "handoff:2", "JSON Lines", 1, "pass"))

        # Retire prior reader 1 and retain explicit HTTP 401 refusal evidence.
        refusal = self.launcher.retire_prior(1)
        self.assertEqual(refusal, {
            "generation": 1,
            "at": 126,
            "state": "refused",
            "http_status": 401,
            "reason": "credential_refused",
        })
        self.assertEqual(len(self.launcher.launched), 4)

    def test_transition_occurs_only_at_assignment_boundary(self):
        self.launcher.now = 345
        self.launcher.dispatch("prime")
        self.server.memory.notes[NOTE] = [AFTER]
        staged_mid_flight = []

        def stage_during_assignment(attempt):
            if not staged_mid_flight:
                self.launcher.now = 350
                staged_mid_flight.append(
                    self.launcher.stage(starts=350, expires=860, expected_citation=2)
                )
            return True

        # Staging completes while assignment "in-flight" is checking ownership.
        # Generation 1's fresh status check authorizes the still-warm cached
        # decision. The changed note itself is read only after the switch.
        in_flight = self.launcher.dispatch("in-flight", owns=stage_during_assignment)
        self.assertEqual(staged_mid_flight[0]["state"], "verified")
        self.assertEqual((in_flight["generation"], in_flight["cutover"], in_flight["citation"],
                          in_flight["launches"], in_flight["build"]),
                         (1, None, "handoff:1", 1, "pass"))
        self.assertEqual((in_flight["cache"], self.launcher.active_id, self.launcher.pending_cutover),
                         ("warm", 1, 2))

        # Cutover takes effect cleanly at the start of the NEXT assignment.
        next_job = self.launcher.dispatch("after-boundary")
        self.assertEqual((next_job["generation"], next_job["cutover"], next_job["reason"],
                          next_job["citation"], next_job["decision"], next_job["launches"],
                          next_job["build"]),
                         (2, "1->2:activated", "ok", "handoff:2", "JSON Lines", 1, "pass"))
        self.assertEqual([r.id for r in self.launcher.launched],
                         ["prime", "in-flight", "after-boundary"])
        # Inspect which credential actually authenticated each session,
        # including the read-only verification in the middle of the attempt.
        readers = {f"Bearer {value}": name for name, value in self.server.tokens.items()}
        calls = [
            (readers.get(headers["Authorization"]), msg["params"]["name"])
            for _, _, headers, msg in self.server.seen if msg and msg["method"] == "tools/call"
        ]
        old, new = "worker-b", "staged-reader-2"
        self.assertEqual(calls, [
            (old, "status"), (old, "read"), (new, "status"), (new, "read"),
            (old, "status"), (new, "status"), (new, "read"),
        ])

    def test_warm_cache_requires_current_read_only_scope(self):
        reader = self.launcher.principals["worker-b"]
        for field, invalid in (
            ("write_vaults", [VAULT]), ("vaults", [VAULT, "team/other"]),
            ("role", "writer"), ("identity", "agent:other"), ("version", "1.9.0"),
        ):
            with self.subTest(field=field):
                self.assertEqual(self.launcher.dispatch("prime-" + field)["reason"], "ok")
                self.launcher.now += 5
                start = len(self.server.seen)
                with patch.dict(reader, {field: invalid}):
                    row = self.launcher.dispatch("changed-" + field)
                tools = [msg["params"]["name"] for _, _, _, msg in self.server.seen[start:]
                         if msg and msg["method"] == "tools/call"]
                self.assertEqual(tools, ["status"])
                self.assertEqual((row["cache"], row["reason"], row["brief"], row["launches"], row["build"]),
                                 ("warm", "denied", False, 1, "pass"))
                self.assertIsNone(self.launcher.receipt)

    def test_warm_cache_cannot_hide_server_only_revocation_or_outage(self):
        self.launcher.dispatch("prime")
        self.launcher.now += 1

        def outage(handler, message):
            self.server.reply(handler, 503)
            return True

        self.server.intercept = outage
        unavailable = self.launcher.dispatch("outage")
        self.assertEqual((unavailable["cache"], unavailable["reason"], unavailable["brief"],
                          unavailable["launches"]), ("warm", "unavailable", False, 1))
        self.server.intercept = None
        self.launcher.now += 5
        self.assertEqual(self.launcher.dispatch("recover")["reason"], "ok")
        self.launcher.now += 1
        self.launcher.revoke(1, server_only=True)
        refused = self.launcher.dispatch("refused")
        self.assertEqual((refused["cache"], refused["reason"], refused["brief"], refused["launches"]),
                         ("warm", "credentials", False, 1))
        self.assertEqual(self.launcher.monitor()["state"], "uncovered")
        self.assertEqual(self.launcher.dispatch("latched")["requests"], 0)

    def test_invalid_monitor_parameters_are_not_reported_as_clock_rollback(self):
        self.launcher.leads = ()
        self.assertEqual(self.launcher.monitor()["reason"], "invalid_snapshot")

    def test_pending_cutover_revoked_before_boundary_is_skipped(self):
        self.launcher.now = 350
        self.server.memory.notes[NOTE] = [AFTER]
        staged = self.launcher.stage(starts=350, expires=860, expected_citation=2)
        self.assertEqual(staged["state"], "verified")
        # Revoke staged generation 2 before any worker dispatches on it.
        self.launcher.now = 351
        self.launcher.revoke(2, server_only=False)
        row = self.launcher.dispatch("after-revoked-stage")
        self.assertEqual((row["generation"], row["cutover"], row["reason"],
                          row["citation"], row["launches"], row["build"]),
                         (1, "1->2:skipped", "ok", "handoff:2", 1, "pass"))
        self.assertEqual(self.launcher.monitor()["loss_at"], 400)

    def test_prior_refusal_distinguishes_refused_still_accepted_and_outage(self):
        self.launcher.now = 350
        self.server.memory.notes[NOTE] = [AFTER]
        self.launcher.stage(starts=350, expires=860, expected_citation=2)
        self.launcher.dispatch("cutover-to-2")

        # Subcase 1: 503 outage during prior refusal probe -> unknown (NOT refused),
        # and the inconclusive probe may be retried after recovery until refused.
        def outage(handler, message):
            self.server.reply(handler, 503)
            return True

        self.server.intercept = outage
        unknown = self.launcher.retire_prior(1)
        self.assertEqual((unknown["state"], unknown["reason"]), ("unknown", "probe_incomplete"))
        self.server.intercept = None

        retried = self.launcher.retire_prior(1)
        self.assertEqual(retried, {
            "generation": 1,
            "at": 350,
            "state": "refused",
            "http_status": 401,
            "reason": "credential_refused",
        })
        # Once explicit refusal is confirmed, the retained secret holder is cleared.
        with self.assertRaises(ValueError):
            self.launcher.retire_prior(1)

        # Subcase 2: old credential still accepted on server -> still_accepted (failed check).
        self.server.memory.notes[NOTE] = [RECOVERED]
        self.launcher.stage(starts=350, expires=860, expected_citation=3)
        self.launcher.dispatch("cutover-to-3")
        prior_token_2 = self.server.tokens[self.launcher._grants[2].principal]

        def restore_token(handler, message):
            self.server.tokens[self.launcher._grants[2].principal] = prior_token_2

        self.server.intercept = restore_token
        still_open = self.launcher.retire_prior(2)
        self.assertEqual((still_open["state"], still_open["http_status"]), ("still_accepted", 200))
        self.server.intercept = None

        # After removing the fault, retrying retirement confirms explicit refusal.
        confirmed = self.launcher.retire_prior(2)
        self.assertEqual((confirmed["state"], confirmed["http_status"]), ("refused", 401))

    def test_revoked_credential_cannot_be_reintroduced_as_replacement(self):
        original_token = self.server.tokens["worker-b"]
        self.launcher.dispatch("base")
        self.launcher.now = 120
        self.launcher.revoke(1, server_only=False)
        self.server.memory.notes[NOTE] = [AFTER]

        reused = self.launcher.stage(
            starts=120, expires=600, expected_citation=2, token=original_token
        )
        self.assertEqual((reused["state"], reused["reason"]), ("failed", "credential_reused"))
        self.assertIsNone(self.launcher.pending_cutover)

        # Fresh distinct replacement succeeds, and the original credential remains refused.
        good = self.launcher.stage(starts=120, expires=600, expected_citation=2)
        self.assertEqual(good["state"], "verified")
        self.launcher.now = 121
        row = self.launcher.dispatch("recovered-fresh")
        self.assertEqual((row["generation"], row["citation"], row["build"]),
                         (good["generation"], "handoff:2", "pass"))
        refusal = self.launcher.retire_prior(1)
        self.assertEqual((refusal["state"], refusal["http_status"]), ("refused", 401))

    def test_post_staging_access_expansion_denied_at_assignment_read(self):
        self.launcher.dispatch("base")
        self.launcher.now = 350
        self.server.memory.notes[NOTE] = [AFTER]
        staged = self.launcher.stage(starts=350, expires=860, expected_citation=2)
        self.assertEqual(staged["state"], "verified")
        principal = self.launcher._grants[2].principal

        # 1. Expand vaults between staging and cutover -> worker read denied, fallback succeeds.
        self.launcher.principals[principal]["vaults"] = [VAULT, "team/private"]
        self.launcher.now = 355
        expanded = self.launcher.dispatch("expanded-vault")
        self.assertEqual((expanded["generation"], expanded["cutover"], expanded["reason"],
                          expanded["brief"], expanded["citation"], expanded["launches"],
                          expanded["build"]),
                         (2, "1->2:activated", "denied", False, None, 1, "pass"))

        # 2. Grant write_vaults after cutover -> still denied on fresh assignment read.
        self.launcher.principals[principal]["vaults"] = [VAULT]
        self.launcher.principals[principal]["write_vaults"] = [VAULT]
        self.launcher.now = 356
        writable = self.launcher.dispatch("expanded-write")
        self.assertEqual((writable["reason"], writable["brief"], writable["launches"], writable["build"]),
                         ("denied", False, 1, "pass"))

        # 3. Wrong server version after cutover -> denied; restoring read-only scope recovers.
        self.launcher.principals[principal]["write_vaults"] = []
        self.launcher.principals[principal]["version"] = "1.9.0"
        self.launcher.now = 357
        wrong_ver = self.launcher.dispatch("expanded-version")
        self.assertEqual((wrong_ver["reason"], wrong_ver["brief"], wrong_ver["launches"], wrong_ver["build"]),
                         ("denied", False, 1, "pass"))

        self.launcher.principals[principal]["version"] = "1.10.0"
        self.launcher.now = 358
        clean = self.launcher.dispatch("restored-scope")
        self.assertEqual((clean["reason"], clean["citation"], clean["decision"], clean["build"]),
                         ("ok", "handoff:2", "JSON Lines", "pass"))

    def test_skew_defers_pending_cutover_and_abandoned_candidate_claims_no_coverage(self):
        # 1. With skew=1, staging at 350 has guaranteed window starting at 351.
        # Dispatch at 350 defers (keeps pending_cutover) and dispatch at 351 activates cleanly.
        self.launcher.skew = 1
        self.launcher.now = 350
        self.server.memory.notes[NOTE] = [AFTER]
        staged = self.launcher.stage(starts=350, expires=860, expected_citation=2)
        self.assertEqual(staged["state"], "verified")

        deferred = self.launcher.dispatch("at-350")
        self.assertEqual((deferred["generation"], deferred["cutover"], deferred["launches"],
                          deferred["build"]),
                         (1, "1->2:deferred", 1, "pass"))
        self.assertEqual(self.launcher.pending_cutover, 2)

        self.launcher.now = 351
        activated = self.launcher.dispatch("at-351")
        self.assertEqual((activated["generation"], activated["cutover"], activated["citation"],
                          activated["launches"], activated["build"]),
                         (2, "1->2:activated", "handoff:2", 1, "pass"))

        # 2. If a pending candidate is abandoned (e.g. skipped under unknown skew),
        # restoring skew later must NOT claim renewal coverage from the abandoned candidate.
        self.server.memory.notes[NOTE] = [RECOVERED]
        self.launcher.now = 360
        staged3 = self.launcher.stage(starts=360, expires=960, expected_citation=3)
        self.assertEqual(staged3["state"], "verified")
        self.launcher.skew = None
        skipped = self.launcher.dispatch("skip-unknown-skew")
        self.assertEqual((skipped["generation"], skipped["cutover"], skipped["launches"],
                          skipped["build"]),
                         (2, "2->3:skipped", 1, "pass"))
        self.assertIsNone(self.launcher.pending_cutover)

        self.launcher.skew = 0
        # Monitor reflects only active generation 2 (loss_at=800), not abandoned generation 3 (900).
        self.assertEqual(self.launcher.monitor()["loss_at"], 800)

    def test_rehearse_handles_failed_staging_without_crashing_and_rejects_empty_worker_evidence(self):
        # 1. Inject HTTP 503 during staged verification only -> no crash, graceful fallback, state=unknown.
        def outage_during_stage(handler, message):
            if self.launcher.now == 350:
                self.server.reply(handler, 503)
                return True
            return False

        self.server.intercept = outage_during_stage
        report = self.launcher.rehearse()
        self.server.intercept = None
        self.assertEqual(report["state"], "unknown")
        self.assertEqual(report["staged"]["state"], "unknown")
        self.assertEqual(report["prior_refusal"]["state"], "skipped")
        self.assertEqual(report["summary"], {
            "unique_assignments": 6,
            "total_launches": 6,
            "writes": 0,
        })
        self.assertTrue(all(
            row["build"] == "pass" for row in report["events"] if row["launches"] > 0
        ))

        # 2. Workers exiting 0 with empty stdout (no verified evidence) must fail the rehearsal,
        # and CLI main() must exit non-zero on a failed rehearsal.
        fresh_server = FixtureServer()
        fresh_server.__enter__()
        self.addCleanup(fresh_server.__exit__)
        silent_launcher = RotationRehearsal(fresh_server, self.root)
        self.addCleanup(silent_launcher.close)
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="")):
            silent_report = silent_launcher.rehearse()
        self.assertEqual(silent_report["state"], "failed")
        self.assertTrue(all(row["citation"] is None for row in silent_report["events"]))

        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="")), \
             patch("sys.stdout"):
            self.assertEqual(cli_main(), 1)

    def test_missing_data_vs_negative_result_in_staging_and_worker(self):
        # Missing note -> staging fails with note_missing; worker sees coverage=unknown, reason=not_found.
        del self.server.memory.notes[NOTE]
        missing_stage = self.launcher.stage(starts=100, expires=600, expected_citation=2)
        self.assertEqual((missing_stage["state"], missing_stage["reason"]), ("unknown", "note_missing"))
        missing_row = self.launcher.dispatch("worker-missing")
        self.assertEqual((missing_row["coverage"], missing_row["reason"], missing_row["brief"],
                          missing_row["build"]),
                         ("unknown", "not_found", False, "pass"))

        # Empty note (exists and completely read, zero matching records) -> negative result no_hits.
        self.server.memory.notes[NOTE] = ["# Empty"]
        empty_stage = self.launcher.stage(starts=100, expires=600, expected_citation=2)
        self.assertEqual((empty_stage["state"], empty_stage["reason"]), ("failed", "no_hits"))
        empty_row = self.launcher.dispatch("worker-empty")
        self.assertEqual((empty_row["coverage"], empty_row["reason"], empty_row["brief"],
                          empty_row["build"]),
                         ("complete", "no_hits", False, "pass"))

        # Partial note -> staging lookup_unverified; worker coverage=partial.
        self.server.memory.notes[NOTE] = [BEFORE, "- factory-v1 broken"]
        partial_stage = self.launcher.stage(starts=100, expires=600, expected_citation=1)
        self.assertEqual((partial_stage["state"], partial_stage["reason"]), ("unknown", "lookup_unverified"))
        partial_row = self.launcher.dispatch("worker-partial")
        self.assertEqual((partial_row["coverage"], partial_row["reason"], partial_row["brief"],
                          partial_row["build"]),
                         ("partial", "partial", False, "pass"))

    def test_ownership_boundaries_deduplication_and_clock_rollback(self):
        self.launcher.dispatch("job-1")
        # Duplicate redelivery launches nothing.
        self.assertEqual(self.launcher.dispatch("job-1")["launches"], 0)

        # Superseded assignment launches nothing on warm or disabled paths.
        for enabled in (True, False):
            sup = self.launcher.dispatch(f"sup-{enabled}", enabled=enabled, owns=lambda _: False)
            self.assertEqual((sup["reason"], sup["launches"]), ("superseded", 0))

        # Ownership check exception never launches and never quotes exception text.
        secret_text = self.server.tokens["worker-b"]

        def broken_owns(attempt):
            raise RuntimeError(secret_text)

        err = self.launcher.dispatch("err-owns", owns=broken_owns)
        self.assertEqual((err["reason"], err["launches"]), ("ownership_unknown", 0))
        self.assertNotIn(secret_text, str(err))

        # Clock rollback invalidates warm cache and returns unknown renewal report safely.
        self.launcher.now = 99
        self.assertEqual(self.launcher.monitor()["state"], "unknown")
        self.assertEqual(self.launcher.monitor()["reason"], "clock_rollback")
        self.launcher.now = 100
        self.launcher.dispatch("clock-prime")
        self.launcher.now = 99
        rewound = self.launcher.dispatch("clock-rewind")
        self.assertEqual((rewound["cache"], rewound["launches"], rewound["build"]),
                         ("invalid", 1, "pass"))

        # Active reader cannot be retired before cutover.
        with self.assertRaises(ValueError):
            self.launcher.retire_prior(1)

        # A failing build stays failed regardless of memory unavailability.
        self.launcher.now = 100
        del self.server.memory.notes[NOTE]
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, stdout="")):
            broken = self.launcher.dispatch("broken-build")
        self.assertEqual((broken["reason"], broken["launches"], broken["build"]),
                         ("not_found", 1, "fail"))

    def test_no_token_or_private_data_ever_reaches_workers_or_observations(self):
        # Directly exercise reads against notes contaminated with active token text and
        # broker exceptions containing tokens, proving the contaminated note was read
        # and zero secret material escaped into worker input, cache or observations.
        token_1 = self.server.tokens["worker-b"]
        self.server.memory.notes[NOTE] = [BEFORE, token_1, f"- factory-v1 9 B r2 result.txt {token_1}"]
        read_texts = []
        original_read = self.server.memory.tool_read

        def capture_read(worker, given):
            result = original_read(worker, given)
            if "text" in result:
                read_texts.append(result["text"])
            return result

        self.server.memory.tool_read = capture_read
        with patch("subprocess.run", wraps=subprocess.run) as launch:
            contaminated = self.launcher.dispatch("contaminated-note")
            self.launcher.now = 105
            self.server.memory.notes[NOTE] = [BEFORE, token_1]
            clean_with_prose_token = self.launcher.dispatch("prose-token-note")
            self.launcher.now = 120
            with patch.object(self.launcher, "broker", side_effect=RuntimeError(token_1)):
                broker_err = self.launcher.dispatch("broker-error")
        self.server.memory.tool_read = original_read

        # Confirm the contaminated notes were genuinely read by the launcher.
        self.assertTrue(any(token_1 in text for text in read_texts))
        self.assertEqual((contaminated["reason"], contaminated["brief"], contaminated["build"]),
                         ("partial", False, "pass"))
        self.assertEqual((clean_with_prose_token["reason"], clean_with_prose_token["citation"],
                          clean_with_prose_token["build"]),
                         ("ok", "handoff:1", "pass"))
        self.assertEqual((broker_err["reason"], broker_err["brief"], broker_err["build"]),
                         ("denied", False, "pass"))

        # Also check full rehearsal outputs, worker envs and cache for any private leak.
        with patch("subprocess.run", wraps=subprocess.run) as rehearsal_launch:
            fresh_server = FixtureServer()
            fresh_server.__enter__()
            self.addCleanup(fresh_server.__exit__)
            fresh = RotationRehearsal(fresh_server, self.root)
            self.addCleanup(fresh.close)
            initial_tokens = list(fresh_server.tokens.values())
            report = fresh.rehearse()
            all_tokens = {token_1, *initial_tokens, *fresh_server.tokens.values()}

        for call in (*launch.call_args_list, *rehearsal_launch.call_args_list):
            self.assertEqual(set(call.kwargs["env"]), {"HOME"})
        self.assertTrue(all(req.permission == "read-only" for req in self.launcher.launched))
        self.assertTrue(all(req.permission == "read-only" for req in fresh.launched))

        cache_bytes = b"".join(
            p.read_bytes() for p in (self.launcher.cache, fresh.cache) if p.exists()
        )
        exposed = str((
            contaminated,
            clean_with_prose_token,
            broker_err,
            report,
            launch.call_args_list,
            rehearsal_launch.call_args_list,
            self.launcher.launched,
            fresh.launched,
            fresh.validations,
            fresh.cutovers,
            fresh.refusal_evidence,
            cache_bytes,
        ))
        private_values = (
            *all_tokens,
            self.server.url,
            fresh_server.url,
            urlsplit(self.server.url).hostname,
            "secret://sample/reader-1",
            "secret://sample/reader-2",
        )
        for private in private_values:
            self.assertNotIn(private, exposed)

    def test_cli_runs_offline_in_isolated_home(self):
        with TemporaryDirectory() as isolated_home:
            result = subprocess.run(
                [sys.executable, "-m", "examples.reader_rotation"],
                capture_output=True,
                text=True,
                env={"HOME": isolated_home},
                timeout=15,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        parsed = json.loads(result.stdout)
        self.assertEqual(parsed["state"], "passed")
        self.assertEqual(parsed["summary"], {
            "unique_assignments": 6,
            "total_launches": 6,
            "writes": 0,
        })
        self.assertNotIn("fixture-", result.stdout)
        self.assertNotIn("secret://", result.stdout)
        self.assertNotRegex(result.stdout, r"https?://")
        self.assertNotRegex(result.stdout, r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


if __name__ == "__main__":
    unittest.main()
