"""Offline process replays of the freshness report over the existing observer."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from operations.dispatch_observer import freshness_example as replay
from operations.dispatch_observer.test_observer import APPLE, BERRY, pulse, snapshot


def probe(minute, outcome="unreachable", producer="stream-a"):
    return dict(producer=producer, observed=minute, outcome=outcome)


class FreshnessTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.directory = self.home / "observer"
        self.directory.mkdir(mode=0o700)
        self.state = self.directory / "claims.json"

    def run_observer(self, now, data, heartbeat=None, check=None, flag=True):
        """Return the process result. A check of False passes JSON null as the probe."""
        command = [sys.executable, "-m", "operations.dispatch_observer",
                   "--minute", str(now), "--state-dir", str(self.directory)]
        files = [("queue.json", data, None)]
        if heartbeat is not None:
            files.append(("pulse.json", heartbeat, "--heartbeat"))
        if check is not None:
            files.append(("probe.json", None if check is False else check, "--probe"))
        for name, content, option in files:
            path = self.home / name
            path.write_text(json.dumps(content))
            command.extend([option, str(path)] if option else [str(path)])
        if flag:
            command.append("--freshness")
        return subprocess.run(command, env=dict(os.environ, HOME=str(self.home)),
                              capture_output=True, text=True, check=False)

    def invoke(self, now, data, heartbeat=None, check=None, flag=True):
        result = self.run_observer(now, data, heartbeat, check, flag)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        for hidden in ("synthetic-task-detail", "restricted-scope"):
            self.assertNotIn(hidden, result.stdout)
        return json.loads(result.stdout)

    def fresh(self, *args, **options):
        return self.invoke(*args, **options)["freshness"]

    def test_hour_of_queue_updates_then_reconnect_with_invisible_claims(self):
        conditions = {0: "healthy", 61: "healthy"}
        conditions.update(dict.fromkeys(range(1, 5), "stale_cache"))
        conditions.update(dict.fromkeys(range(5, 45), "lost_connectivity"))
        conditions.update(dict.fromkeys(range(45, 50), "stale_cache"))
        conditions.update(dict.fromkeys(range(50, 61), "delayed_publication"))
        # The stale claims plus every claim made while nothing was published.
        guarded = {APPLE: {"work-00", "work-01", "work-06", "work-07"}, BERRY: {"work-01"}}
        no_pr_total = actual_total = 0
        for minute, export, heartbeat, check in replay.steps():
            fresh = self.fresh(minute, export, heartbeat, check)
            for repo, (issues, claims) in replay.truth(minute).items():
                row = fresh["projects"][repo]
                actual = len(set(issues) - claims)
                bound = row["unclaimed"]
                self.assertLessEqual(bound["lower"], actual)
                self.assertGreaterEqual(bound["upper"], actual)
                self.assertEqual(row["queue"], dict(observed=minute, age=0, open=len(issues),
                                                    problem=None))
                if conditions[minute] == "healthy":
                    self.assertEqual(row["condition"],
                                     "healthy_claimed" if claims else "healthy_empty")
                    self.assertEqual(row["current"], dict(ownership="reconciled",
                                                          claims=len(claims)))
                    self.assertEqual(row["last_known"], dict(
                        reconciled=minute, age=0, claims=len(claims), in_queue=len(claims)))
                    self.assertEqual(bound, dict(lower=actual, upper=actual,
                                                 confirmed=sorted(set(issues) - claims)))
                    continue
                no_pr_total += len(issues)
                actual_total += actual
                self.assertEqual(row["condition"], conditions[minute])
                # The count last seen stays apart from what is true now.
                first = len(replay.truth(0)[repo][1])
                self.assertEqual(row["last_known"], dict(
                    reconciled=0, age=minute, claims=first,
                    in_queue=len(replay.truth(0)[repo][1] & set(issues))))
                self.assertEqual(row["current"], dict(ownership="unknown", claims=None))
                # Null, never an empty list: no issue is called free while unseen.
                self.assertEqual(bound, dict(lower=0, upper=len(issues), confirmed=None))
        # Hand-worked issue-minutes over the 60 silent minutes. Apple has 442 open
        # and 268 unclaimed, Berry 180 and 152. Calling every open issue without
        # a PR idle would overstate unclaimed work by 202 issue-minutes.
        self.assertEqual((no_pr_total, actual_total), (622, 420))
        # The reconnect lists exactly the unclaimed issues.
        final = fresh["projects"]
        self.assertEqual(final[APPLE]["unclaimed"]["confirmed"],
                         ["work-02", "work-03", "work-04", "work-05", "work-08"])
        self.assertEqual(final[BERRY]["unclaimed"]["confirmed"], ["work-00", "work-02"])
        for repo, issues in guarded.items():
            self.assertFalse(issues.intersection(final[repo]["unclaimed"]["confirmed"]))
        self.assertEqual(fresh["last_heartbeat"], dict(observed=61, age=0))
        saved = json.loads(self.state.read_text())
        self.assertEqual(saved["projects"][APPLE]["claims"], ["work-00", "work-06", "work-07"])

    def test_no_claims_is_confirmed_only_by_a_reconciled_observation(self):
        never = self.fresh(1, snapshot(1))["projects"][APPLE]
        self.assertEqual(never["condition"], "unreconciled_evidence")
        # No inventory and no positive evidence: there is no count to show.
        unknown = dict(reconciled=None, age=None, claims=None, in_queue=None)
        self.assertEqual(never["last_known"], unknown)
        self.assertEqual(never["unclaimed"], dict(lower=0, upper=4, confirmed=None))
        silent = snapshot(2)
        silent["projects"][APPLE]["dispatcher"] = None
        silent["projects"][APPLE]["observed"]["dispatcher"] = None
        cases = [(None, "never_reconciled"), (probe(2), "lost_connectivity"),
                 (probe(2, "reachable"), "delayed_publication")]
        for check, expected in cases:
            row = self.fresh(2, silent, check=check)["projects"][APPLE]
            self.assertEqual(row["condition"], expected)
            self.assertEqual(row["last_known"], unknown)
            self.assertEqual(row["current"], dict(ownership="unknown", claims=None))
            self.assertEqual(row["unclaimed"], dict(lower=0, upper=4, confirmed=None))
        empty = self.fresh(3, snapshot(3), pulse(3, status="idle"))["projects"][APPLE]
        self.assertEqual(empty["condition"], "healthy_empty")
        self.assertEqual(empty["current"], dict(ownership="reconciled", claims=0))
        self.assertEqual(empty["unclaimed"], dict(
            lower=4, upper=4, confirmed=["work-00", "work-01", "work-02", "work-03"]))
        # Supplying the cached export again proves nothing about minute 4.
        cached = self.fresh(4, snapshot(3), pulse(3, status="idle"))["projects"][APPLE]
        self.assertEqual(cached["condition"], "stale_cache")
        self.assertEqual(cached["last_known"], dict(reconciled=3, age=1, claims=0, in_queue=0))
        self.assertEqual(cached["current"], dict(ownership="unknown", claims=None))
        self.assertEqual(cached["unclaimed"], dict(lower=0, upper=4, confirmed=None))

    def test_claims_seen_without_any_inventory_are_counted_as_holds(self):
        row = self.fresh(1, snapshot(1, "work-00", "work-09"))["projects"][APPLE]
        self.assertEqual(row["condition"], "unreconciled_evidence")
        self.assertEqual(row["last_known"], dict(reconciled=None, age=None, claims=2,
                                                 in_queue=1))
        self.assertEqual(row["unclaimed"], dict(lower=0, upper=4, confirmed=None))

    def test_probe_must_be_fresh_pinned_and_not_overtaken(self):
        self.invoke(10, snapshot(10, "work-00"), pulse(10))
        silent = snapshot(12)
        silent["projects"][APPLE]["dispatcher"] = None
        silent["projects"][APPLE]["observed"]["dispatcher"] = None
        cases = [
            (None, "missing", "stale_cache"), (False, "missing", "stale_cache"),
            (probe(8), "stale", "stale_cache"), (probe(13), "future", "stale_cache"),
            (probe(12, producer="stream-b"), "different_producer", "stale_cache"),
            (probe(9, "reachable"), "superseded", "stale_cache"),
            (probe(12, "inconclusive"), "inconclusive", "stale_cache"),
            (probe(10), None, "lost_connectivity"), (probe(12), None, "lost_connectivity"),
            (probe(10, "reachable"), None, "delayed_publication"),
        ]
        for check, problem, expected in cases:
            fresh = self.fresh(12, silent, check=check)
            self.assertEqual(fresh["probe"]["problem"], problem)
            if check:
                self.assertEqual(fresh["probe"]["outcome"], check["outcome"])
                self.assertEqual(fresh["probe"]["age"], 12 - check["observed"])
            else:
                self.assertEqual(fresh["probe"], dict(outcome=None, observed=None, age=None,
                                                      problem="missing"))
            row = fresh["projects"][APPLE]
            self.assertEqual(row["condition"], expected)
            self.assertEqual(row["last_known"], dict(reconciled=10, age=2, claims=1, in_queue=1))
            self.assertEqual(row["unclaimed"], dict(lower=0, upper=4, confirmed=None))
        self.assertEqual(fresh["last_heartbeat"], dict(observed=10, age=2))

    def test_loss_reported_after_the_last_publication_overrides_it(self):
        report = self.invoke(10, snapshot(10, "work-00"), pulse(10), probe(10))
        row = report["freshness"]["projects"][APPLE]
        self.assertEqual(report["projects"][APPLE]["ownership"], "reconciled")
        self.assertEqual(row["condition"], "lost_connectivity")
        self.assertEqual(row["current"], dict(ownership="unknown", claims=None))
        self.assertEqual(row["unclaimed"], dict(lower=0, upper=4, confirmed=None))
        # A later accepted pulse outranks the earlier probe.
        later = self.fresh(12, snapshot(12, "work-00"), pulse(12), probe(11))
        self.assertEqual(later["probe"]["problem"], "superseded")
        self.assertEqual(later["projects"][APPLE]["condition"], "healthy_claimed")
        self.assertEqual(later["projects"][APPLE]["unclaimed"]["confirmed"],
                         ["work-01", "work-02", "work-03"])

    def test_late_partial_and_contradictory_evidence(self):
        self.invoke(10, snapshot(10, "work-00"), pulse(10))
        older = snapshot(11)
        older["projects"][APPLE]["observed"]["dispatcher"] = 10
        cases = [
            # A live pulse with the same claim minute means the claims are late.
            (11, older, pulse(11), None, "delayed_publication"),
            (12, snapshot(12), pulse(12, reconciled=False), None, "unreconciled_evidence"),
            (13, snapshot(13), None, None, "unreconciled_evidence"),
            (14, snapshot(14), pulse(14, producer="stream-b"), probe(14, "reachable"),
             "unreconciled_evidence"),
        ]
        future = snapshot(15)
        future["projects"][APPLE]["observed"]["dispatcher"] = 16
        cases.append((15, future, pulse(15), None, "unreconciled_evidence"))
        old = snapshot(20)
        old["projects"][APPLE]["observed"]["dispatcher"] = 16
        cases.append((20, old, pulse(20), None, "delayed_publication"))
        for now, data, heartbeat, check, expected in cases:
            report = self.invoke(now, data, heartbeat, check)
            row = report["freshness"]["projects"][APPLE]
            self.assertEqual(row["condition"], expected, now)
            self.assertTrue(report["projects"][APPLE]["gaps"])
            self.assertEqual(row["last_known"], dict(reconciled=10, age=now - 10, claims=1,
                                                     in_queue=1))
            self.assertEqual(row["unclaimed"], dict(lower=0, upper=4, confirmed=None))

    def test_missing_queue_is_not_an_empty_queue(self):
        self.invoke(1, snapshot(1, "work-00"), pulse(1))
        data = snapshot(2)
        data["projects"][APPLE]["queue"] = None
        missing = self.fresh(2, data, pulse(2))["projects"][APPLE]
        self.assertEqual(missing["queue"], dict(observed=2, age=0, open=None, problem="missing"))
        self.assertEqual(missing["last_known"], dict(reconciled=1, age=1, claims=1,
                                                     in_queue=None))
        self.assertEqual(missing["unclaimed"], dict(lower=0, upper=None, confirmed=None))
        data = snapshot(7)
        data["projects"][APPLE]["observed"]["queue"] = 3
        stale = self.fresh(7, data, pulse(7))["projects"][APPLE]
        self.assertEqual(stale["queue"], dict(observed=3, age=4, open=None, problem="stale"))
        self.assertIsNone(stale["unclaimed"]["upper"])
        data = snapshot(8)
        data["projects"][APPLE]["queue"] = {}
        data["projects"][APPLE]["dispatcher"]["tasks"] = []
        empty = self.fresh(8, data, pulse(8))["projects"][APPLE]
        self.assertEqual(empty["condition"], "healthy_empty")
        self.assertEqual(empty["queue"], dict(observed=8, age=0, open=0, problem=None))
        self.assertEqual(empty["unclaimed"], dict(lower=0, upper=0, confirmed=[]))

    def test_projects_are_classified_separately(self):
        data = snapshot(5, "work-00")
        data["projects"][BERRY] = snapshot(5)["projects"][APPLE]
        data["projects"][BERRY]["dispatcher"]["claims"] = None
        rows = self.fresh(5, data, pulse(5), probe(5, "reachable"))["projects"]
        self.assertEqual(rows[APPLE]["condition"], "healthy_claimed")
        self.assertEqual(rows[BERRY]["condition"], "unreconciled_evidence")
        self.assertIsNone(rows[BERRY]["unclaimed"]["confirmed"])

    def test_report_only_and_invalid_probes(self):
        steps = [(1, snapshot(1, "work-00"), pulse(1), None), (2, snapshot(2), None, probe(2)),
                 (3, snapshot(3, "work-01"), pulse(3), probe(3, "reachable"))]
        plain = [self.invoke(now, data, beat, flag=False) for now, data, beat, _ in steps]
        without = self.state.read_text()
        self.state.unlink()
        for (now, data, beat, check), expected in zip(steps, plain):
            self.assertNotIn("freshness", expected)
            # A probe alone also requests the report.
            report = self.invoke(now, data, beat, check, flag=check is None)
            self.assertIn("freshness", report)
            del report["freshness"]
            self.assertEqual(report, expected)
        self.assertEqual(self.state.read_text(), without)
        self.assertEqual(list(self.directory.iterdir()), [self.state])
        for invalid in (dict(probe(4), outcome="down"), dict(probe(4), observed=None),
                        dict(probe(4), observed=True), dict(probe(4), producer="not a label"),
                        dict(probe(4), address="extra"), dict(outcome="reachable"), [], 4,
                        dict(probe(4), outcome=["unreachable"])):
            result = self.run_observer(4, snapshot(4), pulse(4), invalid)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertEqual(self.state.read_text(), without)

    def test_roster_snapshots_report_freshness_too(self):
        self.invoke(1, snapshot(1, "work-00"), pulse(1))
        claims = json.loads(self.state.read_text())
        self.state.write_text(json.dumps(dict(version=2, claims=claims, roster_status="missing",
                                              last_complete=None)))
        report = self.invoke(2, snapshot(2), pulse(2), probe(2, "reachable"))
        self.assertEqual(report["roster_status"], "missing")
        row = report["freshness"]["projects"][APPLE]
        self.assertEqual(row["condition"], "unreconciled_evidence")
        self.assertEqual(row["last_known"], dict(reconciled=1, age=1, claims=1, in_queue=1))
        self.assertEqual(row["unclaimed"], dict(lower=0, upper=4, confirmed=None))

    def test_example_prints_the_replay(self):
        result = subprocess.run(
            [sys.executable, "-m", "operations.dispatch_observer.freshness_example"],
            env=dict(os.environ, HOME=str(self.home)), capture_output=True, text=True, check=True)
        lines = [" ".join(line.split()) for line in result.stdout.splitlines()]
        self.assertEqual(len(lines), 19)
        self.assertIn("5-32 demo/berry lost_connectivity probe unreachable open 3 "
                      "last known 0 at 0 (0 open) unclaimed 0..3 no-PR count 3 actual 3", lines)
        self.assertIn("50-60 demo/apple delayed_publication probe reachable open 8 "
                      "last known 2 at 0 (1 open) unclaimed 0..8 no-PR count 8 actual 5", lines)
        self.assertEqual(list(self.home.iterdir()), [self.directory])


if __name__ == "__main__":
    unittest.main()
