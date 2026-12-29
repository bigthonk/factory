"""Offline process replays of the freshness report over the existing observer."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from integrations.queue_export.example import example
from integrations.queue_export.export import export
from operations.dispatch_observer import freshness_example as replay
from operations.dispatch_observer.test_observer import APPLE, BERRY, pulse, snapshot


def probe(minute, outcome="unreachable", producer="stream-a"):
    return dict(producer=producer, observed=minute, outcome=outcome)


def silent(minute):
    """A fresh queue with no dispatcher data at all."""
    data = snapshot(minute)
    data["projects"][APPLE]["dispatcher"] = None
    data["projects"][APPLE]["observed"]["dispatcher"] = None
    return data


def unknown(upper=4):
    return dict(lower=0, upper=upper, confirmed=None, unverified=None)


def exact(*issues, unverified=()):
    return dict(lower=len(issues), upper=len(issues) + len(unverified),
                confirmed=list(issues), unverified=list(unverified))


NOTHING_PENDING = dict(floor=None, released={})


class FreshnessTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.directory = self.home / "observer"
        self.directory.mkdir(mode=0o700)
        self.state = self.directory / "claims.json"
        self.memory = self.directory / "freshness.json"

    def run_observer(self, now, data, heartbeat=None, check=None, flag=True):
        """Return the process result. A check of False supplies JSON null as the probe."""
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

    def apple(self, *args, **options):
        return self.fresh(*args, **options)["projects"][APPLE]

    def test_hour_of_queue_updates_then_reconnect_with_invisible_claims(self):
        conditions = {0: "healthy", 61: "healthy"}
        conditions.update(dict.fromkeys(range(1, 5), "stale_cache"))
        conditions.update(dict.fromkeys(range(5, 45), "lost_connectivity"))
        conditions.update(dict.fromkeys(range(45, 50), "stale_cache"))
        conditions.update(dict.fromkeys(range(50, 61), "delayed_publication"))
        # The stale claims plus every claim made while nothing was published.
        guarded = {APPLE: {"work-00", "work-01", "work-06", "work-07"}, BERRY: {"work-01"}}
        no_pr_total = actual_total = 0
        for minute, queue, heartbeat, check in replay.steps():
            fresh = self.fresh(minute, queue, heartbeat, check)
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
                    self.assertEqual(row["last_known"], dict(reconciled=minute, age=0,
                                                             claims=len(claims)))
                    self.assertEqual(row["holds"], dict(count=len(claims),
                                                        in_queue=len(claims)))
                    self.assertEqual(bound, exact(*sorted(set(issues) - claims)))
                    continue
                no_pr_total += len(issues)
                actual_total += actual
                self.assertEqual(row["condition"], conditions[minute])
                # The count last seen stays apart from what is true now.
                first = replay.truth(0)[repo][1]
                self.assertEqual(row["last_known"], dict(reconciled=0, age=minute,
                                                         claims=len(first)))
                self.assertEqual(row["holds"], dict(count=len(first),
                                                    in_queue=len(first & set(issues))))
                self.assertEqual(row["current"], dict(ownership="unknown", claims=None))
                # Null, never an empty list: no issue is called free while unseen.
                self.assertEqual(bound, unknown(len(issues)))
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
        # The closed issue's hold was dropped at the reconnect and awaits newer evidence.
        self.assertEqual(final[APPLE]["pending"], dict(floor=None, released={"work-01": 61}))
        self.assertEqual(fresh["last_heartbeat"], dict(observed=61, age=0))
        saved = json.loads(self.state.read_text())
        self.assertEqual(saved["projects"][APPLE]["claims"], ["work-00", "work-06", "work-07"])

    def test_no_claims_is_confirmed_only_by_a_reconciled_observation(self):
        never = self.apple(1, snapshot(1))
        self.assertEqual(never["condition"], "unreconciled_evidence")
        # No inventory yet: there is no count to show, only zero retained holds.
        nothing = dict(reconciled=None, age=None, claims=None)
        self.assertEqual(never["last_known"], nothing)
        self.assertEqual(never["holds"], dict(count=0, in_queue=0))
        self.assertEqual(never["unclaimed"], unknown())
        cases = [(None, "never_reconciled"), (probe(2), "lost_connectivity"),
                 (probe(2, "reachable"), "delayed_publication")]
        for check, expected in cases:
            row = self.apple(2, silent(2), check=check)
            self.assertEqual(row["condition"], expected)
            self.assertEqual(row["last_known"], nothing)
            self.assertEqual(row["current"], dict(ownership="unknown", claims=None))
            self.assertEqual(row["unclaimed"], unknown())
        empty = self.apple(3, snapshot(3), pulse(3, status="idle"))
        self.assertEqual(empty["condition"], "healthy_empty")
        self.assertEqual(empty["current"], dict(ownership="reconciled", claims=0))
        self.assertEqual(empty["unclaimed"], exact("work-00", "work-01", "work-02", "work-03"))
        # Supplying the cached export again proves nothing about minute 4.
        cached = self.apple(4, snapshot(3), pulse(3, status="idle"))
        self.assertEqual(cached["condition"], "stale_cache")
        self.assertEqual(cached["last_known"], dict(reconciled=3, age=1, claims=0))
        self.assertEqual(cached["current"], dict(ownership="unknown", claims=None))
        self.assertEqual(cached["unclaimed"], unknown())

    def test_regressing_claim_source_cannot_free_a_seen_claim(self):
        bundle = example()
        self.fresh(60, export(bundle, 60)[0], pulse(60))
        # Minute 61: every source is fresh, but the leases are a minute-59 page
        # from before work-02 was assigned. The oldest source still advances.
        source = bundle["projects"][APPLE]
        for name, minute in dict(queue=61, dispatcher=61, assignments=59, prs=61).items():
            source[name]["observed"] = minute
        leases = source["assignments"]["data"]
        lease = next(row for row in leases if row["issue"] == "work-02")
        leases.remove(lease)
        report = self.invoke(61, export(bundle, 61)[0], pulse(61))
        self.assertEqual(report["projects"][APPLE]["ownership"], "reconciled")
        self.assertNotIn("work-02", report["projects"][APPLE]["held"])
        row = report["freshness"]["projects"][APPLE]
        self.assertEqual(row["condition"], "healthy_claimed")
        self.assertEqual(row["pending"], dict(floor=None, released={"work-02": 61}))
        self.assertEqual(row["unclaimed"]["unverified"], ["work-02"])
        self.assertNotIn("work-02", row["unclaimed"]["confirmed"])
        self.assertEqual((row["unclaimed"]["lower"], row["unclaimed"]["upper"]), (18, 19))
        # Later pages can keep advancing the oldest minute without reaching 61.
        for now, minute in [(62, 60), (63, 61)]:
            for name in ("queue", "dispatcher", "prs"):
                source[name]["observed"] = now
            source["assignments"]["observed"] = minute
            row = self.apple(now, export(bundle, now)[0], pulse(now))
            self.assertEqual(row["current"]["ownership"], "reconciled")
            self.assertEqual(row["unclaimed"]["unverified"], ["work-02"])
            self.assertNotIn("work-02", row["unclaimed"]["confirmed"])
        # A page from after the drop that still shows the lease restores the hold.
        leases.append(lease)
        source["assignments"]["observed"] = 64
        for name in ("queue", "dispatcher", "prs"):
            source[name]["observed"] = 64
        report = self.invoke(64, export(bundle, 64)[0], pulse(64))
        self.assertIn("work-02", report["projects"][APPLE]["held"])
        row = report["freshness"]["projects"][APPLE]
        self.assertEqual(row["pending"], NOTHING_PENDING)
        self.assertEqual(row["unclaimed"]["unverified"], [])

    def test_dropped_hold_is_confirmed_once_every_source_postdates_the_drop(self):
        self.fresh(10, snapshot(10, "work-00"), pulse(10))
        dropped = self.apple(11, snapshot(11), pulse(11, status="idle"))
        # The inventory is empty, but the hold left in this very observation.
        self.assertEqual(dropped["condition"], "unconfirmed_empty")
        self.assertEqual(dropped["current"], dict(ownership="reconciled", claims=0))
        self.assertEqual(dropped["pending"], dict(floor=None, released={"work-00": 11}))
        self.assertEqual(dropped["unclaimed"],
                         exact("work-01", "work-02", "work-03", unverified=["work-00"]))
        lagging = snapshot(12)
        lagging["projects"][APPLE]["observed"]["dispatcher"] = 11
        # Evidence dated 11 replays the watermark, so nothing changes.
        self.assertEqual(self.apple(12, lagging, pulse(12))["unclaimed"], unknown())
        confirmed = self.apple(13, snapshot(13), pulse(13, status="idle"))
        self.assertEqual(confirmed["condition"], "healthy_empty")
        self.assertEqual(confirmed["pending"], NOTHING_PENDING)
        self.assertEqual(confirmed["unclaimed"],
                         exact("work-00", "work-01", "work-02", "work-03"))

    def test_observation_without_the_report_delays_confirmation(self):
        self.fresh(10, snapshot(10, "work-00"), pulse(10))
        # This observation drops the hold while nobody asked for freshness.
        # A failed sidecar write after the claims were saved looks the same.
        self.invoke(11, snapshot(11), pulse(11), flag=False)
        gap = self.apple(12, snapshot(12), pulse(12))
        self.assertEqual(gap["condition"], "unconfirmed_empty")
        self.assertEqual(gap["pending"], dict(floor=12, released={}))
        self.assertEqual(gap["last_known"], dict(reconciled=12, age=0, claims=0))
        self.assertEqual(gap["unclaimed"], exact(
            unverified=["work-00", "work-01", "work-02", "work-03"]))
        # While unreconciled, the unseen inventory's count is not invented.
        later = self.apple(13, silent(13))
        self.assertEqual(later["pending"], dict(floor=12, released={}))
        self.assertEqual(later["unclaimed"], unknown())
        cleared = self.apple(14, snapshot(14), pulse(14))
        self.assertEqual(cleared["condition"], "healthy_empty")
        self.assertEqual(cleared["pending"], NOTHING_PENDING)
        self.assertEqual(len(cleared["unclaimed"]["confirmed"]), 4)

    def test_last_inventory_count_is_not_the_retained_holds(self):
        self.fresh(10, snapshot(10, "work-00"), pulse(10))
        partial = self.apple(11, snapshot(11, "work-01"), pulse(11, reconciled=False))
        self.assertEqual(partial["last_known"], dict(reconciled=10, age=1, claims=1))
        self.assertEqual(partial["holds"], dict(count=2, in_queue=2))
        self.assertEqual(partial["current"], dict(ownership="unknown", claims=None))
        # An inventory reconciled without this report has a minute but no count.
        self.invoke(12, snapshot(12, "work-01", "work-02"), pulse(12), flag=False)
        unseen = self.apple(13, silent(13))
        self.assertEqual(unseen["last_known"], dict(reconciled=12, age=1, claims=None))
        self.assertEqual(unseen["holds"], dict(count=2, in_queue=2))

    def test_probe_must_be_fresh_pinned_and_not_overtaken(self):
        self.invoke(10, snapshot(10, "work-00"), pulse(10))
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
            fresh = self.fresh(12, silent(12), check=check)
            self.assertEqual(fresh["probe"]["problem"], problem)
            if check:
                self.assertEqual(fresh["probe"]["outcome"], check["outcome"])
                self.assertEqual(fresh["probe"]["age"], 12 - check["observed"])
            else:
                self.assertEqual(fresh["probe"], dict(outcome=None, observed=None, age=None,
                                                      problem="missing"))
            row = fresh["projects"][APPLE]
            self.assertEqual(row["condition"], expected)
            self.assertEqual(row["last_known"], dict(reconciled=10, age=2, claims=1))
            self.assertEqual(row["holds"], dict(count=1, in_queue=1))
            self.assertEqual(row["unclaimed"], unknown())
        self.assertEqual(fresh["last_heartbeat"], dict(observed=10, age=2))

    def test_loss_reported_after_the_last_publication_overrides_it(self):
        report = self.invoke(10, snapshot(10, "work-00"), pulse(10), probe(10))
        row = report["freshness"]["projects"][APPLE]
        self.assertEqual(report["projects"][APPLE]["ownership"], "reconciled")
        self.assertEqual(row["condition"], "lost_connectivity")
        self.assertEqual(row["current"], dict(ownership="unknown", claims=None))
        self.assertEqual(row["unclaimed"], unknown())
        # A later accepted pulse outranks the earlier probe.
        later = self.fresh(12, snapshot(12, "work-00"), pulse(12), probe(11))
        self.assertEqual(later["probe"]["problem"], "superseded")
        self.assertEqual(later["projects"][APPLE]["condition"], "healthy_claimed")
        self.assertEqual(later["projects"][APPLE]["unclaimed"],
                         exact("work-01", "work-02", "work-03"))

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
            self.assertEqual(row["last_known"], dict(reconciled=10, age=now - 10, claims=1))
            self.assertEqual(row["unclaimed"], unknown())

    def test_withheld_claim_data_cannot_hide_a_replay(self):
        self.invoke(10, snapshot(10, "work-00"), pulse(10))
        # The exporter withholds a partial page but keeps its minute, here 9.
        withheld = silent(11)
        withheld["projects"][APPLE]["observed"]["dispatcher"] = 9
        report = self.invoke(11, withheld, pulse(11))
        self.assertEqual(report["projects"][APPLE]["gaps"], {"dispatcher": "missing"})
        self.assertEqual(report["freshness"]["projects"][APPLE]["condition"],
                         "delayed_publication")
        self.assertEqual(self.apple(12, dict(withheld))["condition"], "stale_cache")
        current = silent(13)
        current["projects"][APPLE]["observed"]["dispatcher"] = 13
        self.assertEqual(self.apple(13, current)["condition"], "unreconciled_evidence")

    def test_missing_queue_is_not_an_empty_queue(self):
        self.invoke(1, snapshot(1, "work-00"), pulse(1))
        data = snapshot(2)
        data["projects"][APPLE]["queue"] = None
        missing = self.apple(2, data, pulse(2))
        self.assertEqual(missing["queue"], dict(observed=2, age=0, open=None, problem="missing"))
        self.assertEqual(missing["holds"], dict(count=1, in_queue=None))
        self.assertEqual(missing["unclaimed"], unknown(None))
        data = snapshot(7)
        data["projects"][APPLE]["observed"]["queue"] = 3
        stale = self.apple(7, data, pulse(7))
        self.assertEqual(stale["queue"], dict(observed=3, age=4, open=None, problem="stale"))
        self.assertIsNone(stale["unclaimed"]["upper"])
        data = snapshot(8, "work-00")
        data["projects"][APPLE]["queue"] = {}
        data["projects"][APPLE]["dispatcher"]["tasks"] = []
        empty = self.apple(8, data, pulse(8))
        self.assertEqual(empty["condition"], "healthy_claimed")
        self.assertEqual(empty["queue"], dict(observed=8, age=0, open=0, problem=None))
        self.assertEqual(empty["holds"], dict(count=1, in_queue=0))
        self.assertEqual(empty["unclaimed"], exact())

    def test_projects_are_classified_separately(self):
        data = snapshot(5, "work-00")
        data["projects"][BERRY] = snapshot(5)["projects"][APPLE]
        data["projects"][BERRY]["dispatcher"]["claims"] = None
        rows = self.fresh(5, data, pulse(5), probe(5, "reachable"))["projects"]
        self.assertEqual(rows[APPLE]["condition"], "healthy_claimed")
        self.assertEqual(rows[BERRY]["condition"], "unreconciled_evidence")
        self.assertIsNone(rows[BERRY]["unclaimed"]["confirmed"])
        # A project left out of the next export keeps its memory untouched.
        before = json.loads(self.memory.read_text())["projects"][BERRY]
        self.fresh(6, snapshot(6), pulse(6))
        self.assertEqual(json.loads(self.memory.read_text())["projects"][BERRY], before)

    def test_observer_state_and_report_are_unchanged(self):
        steps = [(1, snapshot(1, "work-00"), pulse(1), None), (2, snapshot(2), None, probe(2)),
                 (3, snapshot(3, "work-01"), pulse(3), probe(3, "reachable"))]
        plain = []
        for now, data, beat, _ in steps:
            report = self.invoke(now, data, beat, flag=False)
            plain.append((report, self.state.read_bytes()))
            self.assertEqual(list(self.directory.iterdir()), [self.state])
        self.state.unlink()
        for (now, data, beat, check), (expected, saved) in zip(steps, plain):
            self.assertNotIn("freshness", expected)
            # A probe alone also requests the report.
            report = self.invoke(now, data, beat, check, flag=check is None)
            self.assertIn("freshness", report)
            del report["freshness"]
            self.assertEqual(report, expected)
            self.assertEqual(self.state.read_bytes(), saved)
            self.assertEqual(sorted(self.directory.iterdir()), [self.state, self.memory])
            self.assertEqual(self.memory.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.memory.read_text()), dict(version=1, projects={
            APPLE: dict(reconciled=3, claims=1, floor=None, released={"work-00": 3})}))

    def test_invalid_probe_or_memory_changes_nothing(self):
        self.invoke(3, snapshot(3, "work-00"), pulse(3))
        files = (self.state, self.memory)
        before = [path.read_bytes() for path in files]
        for invalid in (dict(probe(4), outcome="down"), dict(probe(4), observed=None),
                        dict(probe(4), observed=True), dict(probe(4), producer="not a label"),
                        dict(probe(4), address="extra"), dict(outcome="reachable"), [], 4,
                        dict(probe(4), outcome=["unreachable"])):
            result = self.run_observer(4, snapshot(4), pulse(4), invalid)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertEqual([path.read_bytes() for path in files], before)
        good = json.loads(before[1])
        row = good["projects"][APPLE]
        for broken in ({}, dict(good, version=2), dict(good, extra=1),
                       dict(good, projects={"Not/Canonical": row}),
                       dict(good, projects={APPLE: dict(row, floor="soon")}),
                       dict(good, projects={APPLE: dict(row, released={"work-01": None})}),
                       dict(good, projects={APPLE: dict(row, released=["work-01"])})):
            self.memory.write_text(json.dumps(broken))
            result = self.run_observer(4, snapshot(4), pulse(4))
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertEqual(self.state.read_bytes(), before[0])
        self.memory.write_bytes(before[1])
        self.memory.chmod(0o644)
        self.assertEqual(self.run_observer(4, snapshot(4), pulse(4)).returncode, 2)
        self.memory.chmod(0o600)
        self.assertEqual(self.apple(4, snapshot(4, "work-00"), pulse(4))["pending"],
                         NOTHING_PENDING)

    def test_restored_state_file_delays_confirmation(self):
        self.fresh(10, snapshot(10, "work-00"), pulse(10))
        old = self.state.read_bytes()
        self.fresh(11, snapshot(11), pulse(11))
        # A rolled back state file leaves the memory ahead of it.
        self.state.write_bytes(old)
        row = self.apple(12, snapshot(12), pulse(12))
        self.assertEqual(row["condition"], "unconfirmed_empty")
        self.assertEqual(row["pending"], dict(floor=12, released={"work-00": 12}))
        self.assertEqual(row["unclaimed"], exact(
            unverified=["work-00", "work-01", "work-02", "work-03"]))
        # Without any state file the remembered guards still apply.
        self.state.unlink()
        row = self.apple(13, snapshot(13), pulse(13))
        self.assertEqual(row["pending"], dict(floor=13, released={}))
        self.assertEqual(row["unclaimed"]["confirmed"], [])

    def test_roster_snapshots_report_freshness_too(self):
        self.invoke(1, snapshot(1, "work-00"), pulse(1))
        claims = json.loads(self.state.read_text())
        self.state.write_text(json.dumps(dict(version=2, claims=claims, roster_status="missing",
                                              last_complete=None)))
        report = self.invoke(2, snapshot(2), pulse(2), probe(2, "reachable"))
        self.assertEqual(report["roster_status"], "missing")
        row = report["freshness"]["projects"][APPLE]
        self.assertEqual(row["condition"], "unreconciled_evidence")
        self.assertEqual(row["last_known"], dict(reconciled=1, age=1, claims=1))
        self.assertEqual(row["pending"], NOTHING_PENDING)
        self.assertEqual(row["unclaimed"], unknown())

    def test_example_prints_the_replay(self):
        result = subprocess.run(
            [sys.executable, "-m", "operations.dispatch_observer.freshness_example"],
            env=dict(os.environ, HOME=str(self.home)), capture_output=True, text=True, check=True)
        lines = [" ".join(line.split()) for line in result.stdout.splitlines()]
        self.assertEqual(len(lines), 19)
        self.assertIn("5-32 demo/berry lost_connectivity probe unreachable open 3 last known 0 "
                      "at 0 (0 held open) unclaimed 0..3 no-PR count 3 actual 3", lines)
        self.assertIn("50-60 demo/apple delayed_publication probe reachable open 8 last known 2 "
                      "at 0 (1 held open) unclaimed 0..8 no-PR count 8 actual 5", lines)
        self.assertEqual(list(self.home.iterdir()), [self.directory])


if __name__ == "__main__":
    unittest.main()
