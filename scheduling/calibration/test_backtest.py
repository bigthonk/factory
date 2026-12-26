import json
import os
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from scheduling.calibration.backtest import Poll, Window, backtest
from scheduling.calibration.replay import replay
from scheduling.quota.planner import Offer, Pool, Task
from scheduling.runway.replay import samples, stamp


SHORT = Window("shared", "5h", 300)
WEEK = Window("shared", "week", 300)
BUILD = Task("build", "blue", 1, (Offer("codex", "turns", 2),))
EXTRA = Task("extra", "blue", 2, (Offer("gemini", "turns", 1),),
             kind="regression", backlog=True, approved=True)


def trace():
    return [Poll(296, samples(296, 11, 20, 300, 300)),
            Poll(297, samples(297, 9, 18, 300, 300), (EXTRA,)),
            Poll(299, samples(299, 9, 18, 300, 300)),
            Poll(300, samples(300, 10, 20, 600, 10380))]


def run(polls, windows=(SHORT, WEEK), holdout=0):
    return backtest(polls, windows, pools={"shared": Pool("turns", 4, 1, 2)},
                    permitted={"codex": "shared", "gemini": "shared"},
                    repo_slots={"blue": 4}, holdout=holdout)


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_held_out_burst_and_idle_against_runway(self):
        report = replay()
        a, b, burst, idle, stale, weekly = report["windows"]
        self.assertEqual([a["error"], b["error"]], [2, 1])
        self.assertEqual((burst["predicted"], burst["unused"], burst["overestimate"]), (4, 2, 2))
        self.assertEqual(burst["completed_units"], {"codex": 2, "gemini": 1})
        self.assertEqual(idle["completed_units"], {"codex": 1, "gemini": 0})
        self.assertEqual((idle["predicted"], idle["unused"], idle["error"]), (2, 8, -6))
        self.assertEqual(weekly["completed_units"], {"codex": 5, "gemini": 1})
        self.assertEqual((weekly["predicted"], weekly["unused"]), (41, 47))
        self.assertEqual((stale["forecast_gap"], stale["unused"]), ("stale", 10))
        self.assertIsNone(stale["overestimate"])
        short, week = report["recommendations"]
        self.assertEqual((short["train_n"], short["error_range"], short["discount"]), (2, [1, 2], 2))
        self.assertEqual((short["holdout_n"], short["holdout_mae"], short["discounted_mae"]),
                         (2, 4, 4))
        self.assertEqual((short["overestimates"], short["reserve_violations"],
                          short["missed_violations"], short["discounted_misses"]), (1, 1, 1, 0))
        self.assertEqual(week["train_n"], 0)
        self.assertIsNone(week["discount"])
        self.assertEqual(report["premature"], 1)
        self.assertEqual(report["deferrals"][0]["provider"], "gemini")

    def test_split_excludes_forecasts_straddling_cut_and_future_outcomes(self):
        polls = trace()
        for cut, period, n in [(297, "holdout", 0), (300, "straddles", 0), (301, "train", 1)]:
            result = run(polls, holdout=cut)
            self.assertEqual(result["windows"][0]["period"], period)
            self.assertEqual(result["recommendations"][0]["train_n"], n)
            self.assertIsNone(result["recommendations"][0]["discount"])
        polls[2].snapshots[0]["remaining"] = "0"
        row = run(polls)["windows"][0]
        self.assertEqual((row["predicted"], row["unused"], row["error"]), (3, 0, 3))
        self.assertTrue(row["reserve_violation"])

    def test_missing_close_confirmation_and_forecast_do_not_become_zero(self):
        for i, gap in ((1, "forecast_gap"), (2, "close_gap"), (3, "reset_gap")):
            polls = trace()
            del polls[i]
            result = run(polls)
            row = result["windows"][0]
            self.assertEqual(row[gap], "missing")
            self.assertIsNone(row["error"])
            self.assertIsNone(result["recommendations"][0]["holdout_mae"])
            if i != 1:
                self.assertIsNone(row["unused"])
                self.assertIsNone(row["reserve_violation"])
                self.assertEqual(result["unresolved"], 1)
        self.assertEqual(run(trace()[1:])["windows"][0]["forecast_gap"], "unknown_rate")
        self.assertEqual(run([])["recommendations"], [])
        self.assertIsNone(run([])["premature"])

    def test_expired_report_does_not_taint_later_plan_or_create_missing_plan_group(self):
        polls = []
        for minute, end in ((296, 300), (297, 300), (299, 300), (300, 300),
                            (301, 600), (596, 600), (597, 600), (599, 600), (600, 900)):
            rows = samples(minute, 10, 40, end)
            rows[0]["plan"] = "old" if end == 300 else "new"
            polls.append(Poll(minute, rows))
        result = run(polls, [SHORT, Window("shared", "5h", 600), Window("shared", "5h", 1200)])
        first, second, missing = result["windows"]
        self.assertEqual(first["reset_gap"], "unverified")
        self.assertEqual((second["plan"], second["unused"], second["error"]), ("new", 10, 0))
        self.assertEqual(missing["regime_gap"], "missing")
        self.assertEqual([r["plan"] for r in result["recommendations"]], ["old", "new"])

    def test_rolling_observation_outside_window_cannot_set_its_cadence(self):
        for observed in (299, 301):
            rows = samples(300, 10, 40, 600)
            rows[0].update(cadence="rolling", observed_at=stamp(observed), resets_at=None)
            polls = [Poll(300, rows)]
            polls.extend(Poll(m, samples(m, 10, 40, 600)) for m in (301, 596, 597, 599))
            polls.append(Poll(600, samples(600, 10, 40, 900)))
            first, second = run(polls, [SHORT, Window("shared", "5h", 600)])["windows"]
            self.assertEqual(first["reset_gap"], "unverified")
            self.assertEqual((second["regime_gap"], second["error"]), (None, 0))

    def test_unspecified_plan_and_unclassified_evidence(self):
        polls = trace()
        polls[1].snapshots[0]["plan"] = None
        self.assertEqual(run(polls), run(trace()))
        for change in (dict(pool=None), dict(window=None), dict(window="other"), dict(funding=None)):
            polls = trace()
            polls[1] = Poll(297, [dict(polls[1].snapshots[0], **change)])
            self.assertEqual(run(polls)["windows"][0]["forecast_gap"], "unverified")
        polls[1] = Poll(297, [dict(polls[1].snapshots[0], funding="credits")])
        self.assertEqual(run(polls)["windows"][0]["forecast_gap"], "missing")

    def test_null_cadence_uses_fixed_default_and_unknown_labels_fail(self):
        polls = trace()
        polls[1].snapshots[0]["cadence"] = None
        self.assertEqual(run(polls), run(trace()))
        for invalid in ("", "other", False):
            polls[1].snapshots[0]["cadence"] = invalid
            with self.assertRaisesRegex(ValueError, "invalid cadence"):
                run(polls)

    def test_only_scoped_readings_establish_staleness(self):
        for change in (dict(pool=None), dict(window=None), dict(window="other")):
            polls = trace()
            old = dict(polls[1].snapshots[0], observed_at=stamp(290))
            polls[1].snapshots.append(dict(old, **change))
            self.assertEqual(run(polls)["windows"][0]["forecast_gap"], "unverified")
            polls[1].snapshots.append(old)
            self.assertEqual(run(polls)["windows"][0]["forecast_gap"], "stale")

    def test_holdout_error_cannot_set_discount_and_new_plan_starts_fresh(self):
        polls = []
        windows = []
        for end, closing in ((300, 8), (600, 7), (900, 0), (1200, 2)):
            windows.append(Window("shared", "5h", end))
            for m, amount in ((end - 4, 9), (end - 3, 9), (end - 1, closing), (end, 9)):
                rows = samples(m, amount, 40, end if m < end else end + 300)
                rows[0]["plan"] = "old" if m < 900 else "new"
                polls.append(Poll(m, rows))
        old, new = run(polls, windows, holdout=601)["recommendations"]
        self.assertEqual((old["train_n"], old["discount"], old["holdout_mae"]), (2, 2, 9))
        self.assertEqual((new["train_n"], new["holdout_mae"]), (0, 7))
        self.assertIsNone(new["discount"])

    def test_old_close_and_expired_or_rolling_confirmation_cannot_prove_reset(self):
        for index, change, gap, reason in (
            (2, dict(observed_at=stamp(297)), "close_gap", "missing_exact_reading"),
            (2, dict(observed_at=stamp(290)), "close_gap", "stale"),
            (3, dict(observed_at=stamp(299), resets_at=stamp(300)), "reset_gap", "unverified"),
            (3, dict(cadence="rolling"), "reset_gap", "rolling"),
        ):
            polls = trace()
            polls[index].snapshots[0].update(change)
            row = run(polls)["windows"][0]
            self.assertEqual(row[gap], reason)
            self.assertIsNone(row["unused"])

    def test_plan_changes_rolling_and_moved_reset_are_separate(self):
        for change, reason in ((dict(plan="new"), "plan_changed"),
                               (dict(cadence="rolling"), "rolling"),
                               (dict(resets_at=stamp(301)), "reset_changed")):
            polls = trace()
            polls[2].snapshots[0].update(change)
            result = run(polls)
            row = result["windows"][0]
            self.assertEqual(row["regime_gap"], reason)
            self.assertIsNone(row["error"])
            self.assertEqual([r["window"] for r in result["recommendations"]], ["week"])
            self.assertEqual(result["unresolved"], 1)

    def test_premature_requires_both_margins_and_no_retry(self):
        polls = trace()
        self.assertTrue(run(polls)["deferrals"][0]["premature"])
        self.assertIsNone(run(polls, [SHORT])["deferrals"][0]["premature"])
        polls[2].snapshots[1]["remaining"] = "3"
        self.assertFalse(run(polls)["deferrals"][0]["premature"])
        polls = trace()
        polls[2] = replace(polls[2], tasks=(EXTRA,), completed=("extra",))
        self.assertFalse(run(polls)["deferrals"][0]["premature"])
        polls[1] = replace(polls[1], tasks=(replace(EXTRA, approved=False),))
        self.assertEqual(run(polls)["deferrals"], [])

    def test_later_evidence_can_rule_out_prematurity_despite_a_gap(self):
        polls = trace()
        polls.insert(2, Poll(298, []))
        self.assertEqual(run(polls)["unresolved"], 1)
        polls[3].snapshots[0]["remaining"] = "3"
        self.assertEqual(run(polls)["premature"], 0)
        polls[3].snapshots[0]["remaining"] = "9"
        polls[3] = replace(polls[3], tasks=(EXTRA,))
        self.assertEqual(run(polls)["premature"], 0)

    def test_unscoped_snapshot_still_requires_a_permitted_provider(self):
        polls = trace()
        polls[1].snapshots.append(dict(polls[1].snapshots[0], pool=None))
        self.assertEqual(run(polls)["windows"][0]["forecast_gap"], "unverified")
        polls[1].snapshots[-1]["provider"] = "claude"
        with self.assertRaisesRegex(ValueError, "outside permitted pool"):
            run(polls)
        polls[1].snapshots[-1] = None
        with self.assertRaises(ValueError):
            run(polls)

    def test_simultaneous_claims_share_last_capacity_and_cancellation_is_not_usage(self):
        polls = trace()
        a = replace(BUILD, key="a", offers=(Offer("gemini", "turns", 7),))
        polls[1] = replace(polls[1], tasks=(BUILD, a), cancelled=("a",))
        row = run(polls)["windows"][0]
        self.assertEqual((row["predicted"], row["unused"]), (0, 9))
        self.assertEqual(sum(row["completed_units"].values()), 0)
        polls[1] = replace(polls[1], completed=("build",))
        with self.assertRaisesRegex(ValueError, "settlement"):
            run(polls)

    def test_independent_provider_units_and_plan_labels(self):
        polls = trace()
        for poll in polls:
            poll.snapshots.extend([dict(r, provider="claude", pool="solo", units="jobs",
                                        remaining="9", plan="base") for r in poll.snapshots])
        result = backtest(polls, [SHORT, Window("solo", "5h", 300)],
                          pools={"shared": Pool("turns", 2, 1, 2), "solo": Pool("jobs", 1, 0, 0)},
                          permitted={"codex": "shared", "gemini": "shared", "claude": "solo"},
                          repo_slots={"blue": 4}, holdout=0)
        shared, solo = result["windows"]
        self.assertEqual((shared["error"], solo["error"]), (-6, 0))
        self.assertEqual((solo["providers"], solo["unit"], solo["plan"]), (["claude"], "jobs", "base"))

    def test_reject_invalid_trace_and_do_not_disclose_raw_fields(self):
        polls = trace()
        for bad in (polls[::-1], polls + polls, [replace(polls[0], tasks=(BUILD, BUILD))],
                    [replace(polls[0], tasks=(BUILD,), completed=("build", "build"))]):
            with self.assertRaises(ValueError):
                run(bad)
        with self.assertRaises(ValueError):
            run(polls, [SHORT, SHORT])
        polls[1].snapshots[0].update(provider="claude")
        with self.assertRaisesRegex(ValueError, "outside permitted pool"):
            run(polls)
        polls = trace()
        polls[1].snapshots[0].update(source="discard", note="discard")
        polls[1].snapshots.append(dict(polls[1].snapshots[0], funding="api", remaining="900"))
        polls[1] = replace(polls[1], tasks=(replace(EXTRA, key="discard"),))
        self.assertNotIn("discard", json.dumps(run(polls)))
        self.assertEqual(run(polls)["windows"][0]["predicted"], 3)
