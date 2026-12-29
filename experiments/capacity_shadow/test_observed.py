"""Offline tests for observed-cost replay vs predicted #466 evidence reuse."""
from dataclasses import replace
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from examples.guarded_reader import __main__ as guarded
from experiments.proposal_intake.intake import Source
from scheduling.exploration.portfolio_replay.__main__ import GRANTS, PORTFOLIO
from scheduling.exploration.portfolio_replay.replay import compare as baseline_trials

from experiments.capacity_shadow import evidence, residual
from experiments.capacity_shadow.observed import (
    PATHS,
    ObservedRead,
    RequestLog,
    compare,
    from_guarded_profile,
    import_observations,
    replay,
    synthetic_exercises,
)


KEYS = ["edit", "review", "audit"]
PREDICTED = tuple(
    evidence.Read(g.question, cost, 10, "refuted", 360)
    for g, cost in zip(GRANTS, (1, 0, 1))
)


def make_obs(index, requests, outcome="refuted", expires=360, source_kind="direct_receipt"):
    return ObservedRead(PORTFOLIO[index], outcome, expires, tuple(requests), source_kind)


class ObservedReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = replay()
        cls.baseline_predicted = residual.compare(PORTFOLIO, GRANTS, PREDICTED, arrival=75)
        cls.baseline_trials = baseline_trials(PORTFOLIO, GRANTS, arrival=75)

    def test_preserves_original_plan_and_trials_without_scheduler_changes(self):
        for name, report in self.cases.items():
            with self.subTest(case=name):
                self.assertTrue(report["simulated"])
                self.assertIsNone(report["realized_savings"])
                self.assertEqual(report["predicted"], self.baseline_predicted)
                for trial_name, expected in self.baseline_trials.items():
                    obs_path = report["observed"]["paths"][trial_name]
                    self.assertEqual(
                        {k: obs_path[k] for k in ("tokens", "seconds", "priority_wait_seconds",
                                                  "questions", "unresolved")},
                        {k: expected[k] for k in ("tokens", "seconds", "priority_wait_seconds",
                                                  "questions", "unresolved")},
                    )
                    per = report["comparison"]["per_path"][trial_name]
                    self.assertEqual(per["delta"], dict(
                        tokens=0, seconds=0, priority_wait_seconds=0, covered_count=0,
                    ))
                    self.assertEqual(per["observed"]["requests"], 0)
                    self.assertEqual(per["priority_capacity"]["priority_tokens_protected"], 1)
                    self.assertEqual(per["priority_capacity"]["review_tokens_protected"], 2)
                    self.assertEqual(per["priority_capacity"]["priority_minute_protected_seconds"], 60)

    def test_direct_receipt_keeps_predicted_recommendation_and_savings(self):
        report = self.cases["direct_receipt"]
        rk = report["comparison"]["ranking"]
        self.assertEqual(rk["status"], "complete")
        self.assertEqual(rk["predicted_recommended"],
                         ["read", "read_then_shared", "read_then_separate"])
        self.assertEqual(rk["observed_recommended"],
                         ["read", "read_then_shared", "read_then_separate"])
        self.assertFalse(rk["ranking_changed"])
        self.assertFalse(rk["recommended_changed"])
        self.assertEqual(report["observed"]["exploration_tokens_after_reads"], 9)
        for name in ("read", "read_then_shared", "read_then_separate"):
            per = report["comparison"]["per_path"][name]
            self.assertEqual(per["observed"]["tokens"], 2)
            self.assertEqual(per["observed"]["seconds"], 30)
            self.assertEqual(per["observed"]["priority_wait_seconds"], 0)
            self.assertEqual(per["observed"]["requests"], 6)
            self.assertEqual(per["observed"]["failed_requests"], 0)
            self.assertEqual(per["observed"]["repeated_requests"], 0)
            self.assertEqual(per["observed"]["covered_count"], 3)
            self.assertEqual(per["delta"], dict(
                tokens=0, seconds=0, priority_wait_seconds=0, covered_count=0,
            ))
            self.assertEqual(per["priority_capacity"]["priority_tokens_protected"], 1)
            self.assertEqual(per["priority_capacity"]["priority_minute_protected_seconds"], 60)

    def test_copy_extra_reads_flips_recommendation_and_exhausts_exploration_budget(self):
        report = self.cases["copy_extra_reads"]
        rk = report["comparison"]["ranking"]
        self.assertEqual(rk["status"], "complete")
        self.assertTrue(rk["ranking_changed"])
        self.assertTrue(rk["recommended_changed"])
        self.assertEqual(rk["predicted_recommended"],
                         ["read", "read_then_shared", "read_then_separate"])
        self.assertEqual(rk["observed_recommended"], ["shared"])
        self.assertEqual(rk["rank_shifts"]["shared"],
                         dict(predicted_rank=4, observed_rank=1, shift=-3))
        self.assertEqual(report["observed"]["exploration_tokens_after_reads"], 0)
        per = report["comparison"]["per_path"]["read_then_shared"]
        self.assertEqual(per["observed"]["tokens"], 11)
        self.assertEqual(per["observed"]["seconds"], 165)
        self.assertEqual(per["observed"]["priority_wait_seconds"], 70)
        self.assertEqual(per["observed"]["requests"], 13)
        self.assertEqual(per["observed"]["failed_requests"], 1)
        self.assertEqual(per["observed"]["repeated_requests"], 3)
        self.assertEqual(per["delta"], dict(
            tokens=9, seconds=135, priority_wait_seconds=70, covered_count=0,
        ))
        cap = per["priority_capacity"]
        self.assertEqual(cap["priority_tokens_protected"], 1)
        self.assertEqual(cap["review_tokens_protected"], 2)
        self.assertEqual(cap["reserve_shortfall_tokens"], 0)
        self.assertEqual(cap["priority_minute_protected_seconds"], 35)
        # Verify per-question accounting of failed and repeated requests.
        rev_q = report["comparison"]["per_question"]["review"]
        self.assertEqual((rev_q["requests"], rev_q["failed_requests"], rev_q["repeated_requests"]),
                         (6, 1, 2))
        self.assertEqual((rev_q["observed_tokens"], rev_q["observed_seconds"]), (5, 85))

    def test_access_refusal_counts_failed_checks_and_flips_recommendation(self):
        report = self.cases["access_refusal"]
        rk = report["comparison"]["ranking"]
        self.assertEqual(rk["observed_recommended"], ["shared"])
        self.assertTrue(rk["recommended_changed"])
        read_per = report["comparison"]["per_path"]["read"]
        self.assertEqual(read_per["observed"]["tokens"], 4)
        self.assertEqual(read_per["observed"]["seconds"], 60)
        self.assertEqual(read_per["observed"]["requests"], 7)
        self.assertEqual(read_per["observed"]["failed_requests"], 2)
        self.assertEqual(read_per["observed"]["repeated_requests"], 1)
        self.assertEqual(read_per["observed"]["unresolved"], ["audit"])
        self.assertEqual(report["observed"]["paths"]["read"]["questions"]["audit"], "access_refused")
        for cont in ("read_then_shared", "read_then_separate"):
            per = report["comparison"]["per_path"][cont]
            self.assertEqual(per["observed"]["tokens"], 7)
            self.assertEqual(per["observed"]["seconds"], 180)
            self.assertEqual(per["observed"]["covered_count"], 3)
            self.assertEqual(per["observed"]["trial_attempts"], 2)
            self.assertEqual(per["priority_capacity"]["remaining_window_seconds"], 0)
            self.assertEqual(per["priority_capacity"]["priority_tokens_protected"], 1)

    def test_expired_result_leaves_read_empty_and_flips_recommendation(self):
        report = self.cases["expired_result"]
        rk = report["comparison"]["ranking"]
        self.assertEqual(rk["observed_recommended"], ["shared"])
        self.assertTrue(rk["recommended_changed"])
        self.assertEqual(report["observed"]["paths"]["read"]["questions"],
                         dict.fromkeys(KEYS, "expired"))
        self.assertEqual(report["comparison"]["unresolved"]["read"], KEYS)
        self.assertEqual(report["comparison"]["unresolved"]["read_then_shared"], [])
        self.assertEqual(report["comparison"]["unresolved"]["read_then_separate"],
                         ["review", "audit"])
        read_per = report["comparison"]["per_path"]["read"]
        self.assertEqual(read_per["observed"]["tokens"], 3)
        self.assertEqual(read_per["observed"]["seconds"], 70)
        self.assertEqual(read_per["observed"]["priority_wait_seconds"], 10)
        self.assertEqual(read_per["observed"]["requests"], 8)
        rts = report["comparison"]["per_path"]["read_then_shared"]
        self.assertEqual((rts["observed"]["tokens"], rts["observed"]["seconds"]), (6, 190))
        self.assertEqual(rts["observed"]["covered_count"], 3)
        rtsep = report["comparison"]["per_path"]["read_then_separate"]
        self.assertEqual(rtsep["observed"]["covered_count"], 1)

    def test_incomparable_units_and_missing_costs_stay_explicitly_unknown(self):
        report = self.cases["unknown_units"]
        rk = report["comparison"]["ranking"]
        self.assertEqual(rk["status"], "unknown")
        self.assertIsNone(rk["observed_recommended"])
        self.assertIsNone(rk["ranking_changed"])
        self.assertIsNone(rk["recommended_changed"])
        self.assertEqual([row["path"] for row in rk["unranked_observed"]],
                         ["read", "read_then_shared", "read_then_separate"])
        self.assertIsNone(report["observed"]["exploration_tokens_after_reads"])
        for name in ("read", "read_then_shared", "read_then_separate"):
            per = report["comparison"]["per_path"][name]
            self.assertIsNone(per["observed"]["tokens"])
            self.assertIsNone(per["observed"]["seconds"])
            self.assertIsNone(per["observed"]["priority_wait_seconds"])
            self.assertIsNone(per["delta"]["tokens"])
            self.assertIsNone(per["delta"]["seconds"])
            self.assertEqual(per["observed"]["unknown_reasons"],
                             ["incomparable_token_unit", "missing_seconds"])
            self.assertEqual(per["observed"]["incomparable_units"], {"tokens": ["calls"]})
            cap = per["priority_capacity"]
            self.assertIsNone(cap["priority_tokens_protected"])
            self.assertIsNone(cap["priority_minute_protected_seconds"])
            self.assertIsNone(cap["remaining_window_seconds"])

        # Also test missing tokens with known seconds, and incomparable time units (ms).
        missing_tok = (
            make_obs(0, [RequestLog("status", True, tokens=None, seconds=10)]),
            make_obs(1, [RequestLog("receipt", True, tokens=1, seconds=10)]),
        )
        res_tok = compare(PORTFOLIO, GRANTS, PREDICTED, missing_tok, arrival=75)
        self.assertEqual(res_tok["observed"]["paths"]["read"]["questions"]["edit"], "refuted")
        self.assertEqual(res_tok["observed"]["paths"]["read"]["questions"]["review"], "unknown cost")
        self.assertIsNone(res_tok["observed"]["paths"]["read"]["tokens"])
        self.assertEqual(res_tok["observed"]["paths"]["read"]["seconds"], 10)
        self.assertIsNone(res_tok["observed"]["paths"]["read"]["priority_wait_seconds"])
        self.assertEqual(res_tok["comparison"]["ranking"]["status"], "unknown")

        ms_obs = (
            make_obs(0, [RequestLog("receipt", True, tokens=1, seconds=500, time_unit="ms")]),
        )
        res_ms = compare(PORTFOLIO, GRANTS, PREDICTED, ms_obs, arrival=75)
        self.assertEqual(res_ms["observed"]["paths"]["read"]["tokens"], 1)
        self.assertIsNone(res_ms["observed"]["paths"]["read"]["seconds"])
        self.assertEqual(res_ms["observed"]["paths"]["read"]["questions"]["edit"], "unknown cost")
        self.assertEqual(res_ms["observed"]["paths"]["read"]["incomparable_units"],
                         {"seconds": ["ms"]})
        self.assertEqual(res_ms["comparison"]["ranking"]["status"], "unknown")

        # Empty requests never fabricate zero cost.
        empty_obs = (make_obs(0, (), outcome=None, expires=None),)
        res_empty = compare(PORTFOLIO, GRANTS, PREDICTED, empty_obs, arrival=75)
        self.assertIsNone(res_empty["observed"]["paths"]["read"]["tokens"])
        self.assertIsNone(res_empty["observed"]["paths"]["read"]["seconds"])
        self.assertEqual(res_empty["observed"]["paths"]["read"]["questions"]["edit"], "missing")

    def test_distinguishes_missing_data_from_negative_result(self):
        # edit: missing data (outcome=None), review: negative result ("refuted"), audit: omitted.
        obs = (
            make_obs(0, [RequestLog("status", True, tokens=1, seconds=10),
                         RequestLog("receipt", False, tokens=0, seconds=5)],
                     outcome=None, expires=None),
            make_obs(1, [RequestLog("status", True, tokens=0, seconds=5),
                         RequestLog("receipt", True, tokens=0, seconds=5)],
                     outcome="refuted", expires=360),
        )
        report = compare(PORTFOLIO, GRANTS, PREDICTED, obs, arrival=75)
        read_path = report["observed"]["paths"]["read"]
        self.assertEqual(read_path["questions"],
                         dict(edit="missing", review="refuted", audit="missing"))
        self.assertEqual(read_path["covered"], ["review"])
        self.assertEqual(read_path["unresolved"], ["edit", "audit"])
        self.assertEqual((read_path["tokens"], read_path["seconds"]), (1, 25))
        # Follow-up shared trial still resolves the missing questions.
        rts = report["observed"]["paths"]["read_then_shared"]
        self.assertEqual(rts["covered"], KEYS)
        self.assertEqual(rts["unresolved"], [])

    def test_overrunning_window_and_reserve_shortfall_are_reported_honestly(self):
        # Single heavy copy read starting at minute 0 takes 400s (> 360s cutoff) and 13 tokens (> 11 headroom).
        heavy = (
            make_obs(0, [
                RequestLog("status", True, tokens=2, seconds=60),
                RequestLog("provenance", True, tokens=5, seconds=160),
                RequestLog("copy", True, tokens=6, seconds=180),
            ], outcome="refuted", expires=500, source_kind="copy_extra_reads"),
            make_obs(1, [RequestLog("receipt", True, tokens=1, seconds=10)]),
            make_obs(2, [RequestLog("receipt", True, tokens=1, seconds=10)]),
        )
        report = compare(PORTFOLIO, GRANTS, PREDICTED, heavy, arrival=75, allowance=14)
        read_path = report["observed"]["paths"]["read"]
        self.assertEqual(read_path["questions"]["edit"], "window_exhausted")
        self.assertEqual(read_path["questions"]["review"], "pending")
        self.assertEqual(read_path["questions"]["audit"], "pending")
        self.assertEqual(read_path["covered"], [])
        self.assertIsNone(read_path["priority_wait_seconds"])
        cap = report["comparison"]["per_path"]["read"]["priority_capacity"]
        self.assertEqual(cap["remaining_allowance_tokens"], 1)
        self.assertEqual(cap["review_tokens_protected"], 1)
        self.assertEqual(cap["priority_tokens_protected"], 0)
        self.assertEqual(cap["reserve_shortfall_tokens"], 2)
        self.assertEqual(cap["priority_minute_protected_seconds"], 0)
        self.assertEqual(cap["remaining_window_seconds"], 0)
        self.assertTrue(cap["overran_window"])
        self.assertEqual(report["observed"]["exploration_tokens_after_reads"], 0)
        # No follow-up trials can run after window and reserve exhaustion.
        self.assertEqual(report["observed"]["paths"]["read_then_shared"]["covered"], [])
        self.assertEqual(report["comparison"]["ranking"]["observed_recommended"], ["shared"])

    def test_access_boundaries_never_transfer_or_leak_private_data(self):
        base_obs = import_observations(synthetic_exercises()["direct_receipt"], PORTFOLIO)
        # Missing grant, non-sharing grant, withdrawn grant, mismatched recipient/source, duplicate observations.
        secret_obs = (
            replace(base_obs[0], question=replace(PORTFOLIO[0], recipient="secret-reader")),
            base_obs[1],
            base_obs[2],
        )
        cases = [
            (GRANTS[:2], base_obs, "audit"),
            (GRANTS[:2] + (replace(GRANTS[2], share=False),), base_obs, "audit"),
            (GRANTS[:2] + (replace(GRANTS[2], withdrawn=0),), base_obs, "audit"),
            (GRANTS[:2] + (replace(GRANTS[2], readable=GRANTS[2].readable[:-1]),), base_obs, "audit"),
            (GRANTS, secret_obs, "edit"),
            (GRANTS, base_obs + (base_obs[2],), "audit"),
        ]
        for grants, obs, denied_key in cases:
            with self.subTest(denied_key=denied_key, count=len(grants)):
                report = compare(iter(PORTFOLIO), iter(grants), iter(PREDICTED), iter(obs), arrival=75)
                self.assertEqual(report["observed"]["paths"]["read"]["questions"][denied_key], "withheld")
                per_q = report["comparison"]["per_question"][denied_key]
                self.assertEqual(per_q["requests"], 0)
                self.assertIsNone(per_q["observed_tokens"])
                self.assertIsNone(per_q["observed_seconds"])
                dumped = json.dumps(report)
                for private in ("report-a", "decision-a", "auditor", "editor",
                                "reviewer", "set_add", "secret-reader"):
                    self.assertNotIn(private, dumped)

        # Grant expiring before completion charges cost without releasing answer.
        late = (make_obs(0, [RequestLog("copy", True, tokens=2, seconds=65)]),)
        expiring_grants = (replace(GRANTS[0], expires=1),) + GRANTS[1:]
        res = compare(PORTFOLIO, expiring_grants, PREDICTED, late, arrival=75)
        self.assertEqual(res["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
        self.assertEqual(res["observed"]["paths"]["read"]["tokens"], 2)

        # Conflicting cleared views mark the shared measurement disputed.
        conflict = (
            base_obs[0],
            replace(base_obs[1], outcome="supported"),
            base_obs[2],
        )
        res_conflict = compare(PORTFOLIO, GRANTS, PREDICTED, conflict, arrival=75)
        self.assertEqual(res_conflict["observed"]["paths"]["read"]["questions"],
                         dict.fromkeys(KEYS, "disputed"))

    def test_import_from_isolated_guarded_reader_exercise(self):
        # Run a real isolated synthetic loopback exercise and import its retained profile.
        with tempfile.TemporaryDirectory() as home, patch.dict(
            os.environ, {"HOME": home, "TMPDIR": home}, clear=True
        ):
            with guarded.TeamService() as server:
                server.memory = guarded.ScopedMemory()
                try:
                    scoped = guarded.exercise(server, "scoped", profile=True)
                finally:
                    server.tokens.clear()
            with guarded.TeamService() as server:
                server.memory = guarded.ScopedMemory()
                try:
                    delegated = guarded.exercise(server, "delegated", profile=True)
                finally:
                    server.tokens.clear()

        obs = (
            from_guarded_profile(PORTFOLIO[0], scoped["observed"]["assignment"],
                                 outcome="refuted", expires=360),
            from_guarded_profile(PORTFOLIO[1], delegated["observed"]["action"],
                                 outcome="access_refused", expires=None),
        )
        # Assignment profile has 5 status + 4 read calls = 9 requests (5 repeated, 0 failed).
        report = compare(PORTFOLIO, GRANTS, PREDICTED, obs, arrival=75)
        edit_q = report["comparison"]["per_question"]["edit"]
        self.assertEqual(edit_q["requests"], 9)
        self.assertEqual(edit_q["failed_requests"], 0)
        self.assertEqual(edit_q["repeated_requests"], 5)
        self.assertEqual(edit_q["unknown_reasons"], ["incomparable_token_unit", "missing_seconds"])
        self.assertEqual(edit_q["incomparable_units"], {"tokens": ["calls"]})
        self.assertEqual(report["comparison"]["ranking"]["status"], "unknown")
        self.assertIsNone(report["comparison"]["ranking"]["observed_recommended"])

        # Also check delegated action refusal standalone (1 failed status call).
        refused_only = (
            from_guarded_profile(PORTFOLIO[0], delegated["observed"]["action"],
                                 outcome="access_refused", expires=None),
        )
        ref_report = compare(PORTFOLIO, GRANTS, PREDICTED, refused_only, arrival=75)
        self.assertEqual(ref_report["observed"]["paths"]["read"]["questions"]["edit"],
                         "access_refused")
        self.assertEqual(ref_report["comparison"]["per_question"]["edit"]["failed_requests"], 1)

    def test_importer_and_model_validation(self):
        # Mismatched recipient or sources in JSON cannot authorize or leak.
        bad_recipient = json.dumps([dict(
            question="edit", recipient="intruder", outcome="refuted", expires=360,
            requests=[dict(kind="receipt", ok=True, tokens=1, seconds=10)],
        )])
        imported = import_observations(bad_recipient, PORTFOLIO)
        res = compare(PORTFOLIO, GRANTS, PREDICTED, imported, arrival=75)
        self.assertEqual(res["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
        self.assertNotIn("intruder", json.dumps(res))

        bad_sources = json.dumps([dict(
            question="edit", recipient="editor", outcome="refuted", expires=360,
            sources=[dict(ref="decision-a", project="blue", revision="r99")],
            requests=[dict(kind="receipt", ok=True, tokens=1, seconds=10)],
        )])
        res_src = compare(PORTFOLIO, GRANTS, PREDICTED,
                          import_observations(bad_sources, PORTFOLIO), arrival=75)
        self.assertEqual(res_src["observed"]["paths"]["read"]["questions"]["edit"], "withheld")

        # Invalid costs, non-finite JSON, unknown fields, and verified zero-success answers raise.
        for bad in (
            '{"observations": [{"question": "edit", "recipient": "editor", "outcome": "refuted", '
            '"expires": 360, "requests": [{"kind": "r", "ok": true, "tokens": NaN}]}]}',
            '{"observations": [{"question": "edit", "recipient": "editor", "outcome": "refuted", '
            '"expires": 360, "extra": 1, "requests": []}]}',
        ):
            with self.assertRaises(ValueError):
                import_observations(bad, PORTFOLIO)

        with self.assertRaises(ValueError):
            RequestLog("status", True, tokens=-1, seconds=10)
        with self.assertRaises(ValueError):
            RequestLog("status", True, tokens=True, seconds=10)
        with self.assertRaises(ValueError):
            RequestLog("status", True, tokens=1.5, seconds=10)
        with self.assertRaises(ValueError):
            RequestLog("status", True, tokens=1, seconds=float("inf"), time_unit="ms")
        with self.assertRaises(ValueError):
            ObservedRead(PORTFOLIO[0], "refuted", 360,
                         (RequestLog("receipt", False, tokens=1, seconds=10),))
        with self.assertRaises(ValueError):
            ObservedRead(PORTFOLIO[0], "unknown_outcome", 360,
                         (RequestLog("receipt", True, tokens=1, seconds=10),))

    def test_empty_portfolio_and_missing_allowance(self):
        empty = compare((), (), (), (), arrival=75)
        self.assertEqual(empty["observed"]["full_coverage"], [])
        self.assertIsNone(empty["comparison"]["ranking"]["observed_recommended"])
        self.assertIsNone(empty["comparison"]["ranking"]["predicted_recommended"])

        no_quota = compare(PORTFOLIO, GRANTS, PREDICTED,
                           import_observations(synthetic_exercises()["direct_receipt"], PORTFOLIO),
                           arrival=75, allowance=None)
        self.assertEqual(no_quota["observed"]["paths"]["read"]["questions"],
                         dict.fromkeys(KEYS, "unknown allowance"))
        self.assertIsNone(no_quota["observed"]["exploration_tokens_after_reads"])
        self.assertIsNone(no_quota["comparison"]["per_path"]["read"]["priority_capacity"]["priority_tokens_protected"])
        self.assertEqual(list(PATHS), list(no_quota["comparison"]["per_path"]))


if __name__ == "__main__":
    unittest.main()
