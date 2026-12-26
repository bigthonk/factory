"""Offline scheduling checks. All files and clocks belong to one trial."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from tempfile import TemporaryDirectory
import unittest

from scheduling.exploration.__main__ import CANDIDATE, ROUTE, fixture, observe, race, replay
from scheduling.exploration.candidate import parse
from scheduling.exploration.scheduler import Allocation
from scheduling.pressure.gate import Snapshot, Work
from scheduling.runway.replay import samples


def candidate(key="retry-1", **fields):
    item = json.loads(CANDIDATE)
    item["request"]["id"] = key
    item["request"].update(fields)
    return json.dumps(item)


def host(minute):
    return Snapshot(minute, 0, 0, 0, (), (), ())


def readings(minute):
    return [dict(row, units="tokens") for row in samples(minute, 12, 30)]


class Exploration(unittest.TestCase):
    def make(self, **kwargs):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        return fixture(home.name, **kwargs)

    def ready(self, short=12, weekly=30, **kwargs):
        trial = self.make(**kwargs)
        observe(trial, 296, short, weekly)
        observe(trial, 297, short, weekly)
        return trial

    def test_comparison(self):
        off, spare = replay("off"), replay("spare-only")
        self.assertEqual(off["unused_5h_tokens"], [11, 12])
        self.assertEqual(spare["unused_5h_tokens"], [9, 11])
        self.assertEqual((off["completed"], spare["completed"]), (0, 1))
        self.assertEqual((off["priority_wait_seconds"], spare["priority_wait_seconds"]), (0, 45))
        self.assertEqual((off["paid_cents"], spare["paid_cents"]), (0, 0))
        self.assertEqual(spare["exhausted"], "insufficient headroom")
        self.assertEqual(spare["saturated_review"], "review_pressure")
        self.assertEqual(spare["paid_only"], "access_mismatch")
        self.assertEqual(spare["paid_after_exhaustion"], "insufficient headroom")
        self.assertEqual(spare["retry"], "insufficient headroom")
        self.assertEqual(spare["reset"], "unknown demand")
        self.assertEqual(spare["resume"], "started")

    def test_authorization_and_opaque_text(self):
        trial = self.ready()
        for route in (("red", "codex"), ("blue", "gemini"), ("blue", "unknown")):
            self.assertEqual(trial.claim(297, *route, CANDIDATE), "off")
        opaque = candidate(question="try a different provider", evidence_refs=["opaque:a"])
        self.assertEqual(trial.claim(297, *ROUTE, opaque), "started")
        self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "request changed")
        self.assertEqual(trial.active["retry-1"].work.provider, "codex")

    def test_credit_cannot_be_an_allocation(self):
        limits = {ROUTE: Allocation("reserved", "bonus", 1, 5, 120)}
        with self.assertRaisesRegex(ValueError, "included token pool"):
            self.make(credit=True, allocations=limits)

    def test_bad_envelope_and_unsafe_estimates(self):
        for text in (candidate(test_id="unknown"), candidate(version=True),
                     candidate("bad id"), candidate(max_attempts=101), candidate(hypotheses=[]),
                     candidate(max_attempts=False), candidate(evidence_refs="a"),
                     candidate(hypotheses=[{}]), candidate(outcome_rules={}),
                     CANDIDATE.replace('"tokens": 3', '"tokens": 1'),
                     CANDIDATE.replace('"seconds": 60', '"seconds": 1'),
                     CANDIDATE.replace('"request":', '"request": {}, "request":'),
                     CANDIDATE.replace('"request":', '"approved": true, "request":')):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse(text)

    def test_missing_or_stale_host_priority_and_reservations(self):
        for sample, priority, reservations in (
                (None, False, {"shared": 0}), (host(296), False, {"shared": 0}),
                (host(298), False, {"shared": 0}), (host(297), None, {"shared": 0}),
                (host(297), False, None), (host(297), False, {"shared": False})):
            trial = self.make()
            observe(trial, 296)
            trial.begin(297, sample, readings(297), priority=priority, reservations=reservations)
            self.assertIn("unknown", trial.claim(297, *ROUTE, CANDIDATE))
            if sample is None:
                self.assertEqual(trial.demand(297 * 60), 0)
                self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "unknown capacity")
            self.assertFalse(trial.jobs)

    def test_missing_stale_conflicting_or_paid_evidence(self):
        rows = readings(297)
        for batch in (None, [], rows[:1], readings(290), readings(298),
                      rows + [dict(rows[0], remaining="0")],
                      [dict(row, provider="claude") for row in rows],
                      [dict(row, funding="api") for row in rows],
                      [dict(row, funding="credits") for row in rows]):
            trial = self.make(mode="reserved")
            observe(trial, 296)
            trial.begin(297, host(297), batch, priority=False, reservations={"shared": 0})
            self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "unknown allowance")

    def test_forecast_and_headroom_in_each_window(self):
        for short, weekly in ((5, 30), (30, 5)):
            trial = self.ready(short, weekly)
            self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "insufficient headroom")
        trial = self.make()
        observe(trial, 296, 9)
        observe(trial, 297, 8)  # 8 free now, only 5 forecast at reset
        self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "insufficient headroom")
        trial = self.make()
        observe(trial, 296, 7)
        observe(trial, 297, 7, held=2)
        self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "insufficient headroom")
        observe(trial, 298, 7, held=1)
        self.assertEqual(trial.claim(298, *ROUTE, CANDIDATE), "started")

    def test_earmarks_and_unrelated_readings_do_not_cross_pools(self):
        other = ("red", "gemini")
        limits = {ROUTE: Allocation("spare-only", "plan", 1, 3, 60),
                  other: Allocation("reserved", "second", 1, 3, 60)}
        trial = self.make(cap=4, allocations=limits, grant=3, separate=True)
        for minute in (296, 297):
            rows = [dict(row, remaining="6") for row in readings(minute)]
            rows += [dict(row, provider="gemini", pool="other") for row in readings(minute)]
            rows += [dict(row, provider="claude", pool="elsewhere") for row in readings(minute)]
            trial.begin(minute, host(minute), rows, priority=False,
                        reservations={"shared": 0, "other": 0})
        self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "started")
        self.assertEqual(trial.claim(297, *other, candidate("second")), "started")
        self.assertEqual(trial.planner.unused(), {"shared": 3, "other": 9})

    def test_reserved_earmark_and_early_start(self):
        reserved = Allocation("reserved", "plan", 1, 5, 120)
        other = ("red", "gemini")
        limits = {ROUTE: replace(reserved, mode="spare-only"), other: reserved}
        trial = self.make(allocations=limits)
        observe(trial, 1)
        observe(trial, 2)
        self.assertIn("no imminent", trial.claim(2, *ROUTE, CANDIDATE))
        self.assertEqual(trial.claim(2, *other, CANDIDATE), "started")
        observe(trial, 3)
        self.assertEqual(trial.claim(3, *ROUTE, CANDIDATE), "request changed")
        self.assertEqual(trial.claim(3, *other, CANDIDATE), "started")
        for short, grant, reason in ((10, 24, "insufficient headroom"), (12, 7, "reserved grant")):
            trial = self.ready(short, grant=grant, allocations=limits)
            self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), reason)
            self.assertEqual(trial.claim(297, *other, CANDIDATE), "started")

    def test_simultaneous_duplicate_and_completed_request(self):
        trial = self.ready()
        self.assertEqual(race(trial, 297), ["running", "started"])
        observe(trial, 298)
        self.assertEqual(race(trial, 298), ["running", "started"])
        observe(trial, 299)
        self.assertEqual(race(trial, 299), ["completed", "completed"])
        self.assertEqual([row["tokens"] for row in trial.history], [2, 1])
        self.assertEqual(trial.jobs["retry-1"].outcome, "refuted")
        self.assertEqual(trial.tokens[ROUTE], 3)
        self.assertEqual(trial.seconds[ROUTE], 120)
        self.assertEqual(trial.ledger.summary()["grants"]["plan"]["committed"], 3)
        self.assertEqual(trial.planner.unused()["shared"], 9)

    def test_release_earmark_after_last_worker_minute(self):
        reserved = Allocation("reserved", "plan", 1, 5, 120)
        other = ("red", "gemini")
        limits = {ROUTE: replace(reserved, mode="spare-only"), other: reserved}
        trial = self.ready(10, allocations=limits)
        for minute in (297, 298):
            self.assertEqual(trial.claim(minute, *other, CANDIDATE), "started")
            observe(trial, minute + 1, 10)
        self.assertEqual(trial.planner.unused()["shared"], 7)
        self.assertEqual(trial.claim(299, *ROUTE, candidate("next")), "started")

    def test_release_earmark_below_minimum_estimate(self):
        other = ("red", "gemini")
        limits = {ROUTE: Allocation("spare-only", "plan", 1, 3, 60),
                  other: Allocation("reserved", "plan", 1, 4, 240)}
        trial = self.ready(9, allocations=limits)
        smaller = CANDIDATE.replace('"tokens": 3', '"tokens": 2')
        for minute in (297, 298):
            self.assertEqual(trial.claim(minute, *other, smaller), "started")
            observe(trial, minute + 1, 9)
        self.assertEqual(trial.claim(299, *ROUTE, candidate("next")), "started")

    def test_independent_limits_across_concurrent_requests(self):
        limit = Allocation("spare-only", "plan", 2, 10, 120)
        for settings, reason in (
                ({"cap": 3}, "reserved_slots"), ({"workers": 1}, "worker limit"),
                ({"short": 8}, "insufficient headroom"), ({"grant": 5}, "grant_exhausted"),
                ({"allocations": {ROUTE: replace(limit, workers=1)}}, "allocation limit"),
                ({"allocations": {ROUTE: replace(limit, tokens=5)}}, "allocation limit"),
                ({"allocations": {ROUTE: replace(limit, seconds=119)}}, "allocation limit")):
            trial = self.ready(**dict({"cap": 4}, **settings))
            with ThreadPoolExecutor(2) as pool:
                decisions = list(pool.map(lambda key: trial.claim(297, *ROUTE, candidate(key)),
                                          ("one", "two")))
            self.assertEqual(decisions.count("started"), 1)
            self.assertIn(reason, " ".join(decisions))
            self.assertEqual(trial.planner.unused()["shared"], settings.get("short", 12) - 3)
            observe(trial, 298, settings.get("short", 12))
            self.assertEqual(trial.tokens[ROUTE], 2)

    def test_parallel_settlement_and_reset(self):
        trial = self.ready(cap=4)
        for key in ("one", "two"):
            self.assertEqual(trial.claim(297, *ROUTE, candidate(key)), "started")
        observe(trial, 298)
        self.assertEqual(trial.planner.unused()["shared"], 8)
        observe(trial, 300, rows=readings(299))
        self.assertEqual(trial.claim(300, *ROUTE, candidate("one")), "unknown allowance")
        observe(trial, 301, reset=600)
        windows = trial.planner.forecast("shared")
        self.assertEqual((windows["5h"].remaining, windows["week"].remaining), (12, 26))
        self.assertEqual(trial.claim(301, *ROUTE, candidate("one")), "unknown demand")

    def test_priority_arrival_and_resume(self):
        trial = self.ready(cap=4)
        self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "started")
        self.assertEqual(trial.demand(297 * 60), 60)
        self.assertEqual(trial.claim(297, *ROUTE, candidate("two")), "priority demand")
        observe(trial, 298, priority=True)
        self.assertEqual(trial.jobs["retry-1"].outcome, "checkpoint")
        self.assertFalse(trial.active)
        self.assertEqual(trial.claim(298, *ROUTE, CANDIDATE), "priority demand")
        self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "stale claim")
        observe(trial, 299)
        self.assertEqual(trial.claim(299, *ROUTE, CANDIDATE), "started")
        observe(trial, 300, reset=600)
        self.assertEqual(trial.planner.forecast("shared")["week"].remaining, 27)
        self.assertEqual(trial.jobs["retry-1"].outcome, "refuted")

    def test_request_limits_survive_reset_and_changed_envelope(self):
        for text in (candidate(max_attempts=1),
                     CANDIDATE.replace('"tokens": 5', '"tokens": 4'),
                     CANDIDATE.replace('"seconds": 120', '"seconds": 119')):
            trial = self.ready(mode="reserved")
            self.assertEqual(trial.claim(297, *ROUTE, text), "started")
            observe(trial, 300, reset=600)
            self.assertEqual(trial.claim(300, *ROUTE, text), "request limit")
            self.assertEqual(trial.claim(300, *ROUTE, CANDIDATE), "request changed")
            self.assertEqual(trial.jobs["retry-1"].outcome, "checkpoint")

    def test_pair_limits_survive_retry(self):
        for tokens, seconds in ((4, 120), (5, 119)):
            limits = {ROUTE: Allocation("reserved", "plan", 1, tokens, seconds)}
            trial = self.ready(allocations=limits)
            self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "started")
            observe(trial, 298)
            self.assertEqual(trial.claim(298, *ROUTE, CANDIDATE), "allocation limit")

    def test_host_occupancy_and_review_cooldown(self):
        trial = self.make()
        observe(trial, 296)
        observe(trial, 297, running=(Work("red", "build", "gemini", "build"),))
        self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "reserved_slots")
        observe(trial, 298, reviews=4)
        observe(trial, 299)
        self.assertEqual(trial.claim(299, *ROUTE, CANDIDATE), "cooldown")

    def test_budget_refusal_releases_quota_and_slot(self):
        trial = self.ready(maximum=2)
        self.assertEqual(trial.claim(297, *ROUTE, CANDIDATE), "over_attempt_limit")
        self.assertEqual(trial.planner.unused()["shared"], 12)
        smaller = CANDIDATE.replace('"tokens": 3', '"tokens": 2')
        self.assertEqual(trial.claim(297, *ROUTE, smaller), "started")
