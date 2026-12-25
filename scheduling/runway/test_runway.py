import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from threading import Barrier

from scheduling.quota.planner import Offer, Pool, Task
from scheduling.runway.planner import Runway
from scheduling.runway.replay import replay, samples, simulation, stamp


BUILD = Task("build", "blue", 1, (Offer("codex", "turns", 2),))
REVIEW = Task("review", "blue", 2, (Offer("gemini", "turns", 1),), kind="review")
EXTRA = replace(REVIEW, key="extra", backlog=True, approved=True)


class AccountingTests(unittest.TestCase):
    def test_concurrent_routes_compete_for_last_unit_in_either_window(self):
        for amounts in ((1, 9), (9, 1)):
            planner = simulation()
            barrier = Barrier(2)

            def reserve(provider):
                task = replace(REVIEW, key=provider, offers=(Offer(provider, "turns", 1),))
                barrier.wait(timeout=5)
                return planner.poll(0, [task], samples(0, *amounts))[0]

            with ThreadPoolExecutor(max_workers=2) as workers:
                decisions = list(workers.map(reserve, ("codex", "gemini")))
            self.assertEqual(sum(bool(d.proposal) for d in decisions), 1)
            self.assertEqual(planner.unused(), {"shared": 0})
            for f in planner.forecast("shared").values():
                self.assertEqual(f.committed, 1)

    def test_identical_reports_polls_cancellations_and_settlements(self):
        planner = simulation()
        rows = samples(0, 5, 8)
        shared = rows + [dict(r, provider="gemini") for r in rows]
        self.assertTrue(planner.poll(0, [BUILD], shared)[0].proposal)
        self.assertIn("already reserved", planner.poll(0, [BUILD], shared)[0].reason)
        self.assertEqual(planner.unused()["shared"], 3)
        self.assertTrue(planner.settle("build", cancelled=True))
        self.assertFalse(planner.settle("build"))
        self.assertEqual(planner.unused()["shared"], 5)
        planner.poll(0, [BUILD], rows)
        self.assertTrue(planner.settle("build"))
        self.assertFalse(planner.settle("build"))
        self.assertIsNone(planner.poll(1, [BUILD], samples(1, 5, 8))[0].proposal)
        short, week = planner.forecast("shared").values()
        self.assertEqual((short.free, week.free, week.committed), (3, 6, 0))
        self.assertEqual((short.rate, week.rate), (0, 0))

    def test_confirmation_is_required_and_settlement_in_gap_counts(self):
        planner = simulation()
        planner.poll(299, [BUILD, REVIEW], samples(299, 4, 7))
        planner.settle("build")
        planner.poll(300, [], samples(299, 4, 7))
        self.assertIsNone(planner.unused()["shared"])
        self.assertTrue(planner.settle("review"))
        planner.poll(301, [], samples(301, 4, 7, 600))
        short, week = planner.forecast("shared").values()
        self.assertEqual((short.free, week.free), (3, 4))
        self.assertIsNone(short.rate)
        self.assertEqual(week.rate, 0)

    def test_weekly_reset_does_not_refill_short_window_or_release_holds(self):
        planner = simulation()
        planner.poll(10079, [BUILD, REVIEW], samples(10079, 4, 5, 10200))
        self.assertTrue(planner.settle("review"))
        planner.poll(10080, [], samples(10080, 4, 20, 10200, 20160))
        short, week = planner.forecast("shared").values()
        self.assertEqual((short.free, week.free, week.committed), (1, 18, 2))
        self.assertIsNone(week.rate)
        self.assertTrue(planner.settle("build"))
        planner.poll(20160, [], samples(20160, 10, 30, 20400, 30240))
        self.assertEqual(planner.unused()["shared"], 10)

    def test_separate_pools_do_not_share_capacity(self):
        planner = Runway({"shared": Pool("turns", 2, 0, 0), "solo": Pool("jobs", 1, 0, 0)},
                         {"codex": "shared", "gemini": "solo"}, {"blue": 2})
        rows = samples(0, 0, 8)
        rows += [dict(r, pool="solo", units="jobs", provider="gemini")
                 for r in samples(0, 3, 3)]
        task = replace(BUILD, offers=BUILD.offers + (Offer("gemini", "jobs", 1),))
        self.assertEqual(planner.poll(0, [task], rows)[0].proposal, task.offers[1])
        self.assertEqual(planner.unused(), {"shared": 0, "solo": 2})

    def test_conflict_blocks_work_and_requires_new_evidence(self):
        planner = simulation()
        rows = samples(0, 5, 5)
        conflict = dict(rows[1], provider="gemini", remaining="0")
        for batch in (rows + [conflict], rows):
            self.assertIsNone(planner.poll(0, [REVIEW], batch)[0].proposal)
        self.assertTrue(planner.poll(1, [REVIEW], samples(1, 5, 5))[0].proposal)

    def test_bad_or_missing_window_blocks_both_routes(self):
        short, week = samples(6, 5, 5)
        for override in (None, {"remaining": None}, {"observed_at": stamp(0)},
                         {"observed_at": stamp(7)}, {"source": None}, {"funding": None},
                         {"observed_at": "2026-01-01T00:05:30Z"},
                         {"resets_at": "2026-01-01T05:00:30Z"},
                         {"units": "jobs"}, {"remaining": "0.5"}, {"window": "other"},
                         {"resets_at": None}, {"resets_at": stamp(307)}):
            with self.subTest(override=override):
                rows = [week] if override is None else [dict(short, **override), week]
                planner = simulation()
                decisions = planner.poll(6, [BUILD, REVIEW], rows)
                self.assertTrue(all(d.proposal is None for d in decisions))
                self.assertIsNone(planner.unused()["shared"])

    def test_unscoped_allowance_blocks_even_with_complete_reports(self):
        planner = simulation()
        rows = samples(1, 5, 5)
        rows.append(dict(rows[0], pool=None, provider="gemini", remaining="0"))
        self.assertIsNone(planner.poll(1, [REVIEW], rows)[0].proposal)
        self.assertIsNone(planner.unused()["shared"])
        self.assertTrue(planner.poll(2, [REVIEW], samples(2, 5, 5))[0].proposal)

    def test_percentages_are_not_interchangeable_across_windows(self):
        planner = Runway({"shared": Pool("percent", 1, 0, 0)}, {"codex": "shared"}, {"blue": 1})
        rows = [dict(row, units="percent") for row in samples(0, 20, 60)]
        planner.poll(0, [], rows)
        self.assertIsNone(planner.unused()["shared"])

    def test_invalid_lifetime_and_malformed_batch_fail_before_polling(self):
        with self.assertRaises(ValueError):
            Runway({}, {}, {}, max_age=0)
        planner = simulation()
        planner.poll(0, [BUILD], samples(0, 8, 8))
        before = planner.forecast("shared")
        with self.assertRaises(ValueError):
            planner.poll(2, [REVIEW], samples(2, 5, 5) + [{"provider": "unsupported"}])
        self.assertEqual(planner.forecast("shared"), before)
        self.assertTrue(planner.poll(1, [REVIEW], samples(1, 6, 6))[0].proposal)

    def test_reset_cannot_move_or_be_inferred_from_clock(self):
        planner = simulation()
        planner.poll(298, [], samples(298, 0, 5))
        for now, reset in [(299, 301), (300, 599)]:
            self.assertIsNone(planner.poll(now, [REVIEW], samples(now, 5, 5, reset))[0].proposal)
        self.assertTrue(planner.poll(301, [REVIEW], samples(301, 5, 5, 600))[0].proposal)

    def test_linked_credits_and_paid_overflow_are_display_only(self):
        planner = simulation()
        metered = [
            dict(provider="gemini", pool="shared", funding=funding, units=unit,
                 source="simulated", remaining="20.50", observed_at=stamp(0))
            for funding, unit in (("credits", "credits"), ("api", "USD"))
        ]
        offers = tuple(Offer("gemini", "turns", 1, billing) for billing in
                       ("credits", "api", "overage")) + (Offer("codex", "turns", 1, extra_cents=1),)
        paid = replace(REVIEW, key="paid", offers=offers)
        self.assertIsNone(planner.poll(0, [REVIEW], metered)[0].proposal)
        self.assertIsNone(planner.poll(0, [REVIEW], samples(0, 0, 0) + metered)[0].proposal)
        self.assertEqual([(r["funding"], r["usable"]) for r in planner.other_funding("shared")],
                         [("credits", "20.5"), ("api", "20.5")])
        for minute, reports in [(300, metered), (301, [dict(metered[0], remaining=None)]),
                                (302, []), (303, [dict(r, observed_at=stamp(303)) for r in metered])]:
            planner = simulation()
            rows = samples(minute, 5, 5, 600) + reports
            self.assertIsNone(planner.poll(minute, [paid], rows)[0].proposal)
            self.assertEqual(planner.unused()["shared"], 5)
            if minute < 303:
                self.assertTrue(all(r["usable"] is None for r in planner.other_funding("shared")))


class ForecastTests(unittest.TestCase):
    def test_fractional_burn_and_observation_age(self):
        planner = simulation()
        planner.poll(293, [], samples(293, 8, 30))
        planner.poll(298, [BUILD], samples(296, 6, 30))
        short, week = planner.forecast("shared").values()
        self.assertEqual((short.committed, short.reserve, short.rate), (2, 3, Fraction(2, 3)))
        self.assertEqual((short.depletion_in, short.reset_in, short.outlook), (0, 2, "before reset"))
        self.assertEqual(short.projected_unused, 1)
        self.assertEqual((week.outlook, week.projected_unused), ("idle", 28))
        self.assertTrue(planner.settle("build", cancelled=True))
        short = planner.forecast("shared")["5h"]
        self.assertEqual((short.depletion_in, short.outlook), (Fraction(5, 2), "after reset"))

    def test_no_rate_from_one_sample_duplicate_gap_or_refill(self):
        planner = simulation()
        for minute, reset in [(291, 300), (297, 300), (297, 300), (300, 600)]:
            result = planner.poll(minute, [EXTRA], samples(minute, 6, 8, reset))
            self.assertIsNone(result[0].proposal)
            forecast = planner.forecast("shared")["5h"]
            self.assertEqual(forecast.outlook, "unknown")
            self.assertIsNone(forecast.projected_unused)

    def test_weekly_outlook_can_veto_near_reset_opportunity(self):
        planner = simulation()
        planner.poll(296, [], samples(296, 8, 20))
        decision = planner.poll(297, [EXTRA], samples(297, 8, 19))[0]
        self.assertIn("week forecast", decision.reason)
        self.assertIsNone(decision.proposal)

    def test_approval_dependencies_routes_and_reserves(self):
        planner = simulation()
        planner.poll(296, [], samples(296, 4, 8))
        rows = samples(297, 4, 8)
        self.assertEqual(planner.poll(297, [], rows), [])
        for task in (replace(EXTRA, approved=False), replace(EXTRA, kind="build"),
                     replace(EXTRA, dependencies=("missing",)),
                     replace(EXTRA, offers=(Offer("other", "turns", 1),))):
            self.assertIsNone(planner.poll(297, [task], rows)[0].proposal)
        self.assertTrue(planner.poll(297, [EXTRA], rows)[0].proposal)
        self.assertIsNone(planner.poll(297, [replace(EXTRA, key="second")], rows)[0].proposal)
        self.assertTrue(all(d.proposal for d in planner.poll(297, [BUILD, REVIEW], rows)))
        self.assertEqual(planner.unused()["shared"], 0)

    def test_later_window_also_backs_optional_hold(self):
        planner = simulation()
        planner.poll(296, [], samples(296, 8, 9))
        planner.poll(297, [EXTRA], samples(297, 8, 9))
        planner.poll(298, [], samples(298, 8, 8))
        self.assertEqual(planner.expired, ("extra",))
        self.assertFalse(planner.settle("extra"))

    def test_replay_matches_run_guide(self):
        guide = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        expected = guide.split("```text\n")[1].split("\n```")[0]
        self.assertEqual(replay(), expected)
