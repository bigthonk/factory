"""Offline two-read replay and failure cases."""
from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from operations.slot_reconciliation.example import progress, snapshot
from operations.slot_reconciliation.reconcile import GROUPS, reconcile
from workers.leases import Leases


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        env = patch.dict(os.environ, HOME=home.name, PYTHONNOUSERSITE="1")
        env.start()
        self.addCleanup(env.stop)
        self.data = snapshot(20)

    def cli(self, raw, minute=20, invalid=False):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "operations.slot_reconciliation",
             "--minute", str(minute)], input=raw, capture_output=True, timeout=10)
        for private in (b"example/", b"private-value", b"attempt_id", b"ownership_replies"):
            self.assertNotIn(private, proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, 2 if invalid else 0, proc.stderr)
        if invalid:
            self.assertEqual(proc.stdout, b"")
            return
        self.assertEqual(proc.stderr, b"")
        return json.loads(proc.stdout)

    def test_two_reads(self):
        for minute, counts, waits in [(20, [1, 2, 1, 0], [None, 16, 8, None]),
                                      (21, [2, 1, 1, 1], [None, 17, 9, None])]:
            data = snapshot(minute)
            report = self.cli(json.dumps(data).encode(), minute)
            groups = report["groups"]
            self.assertTrue(report["keep_all_holds"])
            self.assertTrue(report["inventory_complete"])
            self.assertEqual([groups[g]["count"] for g in GROUPS], counts)
            self.assertEqual([groups[g]["oldest_wait_minutes"] for g in GROUPS], waits)
            unique = {(r["repository"], r["issue"], r["attempt_id"])
                      for source in data.values() for r in source["rows"]}
            self.assertEqual(report["unique_attempts"], len(unique))
            self.assertEqual(sum(g["count"] for g in groups.values()), len(unique))
            # Every input witness occurs once, even the duplicated queue record.
            for name, source in data.items():
                lines = [n for g in groups.values() for m in g["members"] for n in m[name]]
                self.assertEqual(sorted(lines), list(range(1, len(source["rows"]) + 1)))
            pending, = groups["active_with_pending_resume"]["members"]
            self.assertEqual(pending["resumes"], [1, 3])
            self.assertEqual(groups["queued_only"]["members"][0]["leases"], [2])
        ambiguous, = groups["ambiguous"]["members"]
        self.assertEqual(ambiguous["gaps"], ["uncertain_generation"])
        self.assertEqual(ambiguous["progress"], [3])
        self.assertIsNone(ambiguous["wait_minutes"])

    def test_real_lease_projection_is_read_only(self):
        leases = Leases(self.home)
        leases.advance(20)
        attempt = leases.claim("7")
        with closing(sqlite3.connect(self.home / "leases.sqlite")) as db:
            db.row_factory = sqlite3.Row
            row = dict(db.execute("SELECT issue, attempt_id, state, expires FROM attempts").fetchone())
        self.assertEqual(row["attempt_id"], attempt.attempt_id)
        self.data["leases"]["rows"][0].update(row)
        self.data["progress"]["rows"][0]["attempt_id"] = attempt.attempt_id
        self.data["progress"]["batch"] = progress(self.data["progress"]["rows"], 20)
        before = deepcopy(self.data)
        self.assertEqual(reconcile(self.data, 20)["groups"]["running"]["count"], 1)
        self.assertEqual(self.data, before)
        self.assertFalse(leases.claim("7"))
        self.assertTrue(attempt.workspace.exists())

    def test_rank_order_is_not_identity_and_quiet_is_not_exit(self):
        batch = self.data["progress"]["batch"]
        first, second = batch["empty"]
        self.assertEqual(first["status"], "repeated_ownership")
        batch["empty"] = []
        batch["ranked"] = [dict(second, evidence="observed", last_progress=1)]
        batch["missing"] = [dict(first, evidence="missing", status="unknown_progress",
                                 last_progress=None, quiet_minutes=None)]
        groups = reconcile(self.data, 20)["groups"]
        self.assertEqual(groups["running"]["members"][0]["progress"], [1])
        self.assertEqual(groups["active_with_pending_resume"]["members"][0]["progress"], [2])

    def test_unavailable_is_not_empty(self):
        data = {name: None for name in self.data}
        result = reconcile(data, 20)
        self.assertIsNone(result["unique_attempts"])
        self.assertIsNone(result["sources"]["resumes"]["rows"])
        for name in data:
            data[name] = dict(observed=20, complete=True, rows=[])
        data["progress"]["batch"] = None
        self.assertEqual(reconcile(data, 20)["unique_attempts"], 0)
        data["resumes"] = self.data["resumes"]
        groups = reconcile(data, 20)["groups"]
        self.assertEqual(groups["queued_only"]["count"], 0)
        self.assertEqual(groups["ambiguous"]["count"], 3)

    def test_source_gaps_and_mixed_reads(self):
        for name, change, gap in [
                ("progress", None, "missing"), ("progress", dict(batch=None), "missing_lines"),
                ("resumes", dict(observed=16), "stale"), ("leases", dict(observed=21), "future"),
                ("resumes", dict(complete=False), "partial"), ("leases", dict(observed=None), "missing"),
                ("progress", dict(observed=19), "refresh_batch")]:
            with self.subTest(name=name, gap=gap):
                data = deepcopy(self.data)
                data[name] = None if change is None else dict(data[name], **change)
                result = reconcile(data, 20)
                self.assertIn(gap, result["sources"][name]["gaps"])
                self.assertIsNone(result["unique_attempts"])
                self.assertEqual(result["groups"]["ambiguous"]["count"], 4)
                if gap == "stale":
                    self.assertIsNone(result["groups"]["ambiguous"]["oldest_wait_minutes"])
        later = snapshot(21)
        later["resumes"] = self.data["resumes"]
        result = reconcile(later, 21)
        self.assertTrue(result["mixed_minutes"])
        self.assertEqual(result["groups"]["ambiguous"]["count"], 5)

    def test_bad_worker_is_not_a_queue_only_negative(self):
        batch = self.data["progress"]["batch"]
        batch["empty"].pop()
        for report in [dict(status="timeout"), dict(status="unknown_snapshot", snapshot="stale"),
                       dict(status="unknown_snapshot", snapshot="future"),
                       dict(status="lost_telemetry", worker="missing"), dict(status="duplicate_workspace")]:
            batch["missing"] = [dict(report, line=2)]
            groups = reconcile(self.data, 20)["groups"]
            self.assertEqual(groups["queued_only"]["count"], 2)
            member, = groups["ambiguous"]["members"]
            self.assertIn("unverified_worker", member["gaps"])
            if "snapshot" in report:
                self.assertIn(report["snapshot"] + "_snapshot", member["gaps"])
            self.assertEqual(member["wait_minutes"], 8)

    def test_age_bounds_and_missing_times(self):
        resumes = self.data["resumes"]["rows"]
        resumes[0] = dict(resumes[0], queued_at=20)
        resumes[2] = dict(resumes[2], queued_at=None)
        resumes[1]["queued_at"] = 21
        resumes[3]["queued_at"] = 0
        groups = reconcile(self.data, 20)["groups"]
        self.assertEqual(groups["active_with_pending_resume"]["oldest_wait_minutes"], 0)
        self.assertEqual(groups["active_with_pending_resume"]["unknown_waits"], 1)
        self.assertEqual(groups["queued_only"]["oldest_wait_minutes"], 20)
        self.assertEqual(groups["queued_only"]["unknown_waits"], 1)

    def test_lease_conflicts_and_retries(self):
        rows = self.data["leases"]["rows"]
        rows.append(dict(rows[0]))
        self.assertEqual(reconcile(self.data, 20)["groups"]["running"]["count"], 1)
        rows[-1]["expires"] = 26
        rows[1]["expires"] = 20
        rows[2]["generation"] = None
        rows.append(dict(rows[3], attempt_id="retry"))
        result = reconcile(self.data, 20)
        self.assertEqual(result["unique_attempts"], 5)
        members = result["groups"]["ambiguous"]["members"]
        self.assertEqual(len(members), 5)
        self.assertEqual(sum("multiple_owners" in m["gaps"] for m in members), 2)
        for reason in ("inactive_lease", "uncertain_generation", "conflicting_leases",
                       "lease_without_worker_or_resume"):
            self.assertTrue(any(reason in m["gaps"] for m in members))

    def test_cli_rejects_invalid_input_without_echo(self):
        for raw in (b'{"private-value":1,"private-value":2}', b" " * 65537, b"\xff"):
            self.cli(raw, invalid=True)
        for change in (dict(generation=True), dict(attempt_id=""), dict(issue=7),
                       dict(extra="private-value")):
            data = deepcopy(self.data)
            data["progress"]["rows"][0].update(change)
            self.cli(json.dumps(data).encode(), invalid=True)
        self.data["progress"]["batch"]["empty"][0]["line"] = 2
        self.cli(json.dumps(self.data).encode(), invalid=True)
