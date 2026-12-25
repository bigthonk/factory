import io
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from threading import Barrier

from scheduling.pressure import replay
from scheduling.pressure.gate import Gate, Policy, Snapshot, Threshold, Work


BUILD = Work("orchard", "index", "blue", "build")
LIGHT = Work("grove", "guide", "green", "light")
REVIEW = Work("grove", "check", "green", "review")
RECOVERY = Work("orchard", "retry", "blue", "recovery")
EMPTY = Snapshot(0, 0, 0, 0, (), (), ())


def reasons(result):
    return [decision.reason for decision in result.decisions]


class CapacityTests(unittest.TestCase):
    def test_claims_block_duplicates_but_only_processes_and_reservations_cost_slots(self):
        gate = Gate(Policy(cap=4))
        other = replace(BUILD, repo="grove", provider="green")
        sample = replace(EMPTY, running=(BUILD,), reserved=(BUILD, other),
                         claims=(BUILD.identity, LIGHT.identity))
        result = gate.poll(0, sample, (LIGHT, replace(BUILD, provider="green"),
                                       replace(LIGHT, key="docs"), REVIEW, RECOVERY, BUILD))
        self.assertEqual(reasons(result), ["already_claimed", "already_occupied",
                                           "reserved_slots", "admitted", "admitted",
                                           "already_occupied"])
        self.assertEqual(reasons(gate.poll(0, sample, (replace(BUILD, key="new"),))),
                         ["global_cap"])

    def test_each_reserve_is_protected_until_used_and_extra_reviews_can_share(self):
        for first, other in ((REVIEW, RECOVERY), (RECOVERY, REVIEW)):
            with self.subTest(first=first):
                gate = Gate(Policy(cap=4))
                proposals = (first, replace(first, key="extra"), BUILD, LIGHT,
                             replace(first, key="third"), other)
                self.assertEqual(reasons(gate.poll(0, EMPTY, proposals)),
                                 ["admitted"] * 3 + ["reserved_slots"] * 2 + ["admitted"])

    def test_preexisting_overload_never_preempts_or_strands_the_last_slot(self):
        gate = Gate(Policy(cap=2))
        sample = replace(EMPTY, running=(BUILD, LIGHT, REVIEW))
        self.assertEqual(reasons(gate.poll(0, sample, (RECOVERY, BUILD))),
                         ["global_cap", "already_occupied"])
        self.assertEqual(sample.running, (BUILD, LIGHT, REVIEW))
        less = replace(EMPTY, observed=1, running=(BUILD,))
        self.assertEqual(reasons(gate.poll(1, less, (LIGHT, RECOVERY, REVIEW))),
                         ["reserved_slots", "admitted", "global_cap"])

    def test_holds_survive_polls_until_cancelled_or_observed(self):
        gate = Gate(Policy(cap=1, review_slots=0, recovery_slots=0))
        self.assertEqual(reasons(gate.poll(0, EMPTY, (BUILD, BUILD, LIGHT))),
                         ["admitted", "already_occupied", "global_cap"])
        self.assertEqual(reasons(gate.poll(1, replace(EMPTY, observed=1), (LIGHT,))),
                         ["global_cap"])
        gate.cancel(BUILD)
        self.assertTrue(gate.poll(1, replace(EMPTY, observed=1), (LIGHT,)).decisions[0].admitted)
        for minute, data in [(2, {"reserved": (LIGHT,)}), (3, {"running": (LIGHT,)})]:
            sample = replace(EMPTY, observed=minute, **data)
            self.assertEqual(reasons(gate.poll(minute, sample, (BUILD,))), ["global_cap"])
            with self.assertRaises(ValueError):
                gate.cancel(LIGHT)
        self.assertEqual(reasons(gate.poll(4, replace(EMPTY, observed=4), (BUILD,))),
                         ["admitted"])

    def test_simultaneous_calls_cannot_both_take_the_last_general_slot(self):
        gate = Gate(Policy(cap=3))
        start = Barrier(2)

        def propose(work):
            start.wait(timeout=5)
            return gate.poll(0, EMPTY, (work,)).decisions[0].reason

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(propose, (BUILD, LIGHT)), ["admitted", "reserved_slots"])

    def test_conflicting_work_does_not_drop_hold(self):
        gate = Gate(Policy(cap=3))
        gate.poll(0, EMPTY, (BUILD,))
        conflict = replace(EMPTY, observed=1, running=(replace(BUILD, kind="light"),))
        self.assertEqual(reasons(gate.poll(1, conflict, (LIGHT,))), ["conflicting_work"])
        self.assertEqual(reasons(gate.poll(1, EMPTY, (LIGHT,))), ["conflicting_sample"])
        self.assertEqual(reasons(gate.poll(2, replace(EMPTY, observed=2), (LIGHT,))),
                         ["reserved_slots"])


class PressureTests(unittest.TestCase):
    def test_replay_matches_guide(self):
        guide = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        with redirect_stdout(io.StringIO()) as output:
            replay.main()
        self.assertIn("```text\n" + output.getvalue() + "```", guide)

    def test_each_custom_high_blocks_only_builds(self):
        band = Threshold(1, 2)
        for field, code in (("host_percent", "host_pressure"), ("ci_wait", "ci_pressure"),
                            ("pending_reviews", "review_pressure")):
            with self.subTest(field=field):
                gate = Gate(Policy(cap=4, **{field: band}))
                sample = replace(EMPTY, **{field: 2})
                self.assertEqual(reasons(gate.poll(0, sample, (BUILD, LIGHT, REVIEW, RECOVERY))),
                                 [code, "admitted", "admitted", "admitted"])

    def test_sustained_overload_flapping_and_recovery(self):
        gate = Gate(Policy(cap=3, cooldown=3))
        for minute, host, ci, reviews, reason, retry in (
            (0, 85, 0, 0, "host_pressure", 2),
            (2, 95, 0, 0, "host_pressure", 4),
            (4, 95, 0, 0, "host_pressure", 6),
            (6, 60, 3, 1, "cooldown", 8),
            (8, 60, 4, 1, "above_low", 10),
            (9, 50, 3, 1, "cooldown", 11),
            (11, 50, 3, 4, "review_pressure", 13),
            (12, 60, 3, 1, "cooldown", 14),
            (14, 60, 3, 1, "cooldown", 15),
            (15, 60, 3, 1, "admitted", 17),
        ):
            with self.subTest(minute=minute):
                sample = Snapshot(minute, host, ci, reviews, (), (), ())
                result = gate.poll(minute, sample, (BUILD,))
                self.assertEqual((reasons(result), result.next_evaluation), ([reason], retry))

    def test_repolling_one_low_reading_or_skipping_observations_cannot_clear_pressure(self):
        gate = Gate(Policy(cap=3, cooldown=2))
        gate.poll(0, replace(EMPTY, ci_wait=10), ())
        low = replace(EMPTY, observed=1)
        for now, sample in [(1, low), (3, low), (5, replace(low, observed=5))]:
            result = gate.poll(now, sample, (BUILD,))
            self.assertEqual(reasons(result), ["cooldown"])
            self.assertGreater(result.next_evaluation, now)
        self.assertEqual(reasons(gate.poll(7, replace(low, observed=7), (BUILD,))), ["admitted"])

    def test_invalid_sample_restarts_cooldown_even_if_prior_low_is_replayed(self):
        gate = Gate(Policy(cap=3))
        gate.poll(0, replace(EMPTY, host_percent=90), ())
        low = replace(EMPTY, observed=2)
        gate.poll(2, low, ())
        gate.poll(3, replace(EMPTY, observed=4), ())
        gate.poll(3, low, ())
        gate.poll(4, replace(EMPTY, observed=4), ())
        self.assertEqual(reasons(gate.poll(6, replace(EMPTY, observed=6), (BUILD,))), ["cooldown"])
        self.assertEqual(reasons(gate.poll(8, replace(EMPTY, observed=8), (BUILD,))), ["admitted"])

    def test_bad_samples_stop_all_admissions_without_releasing_holds(self):
        gate = Gate(Policy(cap=3))
        gate.poll(0, EMPTY, (BUILD,))
        gate.poll(2, replace(EMPTY, observed=2), ())
        for now, observed, code in [(2, 1, "older_sample"), (2, 2, "conflicting_sample"),
                                    (2, 3, "future_sample"), (4, 0, "stale_sample")]:
            sample = replace(EMPTY, observed=observed, running=(BUILD,))
            result = gate.poll(now, sample, (BUILD, LIGHT, REVIEW, RECOVERY))
            self.assertEqual(reasons(result), [code] * 4)
            self.assertEqual(result.next_evaluation, now + 1)
        sample = replace(EMPTY, observed=4)
        self.assertEqual(reasons(gate.poll(4, sample, (BUILD, LIGHT))),
                         ["already_occupied", "reserved_slots"])

    def test_freshness_inclusive_and_cooldown_zero(self):
        gate = Gate(Policy(cap=3, cooldown=0))
        self.assertEqual(reasons(gate.poll(3, replace(EMPTY, host_percent=85), (BUILD,))),
                         ["host_pressure"])
        self.assertEqual(reasons(gate.poll(4, replace(EMPTY, observed=4), (BUILD,))),
                         ["admitted"])

    def test_invalid_limits_readings_and_clock(self):
        for change in ({"cap": 1}, {"review_slots": -1}, {"poll_interval": 0},
                       {"max_age": False}, {"host_percent": Threshold(10, 101)}):
            with self.assertRaises(ValueError):
                replace(Policy(cap=3), **change)
        with self.assertRaises(ValueError):
            Threshold(5, 5)
        for change in ({"ci_wait": -1}, {"host_percent": 101}, {"pending_reviews": True},
                       {"running": (BUILD, BUILD)}):
            with self.assertRaises(ValueError):
                replace(EMPTY, **change)
        with self.assertRaises(ValueError):
            replace(BUILD, kind="typo")
        gate = Gate(Policy(cap=3))
        gate.poll(1, EMPTY, ())
        with self.assertRaises(ValueError):
            gate.poll(0, EMPTY, ())
