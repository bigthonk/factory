"""Offline replay of a single authorized attempt."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing

from operations.worker_progress.progress import diagnose
from workers.leases import Leases


SAMPLE = Path(__file__).with_name("snapshot.json").read_text(encoding="utf-8")


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.row = json.loads(SAMPLE)

    def check(self, status, missing, minute=20):
        result = diagnose(self.row, minute)
        self.assertEqual(result["status"], status)
        self.assertEqual(result["missing"], missing)
        self.assertTrue(result["advice"])
        return result

    def test_renewals_and_repeated_polls_never_move_progress(self):
        with tempfile.TemporaryDirectory() as root:
            leases = Leases(Path(root))
            attempt = leases.claim("A").attempt_id
            self.row.update(attempt_id=attempt, ownership_replies=[])
            with closing(sqlite3.connect(Path(root) / "leases.sqlite")) as db:
                for now in range(4, 25, 4):
                    leases.advance(4)
                    self.assertTrue(leases.heartbeat(attempt))
                    state, expires = db.execute(
                        "SELECT state, expires FROM attempts WHERE attempt_id=?", (attempt,)
                    ).fetchone()
                    self.row.update(observed=now, lease=dict(state=state, expires=expires))
                    self.row["heartbeat"]["observed"] = now
                    self.row["ci"]["observed"] = now
                    self.row["ownership_replies"].append(now)
                    result = diagnose(self.row, now)
                    self.assertEqual(result["lease"], "active")
                    self.assertEqual(result["worker"], "live")
                    self.assertEqual(result["last_progress"], 3)
                    self.assertEqual(result["quiet_minutes"], now - 3)
                    self.assertEqual(result, diagnose(self.row, now))
                    self.assertEqual(result["status"], "recent_progress" if now < 13
                                     else "repeated_ownership")
                self.assertEqual(diagnose(self.row, 25)["quiet_minutes"], 22)

    def test_duplicate_replies_and_old_replies_do_not_count(self):
        for times, count in (([1, 2, 3, 20, 20], 1), ([], 0)):
            self.row["ownership_replies"] = times
            result = self.check("quiet_stage", "next_stage_event")
            self.assertEqual(result["reply_minutes_since_progress"], count)

    def test_unavailable_reply_history_preserves_quiet_interval(self):
        self.row["ownership_replies"] = None
        result = self.check("unknown_replies", "ownership_replies")
        self.assertIsNone(result["reply_minutes_since_progress"])
        self.assertEqual(result["quiet_minutes"], 17)

    def test_running_ci_has_its_own_clock(self):
        self.row["ci"] = dict(running=True, observed=17)
        result = self.check("active_check", None)
        self.assertEqual(result["quiet_minutes"], 17)
        self.assertEqual(result["reply_minutes_since_progress"], 3)
        self.row["ci"]["observed"] = 16
        self.assertEqual(self.check("unknown_check", "current_check_status")["ci"], "stale")
        self.row["ci"] = None
        self.assertEqual(self.check("unknown_check", "current_check_status")["ci"], "missing")
        self.row["ci"] = dict(running=False, observed=20)
        self.check("repeated_ownership", "next_stage_event")

    def test_new_artifact_or_result_advances_stage(self):
        for kind in ("artifact", "check_result"):
            self.row["evidence"] = {"artifact": 3, "check_result": 4}
            self.row["evidence"][kind] = 19
            result = self.check("recent_progress", None)
            self.assertEqual(result["last_progress"], 19)
            self.assertEqual(result["reply_minutes_since_progress"], 1)
        self.row.update(stage="review", ci=None, evidence={"review_result": 10})
        boundary = self.check("repeated_ownership", "next_stage_event")
        self.assertEqual(boundary["quiet_minutes"], 10)
        self.row["evidence"]["review_result"] = 11
        self.check("recent_progress", None)

    def test_missing_evidence_differs_from_no_event(self):
        self.row.update(stage="implement", ci=None, evidence=None)
        missing = self.check("unknown_progress", "stage_evidence")
        self.assertIsNone(missing["quiet_minutes"])
        self.row["evidence"] = {}
        empty = self.check("repeated_ownership", "next_stage_event")
        self.assertIsNone(empty["last_progress"])
        self.assertEqual(empty["quiet_minutes"], 19)
        self.row["started"] = 18
        self.check("awaiting_evidence", "first_stage_event")

    def test_pid_reuse_cannot_confirm_liveness_or_exit(self):
        self.row["heartbeat"]["instance"] = "run-2"
        result = self.check("unverified_worker", "bound_worker_status")
        self.assertEqual(result["worker"], "identity_mismatch")
        self.row["exit"] = self.row.pop("heartbeat")
        self.row["heartbeat"] = None
        self.check("unverified_worker", "bound_worker_status")
        self.row["launch"] = None
        self.check("unverified_worker", "launch_identity")

    def test_missing_launch_precedes_missing_telemetry(self):
        self.row.update(launch=None, heartbeat=None, exit=None)
        result = self.check("unverified_worker", "launch_identity")
        self.assertEqual(result["worker"], "unbound")

    def test_confirmed_exit_requires_consistent_evidence(self):
        self.row["exit"] = dict(self.row["launch"], observed=20)
        result = self.check("unverified_worker", "bound_worker_status")
        self.assertEqual(result["worker"], "conflict")
        self.row["heartbeat"]["observed"] = 19
        self.assertEqual(self.check("confirmed_exit", None)["lease"], "active")
        self.row["heartbeat"] = None
        self.check("confirmed_exit", None)

    def test_silence_is_not_exit_even_when_ci_is_running(self):
        self.row["ci"]["running"] = True
        self.row["heartbeat"]["observed"] = 16
        result = self.check("lost_telemetry", "bound_heartbeat")
        self.assertEqual((result["worker"], result["ci"]), ("stale", "running"))
        self.row["heartbeat"] = None
        self.assertEqual(self.check("lost_telemetry", "bound_heartbeat")["worker"], "missing")

    def test_lease_loss_is_not_exit(self):
        self.row["lease"] = None
        self.check("unknown_lease", "lease")
        for state in ("active", "completed", "cancelled", "expired"):
            self.row["lease"] = dict(state=state, expires=20)
            self.assertEqual(self.check("inactive_lease", "current_owner")["worker"], "live")

    def test_snapshot_clock_overrides_other_signals(self):
        for minute in range(20, 24):
            result = self.check("repeated_ownership", "next_stage_event", minute)
            self.assertEqual(result["last_progress"], 3)
            self.assertEqual(result["quiet_minutes"], minute - 3)
        self.row.update(exit=self.row["heartbeat"], heartbeat=None)
        for minute, reason in ((24, "stale"), (19, "future")):
            result = self.check("unknown_snapshot", "current_snapshot", minute)
            self.assertEqual(result["snapshot"], reason)
            self.assertIsNone(result["worker"])
            self.assertIsNone(result["quiet_minutes"])

    def test_invalid_projections(self):
        for patch in (dict(observed=True), dict(started=-1), dict(evidence={"artifact": 21}),
                      dict(evidence={"review_result": 20}), dict(evidence={"artifact": 0}),
                      dict(ownership_replies=[True]), dict(ci={"running": 1, "observed": 20}),
                      dict(heartbeat={"pid": 42, "observed": 20}), dict(stage="other"),
                      dict(lease={"state": "expired", "expires": 21})):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                diagnose(dict(self.row, **patch), 20)

    def test_cli_in_isolated_home(self):
        with tempfile.TemporaryDirectory() as home:
            def run(data):
                return subprocess.run(
                    [sys.executable, "-B", "-m", "operations.worker_progress", "--minute", "20"],
                    input=data, capture_output=True, text=True, env={"HOME": home}, check=False,
                )

            result = run(SAMPLE)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), diagnose(self.row, 20))
            for data in (SAMPLE.replace("{", '{"observed": 1,', 1),
                         json.dumps(dict(self.row, task="forbidden-field")), "{" * 65537):
                result = run(data)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("forbidden-field", result.stderr)
            self.assertEqual(os.listdir(home), [])


if __name__ == "__main__":
    unittest.main()
