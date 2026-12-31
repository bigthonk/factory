"""Offline process replays of the freshness report over the existing observer."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from integrations.queue_export.example import example, sample
from integrations.queue_export.export import export
from operations.dispatch_observer import freshness_example as replay
from operations.dispatch_observer.__main__ import run
from operations.dispatch_observer.freshness import digest, seal
from scheduling.refill.example import project
from operations.dispatch_observer.test_observer import APPLE, BERRY, pulse, snapshot


def probe(minute, outcome="unreachable", producer="stream-a"):
    return dict(producer=producer, observed=minute, outcome=outcome)


def silent(minute):
    """A fresh queue with no dispatcher data at all."""
    data = snapshot(minute)
    data["projects"][APPLE]["dispatcher"] = None
    data["projects"][APPLE]["observed"]["dispatcher"] = None
    return data


def pages(minute, leases=(), expires=None, **times):
    """Exporter input for Apple with four open issues and separately dated sources."""
    base = project(4)
    when = dict(dict.fromkeys(("queue", "dispatcher", "assignments", "prs"), minute), **times)
    rows = [dict(id=f"attempt-{issue}", issue=issue, reads=[], writes=[f"parts/{issue}"],
                 expires=expires or minute + 9) for issue in leases]
    bundle = dict(projects={APPLE: dict(
        target=base["target"], queue=sample(when["queue"], base["queue"]),
        dispatcher=sample(when["dispatcher"], base["dispatcher"]),
        assignments=sample(when["assignments"], rows), prs=sample(when["prs"], []))})
    return export(bundle, minute)[0]


def unknown(upper=4):
    return dict(lower=0, upper=upper, confirmed=None, unverified=None)


def exact(*issues, unverified=()):
    return dict(lower=len(issues), upper=len(issues) + len(unverified),
                confirmed=list(issues), unverified=list(unverified))


NOTHING_PENDING = dict(floor=None, released={})


def outage(observed, age, restored=None, producer="stream-a"):
    return dict(producer=producer, observed=observed, age=age, restored=restored)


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
        self.stdout = result.stdout
        return json.loads(result.stdout)

    def fresh(self, *args, **options):
        return self.invoke(*args, **options)["freshness"]

    def apple(self, *args, **options):
        return self.fresh(*args, **options)["projects"][APPLE]

    def test_hour_of_queue_updates_then_reconnect_with_invisible_claims(self):
        conditions = {0: "healthy", 61: "healthy"}
        conditions.update(dict.fromkeys(range(1, 5), "stale_cache"))
        # The loss recorded at minute 44 stays in effect while it is fresh.
        conditions.update(dict.fromkeys(range(5, 48), "lost_connectivity"))
        conditions.update(dict.fromkeys(range(48, 50), "stale_cache"))
        conditions.update(dict.fromkeys(range(50, 61), "delayed_publication"))
        # The stale claims plus every claim made while nothing was published.
        guarded = {APPLE: {"work-00", "work-01", "work-06", "work-07"}, BERRY: {"work-01"}}
        no_pr_total = actual_total = 0
        for minute, queue, heartbeat, check in replay.steps():
            fresh = self.fresh(minute, queue, heartbeat, check)
            self.assertEqual(fresh["outage"] is not None, 5 <= minute < 48, minute)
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
        cases = [(None, "never_reconciled"), (probe(2, "reachable"), "delayed_publication"),
                 (probe(2), "lost_connectivity")]
        for check, expected in cases:
            row = self.apple(2, silent(2), check=check)
            self.assertEqual(row["condition"], expected)
            self.assertEqual(row["last_known"], nothing)
            self.assertEqual(row["current"], dict(ownership="unknown", claims=None))
            self.assertEqual(row["unclaimed"], unknown())
        # The pulse at minute 3 postdates the loss reported at minute 2.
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

    def test_memory_is_kept_without_the_flag_once_it_exists(self):
        self.fresh(10, snapshot(10, "work-00"), pulse(10))
        # This observation drops the hold while nobody asked for the section.
        self.assertNotIn("freshness", self.invoke(11, snapshot(11), pulse(11), flag=False))
        self.assertEqual(sorted(self.directory.iterdir()), [self.state, self.memory])
        saved = json.loads(self.memory.read_text())
        self.assertEqual(saved["projects"][APPLE], dict(reconciled=11, claims=0, floor=None,
                                                        released={"work-00": 11}))
        self.assertEqual(saved["digest"], digest(json.loads(self.state.read_text())))
        # So the next requested report has no gap and needs no floor.
        row = self.apple(12, snapshot(12), pulse(12))
        self.assertEqual(row["condition"], "healthy_empty")
        self.assertEqual(row["pending"], NOTHING_PENDING)
        self.assertEqual(len(row["unclaimed"]["confirmed"]), 4)

    def test_first_request_over_older_history_waits_for_newer_evidence(self):
        self.invoke(10, snapshot(10, "work-00"), pulse(10), flag=False)
        self.invoke(11, snapshot(11), pulse(11), flag=False)
        self.assertEqual(list(self.directory.iterdir()), [self.state])
        # Holds dropped before the report existed are unknown to it.
        late = snapshot(12)
        late["projects"][APPLE]["observed"]["dispatcher"] = 11
        first = self.apple(12, late)
        self.assertEqual(first["pending"], dict(floor=12, released={}))
        # The unseen inventory has a minute but no invented count.
        self.assertEqual(first["last_known"], dict(reconciled=11, age=1, claims=None))
        self.assertEqual(first["unclaimed"], unknown())
        gap = self.apple(13, snapshot(12), pulse(13))
        self.assertEqual(gap["condition"], "unconfirmed_empty")
        self.assertEqual(gap["pending"], dict(floor=12, released={}))
        self.assertEqual(gap["last_known"], dict(reconciled=12, age=1, claims=0))
        self.assertEqual(gap["unclaimed"], exact(
            unverified=["work-00", "work-01", "work-02", "work-03"]))
        cleared = self.apple(14, snapshot(14), pulse(14))
        self.assertEqual(cleared["condition"], "healthy_empty")
        self.assertEqual(cleared["pending"], NOTHING_PENDING)
        self.assertEqual(len(cleared["unclaimed"]["confirmed"]), 4)
        # A lost sidecar is treated the same, even with no reconciled history.
        for path in (self.state, self.memory):
            path.unlink()
        self.invoke(20, snapshot(20), flag=False)
        self.assertEqual(self.apple(21, snapshot(21), pulse(21))["pending"],
                         dict(floor=21, released={}))

    def test_last_inventory_count_is_not_the_retained_holds(self):
        self.fresh(10, snapshot(10, "work-00"), pulse(10))
        partial = self.apple(11, snapshot(11, "work-01"), pulse(11, reconciled=False))
        self.assertEqual(partial["last_known"], dict(reconciled=10, age=1, claims=1))
        self.assertEqual(partial["holds"], dict(count=2, in_queue=2))
        self.assertEqual(partial["current"], dict(ownership="unknown", claims=None))

    def test_claim_the_observer_discards_is_still_guarded(self):
        self.fresh(10, pages(10), pulse(10))
        # A replayed dispatcher page and pulse arrive with a current lease page.
        report = self.invoke(12, pages(12, ["work-00"], dispatcher=9), pulse(9))
        self.assertEqual(report["projects"][APPLE]["held"], [])
        row = report["freshness"]["projects"][APPLE]
        self.assertEqual(row["pending"], dict(floor=None, released={"work-00": 12}))
        self.assertEqual(row["unclaimed"], unknown())
        # The lease page now predates the lease while the oldest minute advances.
        report = self.invoke(13, pages(13, assignments=11), pulse(13))
        self.assertEqual(report["projects"][APPLE]["ownership"], "reconciled")
        row = report["freshness"]["projects"][APPLE]
        self.assertEqual(row["condition"], "unconfirmed_empty")
        self.assertEqual(row["unclaimed"],
                         exact("work-01", "work-02", "work-03", unverified=["work-00"]))
        self.assertEqual(self.apple(14, pages(14), pulse(14))["condition"], "healthy_empty")

    def test_withheld_claim_pages_delay_confirmation(self):
        self.fresh(10, pages(10), pulse(10))
        # A stale dispatcher page makes the exporter withhold a lease it was given.
        blind = self.invoke(12, pages(12, ["work-00"], dispatcher=8), pulse(12))
        self.assertIsNone(json.loads((self.home / "queue.json").read_text())
                          ["projects"][APPLE]["dispatcher"])
        self.assertEqual(blind["freshness"]["projects"][APPLE]["pending"],
                         dict(floor=12, released={}))
        row = self.apple(13, pages(13, assignments=11), pulse(13))
        self.assertEqual(row["condition"], "unconfirmed_empty")
        self.assertEqual(row["unclaimed"], exact(
            unverified=["work-00", "work-01", "work-02", "work-03"]))

    def test_recorded_loss_outlasts_the_invocation_that_supplied_it(self):
        self.fresh(8, snapshot(8), pulse(8))
        lost = self.fresh(11, silent(11), check=probe(11))
        self.assertEqual(lost["outage"], outage(11, 0))
        # No probe now, and a publication from before the loss.
        early = snapshot(12)
        early["projects"][APPLE]["observed"]["dispatcher"] = 10
        report = self.invoke(12, early, pulse(10))
        self.assertEqual(report["projects"][APPLE]["ownership"], "reconciled")
        fresh = report["freshness"]
        self.assertEqual(fresh["probe"]["problem"], "missing")
        self.assertEqual(fresh["outage"], outage(11, 1))
        row = fresh["projects"][APPLE]
        self.assertEqual(row["condition"], "lost_connectivity")
        self.assertEqual(row["current"], dict(ownership="unknown", claims=None))
        self.assertEqual(row["unclaimed"], unknown())
        # Reachable again, but the newest publication is from the minute of the loss.
        same = snapshot(13)
        same["projects"][APPLE]["observed"]["dispatcher"] = 11
        for check in (probe(13, "reachable"), None, probe(13, "inconclusive")):
            fresh = self.fresh(13, same, pulse(11), check)
            self.assertEqual(fresh["outage"], outage(11, 2, restored=13))
            self.assertEqual(fresh["projects"][APPLE]["condition"], "delayed_publication")
            self.assertEqual(fresh["projects"][APPLE]["unclaimed"], unknown())
            same["projects"][APPLE]["observed"]["queue"] = 13
        recovered = self.fresh(14, snapshot(14), pulse(14))
        self.assertIsNone(recovered["outage"])
        self.assertEqual(recovered["projects"][APPLE]["condition"], "healthy_empty")
        self.assertEqual(len(recovered["projects"][APPLE]["unclaimed"]["confirmed"]), 4)

    def test_recorded_loss_expires_with_its_freshness_window(self):
        self.fresh(8, snapshot(8), pulse(8))
        self.fresh(11, silent(11), check=probe(11))
        for now, expected in [(14, "lost_connectivity"), (15, "stale_cache")]:
            fresh = self.fresh(now, silent(now))
            self.assertEqual(fresh["projects"][APPLE]["condition"], expected)
            self.assertEqual(fresh["outage"] is None, now == 15)
        self.assertEqual(json.loads(self.memory.read_text())["statements"], {})

    def test_late_observation_cannot_confirm_after_a_loss_expires(self):
        initial = snapshot(8)
        initial["projects"][BERRY] = snapshot(8)["projects"][APPLE]
        self.fresh(8, initial, pulse(8))
        self.assertEqual(self.apple(10, silent(10), check=probe(10))["condition"],
                         "lost_connectivity")
        self.assertEqual(self.fresh(14, silent(14))["statements"], {})
        # Apple's queue watermark already blocks a replay. Berry was omitted
        # during the silence, so the observer can still reconcile it.
        late = snapshot(10)
        late["projects"][BERRY] = snapshot(10)["projects"][APPLE]
        report = self.invoke(11, late, pulse(10))
        self.assertEqual(report["projects"][BERRY]["ownership"], "reconciled")
        for row in report["freshness"]["projects"].values():
            self.assertNotEqual(row["condition"], "healthy_empty")
            self.assertEqual(row["current"], dict(ownership="unknown", claims=None))
            self.assertIsNone(row["unclaimed"]["confirmed"])
        self.assertEqual(self.apple(15, snapshot(15), pulse(15))["condition"], "healthy_empty")

    def test_probe_must_be_fresh_pinned_and_not_overtaken(self):
        self.invoke(10, snapshot(10, "work-00"), pulse(10))
        cases = [
            (None, "missing", "stale_cache"), (False, "missing", "stale_cache"),
            (probe(8), "stale", "stale_cache"), (probe(13), "future", "stale_cache"),
            (probe(12, producer="stream-b"), "different_producer", "stale_cache"),
            (probe(9, "reachable"), "superseded", "stale_cache"),
            (probe(12, "inconclusive"), "inconclusive", "stale_cache"),
            (probe(10, "reachable"), None, "delayed_publication"),
            (probe(10), None, "lost_connectivity"), (probe(12), None, "lost_connectivity"),
            # Neither an older reachable probe nor a missing one ends the loss.
            (probe(11, "reachable"), None, "lost_connectivity"),
            (None, "missing", "lost_connectivity"),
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
            self.assertNotIn("freshness", self.invoke(now, data, beat, flag=False))
            plain.append((self.stdout, self.state.read_bytes()))
            self.assertEqual(list(self.directory.iterdir()), [self.state])
        self.state.unlink()
        for (now, data, beat, check), (expected, saved) in zip(steps, plain):
            # A probe alone also requests the report.
            report = self.invoke(now, data, beat, check, flag=check is None)
            del report["freshness"]
            # Serialized as the command prints it, so 0 and false stay distinct.
            self.assertEqual(json.dumps(report, sort_keys=True, indent=2) + "\n", expected)
            self.assertEqual(self.state.read_bytes(), saved)
            self.assertEqual(sorted(self.directory.iterdir()), [self.state, self.memory])
            self.assertEqual(self.memory.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.memory.read_text()), seal(dict(
            version=1, digest=digest(json.loads(self.state.read_text())), minute=3,
            stamp=self.state.stat().st_mtime_ns,
            # The pulse at minute 3 overtook the loss and is as late as the probe.
            statements={"stream-a": dict(unreachable=None, reachable=3)},
            projects={APPLE: dict(reconciled=3, claims=1, floor=None,
                                  released={"work-00": 3})})))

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
        broken = [dict(good, version=2), dict(good, extra=1), dict(good, digest="short"),
                  dict(good, stamp=None), dict(good, stamp="1"), dict(good, minute=None),
                  dict(good, statements=[]), dict(good, statements={"not a label": {}}),
                  dict(good, statements={"stream-a": dict(unreachable=3)}),
                  dict(good, statements={"stream-a": dict(unreachable=3, reachable=True)}),
                  dict(good, projects={"Not/Canonical": row}),
                  dict(good, projects={APPLE: dict(row, floor="soon")}),
                  dict(good, projects={APPLE: dict(row, released={"work-01": None})}),
                  dict(good, projects={APPLE: dict(row, released=["work-01"])})]
        # Each is refused for its content even when its checksum is right. Any
        # edit that leaves the old checksum is refused as damage.
        damaged = [dict(good, minute=2), dict(good, projects={}),
                   dict(good, statements={"stream-a": dict(unreachable=3, reachable=None)})]
        for content in [{}] + [seal(item) for item in broken] + damaged:
            self.memory.write_text(json.dumps(content))
            result = self.run_observer(4, snapshot(4), pulse(4))
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertEqual(self.state.read_bytes(), before[0])
            # The plain observation is refused too while the sidecar is unusable.
            self.assertEqual(self.run_observer(4, snapshot(4), pulse(4), flag=False).returncode, 2)
        self.memory.write_bytes(before[1])
        self.memory.chmod(0o644)
        self.assertEqual(self.run_observer(4, snapshot(4), pulse(4)).returncode, 2)
        self.memory.chmod(0o600)
        self.assertEqual(self.apple(4, snapshot(4, "work-00"), pulse(4))["pending"],
                         NOTHING_PENDING)

    def test_null_sidecar_is_refused_even_on_plain_runs(self):
        self.fresh(10, silent(10), check=probe(10))
        saved = self.state.read_bytes(), self.state.stat().st_mtime_ns
        self.memory.write_text("null")
        for flag in (False, False, True):
            result = self.run_observer(11, snapshot(11), pulse(11), flag=flag)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertEqual((self.state.read_bytes(), self.state.stat().st_mtime_ns), saved)
            self.assertEqual(self.memory.read_text(), "null")

    def test_restored_state_file_delays_confirmation(self):
        self.fresh(10, snapshot(10, "work-00"), pulse(10))
        old = self.state.read_bytes()
        self.fresh(11, snapshot(11), pulse(11))
        # A rolled back state file no longer matches the remembered fingerprint.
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

    def test_restore_across_a_partial_sighting_is_noticed(self):
        for reconciled_first in (True, False):
            with self.subTest(reconciled_first=reconciled_first):
                for path in (self.state, self.memory):
                    path.unlink(missing_ok=True)
                self.fresh(10, snapshot(10), pulse(10) if reconciled_first else None)
                old = self.state.read_bytes()
                # The sighting adds a hold. No reconciled minute changes.
                seen = self.apple(12, snapshot(12, "work-00"), pulse(12, reconciled=False))
                self.assertEqual(seen["holds"], dict(count=1, in_queue=1))
                self.assertEqual(seen["last_known"]["reconciled"],
                                 10 if reconciled_first else None)
                self.state.write_bytes(old)
                early = snapshot(13)
                early["projects"][APPLE]["observed"]["dispatcher"] = 11
                report = self.invoke(13, early, pulse(13))
                self.assertEqual(report["projects"][APPLE]["ownership"], "reconciled")
                row = report["freshness"]["projects"][APPLE]
                self.assertEqual(row["condition"], "unconfirmed_empty")
                self.assertEqual(row["pending"], dict(floor=13, released={}))
                self.assertEqual(row["unclaimed"], exact(
                    unverified=["work-00", "work-01", "work-02", "work-03"]))

    def arguments(self, now, data, heartbeat):
        paths = {}
        for name, content in dict(queue=data, pulse=heartbeat).items():
            paths[name] = self.home / f"{name}.json"
            paths[name].write_text(json.dumps(content))
        return argparse.Namespace(export=paths["queue"], heartbeat=paths["pulse"], minute=now,
                                  state_dir=self.directory, roster_source=None,
                                  freshness=True, probe=None)

    def test_cannot_enable_freshness_without_saving_the_minute(self):
        with patch("os.setxattr", side_effect=OSError("unsupported")), self.assertRaises(OSError):
            run(self.arguments(10, pages(10), pulse(10)))
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_failed_second_write_cannot_lose_a_sighting(self):
        self.fresh(10, pages(10), pulse(10))
        claims = self.state.read_bytes()
        # The observer discards this lease and leaves its own state unchanged,
        # so only the sidecar has anything new to save.
        sighting = self.arguments(12, pages(12, ["work-00"], queue=10, dispatcher=9), pulse(9))
        real, calls = os.replace, []

        def fail_second(source, target):
            calls.append(Path(target).name)
            if len(calls) == 2:
                raise OSError("synthetic failure")
            real(source, target)

        with patch("os.replace", side_effect=fail_second), self.assertRaises(OSError):
            run(sighting)
        self.assertEqual(calls, ["freshness.json", "claims.json"])
        self.assertEqual(self.state.read_bytes(), claims)
        self.assertEqual(sorted(self.directory.iterdir()), [self.state, self.memory])
        saved = json.loads(self.memory.read_text())
        self.assertEqual(saved["projects"][APPLE]["released"], {"work-00": 12})
        self.assertEqual(saved["digest"], digest(json.loads(claims)))
        self.assertNotEqual(saved["stamp"], self.state.stat().st_mtime_ns)
        # The lease page now predates the lease. Nothing may be confirmed.
        row = self.apple(13, pages(13, assignments=11), pulse(13))
        self.assertEqual(row["condition"], "unconfirmed_empty")
        self.assertEqual(row["pending"], dict(floor=13, released={"work-00": 12}))
        self.assertEqual(row["unclaimed"], exact(
            unverified=["work-00", "work-01", "work-02", "work-03"]))
        with patch("os.replace", side_effect=OSError("synthetic failure")), \
                self.assertRaises(OSError):
            run(self.arguments(14, pages(14), pulse(14)))
        # A run that saved nothing left both files as they were.
        self.assertEqual(json.loads(self.memory.read_text())["stamp"],
                         self.state.stat().st_mtime_ns)

    def test_restored_sidecar_is_noticed_even_with_unchanged_claims(self):
        self.fresh(10, pages(10), pulse(10))
        old = self.memory.read_bytes()
        claims = self.state.read_bytes()
        seen = self.apple(12, pages(12, ["work-00"], queue=10, dispatcher=9), pulse(9))
        self.assertEqual(seen["pending"], dict(floor=None, released={"work-00": 12}))
        self.assertEqual(self.state.read_bytes(), claims)
        self.memory.write_bytes(old)
        row = self.apple(13, pages(13, assignments=11), pulse(13))
        self.assertEqual(row["condition"], "unconfirmed_empty")
        self.assertEqual(row["pending"], dict(floor=13, released={}))
        self.assertEqual(row["unclaimed"]["confirmed"], [])

    def test_late_observation_after_restore_keeps_the_sighting_minute(self):
        for exported, queue in ((13, 13), (12, 10)):
            with self.subTest(exported=exported, queue=queue):
                for path in (self.state, self.memory):
                    path.unlink(missing_ok=True)
                self.fresh(10, pages(10), pulse(10))
                old = self.memory.read_bytes()
                # At 13 the exporter withholds the stale page. At 12 it still
                # shows the lease, but the observer discards it on arrival at 13.
                data = pages(exported, ["work-00"], queue=queue, dispatcher=9)
                seen = self.apple(13, data, pulse(9))
                if exported == 13:
                    self.assertEqual(seen["pending"]["floor"], 13)
                else:
                    self.assertEqual(seen["pending"]["released"], {"work-00": 13})
                self.memory.write_bytes(old)
                late = self.apple(11, pages(11), pulse(11))
                self.assertEqual(late["pending"]["floor"], 13)
                for minute in (12, 13, 14):
                    row = self.apple(14, pages(14, assignments=minute), pulse(minute))
                    self.assertEqual(row["current"]["ownership"], "reconciled")
                    self.assertEqual("work-00" in row["unclaimed"]["confirmed"], minute > 13)

    def test_probes_arriving_out_of_order_keep_the_latest_statement(self):
        self.fresh(8, snapshot(8), pulse(8))
        steps = [(10, probe(10), None, "lost_connectivity"),
                 (11, probe(11, "reachable"), 11, "delayed_publication"),
                 # A replay of the old loss does not undo the restoration.
                 (12, probe(10), 11, "delayed_publication"),
                 (12, probe(12, "reachable"), 12, "delayed_publication"),
                 # A loss dated before the restoration only moves the start.
                 (13, probe(11), 12, "delayed_publication"),
                 (13, probe(12), None, "lost_connectivity"),
                 (13, probe(12, "reachable"), None, "lost_connectivity")]
        starts = [10, 10, 10, 10, 11, 12, 12]
        for (now, check, restored, expected), start in zip(steps, starts):
            fresh = self.fresh(now, silent(now), check=check)
            self.assertEqual(fresh["probe"]["problem"], None)
            self.assertEqual(fresh["outage"], outage(start, now - start, restored))
            self.assertEqual(fresh["projects"][APPLE]["condition"], expected)

    def test_a_reachable_probe_that_arrives_first_still_counts(self):
        deliveries = [[probe(11, "reachable"), probe(10)], [probe(10), probe(11, "reachable")]]
        for order in deliveries:
            with self.subTest(first=order[0]["outcome"]):
                for path in (self.state, self.memory):
                    path.unlink(missing_ok=True)
                self.fresh(8, snapshot(8), pulse(8))
                self.fresh(11, silent(11), check=order[0])
                fresh = self.fresh(12, silent(12), check=order[1])
                self.assertEqual(fresh["statements"],
                                 {"stream-a": dict(unreachable=10, reachable=11)})
                self.assertEqual(fresh["outage"], outage(10, 2, restored=11))
                self.assertEqual(fresh["projects"][APPLE]["condition"], "delayed_publication")
        # A reachable statement alone also stays in effect while it is fresh.
        for path in (self.state, self.memory):
            path.unlink()
        self.fresh(8, snapshot(8), pulse(8))
        self.fresh(11, silent(11), check=probe(11, "reachable"))
        for now, expected in [(14, "delayed_publication"), (15, "stale_cache")]:
            fresh = self.fresh(now, silent(now))
            self.assertIsNone(fresh["outage"])
            self.assertEqual(fresh["projects"][APPLE]["condition"], expected)

    def test_another_producers_probe_cannot_touch_a_remembered_loss(self):
        # No heartbeat has pinned a producer yet, so statements are kept per label.
        first = self.fresh(10, silent(10), check=probe(10))
        self.assertEqual(first["outage"], outage(10, 0))
        other = self.fresh(11, silent(11), check=probe(11, "reachable", "stream-b"))
        self.assertEqual(other["probe"]["problem"], None)
        self.assertEqual(other["outage"], outage(10, 1))
        self.assertEqual(other["projects"][APPLE]["condition"], "lost_connectivity")
        own = self.fresh(11, silent(11), check=probe(11, "reachable"))
        self.assertEqual(own["outage"], outage(10, 1, restored=11))
        self.assertEqual(own["projects"][APPLE]["condition"], "delayed_publication")
        # A second producer's loss is its own outage and is not restored by the first.
        both = self.fresh(12, silent(12), check=probe(12, producer="stream-b"))
        self.assertEqual(both["outage"], outage(12, 0, producer="stream-b"))
        self.assertEqual(both["projects"][APPLE]["condition"], "lost_connectivity")
        self.assertEqual(both["statements"], {
            "stream-a": dict(unreachable=10, reachable=11),
            "stream-b": dict(unreachable=12, reachable=11)})

    def test_only_the_pinned_producer_can_signal_reachability(self):
        self.fresh(10, silent(10), check=probe(10, "reachable", "stream-b"))
        # The accepted pulse itself explains a delay on the pinning run.
        pinned = self.apple(11, silent(11), pulse(11, producer="stream-a"))
        self.assertEqual(pinned["condition"], "delayed_publication")
        self.assertEqual(self.apple(12, snapshot(12), pulse(12))["condition"], "healthy_empty")
        # With no new pulse, the still fresh statement from B proves nothing about A.
        fresh = self.fresh(13, silent(13))
        self.assertEqual(fresh["statements"]["stream-b"]["reachable"], 10)
        self.assertEqual(fresh["projects"][APPLE]["condition"], "stale_cache")

    def test_another_producers_heartbeat_cannot_end_a_remembered_loss(self):
        self.fresh(10, silent(10), check=probe(10))
        # A stale first pulse from another producer pins that producer.
        report = self.invoke(11, silent(11), pulse(7, producer="stream-b"))
        self.assertEqual(report["heartbeat_problem"], "stale")
        self.assertEqual(report["heartbeat_watermarks"]["producer"], "stream-b")
        fresh = report["freshness"]
        self.assertEqual(fresh["outage"], outage(10, 1))
        self.assertEqual(fresh["projects"][APPLE]["condition"], "lost_connectivity")
        # A usable pulse from the other producer does not end it either.
        report = self.invoke(12, snapshot(12), pulse(12, producer="stream-b"))
        self.assertEqual(report["projects"][APPLE]["ownership"], "reconciled")
        row = report["freshness"]["projects"][APPLE]
        self.assertEqual(row["condition"], "lost_connectivity")
        self.assertEqual(row["unclaimed"], unknown())
        # The first label can no longer add statements, and its loss expires.
        late = self.fresh(13, snapshot(13), pulse(13, producer="stream-b"),
                          probe(13, "reachable"))
        self.assertEqual(late["probe"]["problem"], "different_producer")
        self.assertEqual(late["outage"], outage(10, 3))
        over = self.fresh(14, snapshot(14), pulse(14, producer="stream-b"))
        self.assertIsNone(over["outage"])
        self.assertEqual(over["projects"][APPLE]["condition"], "healthy_empty")

    def test_observation_processed_late_cannot_predate_a_sighting(self):
        self.fresh(10, pages(10), pulse(10))
        seen = self.invoke(13, pages(13, ["work-00"], queue=10, dispatcher=10), pulse(10))
        self.assertEqual(seen["projects"][APPLE]["held"], ["work-00"])
        # A minute-11 invocation that was prepared earlier acquires the lock late.
        late = self.invoke(11, pages(11), pulse(11))
        self.assertEqual(late["projects"][APPLE]["held"], [])
        self.assertEqual(late["freshness"]["projects"][APPLE]["pending"],
                         dict(floor=None, released={"work-00": 13}))
        self.assertEqual(json.loads(self.memory.read_text())["minute"], 13)
        # The lease page still predates the sighting at minute 13.
        row = self.apple(14, pages(14, assignments=12), pulse(14))
        self.assertEqual(row["unclaimed"],
                         exact("work-01", "work-02", "work-03", unverified=["work-00"]))
        self.assertEqual(self.apple(15, pages(15), pulse(15))["pending"], NOTHING_PENDING)

    def test_sidecar_without_a_known_project_is_not_trusted(self):
        self.fresh(10, pages(10), pulse(10))
        seen = self.apple(12, pages(12, ["work-00"], queue=10, dispatcher=9), pulse(9))
        self.assertEqual(seen["pending"], dict(floor=None, released={"work-00": 12}))
        saved = json.loads(self.memory.read_text())
        # Left with its old checksum, the edited file is refused outright.
        self.memory.write_text(json.dumps(dict(saved, projects={})))
        result = self.run_observer(13, pages(13, assignments=11), pulse(13))
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        # Even with a matching checksum, a project the claims file knows gets a floor.
        self.memory.write_text(json.dumps(seal(dict(saved, projects={}))))
        row = self.apple(13, pages(13, assignments=11), pulse(13))
        self.assertEqual(row["condition"], "unconfirmed_empty")
        self.assertEqual(row["pending"], dict(floor=13, released={}))
        self.assertEqual(row["unclaimed"], exact(
            unverified=["work-00", "work-01", "work-02", "work-03"]))

    def test_lease_expiry_is_evaluated_at_the_export_minute(self):
        # A never seen lease on the minute-17 page has expired by minute 19, so
        # the exporter omits it. The inventory is a composite dated by its oldest page.
        expiring = pages(10, ["work-00"], expires=19)
        self.assertEqual(expiring["projects"][APPLE]["dispatcher"]["claims"][0]["issue"],
                         "work-00")
        composite = pages(19, ["work-00"], expires=19, assignments=17)
        self.assertEqual(composite["projects"][APPLE]["dispatcher"]["claims"], [])
        row = self.apple(19, composite, pulse(19))
        self.assertEqual(row["last_known"], dict(reconciled=17, age=2, claims=0))
        self.assertEqual(row["unclaimed"]["confirmed"][0], "work-00")
        # A lease that was seen is different: its expiry alone confirms nothing.
        for path in (self.state, self.memory):
            path.unlink()
        self.fresh(10, expiring, pulse(10))
        expired = self.apple(19, composite, pulse(19))
        self.assertEqual(expired["pending"], dict(floor=None, released={"work-00": 19}))
        self.assertEqual(expired["unclaimed"]["unverified"], ["work-00"])
        self.assertEqual(self.apple(20, pages(20), pulse(20))["pending"], NOTHING_PENDING)

    def test_roster_snapshots_report_freshness_too(self):
        self.invoke(1, snapshot(1, "work-00"), pulse(1))
        claims = json.loads(self.state.read_text())
        written = self.state.stat().st_mtime_ns
        self.state.write_text(json.dumps(dict(version=2, claims=claims, roster_status="missing",
                                              last_complete=None)))
        # Stand in for the observer's own conversion, which the sidecar would follow.
        os.utime(self.state, ns=(written, written))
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
        self.assertEqual(len(lines), 21)
        self.assertIn("45-47 demo/berry lost_connectivity probe inconclusive open 3 last known "
                      "0 at 0 (0 held open) unclaimed 0..3 no-PR count 3 actual 2", lines)
        self.assertIn("5-32 demo/berry lost_connectivity probe unreachable open 3 last known 0 "
                      "at 0 (0 held open) unclaimed 0..3 no-PR count 3 actual 3", lines)
        self.assertIn("50-60 demo/apple delayed_publication probe reachable open 8 last known 2 "
                      "at 0 (1 held open) unclaimed 0..8 no-PR count 8 actual 5", lines)
        self.assertEqual(list(self.home.iterdir()), [self.directory])


if __name__ == "__main__":
    unittest.main()
