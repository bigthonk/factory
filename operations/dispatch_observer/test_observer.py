"""Offline process replays using the existing queue exporter."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from integrations.queue_export.example import example, sample
from integrations.queue_export.export import export
from scheduling.refill.example import project


APPLE = "demo/apple"
BERRY = "demo/berry"


def pulse(minute, generation=1, status="active", reconciled=True, producer="stream-a"):
    return dict(observed=minute, generation=generation, producer=producer,
                status=status, reconciled=reconciled)


def snapshot(minute, *claims):
    source = project(4)
    source["observed"] = dict(queue=minute, dispatcher=minute)
    source["dispatcher"]["claims"] = [
        dict(issue=issue, reads=[], writes=["restricted-scope"]) for issue in claims]
    source["dispatcher"]["tasks"][0]["reads"] = ["synthetic-task-detail"]
    return dict(projects={APPLE: source})


class ObserverTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.directory = self.home / "observer"
        self.directory.mkdir(mode=0o700)
        self.state = self.directory / "claims.json"

    def invoke(self, now, data, heartbeat=None, error=False):
        path = self.home / "queue.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        command = [sys.executable, "-m", "operations.dispatch_observer", str(path),
                   "--minute", str(now), "--state-dir", str(self.directory)]
        if heartbeat is not None:
            beat = self.home / "pulse.json"
            beat.write_text(json.dumps(heartbeat))
            command.extend(["--heartbeat", str(beat)])
        result = subprocess.run(command, env=dict(os.environ, HOME=str(self.home)),
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 2 if error else 0, result.stderr)
        for content in (result.stdout, result.stderr):
            self.assertNotIn("synthetic-task-detail", content)
            self.assertNotIn("restricted-scope", content)
        if error:
            self.assertEqual(result.stdout, "")
            return
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_queue_export_through_silence(self):
        bundle = example()
        healthy = self.invoke(60, export(bundle, 60)[0], pulse(60))
        self.assertEqual(healthy["status"], "active")
        apple = healthy["projects"][APPLE]
        self.assertEqual(apple["ready"], dict(lower=15, upper=15))
        self.assertEqual(apple["ownership"], "reconciled")
        self.assertEqual(len(apple["held"]), 12)
        self.assertEqual(apple["last_reconciled"], 58)
        self.assertEqual(healthy["projects"][BERRY]["ready"], dict(lower=30, upper=30))

        for now, status in [(61, "missing_telemetry"), (65, "stale_producer")]:
            for source in bundle["projects"].values():
                source["queue"]["observed"] = now
                source["dispatcher"] = source["assignments"] = None
                source["prs"] = sample(now, [])
            silent = self.invoke(now, export(bundle, now)[0])
            self.assertEqual(silent["status"], status)
            self.assertEqual(silent["heartbeat_problem"], "missing")
            self.assertEqual(silent["heartbeat_watermarks"]["observed"], 60)
            row = silent["projects"][APPLE]
            self.assertEqual(row["ownership"], "unknown")
            self.assertEqual(row["observed"], dict(queue=now, dispatcher=None))
            self.assertEqual(row["held"], apple["held"])
            self.assertEqual(row["ready"], dict(lower=0, upper=16))
            self.assertEqual(silent["projects"][BERRY]["ready"], dict(lower=0, upper=30))

    def test_restart_replay_and_recovery(self):
        self.invoke(10, snapshot(10, "work-00"), pulse(10))
        partial = self.invoke(11, snapshot(11, "work-01"), pulse(11, 2, reconciled=False))
        self.assertEqual(partial["projects"][APPLE]["gaps"], {"heartbeat": "partial"})
        old = self.invoke(12, snapshot(12), pulse(12, 1, "idle"))
        self.assertEqual(old["heartbeat_problem"], "old_generation")
        replay = self.invoke(13, snapshot(13), pulse(11, 2, "idle"))
        self.assertEqual(replay["heartbeat_problem"], "replay")
        older = snapshot(14)
        older["projects"][APPLE]["observed"]["dispatcher"] = 12
        delayed = self.invoke(14, older, pulse(14, 2))
        self.assertEqual(delayed["projects"][APPLE]["gaps"]["dispatcher"], "replay")
        for report in (partial, old, replay, delayed):
            row = report["projects"][APPLE]
            self.assertEqual(row["held"], ["work-00", "work-01"])
            self.assertEqual(row["ready"], dict(lower=0, upper=2))
            self.assertEqual(row["last_reconciled"], 10)
        recovered = self.invoke(15, snapshot(15, "work-01"), pulse(15, 2))
        row = recovered["projects"][APPLE]
        self.assertEqual(row["held"], ["work-01"])
        self.assertEqual(row["ready"], dict(lower=3, upper=3))
        self.assertEqual(row["last_reconciled"], 15)
        # Old positives cannot resurrect a claim superseded by recovery.
        stale = self.invoke(19, snapshot(11, "work-00"), pulse(11, 2))
        self.assertEqual(stale["status"], "stale_producer")
        self.assertEqual(stale["projects"][APPLE]["held"], ["work-01"])
        self.assertIsNone(stale["projects"][APPLE]["ready"]["upper"])

    def test_no_heartbeat_then_partial_empty_and_explicit_states(self):
        first = self.invoke(5, snapshot(5, "work-00"))
        self.assertEqual(first["status"], "missing_telemetry")
        self.assertIsNone(first["heartbeat_watermarks"])
        paused = self.invoke(6, snapshot(6), pulse(6, status="paused", reconciled=False))
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["projects"][APPLE]["held"], ["work-00"])
        foreign = self.invoke(7, snapshot(7), pulse(7, producer="stream-b"))
        self.assertEqual(foreign["heartbeat_problem"], "different_producer")
        self.assertEqual(foreign["projects"][APPLE]["held"], ["work-00"])
        idle = self.invoke(8, snapshot(8), pulse(8, status="idle"))
        self.assertEqual(idle["status"], "idle")
        self.assertEqual(idle["projects"][APPLE]["held"], [])
        self.assertEqual(idle["projects"][APPLE]["ready"], dict(lower=4, upper=4))

    def test_unusable_evidence_never_clears_claims(self):
        self.invoke(8, snapshot(8, "work-00"), pulse(8))
        for now, sample_time, queue_time, dispatch_time in [
                (9, 10, 9, 9), (10, 9, 10, 10), (11, 11, 9, 11),
                (12, 12, None, 12), (13, 13, 13, 14), (14, 14, 14, None)]:
            data = snapshot(now)
            data["projects"][APPLE]["observed"] = dict(queue=queue_time, dispatcher=dispatch_time)
            report = self.invoke(now, data, pulse(sample_time))
            row = report["projects"][APPLE]
            self.assertEqual(row["held"], ["work-00"])
            self.assertEqual(row["ownership"], "unknown")
            self.assertTrue(row["gaps"])
            self.assertEqual(row["ready"]["upper"], None if now in (11, 12) else 3)
        stale = self.invoke(20, snapshot(20), pulse(15, status="paused"))
        self.assertEqual(stale["status"], "stale_producer")
        self.assertEqual(stale["projects"][APPLE]["held"], ["work-00"])

    def test_missing_project_and_collections(self):
        other = snapshot(5, "work-00")
        other["projects"][BERRY] = other["projects"].pop(APPLE)
        self.invoke(5, other, pulse(5))
        just_apple = self.invoke(6, snapshot(6), pulse(6))
        self.assertNotIn(BERRY, just_apple["projects"])
        other["projects"][BERRY]["dispatcher"]["claims"] = None
        other["projects"][BERRY]["observed"] = dict(queue=7, dispatcher=7)
        unknown = self.invoke(7, other, pulse(7))["projects"][BERRY]
        self.assertEqual(unknown["held"], ["work-00"])
        self.assertEqual(unknown["gaps"]["claims"], "missing")
        other["projects"][BERRY]["queue"] = None
        self.assertIsNone(self.invoke(8, other)["projects"][BERRY]["ready"]["upper"])

    def test_same_minute_restart_and_undated_claims(self):
        self.invoke(10, snapshot(10, "work-00"), pulse(10))
        restart = snapshot(10, "work-01")
        restart["projects"][APPLE]["observed"]["dispatcher"] = None
        report = self.invoke(11, restart, pulse(10, 2))
        self.assertEqual(report["heartbeat_problem"], "replay")
        self.assertEqual(report["heartbeat_watermarks"]["generation"], 2)
        prior = self.invoke(12, snapshot(11), pulse(12))
        self.assertEqual(prior["heartbeat_problem"], "old_generation")
        delayed = self.invoke(12, snapshot(11), pulse(12, 2))
        self.assertEqual(delayed["projects"][APPLE]["held"], ["work-00", "work-01"])
        self.assertEqual(delayed["projects"][APPLE]["gaps"], {"dispatcher": "replay"})
        fresh = self.invoke(13, snapshot(13), pulse(13, 2))
        self.assertEqual(fresh["projects"][APPLE]["held"], [])

    def test_empty_queue_is_distinct_from_no_queue(self):
        data = snapshot(1)
        data["projects"][APPLE]["queue"] = {}
        empty = self.invoke(1, data)
        self.assertEqual(empty["projects"][APPLE]["ready"], dict(lower=0, upper=0))
        self.assertEqual(empty["projects"][APPLE]["ownership"], "unknown")
        data["projects"][APPLE]["queue"] = None
        missing = self.invoke(2, data)
        self.assertEqual(missing["projects"][APPLE]["ready"], dict(lower=0, upper=None))

    def test_private_minimal_snapshot_and_validation(self):
        self.invoke(1, snapshot(1, "work-00"), pulse(1))
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.directory.iterdir()), [self.state])
        saved = self.state.read_text()
        self.assertEqual(json.loads(saved), dict(
            version=1, heartbeat=dict(producer="stream-a", generation=1, observed=1),
            projects={APPLE: dict(claims=["work-00"], queue=1, dispatcher=1, reconciled=1)}))
        bad = snapshot(2)
        bad["projects"][APPLE]["dispatcher"]["tasks"][0]["body"] = "synthetic-task-detail"
        self.invoke(2, bad, pulse(2), error=True)
        self.invoke(2, '{"projects": {}, "projects": {}}', error=True)
        for invalid in (pulse(2, True), pulse(2, reconciled=1), pulse(2, status="down")):
            self.invoke(2, snapshot(2), invalid, error=True)
        self.directory.chmod(0o755)
        self.invoke(2, snapshot(2), pulse(2), error=True)
        self.directory.chmod(0o700)
        self.assertEqual(self.state.read_text(), saved)
        self.state.write_text("{}")
        self.invoke(2, snapshot(2), pulse(2), error=True)
        self.assertEqual(self.state.read_text(), "{}")
