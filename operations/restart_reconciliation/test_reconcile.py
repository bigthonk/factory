"""Offline replay across independent processes and existing producers."""
from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from operations.dispatch_observer.observer import observe
from operations.restart_reconciliation.reconcile import reconcile
from scheduling.refill.example import project
from workers.leases import Leases


HERE = Path(__file__).parent
WIDGETS = "example/widgets"
PARTS = "example/parts"


class RestartTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.snapshot = json.loads((HERE / "claims.json").read_text())
        self.evidence = json.loads((HERE / "evidence.json").read_text())
        self.project = self.evidence["projects"][WIDGETS]
        self.west = self.project["shards"]["west"]
        self.github = self.project["github"]
        self.lease = self.west["data"][0]

    def invoke(self, *args, error=False):
        result = subprocess.run([sys.executable, *args], env=dict(os.environ, HOME=str(self.home)),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2 if error else 0, result.stderr)
        self.assertNotIn("synthetic-detail", result.stdout + result.stderr)
        if error:
            self.assertEqual(result.stdout, "")
            return
        return result.stdout

    def item(self, issue="10"):
        return reconcile(self.snapshot, self.evidence, 66)["projects"][WIDGETS]["claims"][issue]

    def test_process_replay(self):
        self.snapshot["projects"][WIDGETS]["claims"].append("10")
        self.project["attempts"]["10"].append("c")
        self.west["data"].append(self.lease)
        self.github["data"]["issues"]["8"]["reason"] = "synthetic-detail"
        paths = [self.home / name for name in ("claims.json", "evidence.json")]
        for path, data in zip(paths, [self.snapshot, self.evidence]):
            path.write_text(json.dumps(data))
            path.chmod(0o600)
        command = ["-m", "operations.restart_reconciliation", *paths, "--minute", "66"]
        before = {p: p.read_bytes() for p in self.home.iterdir()}
        first = self.invoke(*command)
        self.assertEqual(first, self.invoke(*command))
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.iterdir()})
        reports = json.loads(first)["projects"]
        self.assertEqual(reports[PARTS]["gaps"], ["east:missing"])
        self.assertEqual(reports[PARTS]["claims"]["10"]["proposal"], "hold")
        claims = reports[WIDGETS]["claims"]
        self.assertEqual({k: v["proposal"] for k, v in claims.items()},
                         {"8": "hold", "9": "resume", "10": "release_review"})
        self.assertEqual(claims["8"]["pulls"], [20])
        self.assertTrue(claims["8"]["leases"][0]["associated"])
        self.assertEqual(claims["10"]["attempts"], ["c"])
        self.assertEqual(len(claims["10"]["leases"]), 1)
        self.assertEqual(claims["10"]["pulls"], [])

    def test_actual_observer_lease_and_late_github_export(self):
        leases = Leases(self.home)
        leases.advance(60)
        attempt = leases.claim("8").attempt_id
        source = project(0)
        source["dispatcher"]["claims"] = [dict(issue="8", reads=[], writes=["part"])]
        pulse = dict(self.snapshot["heartbeat"], status="active", reconciled=True)
        self.snapshot, _ = observe(dict(projects={WIDGETS: source}), pulse,
                                   dict(version=1, heartbeat=None, projects={}), 60)
        leases.advance(5)
        with closing(sqlite3.connect((self.home / "leases.sqlite").as_uri() + "?mode=ro",
                                     uri=True)) as db:
            db.row_factory = sqlite3.Row
            row = dict(db.execute("SELECT issue, attempt_id, state, expires FROM attempts").fetchone())
        del self.evidence["projects"][PARTS]
        self.project["attempts"] = {"8": [attempt]}
        self.project["shards"]["east"]["data"] = []
        self.west["data"] = [dict(row, worker="exited")]
        self.github["data"] = {"issues": {"8": self.github["data"]["issues"]["10"]}}
        self.assertEqual(self.item("8")["proposal"], "release_review")
        self.github["data"] = json.loads(self.invoke("integrations/github/run.py"))
        self.github["observed"] = 67
        report = reconcile(self.snapshot, self.evidence, 67)["projects"][WIDGETS]
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["claims"]["8"]["proposal"], "hold")
        self.assertEqual(report["claims"]["8"]["pulls"], [20])
        self.assertIn("associated_pr", report["claims"]["8"]["reasons"])

    def test_expiry_and_lease_disposition_do_not_prove_termination(self):
        for state in ("expired", "completed", "cancelled", "active"):
            for worker in (None, "running"):
                with self.subTest(state=state, worker=worker):
                    self.lease.update(state=state, worker=worker)
                    self.assertEqual(self.item()["proposal"], "hold")
        self.lease.update(worker="exited", state="active", expires=68)
        self.assertEqual(self.item()["proposal"], "hold")
        self.lease.update(state="cancelled", pull=31)
        self.assertIn("published_pr", self.item()["reasons"])

    def test_no_inference_from_unknown_or_conflicting_attempts(self):
        del self.project["attempts"]["10"]
        self.assertIn("missing_attempt_binding", self.item()["reasons"])
        self.project["attempts"]["10"] = ["old"]
        self.assertIn("other_attempt", self.item()["reasons"])
        self.assertIn("missing_lease", self.item()["reasons"])
        self.project["attempts"]["10"].append("c")
        self.west["data"].append(dict(self.lease, attempt_id="old", worker=None))
        self.assertEqual(self.item()["proposal"], "hold")
        self.west["data"][1]["worker"] = "exited"
        self.assertEqual(self.item()["proposal"], "release_review")
        self.project["shards"]["east"]["data"].append(self.lease)
        self.assertIn("multiple_shard_owners", self.item()["reasons"])

    def test_all_shards_must_cover_restart_even_if_empty(self):
        east = self.project["shards"]["east"]
        for changes in (dict(complete=False), dict(data=None), dict(observed=62),
                        dict(observed=67), dict(generation=1), dict(producer="other")):
            with self.subTest(changes=changes):
                self.project["shards"]["east"] = dict(east, data=[]) | changes
                self.assertEqual(self.item()["proposal"], "hold")
        self.project["shards"]["east"] = dict(east, data=[])
        self.assertEqual(self.item()["proposal"], "release_review")
        self.snapshot["projects"][WIDGETS]["queue"] = 65
        self.assertEqual(self.item()["proposal"], "hold")
        self.snapshot["projects"][WIDGETS]["queue"] = 60
        self.evidence["previous"]["observed"] = 59
        self.assertEqual(self.item()["proposal"], "hold")
        self.evidence["previous"]["observed"] = 60
        self.evidence["generation"] = 1
        for shard in self.project["shards"].values():
            shard["generation"] = 1
        self.assertEqual(self.item()["proposal"], "hold")

    def test_require_later_complete_github_and_positive_open_issue(self):
        for changes in (dict(complete=False), dict(data=None), dict(observed=65),
                        dict(observed=67), dict(observed=None), dict(data={"issues": {}})):
            with self.subTest(changes=changes):
                self.project["github"] = dict(self.github, **changes)
                self.assertEqual(self.item()["proposal"], "hold")
        self.project["github"] = self.github
        issues = self.github["data"]["issues"]
        clear = issues["10"]
        for changes in (dict(associations=None), dict(unidentified_links=1), dict(status="unknown"),
                        dict(github_state="closed"), dict(unidentified_commits=["unknown"]),
                        dict(associations=[dict(pull=31, strength="uncertain")])):
            with self.subTest(changes=changes):
                issues["10"] = dict(clear, **changes)
                self.assertEqual(self.item()["proposal"], "hold")
        del self.project["github"]
        self.assertIsNone(self.item()["pulls"])
        del self.evidence["projects"][WIDGETS]
        self.assertEqual(self.item()["proposal"], "hold")

    def test_private_inputs_and_invalid_evidence(self):
        snapshot, evidence = self.home / "snapshot", self.home / "evidence"
        command = ["-m", "operations.restart_reconciliation", snapshot, evidence, "--minute", "66"]
        snapshot.write_text(json.dumps(self.snapshot))
        snapshot.chmod(0o600)
        evidence.write_text(json.dumps(self.evidence))
        evidence.chmod(0o644)
        self.invoke(*command, error=True)
        evidence.chmod(0o600)
        evidence.write_text('{"synthetic-detail":1,"synthetic-detail":2}')
        self.invoke(*command, error=True)
        evidence.unlink()
        evidence.symlink_to(snapshot)
        self.invoke(*command, error=True)
        invalid = deepcopy(self.evidence)
        invalid["projects"]["example/other"] = {}
        with self.assertRaises(ValueError):
            reconcile(self.snapshot, invalid, 66)
        self.west["data"].append(dict(self.lease, worker="running"))
        with self.assertRaises(ValueError):
            self.item()
