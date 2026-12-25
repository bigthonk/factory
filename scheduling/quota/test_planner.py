import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

from scheduling.quota.planner import Offer, Planner, Pool, Signal, Task
from scheduling.quota.replay import replay


SIGNAL = Signal("joint", "turns", 4, 0, 3)
BUILD = Task("build", "red", 1, (Offer("Codex", "turns", 1),))
REVIEW = Task("review", "blue", 2, (Offer("Gemini", "turns", 1),), kind="review")
EXTRA = replace(REVIEW, key="extra", backlog=True, approved=True)


def planner(workers=4, slots=4):
    pools = {"joint": Pool("turns", workers, 1, 2), "solo": Pool("jobs", 2, 0, 0)}
    return Planner(pools, {"Codex": "joint", "Gemini": "joint", "Claude": "solo"},
                   {"red": slots, "blue": slots})


class SchedulingTests(unittest.TestCase):
    def test_priority_dependencies_and_review_reserve(self):
        p = planner()
        waiting = replace(REVIEW, dependencies=("build",))
        low = replace(BUILD, key="another", priority=3)
        signals = [replace(SIGNAL, remaining=2)]
        a, b, c = p.poll(0, [low, waiting, BUILD], signals)
        self.assertEqual(a.proposal, BUILD.offers[0])
        self.assertIn("dependencies", b.reason)
        self.assertIn("protected reserve", c.reason)
        self.assertTrue(p.settle("build"))
        self.assertEqual(p.poll(1, [waiting], signals)[0].proposal, REVIEW.offers[0])

    def test_share_across_pools_and_workers_across_providers(self):
        p = planner(workers=1, slots=1)
        other = Task("other", "red", 3, (Offer("Claude", "jobs", 1),))
        signals = [SIGNAL, Signal("solo", "jobs", 8, 0)]
        a, b, c = p.poll(0, [BUILD, REVIEW, other], signals)
        self.assertTrue(a.proposal)
        self.assertIn("worker limit", b.reason)
        self.assertIn("repository share", c.reason)
        self.assertTrue(p.settle("build", cancelled=True))
        self.assertTrue(all(d.proposal for d in p.poll(1, [REVIEW, other], signals)))

    def test_concurrent_polls_compete_for_last_unit(self):
        p = planner()
        barrier = Barrier(2)

        def poll(task):
            barrier.wait(timeout=5)
            return p.poll(0, [task], [replace(SIGNAL, remaining=1)])[0]

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(poll, [replace(BUILD, kind="review"), REVIEW]))
        self.assertEqual(sum(d.proposal is not None for d in results), 1)
        self.assertTrue(any("insufficient allowance" in d.reason for d in results))
        self.assertEqual(p.unused()["joint"], 0)

    def test_usage_and_cancellation_are_idempotent(self):
        p = planner()
        self.assertTrue(p.poll(0, [BUILD], [SIGNAL])[0].proposal)
        self.assertIn("already reserved", p.poll(0, [BUILD], [SIGNAL])[0].reason)
        self.assertEqual(p.unused()["joint"], 3)
        self.assertTrue(p.settle("build", cancelled=True))
        self.assertFalse(p.settle("build", cancelled=True))
        self.assertEqual(p.unused()["joint"], 4)
        self.assertTrue(p.poll(1, [BUILD], [SIGNAL])[0].proposal)
        self.assertTrue(p.settle("build"))
        self.assertFalse(p.settle("build"))
        newer = replace(SIGNAL, observed=2)
        self.assertIn("already completed", p.poll(2, [BUILD], [newer])[0].reason)
        self.assertEqual(p.unused()["joint"], 3)

    def test_capacity_in_whole_tasks_and_explicit_authorization(self):
        p = planner()
        first = Offer("Claude", "jobs", 40)
        second = Offer("Codex", "turns", 1)
        signals = [SIGNAL, Signal("solo", "jobs", 50, 0)]
        task = replace(BUILD, offers=(first, second))
        decision = p.poll(0, [task], signals)[0]
        self.assertEqual(decision.proposal, second)
        self.assertIn("Claude: 1", decision.reason)
        self.assertIn("Codex: 3", decision.reason)
        restricted = replace(task, key="fixed", offers=(first,))
        self.assertEqual(p.poll(0, [restricted], signals)[0].proposal, first)

    def test_reject_unapproved_metered_or_invalid_offers(self):
        for offer, why in [
            (Offer("Grok", "turns", 1), "unauthorized"),
            (Offer("Codex", "jobs", 1), "unit"),
            (Offer("Codex", "turns", -1), "demand"),
            (Offer("Codex", "turns", True), "demand"),
            (Offer("Codex", "turns", 1, "api"), "included only"),
            (Offer("Codex", "turns", 1, "overage"), "included only"),
            (Offer("Codex", "turns", 1, extra_cents=1), "zero extra spend"),
        ]:
            with self.subTest(offer=offer):
                task = replace(BUILD, offers=(offer,))
                result = planner().poll(0, [task], [SIGNAL])[0]
                self.assertIsNone(result.proposal)
                self.assertIn(why, result.reason)

    def test_near_reset_backlog_preserves_both_reserves(self):
        p = planner()
        self.assertEqual(p.poll(0, [], [SIGNAL]), [])
        self.assertTrue(p.poll(0, [EXTRA], [SIGNAL])[0].proposal)
        self.assertEqual(p.unused()["joint"], 3)
        second = replace(EXTRA, key="more")
        self.assertIn("protected reserve", p.poll(1, [second], [SIGNAL])[0].reason)
        urgent = replace(BUILD, offers=(Offer("Codex", "turns", 2),))
        self.assertTrue(all(d.proposal for d in p.poll(1, [REVIEW, urgent], [SIGNAL])))
        self.assertEqual(p.unused()["joint"], 0)

    def test_optional_hold_cannot_consume_reserves_after_refill(self):
        p = planner()
        self.assertTrue(p.poll(0, [EXTRA], [SIGNAL])[0].proposal)
        urgent = replace(BUILD, offers=(Offer("Codex", "turns", 2),))
        refill = replace(SIGNAL, remaining=3, observed=3, reset=10)
        decisions = p.poll(3, [urgent, REVIEW], [refill])
        self.assertTrue(all(d.proposal for d in decisions))
        self.assertFalse(p.settle("extra"))
        self.assertEqual(p.expired, ("extra",))
        self.assertEqual(p.unused()["joint"], 0)

    def test_optional_hold_expires_on_exhaustion_uncertainty_or_debit(self):
        for now, signals in [
            (3, [replace(SIGNAL, remaining=0, observed=3, reset=10)]),
            (3, [SIGNAL]), (1, []), (1, [replace(SIGNAL, remaining=3, observed=1)]),
        ]:
            with self.subTest(signals=signals):
                p = planner()
                p.poll(0, [EXTRA], [SIGNAL])
                p.poll(now, [], signals)
                self.assertFalse(p.settle("extra"))
                self.assertEqual(p.expired, ("extra",))

    def test_optional_hold_repeated_and_then_reconsidered_in_new_window(self):
        p = planner()
        p.poll(0, [EXTRA], [SIGNAL])
        same = replace(SIGNAL, observed=1)
        self.assertIn("already reserved", p.poll(1, [EXTRA], [same])[0].reason)
        self.assertEqual(p.expired, ())
        refill = replace(SIGNAL, observed=3, reset=6)
        self.assertTrue(p.poll(3, [EXTRA], [refill])[0].proposal)
        self.assertEqual(p.expired, ("extra",))
        self.assertTrue(p.settle("extra"))
        self.assertEqual(p.unused()["joint"], 3)

    def test_committed_deficit_stays_visible_and_blocks_work(self):
        p = planner()
        p.poll(0, [BUILD], [SIGNAL])
        empty = replace(SIGNAL, remaining=0, observed=3, reset=6)
        p.poll(3, [], [empty])
        self.assertEqual(p.unused()["joint"], -1)
        self.assertTrue(p.settle("build"))
        self.assertEqual(p.unused()["joint"], -1)
        self.assertIsNone(p.poll(3, [REVIEW], [empty])[0].proposal)

    def test_backlog_requires_approval_kind_and_near_reset(self):
        for task, signal in [
            (replace(EXTRA, approved=False), SIGNAL),
            (replace(EXTRA, kind="build"), SIGNAL),
            (EXTRA, replace(SIGNAL, reset=None)),
            (EXTRA, replace(SIGNAL, reset=4)),
        ]:
            with self.subTest(task=task, signal=signal):
                self.assertIsNone(planner().poll(0, [task], [signal])[0].proposal)

    def test_foreground_precedes_backlog_even_with_lower_numeric_backlog_priority(self):
        normal, extra = planner().poll(0, [replace(EXTRA, priority=0), BUILD], [SIGNAL])
        self.assertEqual(normal.key, "build")
        self.assertTrue(normal.proposal)
        self.assertIn("protected reserve", extra.reason)


class ObservationTests(unittest.TestCase):
    def test_confirmed_change_cannot_rewrite_earlier_evidence(self):
        # Check both a refill and an outside debit within a window.
        refill = replace(SIGNAL, observed=3, reset=6)
        for prior, current, minute in [
            (replace(SIGNAL, remaining=0, observed=2), refill, 2),
            (replace(SIGNAL, remaining=0, observed=0), refill, 2),
            (replace(SIGNAL, remaining=5), replace(SIGNAL, observed=1), 0),
        ]:
            early = replace(current, observed=minute)
            for reports in ([early, current], [current, early]):
                with self.subTest(prior=prior, reports=reports):
                    p = planner()
                    p.poll(prior.observed, [], [prior])
                    now = current.observed
                    p.poll(now, [], [current])
                    self.assertEqual(p.unused()["joint"], 4)
                    self.assertIsNone(p.poll(now, [EXTRA], reports)[0].proposal)
                    self.assertIsNone(p.poll(now, [EXTRA], [current])[0].proposal)
                    fresh = replace(current, observed=now + 1)
                    self.assertTrue(p.poll(now + 1, [EXTRA], [fresh])[0].proposal)

    def test_pre_reset_contradiction_cannot_hide_behind_a_refill(self):
        early = Signal("joint", "turns", 4, 2, 6)
        refill = replace(early, observed=3)
        for reports in ([early, refill], [refill, early]):
            p = planner()
            p.poll(0, [], [replace(SIGNAL, remaining=0)])
            self.assertIsNone(p.poll(3, [EXTRA], reports)[0].proposal)
            self.assertIsNone(p.poll(3, [EXTRA], [refill])[0].proposal)
            fresh = replace(refill, observed=4)
            self.assertTrue(p.poll(4, [EXTRA], [fresh])[0].proposal)

    def test_rejected_batches_require_newer_evidence(self):
        for bad in (None, 1):
            p = planner()
            p.poll(0, [], [replace(SIGNAL, remaining=0), replace(SIGNAL, observed=bad)])
            self.assertIsNone(p.poll(0, [EXTRA], [SIGNAL])[0].proposal)
            fresh = replace(SIGNAL, observed=1)
            self.assertTrue(p.poll(1, [EXTRA], [fresh])[0].proposal)

    def test_expired_signal_cannot_be_replaced_at_same_timestamp(self):
        p = planner()
        p.poll(3, [], [SIGNAL])
        changed = replace(SIGNAL, reset=6)
        self.assertIsNone(p.poll(3, [EXTRA], [changed])[0].proposal)

    def test_unusable_observation_cannot_establish_a_reset(self):
        for observed, reset in [(1, 3), (2, 6), (1, 9)]:
            with self.subTest(observed=observed, reset=reset):
                p = planner()
                p.poll(0, [BUILD], [replace(SIGNAL, reset=None)])
                p.settle("build")
                p.poll(7, [], [replace(SIGNAL, observed=observed, reset=reset)])
                self.assertIsNone(p.unused()["joint"])
                fresh = replace(SIGNAL, observed=7, reset=10)
                self.assertIn("protected reserve", p.poll(7, [EXTRA], [fresh])[0].reason)
                self.assertEqual(p.unused()["joint"], 3)

    def test_bad_timestamp_cannot_hide_a_dispute(self):
        for bad in (None, 1):
            with self.subTest(bad=bad):
                p = planner()
                p.poll(0, [], [SIGNAL, replace(SIGNAL, remaining=0),
                               replace(SIGNAL, observed=bad)])
                self.assertIsNone(p.poll(0, [EXTRA], [SIGNAL])[0].proposal)
                fresh = replace(SIGNAL, observed=1)
                self.assertTrue(p.poll(1, [EXTRA], [fresh])[0].proposal)

    def test_agreeing_reports_use_latest_observation(self):
        latest = replace(SIGNAL, observed=1)
        for signals in ([latest, SIGNAL], [SIGNAL, latest]):
            p = planner()
            self.assertTrue(p.poll(1, [BUILD], signals)[0].proposal)
            self.assertIn("out of order", p.poll(1, [REVIEW], [SIGNAL])[0].reason)

    def test_missing_stale_future_invalid_and_conflicting_are_unknown(self):
        for now, signals in [
            (0, []), (0, [replace(SIGNAL, remaining=None)]),
            (0, [replace(SIGNAL, observed=None)]), (0, [replace(SIGNAL, observed=1)]),
            (0, [replace(SIGNAL, unit="jobs")]), (0, [replace(SIGNAL, remaining=-1)]),
            (6, [replace(SIGNAL, reset=7)]), (0, [SIGNAL, replace(SIGNAL, reset=2)]),
            (0, [SIGNAL, replace(SIGNAL, remaining=1)]),
        ]:
            with self.subTest(signals=signals):
                p = planner()
                for d in p.poll(now, [BUILD, EXTRA], signals):
                    self.assertIsNone(d.proposal)
                    self.assertIn("unknown", d.reason)
                self.assertIsNone(p.unused()["joint"])

    def test_cross_poll_dispute_requires_newer_confirmation(self):
        p = planner()
        p.poll(0, [], [SIGNAL, SIGNAL])
        self.assertEqual(p.unused()["joint"], 4)
        for s in (replace(SIGNAL, remaining=1), SIGNAL):
            self.assertIsNone(p.poll(0, [EXTRA], [s])[0].proposal)
        self.assertTrue(p.poll(1, [EXTRA], [replace(SIGNAL, observed=1)])[0].proposal)
        for signals in ([], [SIGNAL], [replace(SIGNAL, remaining=5, observed=2)]):
            self.assertIn("unknown", p.poll(2, [BUILD], signals)[0].reason)

    def test_zero_timer_and_confirmed_refill(self):
        p = planner()
        empty = replace(SIGNAL, remaining=0)
        self.assertIn("insufficient", p.poll(0, [BUILD], [empty])[0].reason)
        self.assertEqual(p.unused()["joint"], 0)
        self.assertIn("awaiting", p.poll(3, [BUILD], [empty])[0].reason)
        self.assertIsNone(p.unused()["joint"])
        fresh = replace(SIGNAL, observed=3, reset=9)
        self.assertTrue(p.poll(3, [BUILD], [fresh])[0].proposal)

    def test_holds_survive_refill_and_completed_usage_expires(self):
        p = planner()
        p.poll(0, [BUILD, REVIEW], [SIGNAL])
        p.settle("build")
        self.assertEqual(p.unused()["joint"], 2)
        p.poll(3, [], [replace(SIGNAL, observed=3, reset=None)])
        self.assertEqual(p.unused()["joint"], 3)
        p.settle("review")
        self.assertEqual(p.unused()["joint"], 3)
        with self.assertRaises(ValueError):
            p.poll(2, [], [])

    def test_completion_while_waiting_for_confirmation_charges_new_window(self):
        p = planner()
        p.poll(0, [BUILD], [SIGNAL])
        p.poll(3, [], [])
        p.settle("build")
        p.poll(4, [], [replace(SIGNAL, observed=4, reset=7)])
        self.assertEqual(p.unused()["joint"], 3)


class ReplayTests(unittest.TestCase):
    def test_scorecards(self):
        common = ["build", "fix", "lint", "next", "review"]
        for fixed, extra, deferred, requests in [(True, [], 7, 10), (False, ["check", "extra"], 4, 7)]:
            row = replay(fixed)
            self.assertEqual(row, replay(fixed))
            self.assertEqual(row["completed"], sorted(common + extra))
            self.assertEqual(row["deferrals"], deferred)
            self.assertEqual(row["unused"], {
                "shared (turns)": 4, "solo (requests)": requests, "other (jobs)": 0
            })
            self.assertEqual(row["budget_violations"], 0)
            trace = "\n".join(row["trace"])
            for reason in ("already reserved", "insufficient allowance",
                           "awaiting confirmed refill", "stale signal"):
                self.assertIn(reason, trace)
