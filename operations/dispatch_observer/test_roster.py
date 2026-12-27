"""Offline, private observer and restart handoffs."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from operations.dispatch_observer.__main__ import run
from operations.dispatch_observer.roster import refresh
from operations.dispatch_observer.roster_example import example


WIDGETS = "example/widgets"
PARTS = "example/parts"
OBSERVER = "operations.dispatch_observer"


def pulse(minute):
    return dict(producer="stream-a", generation=1, observed=minute, status="active", reconciled=True)


class RosterTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.state = self.home / "state"
        self.state.mkdir(mode=0o700)
        self.snapshot = self.state / "claims.json"

    def save(self, name, data):
        path = self.home / name
        path.write_text(json.dumps(data))
        path.chmod(0o600)
        return path

    def invoke(self, module, *args, error=False, status=None):
        proc = subprocess.run([sys.executable, "-m", module, *args], text=True,
                              env=dict(os.environ, HOME=str(self.home)), capture_output=True)
        self.assertEqual(proc.returncode, 2 if error else 0, proc.stderr)
        self.assertNotIn(str(self.home), proc.stdout + proc.stderr)
        self.assertNotIn("synthetic-detail", proc.stdout + proc.stderr)
        if error:
            self.assertEqual(proc.stdout, "")
            return
        self.assertEqual(proc.stderr, f"roster_status={status}\n" if status else "")
        return json.loads(proc.stdout)

    def observe(self, sample, minute=60, enabled=True, error=False):
        args = [self.save("queue", sample["queue"]), "--heartbeat", self.save("beat", pulse(minute)),
                "--state-dir", self.state, "--minute", str(minute)]
        if enabled:
            args.extend(["--roster-source", self.save("source", sample["source"])])
        return self.invoke(OBSERVER, *args, error=error)

    def recover(self, sample, status="complete", error=False):
        return self.invoke(OBSERVER + ".recover", self.snapshot, self.save("new", sample["restart"]),
                           "--minute", "66", status=status, error=error)

    def test_restart_and_same_issue_replacement(self):
        sample = example()
        self.assertEqual(self.observe(sample)["roster_status"], "complete")
        before = self.snapshot.read_bytes()
        self.assertEqual(self.snapshot.stat().st_mode & 0o777, 0o600)
        saved = json.loads(before)
        self.assertEqual(saved["version"], 2)
        self.assertEqual(saved["last_complete"], dict(
            previous=dict(producer="stream-a", generation=1, observed=60),
            projects={WIDGETS: dict(expected=["east", "west"],
                                    attempts={"8": ["a"], "9": ["b"], "10": ["c"]}),
                      PARTS: dict(expected=["east", "west"], attempts={"10": ["c"]})}))
        self.assertNotIn(b"writes", before)
        report = self.recover(sample)
        self.assertEqual(report, self.recover(sample))
        projects = report["projects"]
        self.assertEqual(projects[PARTS]["gaps"], ["east:missing"])
        self.assertEqual(projects[PARTS]["claims"]["10"]["proposal"], "hold")
        self.assertEqual({i: v["proposal"] for i, v in projects[WIDGETS]["claims"].items()},
                         {"8": "hold", "9": "resume", "10": "release_review"})
        # Identical negative evidence, but the exited worker is a replacement.
        sample["restart"]["projects"][WIDGETS]["shards"]["west"]["data"][0]["attempt_id"] = "new"
        result = self.recover(sample)["projects"][WIDGETS]["claims"]["10"]
        self.assertEqual(result["proposal"], "hold")
        self.assertEqual(result["reasons"], ["missing_lease", "other_attempt"])
        self.assertEqual(self.snapshot.read_bytes(), before)

    def test_multiple_attempts_require_every_exit(self):
        sample = example()
        east = sample["source"]["projects"][WIDGETS]["shards"]["east"]
        east["data"].append(dict(issue="10", attempt_id="older"))
        self.observe(sample)
        result = self.recover(sample)["projects"][WIDGETS]["claims"]["10"]
        self.assertEqual(result["attempts"], ["c", "older"])
        self.assertEqual(result["proposal"], "hold")

    def test_legacy_and_missing_do_not_infer_bindings(self):
        sample = example()

        def check_missing():
            project = self.recover(sample, "missing")["projects"][WIDGETS]
            self.assertIn("missing_roster", project["gaps"])
            self.assertTrue(all(row["proposal"] == "hold" for row in project["claims"].values()))

        self.observe(sample, enabled=False)
        self.assertEqual(json.loads(self.snapshot.read_text())["version"], 1)
        check_missing()
        self.observe(example(61), 61)
        claims = self.recover(sample)["projects"][WIDGETS]["claims"]
        self.assertEqual(claims["9"]["proposal"], "resume")
        missing = self.observe(example(62), 62, enabled=False)
        self.assertEqual(missing["roster_status"], "missing")
        check_missing()

    def test_partial_retains_prior_holds_until_confirmed_empty(self):
        def empty(minute):
            sample = example(minute)
            for project in sample["queue"]["projects"].values():
                project["dispatcher"]["claims"] = []
            for project in sample["source"]["projects"].values():
                for shard in project["shards"].values():
                    shard["data"] = []
            return sample

        self.observe(example())
        last = json.loads(self.snapshot.read_text())["last_complete"]
        partial = empty(61)
        del partial["source"]["projects"][PARTS]["shards"]["east"]
        status = "incomplete_generation"
        self.assertEqual(self.observe(partial, 61)["roster_status"], status)
        self.assertEqual(json.loads(self.snapshot.read_text())["last_complete"], last)
        claims = self.recover(partial, status)["projects"][WIDGETS]["claims"]
        self.assertEqual(set(claims), {"8", "9", "10"})
        self.assertTrue(all(row["proposal"] == "hold" for row in claims.values()))
        complete = empty(62)
        self.assertEqual(self.observe(complete, 62)["roster_status"], "confirmed_empty")
        complete["restart"]["projects"] = {}
        projects = self.recover(complete, "confirmed_empty")["projects"]
        self.assertEqual(projects[WIDGETS]["claims"], {})

    def test_incomplete_or_conflicting_generation(self):
        for change in (dict(data=None), dict(complete=False), dict(generation=2),
                       dict(observed=59), dict(producer="other"), dict(data=[]),
                       dict(data=[dict(issue="10", attempt_id="a")])):
            with self.subTest(change=change):
                sample = example()
                sample["source"]["projects"][WIDGETS]["shards"]["west"].update(change)
                empty = dict(version=1, heartbeat=None, projects={})
                saved, report = refresh(sample["queue"], pulse(60), empty, 60, sample["source"])
                self.assertEqual(report["roster_status"], "incomplete_generation")
                self.assertIsNone(saved["last_complete"])
                self.assertEqual(report["projects"][WIDGETS]["ownership"], "unknown")

    def test_interrupted_replacement_keeps_paired_snapshot(self):
        self.observe(example())
        before = self.snapshot.read_bytes()
        sample = example(61)
        sample["source"]["projects"][WIDGETS]["shards"]["west"]["data"][0]["attempt_id"] = "new"
        args = argparse.Namespace(export=self.save("queue", sample["queue"]), minute=61,
                                  heartbeat=self.save("beat", pulse(61)), state_dir=self.state,
                                  roster_source=self.save("source", sample["source"]))
        with patch("os.replace", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            run(args)
        self.assertEqual(list(self.state.iterdir()), [self.snapshot])
        self.assertEqual(self.snapshot.read_bytes(), before)
        lease = sample["restart"]["projects"][WIDGETS]["shards"]["west"]["data"][0]
        lease["attempt_id"] = "new"
        old = self.recover(sample)["projects"][WIDGETS]["claims"]["10"]
        self.assertEqual(old["attempts"], ["c"])
        self.assertEqual(old["proposal"], "hold")
        lease["attempt_id"] = "c"
        self.observe(sample, 61)
        result = self.recover(sample)["projects"][WIDGETS]["claims"]["10"]
        self.assertEqual(result["attempts"], ["new"])
        self.assertEqual(result["proposal"], "hold")

    def test_private_files_strict_fields_and_binding(self):
        sample = example()
        self.observe(sample)
        before = self.snapshot.read_bytes()
        for extra in (dict(attempt_id="part/synthetic-detail"), dict(note="synthetic-detail")):
            bad = example(61)
            bad["source"]["projects"][WIDGETS]["shards"]["west"]["data"][0].update(extra)
            self.observe(bad, 61, error=True)
        source = self.home / "source"
        source.write_text(json.dumps(sample["source"]))
        source.chmod(0o644)
        self.invoke(OBSERVER, self.home / "queue", "--state-dir", self.state,
                    "--minute", "61", "--roster-source", source, error=True)
        self.assertEqual(self.snapshot.read_bytes(), before)
        self.snapshot.chmod(0o644)
        self.recover(sample, error=True)
        self.snapshot.chmod(0o600)
        sample["restart"]["projects"][WIDGETS]["attempts"] = {"10": ["new"]}
        self.recover(sample, error=True)
        broken = json.loads(before)
        broken["last_complete"]["previous"]["generation"] = 0
        self.snapshot.write_text(json.dumps(broken))
        self.recover(example(), error=True)
