"""Offline queue-gap comparisons using isolated private snapshots."""
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from operations.restart_reconciliation.gap import compare_gap
from operations.restart_reconciliation.gap_example import fixture


WIDGETS = "example/widgets"
PARTS = "example/parts"


class GapTest(unittest.TestCase):
    def setUp(self):
        self.data = fixture()
        self.snapshot = self.data["snapshot"]
        self.old = self.data["bindings"]["projects"][WIDGETS]
        self.project = self.data["current"]["projects"][WIDGETS]
        self.east = self.project["shards"]["east"]
        self.leases = self.east["data"]
        self.github = self.project["github"]
        self.issues = self.github["data"]["issues"]
        self.pull = self.github["data"]["pulls"]["20"]

    def report(self, now=121):
        return compare_gap(**self.data, now=now)["projects"][WIDGETS]

    def status(self, attempt="a", now=121):
        return next(r["status"] for r in self.report(now)["attempts"]
                    if r["attempt_id"] == attempt)

    def test_gap_and_reimport(self):
        before = deepcopy(self.data)
        with patch("subprocess.Popen") as launch, patch("os.system") as shell:
            result = compare_gap(**self.data, now=121)
            launch.assert_not_called()
            shell.assert_not_called()
        self.assertEqual(before, self.data)
        self.assertTrue(result["keep_all_holds"])
        self.assertEqual(result["automatic_restarts"], 0)
        widgets = result["projects"][WIDGETS]
        self.assertEqual([(r["attempt_id"], r["status"]) for r in widgets["attempts"]],
                         [("a", "independently_completed"), ("b", "continuing"),
                          ("c", "superseded")])
        self.assertEqual(widgets["attempts"][0]["landing"]["pull"], 20)
        self.assertEqual(widgets["assignments"]["10"][0]["attempt_id"], "d")
        parts = result["projects"][PARTS]["attempts"][0]
        self.assertEqual((parts["attempt_id"], parts["status"], parts["reason"]),
                         ("c", "waiting_for_proof", "reopened"))
        self.leases.pop(1)
        self.leases.reverse()
        self.issues["8"]["associations"] *= 2
        self.assertEqual(compare_gap(**self.data, now=121), result)

    def test_only_matching_confirmed_current_landing(self):
        issue = self.issues["8"]
        unmatched = "unverified_landed_revision"
        for row, change, reason in [
                (issue, dict(status="closed_without_landing"), "no_verified_landing"),
                (issue, dict(github_state="open"), "no_verified_landing"),
                (issue, dict(landed_at=None), "uncertain_landing_time"),
                (issue, dict(associations=[dict(pull=20, strength="stated")]), unmatched),
                (self.old["a"], dict(pull=21), unmatched),
                (self.old["a"], dict(revision=None), "missing_binding"),
                (self.old["a"], dict(generation=None), "missing_binding"),
                (self.pull, dict(state="closed"), unmatched),
                (self.pull, dict(landing=None), "missing_pr_evidence"),
                (self.pull, dict(checks=dict(revision="other", verdict="passed")), unmatched),
                (self.pull["landing"], dict(state="not_on_default"), unmatched),
                (self.pull["landing"], dict(at="1970-01-01T01:31:00Z"), unmatched)]:
            with self.subTest(change=change), patch.dict(row, change):
                result = self.report()["attempts"][0]
                self.assertEqual((result["status"], result["reason"]), ("waiting_for_proof", reason))
        self.github["data"]["pulls"].clear()
        self.assertEqual(self.status(), "waiting_for_proof")

    def test_pre_gap_and_future_delivery(self):
        for at in ("1970-01-01T01:00:59Z", "1970-01-01T02:02:00Z", "unknown"):
            self.pull["landing"]["at"] = self.issues["8"]["landed_at"] = at
            self.assertEqual(self.status(), "waiting_for_proof")

    def test_missing_page_is_not_empty(self):
        self.assertTrue(self.report()["inventory_complete"])
        self.github["complete"] = False
        self.assertIn("github:partial", self.report()["gaps"])
        self.assertTrue(all(r["status"] == "waiting_for_proof" for r in self.report()["attempts"]))
        self.github["complete"] = True
        del self.project["shards"]["west"]
        report = self.report()
        self.assertFalse(report["inventory_complete"])
        self.assertIn("west:missing", report["gaps"])
        self.assertEqual(report["assignments"]["10"][0]["generation"], 2)
        self.assertEqual(self.status(), "waiting_for_proof")

    def test_stale_wrong_stream_and_unpaired_sources(self):
        for row, change, gap in [
                (self.east, dict(observed=60), "east:wrong_epoch"),
                (self.east, dict(observed=117), "east:stale"),
                (self.east, dict(producer="other"), "east:wrong_epoch"),
                (self.east, dict(generation=1), "east:wrong_epoch"),
                (self.github, dict(observed=120), "github:before_or_at_inventory"),
                (self.github, dict(observed=122), "github:future"),
                (self.github, dict(data=None), "github:missing_data"),
                (self.data["current"], dict(generation=0), "old_generation"),
                (self.data["bindings"], dict(previous=None), "unpaired_revisions")]:
            with self.subTest(change=change), patch.dict(row, change):
                self.assertIn(gap, self.report()["gaps"])
                self.assertEqual(self.status(), "waiting_for_proof")
        del self.issues["8"]
        self.assertEqual(self.report()["attempts"][0]["reason"], "missing_issue")

    def test_missing_and_incomplete_rosters(self):
        del self.old["b"]
        self.assertEqual(self.status("b"), "waiting_for_proof")
        self.snapshot["roster_status"] = "incomplete_generation"
        self.assertEqual(self.status(), "waiting_for_proof")
        self.data["snapshot"] = self.snapshot["claims"]
        with self.assertRaises(ValueError):
            self.report()
        self.data["bindings"] = dict(previous=None, projects={})
        self.assertEqual(self.report()["attempts"], [])
        self.assertEqual(set(self.report()["unbound_claims"]), {"8", "9", "10"})

    def test_conflicts_and_reused_ids(self):
        self.leases.append(dict(self.leases[0], attempt_id="other", generation=2))
        self.assertEqual(self.status("b"), "conflicting_ownership")
        self.assertEqual(len(self.report()["assignments"]["9"]), 2)
        self.leases[-1].update(issue="10", attempt_id="a")
        self.assertEqual(self.status(), "conflicting_ownership")
        self.assertEqual(self.status("c"), "conflicting_ownership")

    def test_outstanding_predecessor_blocks_landing_and_replacement(self):
        for state, worker in (("expired", None), ("completed", "exited")):
            with self.subTest(state=state):
                predecessors = [dict(self.old[key], attempt_id=key, state=state,
                                     expires=100, worker=worker) for key in ("a", "c")]
                with patch.dict(self.east, data=self.leases + predecessors):
                    report = self.report()
                    landed, _, replaced = report["attempts"]
                    self.assertEqual(landed["status"], "waiting_for_proof")
                    self.assertEqual(landed["reason"], "unverified_live_owner")
                    self.assertEqual(replaced["status"], "conflicting_ownership")
                    self.assertEqual({r["attempt_id"] for r in report["assignments"]["10"]},
                                     {"c", "d"})
        # The original projection attests both predecessors are fully resolved.
        self.assertEqual(self.status(), "independently_completed")
        self.assertEqual(self.status("c"), "superseded")

    def test_unresolved_replacement_and_in_place_generation_change(self):
        self.leases[-1]["worker"] = "exited"
        self.assertEqual(self.report()["attempts"][2]["reason"], "unresolved_replacement")
        self.leases.pop(1)
        self.issues["9"].update(status="reopened", reopens=1)
        self.assertEqual(self.status("b"), "waiting_for_proof")
        self.leases[0]["generation"] = 2
        self.assertEqual(self.status("b"), "superseded")

    def test_newer_assignment_outweighs_old_landing(self):
        self.leases[-1].update(issue="8", attempt_id="a")
        self.assertEqual(self.status(), "superseded")
        self.leases[-1]["generation"] = 1
        self.assertEqual(self.status(), "conflicting_ownership")
        self.leases[-1]["generation"] = None
        self.assertEqual(self.status(), "waiting_for_proof")

    def test_expiry_silence_and_pr_do_not_continue(self):
        self.leases.pop(1)
        self.leases[0]["expires"] = 122
        self.assertEqual(self.status("b", now=122), "waiting_for_proof")
        self.leases[0]["worker"] = None
        self.assertEqual(self.status("b"), "waiting_for_proof")
        self.leases[0]["worker"] = "running"
        self.issues["9"]["associations"] = [dict(pull=20, strength="uncertain")]
        self.assertEqual(self.status("b"), "waiting_for_proof")

    def test_actual_github_adapter(self):
        with tempfile.TemporaryDirectory() as home:
            adapter = Path(__file__).resolve().parents[2] / "integrations/github/run.py"
            data = subprocess.check_output([sys.executable, adapter],
                                           stderr=subprocess.PIPE, env=dict(os.environ, HOME=home))
        self.github["data"] = json.loads(data)
        # Bind issue 1 of the adapter's synthetic Widgets project.
        self.snapshot["claims"]["projects"][WIDGETS]["claims"] = ["1", "9", "10"]
        bound = self.snapshot["last_complete"]["projects"][WIDGETS]["attempts"]
        bound["1"] = bound.pop("8")
        self.old["a"].update(issue="1", pull=11, revision="head-11")
        now = int(datetime(2026, 1, 21, tzinfo=timezone.utc).timestamp() // 60)
        for shard in self.project["shards"].values():
            shard["observed"] = now - 1
        self.github["observed"] = now
        self.assertEqual(self.status(now=now), "independently_completed")

    def test_private_cli_repeats_without_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            paths = [home / k for k in ("snapshot", "bindings", "current")]
            for path in paths:
                path.write_text(json.dumps(self.data[path.name]))
                path.chmod(0o600)

            def invoke(error=False, minute=True):
                command = [sys.executable, "-B", "-m", "operations.restart_reconciliation",
                           "--gap", *paths]
                if minute:
                    command.extend(["--minute", "121"])
                p = subprocess.run(command, capture_output=True, env=dict(os.environ, HOME=directory))
                self.assertEqual(p.returncode, 2 if error else 0, p.stderr)
                self.assertNotIn(directory.encode(), p.stderr + p.stdout)
                if error:
                    self.assertEqual(p.stdout, b"")
                return p.stdout

            before = {p: p.read_bytes() for p in home.iterdir()}
            first = invoke()
            self.assertEqual(first, invoke())
            self.assertEqual(json.loads(first), compare_gap(**self.data, now=121))
            invoke(error=True, minute=False)
            self.assertEqual(before, {p: p.read_bytes() for p in home.iterdir()})
            paths[1].chmod(0o644)
            invoke(error=True)
            paths[1].chmod(0o600)
            paths[2].write_text('{"generation":1,"generation":2,"projects":{}}')
            invoke(error=True)
            paths[2].unlink()
            paths[2].symlink_to(paths[1])
            invoke(error=True)
