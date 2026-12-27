"""All balances are outside-only, with one fresh scheduler per comparison arm."""
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.proposal_intake.__main__ import replay as intake
from scheduling.exploration.__main__ import CANDIDATE
from scheduling.exploration.reset_replay.__main__ import RESERVED, SPARE, examples, tick
from scheduling.exploration.reset_replay.replay import compare


def run(ticks, policy=RESERVED, **kwargs):
    return compare(ticks, start=299, envelope=CANDIDATE, allocation=policy,
                   **kwargs)["configured"]


class ResetReplay(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        for guard in (patch.dict(os.environ, HOME=home.name),
                      patch("socket.socket.connect", side_effect=AssertionError),
                      patch("subprocess.Popen", side_effect=AssertionError)):
            guard.start()
            self.addCleanup(guard.stop)
        self.home = Path(home.name)
        self.early = [tick(298), tick(299), tick(300, 600), tick(301, 600)]

    def test_examples(self):
        cases = dict(examples())
        self.assertEqual(list(self.home.iterdir()), [])
        for result in cases.values():
            self.assertEqual(result["off"]["attempts"], [])
        early = cases["early"]["configured"]
        self.assertEqual(early["trace"][2]["decision"], "unknown demand")
        self.assertEqual((early["outcome"], early["seconds"]), ("checkpoint", 60))
        late = cases["late"]["configured"]
        self.assertEqual([a["minute"] for a in late["attempts"]], [299, 300])
        self.assertEqual((late["tokens"], late["seconds"]), (3, 120))
        self.assertEqual(late["trace"][-1]["windows"]["5h"]["remaining"], 8)
        self.assertEqual(cases["unconfirmed"]["configured"]["outcome"], "checkpoint")
        self.assertEqual(cases["allocated"]["configured"]["mode"], "reserved")
        mid = cases["mid_slice"]
        self.assertEqual(mid["configured"]["mode"], "spare-only")
        self.assertEqual(mid["configured"]["priority"]["build"]["wait_seconds"], 45)
        self.assertEqual(mid["off"]["priority"]["build"]["wait_seconds"], 0)
        for arm in mid.values():
            self.assertEqual(arm["priority"]["review"]["wait_seconds"], 0)
        burst = cases["weekly_burst"]
        week = burst["configured"]["trace"][2]["windows"]["week"]
        self.assertEqual((week["free"], week["shortfall"]), (2, 1))
        build = burst["configured"]["priority"]["build"]
        for probe in ("at_arrival", "at_release"):
            self.assertEqual(build[probe], "codex: protected reserve")
            self.assertEqual(burst["off"]["priority"]["build"][probe], "admitted")
            self.assertEqual(burst["configured"]["priority"]["review"][probe], "admitted")

    def test_spare_cannot_use_fresh_window_even_after_rate_returns_far_from_reset(self):
        report = run(self.early + [tick(302, 600)], SPARE)
        self.assertIn("no imminent", report["trace"][3]["decision"])
        self.assertEqual(report["tokens"], 2)

    def test_explicit_allocation_settles_once_across_overlapping_windows(self):
        report = run(self.early)
        self.assertEqual([a["tokens"] for a in report["attempts"]], [2, 1])
        self.assertEqual((report["tokens"], report["seconds"]), (3, 120))
        self.assertEqual(report["outcome"], "refuted")
        first, second, final = (row["windows"] for row in report["trace"][1:])
        self.assertEqual(first["5h"]["committed"], 3)
        self.assertEqual((second["5h"]["free"], second["week"]["free"]), (5, 7))
        self.assertEqual((final["5h"]["free"], final["week"]["free"]), (7, 9))
        self.assertEqual(final["week"]["committed"], 0)

    def test_weekly_and_simultaneous_resets(self):
        for short_reset, expected in ((301, 8), (302, 5), (300, 7)):
            ticks = [tick(m, short_reset if m < short_reset else short_reset + 300,
                          week_reset=300 if m < 300 else 10380) for m in range(298, 302)]
            report = run(ticks)
            closing = report["trace"][-1]["windows"]
            self.assertEqual(closing["5h"]["remaining"], expected)
            self.assertEqual(closing["week"]["remaining"], 11)
            self.assertEqual(report["tokens"], 3)

    def test_missing_expired_future_paid_and_foreign_readings(self):
        valid = self.early[2]
        for rows in ((), valid.rows[1:], self.early[1].rows, self.early[3].rows,
                     tuple(dict(r, funding="api") for r in valid.rows),
                     tuple(dict(r, provider="claude") for r in valid.rows)):
            with self.subTest(rows=rows):
                ticks = self.early.copy()
                ticks[2] = replace(valid, rows=rows)
                report = run(ticks, arrival=300 * 60 + 5)
                self.assertEqual(report["trace"][2]["decision"], "unknown allowance")
                self.assertIsNone(report["trace"][2]["windows"]["5h"])
                self.assertEqual(report["outcome"], "checkpoint")
                for probe in report["priority"].values():
                    self.assertEqual(probe["at_arrival"], "unknown")
                    self.assertIsNone(probe["wait_seconds"])

    def test_moved_reset_is_unknown_and_late_confirmation_can_resume(self):
        moved = [tick(298, 301), tick(299), tick(300, 600)]
        self.assertEqual(run(moved)["trace"][1]["decision"], "unknown allowance")
        late = self.early.copy()
        late[2] = replace(late[2], rows=())
        report = run(late + [tick(302, 600)])
        self.assertEqual([a["minute"] for a in report["attempts"]], [299, 301])
        self.assertEqual(report["trace"][-1]["windows"]["week"]["free"], 9)

    def test_mid_slice_arrival_protects_review_and_blocks_retry(self):
        result = compare(self.early, start=299, envelope=CANDIDATE, allocation=RESERVED,
                         arrival=299 * 60 + 15)
        self.assertEqual(result["off"]["priority"]["build"]["wait_seconds"], 0)
        trial = result["configured"]
        self.assertEqual(trial["priority"]["build"], dict(
            at_arrival="reserved_slots", at_release="admitted", wait_seconds=45))
        self.assertEqual(trial["priority"]["review"]["wait_seconds"], 0)
        self.assertEqual(trial["trace"][2]["decision"], "priority demand")
        self.assertEqual(trial["tokens"], 2)

    def test_burst_can_block_build_then_review_despite_short_refill(self):
        for weekly, review in ((4, "admitted"), (3, "codex: insufficient allowance")):
            ticks = self.early[:2] + [tick(m, 600, weekly=weekly) for m in (300, 301)]
            result = compare(ticks, start=299, envelope=CANDIDATE, allocation=RESERVED,
                             arrival=300 * 60 + 15)
            for arm in ("off", "configured"):
                row = result[arm]["trace"][2]
                self.assertEqual(row["windows"]["5h"]["shortfall"], 0)
                expected = 0 if arm == "off" else 5 - weekly
                self.assertEqual(row["windows"]["week"]["shortfall"], expected)
            self.assertEqual(result["off"]["priority"]["build"]["wait_seconds"], 0)
            trial = result["configured"]
            self.assertEqual(trial["trace"][2]["decision"], "insufficient headroom")
            self.assertIsNone(trial["priority"]["build"]["wait_seconds"])
            self.assertEqual(trial["priority"]["review"]["at_arrival"], review)

    def test_outside_holds_and_unknown_inputs(self):
        for held, priority, reason in ((None, False, "unknown reservations"),
                                       (0, None, "unknown capacity"),
                                       (0, True, "priority demand"),
                                       (7, False, "insufficient headroom")):
            ticks = [tick(299, held=held, priority=priority), tick(300, 600)]
            report = run(ticks, arrival=299 * 60 + 1)
            self.assertEqual(report["trace"][0]["decision"], reason)
            self.assertEqual(report["outcome"], "unstarted")
            if held is None or held == 7:
                expected = None if held is None else 2
                self.assertEqual(report["trace"][0]["windows"]["5h"]["shortfall"], expected)
                self.assertNotEqual(report["priority"]["review"]["at_arrival"], "admitted")

    def test_policy_and_stop_limits_survive_refill(self):
        self.assertEqual(compare(self.early, start=299, envelope=CANDIDATE)
                         ["configured"]["outcome"], "unstarted")
        for limit in (replace(RESERVED, seconds=119), replace(RESERVED, tokens=4)):
            self.assertEqual(run(self.early, limit)["trace"][2]["decision"], "allocation limit")
        offer = json.loads(CANDIDATE)
        offer["stop_condition"]["seconds"] = 119
        trial = compare(self.early, start=299, allocation=RESERVED,
                        envelope=json.dumps(offer))["configured"]
        self.assertEqual(trial["trace"][2]["decision"], "request limit")
        self.assertEqual(trial["seconds"], 60)

    def test_intake_envelope_remains_one_attempt_and_private(self):
        candidate = intake()["full_grants"].candidate
        result = compare(self.early, start=299, allocation=RESERVED, envelope=candidate.envelope)
        self.assertEqual(result["configured"]["trace"][2]["decision"], "request limit")
        self.assertEqual(result["configured"]["outcome"], "checkpoint")
        request = json.loads(candidate.envelope)["request"]
        for value in (request["id"], request["question"], *request["evidence_refs"]):
            self.assertNotIn(value, json.dumps(result))

    def test_reject_unordered_clock_and_out_of_range_arrivals(self):
        for ticks in ([], self.early[:1], self.early[::-1], self.early[::2],
                      self.early + self.early[-1:]):
            with self.assertRaises(ValueError):
                run(ticks)
        for arrival in (True, 299 * 60, 298 * 60 + 1, 301 * 60 + 1):
            with self.assertRaises(ValueError):
                run(self.early, arrival=arrival)
