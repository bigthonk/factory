"""Offline tests for observed-cost replay vs predicted #466 evidence reuse."""
from dataclasses import asdict, replace
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from examples.guarded_reader import __main__ as guarded
from scheduling.exploration.portfolio_replay.__main__ import GRANTS, PORTFOLIO, SOURCES, envelope
from scheduling.exploration.portfolio_replay import replay as portfolio
from scheduling.exploration.portfolio_replay.replay import compare as baseline_trials

from experiments.capacity_shadow import evidence, residual
from experiments.capacity_shadow.observed import (
    PATHS,
    ObservedRead,
    RequestLog,
    WithheldObservation,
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
BINDING = dict(
    scope=asdict(portfolio.SET),
    separate=PORTFOLIO[0].separate,
    shared=PORTFOLIO[0].shared,
    sources=[asdict(src) for src in SOURCES],
)


def make_obs(index, requests, outcome="refuted", expires=360,
             source_kind="direct_receipt", unattempted=False):
    return ObservedRead(PORTFOLIO[index], outcome, expires, tuple(requests),
                        source_kind, unattempted=unattempted)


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
        for name in PATHS:
            self.assertIsNone(rk["rank_shifts"][name]["observed_rank"])
            self.assertIsNone(rk["rank_shifts"][name]["shift"])
        sub = rk["comparable_subset"]
        self.assertEqual(sub["paths"], ["separate", "shared"])
        self.assertEqual(sub["shifts"]["shared"], dict(predicted_rank=1, observed_rank=1, shift=0))
        self.assertEqual(sub["shifts"]["separate"], dict(predicted_rank=2, observed_rank=2, shift=0))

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
            # Unknown completion time suppresses observation-derived metadata and outcomes.
            self.assertEqual(per["observed"]["incomparable_units"], {})
            self.assertEqual(per["observed"]["requests_by_kind"], {})
            cap = per["priority_capacity"]
            self.assertIsNone(cap["priority_tokens_protected"])
            self.assertIsNone(cap["priority_minute_protected_seconds"])
            self.assertIsNone(cap["remaining_window_seconds"])

        # Known completion time with incomparable token unit exports unit metadata once authorized.
        calls_known_sec = (
            make_obs(0, [RequestLog("receipt", True, tokens=1, seconds=10, token_unit="calls")]),
            make_obs(1, [RequestLog("receipt", True, tokens=1, seconds=10)]),
            make_obs(2, [RequestLog("receipt", True, tokens=1, seconds=10)]),
        )
        res_calls = compare(PORTFOLIO, GRANTS, PREDICTED, calls_known_sec, arrival=75)
        self.assertEqual(res_calls["observed"]["paths"]["read"]["incomparable_units"],
                         {"tokens": ["calls"]})
        self.assertEqual(res_calls["observed"]["paths"]["read"]["questions"]["edit"], "refuted")
        self.assertIsNone(res_calls["observed"]["paths"]["read"]["tokens"])
        self.assertEqual(res_calls["comparison"]["ranking"]["status"], "unknown")

        # Missing tokens with known seconds.
        missing_tok = (
            make_obs(0, [RequestLog("receipt", True, tokens=None, seconds=10)]),
            make_obs(1, [RequestLog("receipt", True, tokens=1, seconds=10)]),
            make_obs(2, [RequestLog("receipt", True, tokens=1, seconds=10)]),
        )
        res_tok = compare(PORTFOLIO, GRANTS, PREDICTED, missing_tok, arrival=75)
        self.assertEqual(res_tok["observed"]["paths"]["read"]["questions"]["edit"], "refuted")
        self.assertEqual(res_tok["observed"]["paths"]["read"]["questions"]["review"], "unknown cost")
        self.assertIsNone(res_tok["observed"]["paths"]["read"]["tokens"])
        self.assertEqual(res_tok["observed"]["paths"]["read"]["seconds"], 10)
        self.assertIsNone(res_tok["observed"]["paths"]["read"]["priority_wait_seconds"])
        self.assertEqual(res_tok["comparison"]["ranking"]["status"], "unknown")

        # Incomparable time unit leaves completion time unknown and suppresses unit/outcome.
        ms_obs = (
            make_obs(0, [RequestLog("receipt", True, tokens=1, seconds=500, time_unit="ms")]),
            make_obs(1, (), outcome=None, expires=None, unattempted=True),
            make_obs(2, (), outcome=None, expires=None, unattempted=True),
        )
        res_ms = compare(PORTFOLIO, GRANTS, PREDICTED, ms_obs, arrival=75)
        self.assertEqual(res_ms["observed"]["paths"]["read"]["tokens"], 1)
        self.assertIsNone(res_ms["observed"]["paths"]["read"]["seconds"])
        self.assertEqual(res_ms["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
        self.assertIn("incomparable_time_unit", res_ms["observed"]["paths"]["read"]["unknown_reasons"])
        self.assertEqual(res_ms["observed"]["paths"]["read"]["incomparable_units"], {})
        self.assertEqual(res_ms["comparison"]["ranking"]["status"], "unknown")

        # Empty requests (not unattempted) never fabricate zero cost.
        empty_obs = (
            make_obs(0, (), outcome=None, expires=None),
            make_obs(1, (), outcome=None, expires=None, unattempted=True),
            make_obs(2, (), outcome=None, expires=None, unattempted=True),
        )
        res_empty = compare(PORTFOLIO, GRANTS, PREDICTED, empty_obs, arrival=75)
        self.assertIsNone(res_empty["observed"]["paths"]["read"]["tokens"])
        self.assertIsNone(res_empty["observed"]["paths"]["read"]["seconds"])
        self.assertIsNone(res_empty["observed"]["paths"]["read"]["failed_requests"])
        self.assertEqual(res_empty["observed"]["paths"]["read"]["questions"]["edit"], "withheld")

    def test_unknown_duration_suppresses_metadata_and_keeps_clock_lower_bound(self):
        # B2: Finite grant beyond 6 minutes (expires=7) with seconds=None must suppress unit & outcome.
        grants_7 = (replace(GRANTS[0], expires=7),) + GRANTS[1:]
        obs_b2 = (
            make_obs(0, [RequestLog("copy", True, tokens=1, seconds=None,
                                    token_unit="private-unit-marker")],
                     outcome="disputed", expires=None),
            make_obs(1, (), outcome=None, expires=None, unattempted=True),
            make_obs(2, (), outcome=None, expires=None, unattempted=True),
        )
        res_b2 = compare(PORTFOLIO, grants_7, PREDICTED, obs_b2, arrival=75)
        self.assertEqual(res_b2["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
        dumped_b2 = json.dumps(res_b2)
        self.assertNotIn("private-unit-marker", dumped_b2)
        self.assertNotIn("disputed", dumped_b2)
        self.assertEqual(res_b2["comparison"]["per_question"]["edit"]["requests"], 1)

        # B3 & Round 3 B1: Both prior known duration and partial known request durations inside
        # an unknown-duration lookup advance the clock lower bound so expired grants stay withheld.
        grants_b3 = GRANTS[:2] + (replace(GRANTS[2], expires=1),)
        for include_audit in (True, False):
            with self.subTest(case="prior_read", include_audit=include_audit):
                obs_b3 = [
                    make_obs(0, [RequestLog("receipt", True, tokens=1, seconds=65)]),
                    make_obs(1, [RequestLog("copy", True, tokens=1, seconds=None)],
                             outcome=None, expires=None),
                ]
                if include_audit:
                    obs_b3.append(make_obs(2, [RequestLog("receipt", True, tokens=1, seconds=10)]))
                res_b3 = compare(PORTFOLIO, grants_b3, PREDICTED, obs_b3, arrival=75)
                self.assertEqual(res_b3["observed"]["paths"]["read"]["questions"]["audit"], "withheld")
                self.assertEqual(res_b3["comparison"]["per_question"]["audit"]["requests"], 0)

        # N1: Partial known duration of 65s advances lower bound to minute 2, so expires=2
        # (not merely expires=1) is provably expired and review stays withheld.
        grants_partial = (GRANTS[0], replace(GRANTS[1], expires=2), GRANTS[2])
        for include_review in (True, False):
            with self.subTest(case="partial_request_duration", include_review=include_review):
                obs_partial = [
                    make_obs(0, [
                        RequestLog("status", True, 1, 65),
                        RequestLog("receipt", True, 1, None),
                    ]),
                ]
                if include_review:
                    obs_partial.append(make_obs(1, [RequestLog("receipt", True, 1, 5)]))
                res_partial = compare(PORTFOLIO, grants_partial, PREDICTED, obs_partial)
                self.assertEqual(res_partial["observed"]["paths"]["read"]["questions"]["review"], "withheld")
                self.assertEqual(res_partial["comparison"]["per_question"]["review"]["requests"], 0)

        # Round 4 S2: Omitted admitted edit advances minimum clock by 1 minute so expires=1 stays withheld.
        grants_omitted = (GRANTS[0], replace(GRANTS[1], expires=1), GRANTS[2])
        res_omit_clk = compare(PORTFOLIO, grants_omitted, PREDICTED, ())
        self.assertEqual(res_omit_clk["observed"]["paths"]["read"]["questions"]["edit"], "missing")
        self.assertEqual(res_omit_clk["observed"]["paths"]["read"]["questions"]["review"], "withheld")

        # Round 4 S4: Known 400s lower bound inside unknown-duration lookup establishes window
        # overrun and zero protected priority minute while keeping total seconds and wait unknown.
        obs_lb = (
            make_obs(0, [
                RequestLog("status", True, 1, 400),
                RequestLog("receipt", True, 1, None),
            ]),
        )
        res_lb = compare(PORTFOLIO, GRANTS, PREDICTED, obs_lb, arrival=75, allowance=14)
        for pname in ("read", "read_then_shared", "read_then_separate"):
            path_lb = res_lb["observed"]["paths"][pname]
            self.assertEqual(path_lb["tokens"], 2)
            self.assertIsNone(path_lb["seconds"])
            self.assertIsNone(path_lb["priority_wait_seconds"])
            cap_lb = res_lb["comparison"]["per_path"][pname]["priority_capacity"]
            self.assertTrue(cap_lb["overran_window"])
            self.assertEqual(cap_lb["remaining_window_seconds"], 0)
            self.assertEqual(cap_lb["priority_minute_protected_seconds"], 0)
            self.assertEqual(cap_lb["priority_tokens_protected"], 1)

    def test_withheld_admitted_read_stops_replay_with_unknown_totals(self):
        records = json.loads(synthetic_exercises()["direct_receipt"])["observations"]
        records[0]["requests"][0]["target"] = "private-target"
        direct = import_observations(records, PORTFOLIO, grants=GRANTS)
        rebound = dict(records[0], recipient="other-reader")
        mismatched = replace(direct[0], question=replace(PORTFOLIO[0], recipient="other-reader"))
        for case, observations in (
            ("imported mismatch", import_observations([rebound] + records[1:], PORTFOLIO, grants=GRANTS)),
            ("imported duplicate", import_observations(records + [rebound], PORTFOLIO, grants=GRANTS)),
            ("direct mismatch", (mismatched,) + direct[1:]),
            ("direct duplicate", direct + (direct[0],)),
        ):
            with self.subTest(case=case):
                report = compare(PORTFOLIO, GRANTS, PREDICTED, observations, arrival=75)
                for name in ("read", "read_then_shared", "read_then_separate"):
                    path = report["observed"]["paths"][name]
                    for field in ("tokens", "seconds", "requests", "failed_requests",
                                  "repeated_requests", "priority_wait_seconds"):
                        self.assertIsNone(path[field], field)
                    self.assertEqual(path["questions"],
                                     dict(edit="withheld", review="unknown cost", audit="unknown cost"))
                    self.assertEqual(path["attempts"], [])
                    self.assertEqual(path["requests_by_kind"], {})
                self.assertEqual(report["comparison"]["ranking"]["status"], "unknown")
                self.assertIsNone(report["comparison"]["ranking"]["observed_recommended"])
                dumped = json.dumps(report)
                self.assertNotIn("other-reader", dumped)
                self.assertNotIn("private-target", dumped)

    def test_unknown_clock_skips_reserved_minute_before_grant_check(self):
        direct = import_observations(synthetic_exercises()["direct_receipt"], PORTFOLIO, grants=GRANTS)
        grants = GRANTS[:2] + (replace(GRANTS[2], expires=3),)
        report = compare(PORTFOLIO, grants, PREDICTED, (direct[0], direct[2]), arrival=75)
        self.assertEqual(report["observed"]["paths"]["read"]["questions"],
                         dict(edit="refuted", review="missing", audit="withheld"))
        self.assertEqual(report["comparison"]["per_question"]["audit"]["requests"], 0)

    def test_known_duration_can_exhaust_priority_minute_with_unknown_tokens(self):
        for seconds, protected in ((179, None), (180, 0)):
            with self.subTest(seconds=seconds):
                edit = make_obs(0, [RequestLog("receipt", True, tokens=None, seconds=seconds)])
                report = compare(PORTFOLIO, GRANTS, PREDICTED, (edit,), arrival=75)
                for name in ("read", "read_then_shared", "read_then_separate"):
                    path = report["observed"]["paths"][name]
                    self.assertIsNone(path["tokens"])
                    self.assertIsNone(path["priority_wait_seconds"])
                    self.assertEqual(path["seconds"], seconds)
                    cap = report["comparison"]["per_path"][name]["priority_capacity"]
                    self.assertEqual(cap["priority_minute_protected_seconds"], protected)
                    self.assertIsNone(cap["priority_tokens_protected"])

    def test_omitted_observations_propagate_unknown_counts_vs_confirmed_unattempted(self):
        # S2 & S3: Omitted observation for admitted edit propagates unknown counts & costs;
        # subsequent stopped lookups remain unknown cost without fabricating counts.
        omitted = compare(PORTFOLIO, GRANTS, PREDICTED, (), arrival=75)
        read_path = omitted["observed"]["paths"]["read"]
        self.assertEqual(read_path["questions"],
                         dict(edit="missing", review="unknown cost", audit="unknown cost"))
        self.assertIsNone(read_path["tokens"])
        self.assertIsNone(read_path["seconds"])
        self.assertIsNone(read_path["requests"])
        self.assertIsNone(read_path["failed_requests"])
        self.assertIsNone(read_path["repeated_requests"])
        self.assertIn("missing_observation", read_path["unknown_reasons"])
        pq_edit = omitted["comparison"]["per_question"]["edit"]
        self.assertIsNone(pq_edit["observed_tokens"])
        self.assertIsNone(pq_edit["observed_seconds"])
        self.assertIsNone(pq_edit["requests"])
        self.assertIsNone(pq_edit["failed_requests"])
        self.assertIsNone(pq_edit["repeated_requests"])
        self.assertIsNone(omitted["observed"]["exploration_tokens_after_reads"])
        self.assertEqual(omitted["comparison"]["ranking"]["status"], "unknown")
        self.assertIsNone(omitted["comparison"]["ranking"]["observed_recommended"])
        self.assertEqual(omitted["observed"]["paths"]["read_then_shared"]["covered"], [])

        # Round 3 S1 & Round 4 S3: Stopped lookups neither corrupt settled counts nor inspect
        # duplicate, withheld, or mismatched observation bindings.
        edit_unknown = make_obs(0, [RequestLog("receipt", True, tokens=None, seconds=10)])
        review_valid = make_obs(1, [RequestLog("receipt", True, tokens=1, seconds=10)])
        review_mismatched = ObservedRead(
            replace(PORTFOLIO[1], recipient="other"), "refuted", 360,
            (RequestLog("receipt", True, tokens=1, seconds=10),),
        )
        for label, obs_seq in (
            ("omitted", (edit_unknown,)),
            ("supplied", (edit_unknown, review_valid,
                          make_obs(2, [RequestLog("receipt", True, tokens=1, seconds=10)]))),
            ("duplicate", (edit_unknown, review_valid, review_valid)),
            ("withheld_marker", (edit_unknown, WithheldObservation(PORTFOLIO[1]))),
            ("mismatched", (edit_unknown, review_mismatched)),
        ):
            with self.subTest(stopped_case=label):
                rep = compare(PORTFOLIO, GRANTS, PREDICTED, obs_seq, arrival=75)
                rp = rep["observed"]["paths"]["read"]
                self.assertEqual(rp["seconds"], 10)
                self.assertEqual((rp["requests"], rp["failed_requests"], rp["repeated_requests"]),
                                 (1, 0, 0))
                self.assertEqual(rp["questions"],
                                 dict(edit="refuted", review="unknown cost", audit="unknown cost"))

        # Explicitly unattempted observations report confirmed zero costs and request counts.
        unattempted = tuple(make_obs(i, (), outcome=None, expires=None, unattempted=True)
                            for i in range(3))
        confirmed = compare(PORTFOLIO, GRANTS, PREDICTED, unattempted, arrival=75)
        c_read = confirmed["observed"]["paths"]["read"]
        self.assertEqual((c_read["tokens"], c_read["seconds"]), (0, 0))
        self.assertEqual((c_read["requests"], c_read["failed_requests"], c_read["repeated_requests"]),
                         (0, 0, 0))
        for key in KEYS:
            pq = confirmed["comparison"]["per_question"][key]
            self.assertEqual((pq["observed_tokens"], pq["observed_seconds"]), (0, 0))
            self.assertEqual((pq["requests"], pq["failed_requests"], pq["repeated_requests"]),
                             (0, 0, 0))
        self.assertEqual(confirmed["observed"]["paths"]["read_then_shared"]["covered"], KEYS)
        self.assertEqual(confirmed["comparison"]["ranking"]["status"], "complete")

    def test_missing_or_ambiguous_predictions_never_fabricate_zero_admission_cost(self):
        direct = import_observations(synthetic_exercises()["direct_receipt"], PORTFOLIO, grants=GRANTS)
        undeclared = compare(PORTFOLIO, GRANTS, (), direct, arrival=75, allowance=3)
        self.assertEqual(undeclared["observed"]["paths"]["read"]["questions"],
                         dict.fromkeys(KEYS, "unknown predicted cost"))
        self.assertEqual(undeclared["observed"]["paths"]["read"]["tokens"], 0)
        self.assertEqual(undeclared["observed"]["paths"]["read"]["attempts"], [])

        dup_pred = PREDICTED + (PREDICTED[0],)
        res_dup = compare(PORTFOLIO, GRANTS, dup_pred, direct, arrival=75)
        self.assertEqual(res_dup["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
        self.assertEqual(res_dup["observed"]["paths"]["read"]["covered"], ["review", "audit"])

        bad_pred = (replace(PREDICTED[0], question=replace(PORTFOLIO[0], recipient="other")),) + PREDICTED[1:]
        res_bad = compare(PORTFOLIO, GRANTS, bad_pred, direct, arrival=75)
        self.assertEqual(res_bad["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
        self.assertNotIn("other", json.dumps(res_bad))

    def test_distinguishes_missing_data_from_negative_result(self):
        obs = (
            make_obs(0, [RequestLog("status", True, tokens=1, seconds=10),
                         RequestLog("receipt", False, tokens=0, seconds=5)],
                     outcome=None, expires=None),
            make_obs(1, [RequestLog("status", True, tokens=0, seconds=5),
                         RequestLog("receipt", True, tokens=0, seconds=5)],
                     outcome="refuted", expires=360),
            make_obs(2, (), outcome=None, expires=None, unattempted=True),
        )
        report = compare(PORTFOLIO, GRANTS, PREDICTED, obs, arrival=75)
        read_path = report["observed"]["paths"]["read"]
        self.assertEqual(read_path["questions"],
                         dict(edit="missing", review="refuted", audit="missing"))
        self.assertEqual(read_path["covered"], ["review"])
        self.assertEqual(read_path["unresolved"], ["edit", "audit"])
        self.assertEqual((read_path["tokens"], read_path["seconds"]), (1, 25))
        rts = report["observed"]["paths"]["read_then_shared"]
        self.assertEqual(rts["covered"], KEYS)
        self.assertEqual(rts["unresolved"], [])

    def test_failed_evidence_and_ambiguous_retries_cannot_establish_verified_answer(self):
        # B3 & S1: Failed receipt, failed source, admin-only, or targetless/unflagged retry rejected.
        for bad_requests in (
            (RequestLog("status", True, 0, 5), RequestLog("receipt", False, 1, 5)),
            (RequestLog("index", True, 0, 5), RequestLog("source", False, 1, 5)),
            (RequestLog("status", True, 0, 5), RequestLog("permission", True, 0, 5)),
            (RequestLog("source", False, 1, 5), RequestLog("source", True, 1, 5)),
            (RequestLog("source", False, 1, 5), RequestLog("source", True, 1, 5, repeated=True)),
            (RequestLog("source", False, 1, 5, target="s1"),
             RequestLog("source", True, 1, 5, target="s1")),
        ):
            with self.subTest(reqs=bad_requests):
                with self.assertRaises(ValueError):
                    ObservedRead(PORTFOLIO[0], "refuted", 360, bad_requests)

        # Targetless distinct source reads without repeated=True do NOT count as repeated.
        ambiguous_missing = (
            make_obs(0, [RequestLog("source", False, 1, 5), RequestLog("source", True, 1, 5)],
                     outcome=None, expires=None),
            make_obs(1, (), outcome=None, expires=None, unattempted=True),
            make_obs(2, (), outcome=None, expires=None, unattempted=True),
        )
        res_amb = compare(PORTFOLIO, GRANTS, PREDICTED, ambiguous_missing, arrival=75)
        self.assertEqual(res_amb["comparison"]["per_question"]["edit"]["repeated_requests"], 0)
        self.assertEqual(res_amb["comparison"]["per_question"]["edit"]["failed_requests"], 1)

        # Unconfirmed per-request status (ok=None) even with known seconds cannot close a question.
        unconfirmed = (
            make_obs(0, [RequestLog("receipt", None, tokens=1, seconds=10)],
                     outcome="refuted", expires=360),
            make_obs(1, [RequestLog("receipt", True, tokens=0, seconds=10)]),
            make_obs(2, [RequestLog("receipt", True, tokens=1, seconds=10)]),
        )
        res = compare(PORTFOLIO, GRANTS, PREDICTED, unconfirmed, arrival=75)
        self.assertEqual(res["observed"]["paths"]["read"]["questions"]["edit"], "unknown cost")
        self.assertNotIn("edit", res["observed"]["paths"]["read"]["covered"])

    def test_overrunning_window_and_reserve_shortfall_are_reported_honestly(self):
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
        self.assertEqual(report["observed"]["paths"]["read_then_shared"]["covered"], [])
        self.assertEqual(report["comparison"]["ranking"]["observed_recommended"], ["shared"])

    def test_access_boundaries_gate_before_inspection_and_suppress_late_metadata(self):
        base_obs = import_observations(synthetic_exercises()["direct_receipt"], PORTFOLIO, grants=GRANTS)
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

        # Round 1 B1: Malformed unauthorized record skipped before inspection.
        payload = json.loads(synthetic_exercises()["direct_receipt"])
        payload["observations"][2] = dict(
            question="audit", outcome="private-marker", requests="secret-corrupt",
        )
        imported = import_observations(json.dumps(payload), PORTFOLIO, grants=GRANTS[:2])
        self.assertEqual(len(imported), 2)
        res_unauth = compare(PORTFOLIO, GRANTS[:2], PREDICTED, imported, arrival=75)
        self.assertEqual(res_unauth["observed"]["paths"]["read"]["questions"]["audit"], "withheld")
        self.assertEqual(res_unauth["observed"]["paths"]["read"]["covered"], ["edit", "review"])
        self.assertNotIn("private-marker", json.dumps(res_unauth))
        self.assertNotIn("secret-corrupt", json.dumps(res_unauth))

        # Round 2 B1: Mismatched recipient checked BEFORE parsing requests/outcome; returns
        # payload-free WithheldObservation without exposing unauthorized recipient or target.
        bad_binding_dict = json.dumps([dict(
            question="edit", recipient="other-reader", **BINDING,
            outcome="private-outcome", expires=360,
            requests="malformed",
        )])
        imp_bad = import_observations(bad_binding_dict, PORTFOLIO, grants=GRANTS)
        self.assertEqual(imp_bad, (WithheldObservation(PORTFOLIO[0]),))
        self.assertNotIn("other-reader", repr(imp_bad))
        self.assertNotIn("private-outcome", repr(imp_bad))

        # Same for preconstructed ObservedRead with mismatched recipient and private target.
        pre_bad = ObservedRead(
            replace(PORTFOLIO[0], recipient="other-reader"), "refuted", 360,
            (RequestLog("receipt", True, 1, 5, target="private-marker"),),
        )
        imp_pre = import_observations((pre_bad,), PORTFOLIO, grants=GRANTS)
        self.assertEqual(imp_pre, (WithheldObservation(PORTFOLIO[0]),))
        self.assertNotIn("other-reader", repr(imp_pre))
        self.assertNotIn("private-marker", repr(imp_pre))

        # S5: Grant expiring or withdrawn during read keeps settled charge, suppresses metadata.
        for change in (dict(expires=1), dict(withdrawn=1)):
            with self.subTest(change=change):
                late_obs = (
                    make_obs(0, [RequestLog("copy", True, tokens=2, seconds=65)]),
                    base_obs[1],
                    base_obs[2],
                )
                grants = (replace(GRANTS[0], **change),) + GRANTS[1:]
                res = compare(PORTFOLIO, grants, PREDICTED, late_obs, arrival=75)
                self.assertEqual(res["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
                self.assertEqual(res["observed"]["paths"]["read"]["attempts"][0]["tokens"], 2)
                self.assertEqual(res["observed"]["paths"]["read"]["attempts"][0]["seconds"], 65)
                self.assertEqual(res["observed"]["paths"]["read"]["attempts"][0]["requests_by_kind"], {})
                self.assertEqual(res["comparison"]["per_question"]["edit"]["requests_by_kind"], {})

                late_unit_obs = (
                    make_obs(0, [RequestLog("copy", True, tokens=2, seconds=65,
                                            token_unit="private-unit-marker")]),
                    base_obs[1],
                    base_obs[2],
                )
                res_unit = compare(PORTFOLIO, grants, PREDICTED, late_unit_obs, arrival=75)
                self.assertEqual(res_unit["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
                self.assertNotIn("private-unit-marker", json.dumps(res_unit))

        # Round 3 S2: Duplicate routing IDs become one withheld marker before payload parsing.
        dup_records = json.loads(synthetic_exercises()["direct_receipt"])["observations"]
        dup_records.append(dict(dup_records[0], requests="malformed"))
        imp_dup = import_observations(dup_records, PORTFOLIO, grants=GRANTS)
        self.assertEqual(len(imp_dup), 3)
        self.assertEqual(imp_dup[0], WithheldObservation(PORTFOLIO[0]))
        res_dup_imp = compare(PORTFOLIO, GRANTS, PREDICTED, imp_dup, arrival=75)
        self.assertEqual(res_dup_imp["observed"]["paths"]["read"]["questions"],
                         dict(edit="withheld", review="unknown cost", audit="unknown cost"))
        self.assertEqual(res_dup_imp["observed"]["paths"]["read"]["covered"], [])

        # Round 3 S4: Unanimous observed answers conflicting with predicted/trial answers cannot
        # claim preserved reuse savings.
        opposite = tuple(replace(o, outcome="supported") for o in base_obs)
        res_opp = compare(PORTFOLIO, GRANTS, PREDICTED, opposite, arrival=75)
        ae = res_opp["comparison"]["answer_equivalence"]
        self.assertTrue(ae["has_conflicts"])
        for name in ("read", "read_then_shared", "read_then_separate"):
            self.assertEqual(ae["per_path"][name]["conflicts_vs_predicted"], KEYS)
            self.assertEqual(ae["per_path"][name]["conflicts_vs_trials"], KEYS)
        rk_opp = res_opp["comparison"]["ranking"]
        self.assertEqual(rk_opp["status"], "unknown")
        self.assertIsNone(rk_opp["observed_recommended"])
        self.assertIsNone(rk_opp["recommended_changed"])
        self.assertEqual([r["path"] for r in rk_opp["unranked_observed"]],
                         ["read", "read_then_shared", "read_then_separate"])
        self.assertTrue(all("answer_conflict" in r["unknown_reasons"]
                            for r in rk_opp["unranked_observed"]))

        conflict = (base_obs[0], replace(base_obs[1], outcome="supported"), base_obs[2])
        res_conflict = compare(PORTFOLIO, GRANTS, PREDICTED, conflict, arrival=75)
        self.assertEqual(res_conflict["observed"]["paths"]["read"]["questions"],
                         dict.fromkeys(KEYS, "disputed"))

    def test_requires_explicit_source_pins_and_blocks_cross_revision_reuse(self):
        # Round 4 S1: Omitting grants fails closed (empty authorization set); grants=None raises.
        self.assertEqual(
            import_observations(synthetic_exercises()["direct_receipt"], PORTFOLIO), (),
        )
        self.assertEqual(
            import_observations(
                json.dumps([dict(question="edit", outcome="private-marker", requests="malformed")]),
                PORTFOLIO,
            ),
            (),
        )
        with self.assertRaises(ValueError):
            import_observations(synthetic_exercises()["direct_receipt"], PORTFOLIO, grants=None)

        # Round 4 B1: Changed request wording with unchanged ID, recipient, scope and source pins
        # cannot be closed by a retained JSON receipt from the original wording.
        reworded_q0 = replace(PORTFOLIO[0], separate=envelope("edit", "Different question wording?"))
        reworded_portfolio = (reworded_q0,) + PORTFOLIO[1:]
        reworded_grants = (replace(GRANTS[0], question=reworded_q0),) + GRANTS[1:]
        reworded_predicted = (
            evidence.Read(reworded_q0, 1, 10, "refuted", 360),
        ) + PREDICTED[1:]
        imp_reworded = import_observations(
            synthetic_exercises()["direct_receipt"], reworded_portfolio, grants=reworded_grants,
        )
        self.assertEqual(imp_reworded[0], WithheldObservation(reworded_q0))
        res_reworded = compare(
            reworded_portfolio, reworded_grants, reworded_predicted, imp_reworded, arrival=75,
        )
        self.assertEqual(res_reworded["observed"]["paths"]["read"]["questions"],
                         dict(edit="withheld", review="unknown cost", audit="unknown cost"))
        self.assertEqual(res_reworded["observed"]["paths"]["read"]["covered"], [])

        no_sources = json.dumps([dict(
            question="edit", recipient="editor", scope=asdict(portfolio.SET),
            separate=PORTFOLIO[0].separate, shared=PORTFOLIO[0].shared,
            outcome="refuted", expires=360,
            requests=[dict(kind="receipt", ok=True, tokens=1, seconds=10)],
        )])
        with self.assertRaises(ValueError):
            import_observations(no_sources, PORTFOLIO, grants=GRANTS)

        no_separate = json.dumps([dict(
            question="edit", recipient="editor", scope=asdict(portfolio.SET),
            shared=PORTFOLIO[0].shared, sources=[asdict(src) for src in SOURCES],
            outcome="refuted", expires=360,
            requests=[dict(kind="receipt", ok=True, tokens=1, seconds=10)],
        )])
        with self.assertRaises(ValueError):
            import_observations(no_separate, PORTFOLIO, grants=GRANTS)

        r2_sources = tuple(replace(src, revision="r2") for src in SOURCES)
        r2_portfolio = tuple(replace(q, sources=r2_sources) for q in PORTFOLIO)
        r2_grants = tuple(replace(g, question=q, readable=r2_sources)
                          for g, q in zip(GRANTS, r2_portfolio))
        r2_predicted = tuple(evidence.Read(q, cost, 10, "refuted", 360)
                             for q, cost in zip(r2_portfolio, (1, 0, 1)))
        r1_imported = import_observations(
            synthetic_exercises()["direct_receipt"], r2_portfolio, grants=r2_grants,
        )
        self.assertTrue(all(isinstance(item, WithheldObservation) for item in r1_imported))
        res = compare(r2_portfolio, r2_grants, r2_predicted, r1_imported, arrival=75)
        self.assertEqual(res["observed"]["paths"]["read"]["questions"],
                         dict(edit="withheld", review="unknown cost", audit="unknown cost"))
        self.assertEqual(res["observed"]["paths"]["read"]["covered"], [])

    def test_import_from_isolated_guarded_reader_exercise_without_inventing_failures(self):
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
            make_obs(2, (), outcome=None, expires=None, unattempted=True),
        )
        report = compare(PORTFOLIO, GRANTS, PREDICTED, obs, arrival=75)
        edit_q = report["comparison"]["per_question"]["edit"]
        self.assertEqual(edit_q["requests"], 9)
        self.assertIsNone(edit_q["failed_requests"])
        # 5 administrative status calls -> 4 repeated; evidence calls preserve empty target.
        self.assertEqual(edit_q["repeated_requests"], 4)
        self.assertTrue(all(req.target == "" for req in obs[0].requests))
        self.assertEqual(edit_q["unknown_reasons"],
                         ["incomparable_token_unit", "missing_seconds", "unknown_request_status"])
        self.assertEqual(edit_q["incomparable_units"], {})
        self.assertEqual(report["comparison"]["ranking"]["status"], "unknown")
        self.assertIsNone(report["comparison"]["ranking"]["observed_recommended"])

        # Round 3 S3: Repeated evidence calls without target identity are not counted as retries.
        two_screen = {"by_purpose": {
            "screen": ["status", "index", "status"],
            "release": ["status", "index", "status"],
        }}
        adapted_two = from_guarded_profile(PORTFOLIO[0], two_screen, outcome=None, expires=None)
        self.assertTrue(all(req.target == "" for req in adapted_two.requests))
        res_two = compare(PORTFOLIO, GRANTS, PREDICTED,
                          (adapted_two,
                           make_obs(1, (), outcome=None, expires=None, unattempted=True),
                           make_obs(2, (), outcome=None, expires=None, unattempted=True)),
                          arrival=75)
        self.assertEqual(res_two["comparison"]["per_question"]["edit"]["requests"], 6)
        self.assertEqual(res_two["comparison"]["per_question"]["edit"]["repeated_requests"], 3)

        complete_phase = {"by_purpose": {"screen": ["status", "index", "status"]}}
        for outcome in ("expired", "disputed", None):
            with self.subTest(outcome=outcome):
                adapted = from_guarded_profile(PORTFOLIO[0], complete_phase,
                                               outcome=outcome, expires=None)
                self.assertEqual(len(adapted.requests), 3)
                self.assertTrue(all(req.ok is None for req in adapted.requests))
                res = compare(PORTFOLIO, GRANTS, PREDICTED,
                              (adapted,
                               make_obs(1, (), outcome=None, expires=None, unattempted=True),
                               make_obs(2, (), outcome=None, expires=None, unattempted=True)),
                              arrival=75)
                q = res["comparison"]["per_question"]["edit"]
                self.assertEqual(q["requests"], 3)
                self.assertIsNone(q["failed_requests"])
                # Unknown completion time suppresses observation-derived outcome.
                self.assertEqual(res["observed"]["paths"]["read"]["questions"]["edit"], "withheld")

        empty_phase = {"by_purpose": {"screen": []}}
        adapted_empty = from_guarded_profile(PORTFOLIO[0], empty_phase, outcome=None, expires=None)
        self.assertEqual(adapted_empty.requests, ())
        res_empty = compare(PORTFOLIO, GRANTS, PREDICTED,
                            (adapted_empty,
                             make_obs(1, (), outcome=None, expires=None, unattempted=True),
                             make_obs(2, (), outcome=None, expires=None, unattempted=True)),
                            arrival=75)
        self.assertEqual(res_empty["comparison"]["per_question"]["edit"]["requests"], 0)
        self.assertIsNone(res_empty["comparison"]["per_question"]["edit"]["failed_requests"])
        self.assertEqual(res_empty["observed"]["paths"]["read"]["questions"]["edit"], "withheld")

    def test_importer_and_model_validation(self):
        bad_recipient = json.dumps([dict(
            question="edit", recipient="intruder", **BINDING, outcome="refuted", expires=360,
            requests=[dict(kind="receipt", ok=True, tokens=1, seconds=10)],
        )])
        imported = import_observations(bad_recipient, PORTFOLIO, grants=GRANTS)
        self.assertEqual(imported, (WithheldObservation(PORTFOLIO[0]),))
        res = compare(PORTFOLIO, GRANTS, PREDICTED,
                      imported + (make_obs(1, (), None, None, unattempted=True),
                                  make_obs(2, (), None, None, unattempted=True)),
                      arrival=75)
        self.assertEqual(res["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
        self.assertNotIn("intruder", json.dumps(res))

        bad_sources = json.dumps([dict(
            question="edit", recipient="editor", scope=asdict(portfolio.SET),
            separate=PORTFOLIO[0].separate, shared=PORTFOLIO[0].shared,
            sources=[dict(ref="decision-a", project="blue", revision="r99")],
            outcome="refuted", expires=360,
            requests=[dict(kind="receipt", ok=True, tokens=1, seconds=10)],
        )])
        imp_src = import_observations(bad_sources, PORTFOLIO, grants=GRANTS)
        self.assertEqual(imp_src, (WithheldObservation(PORTFOLIO[0]),))
        res_src = compare(PORTFOLIO, GRANTS, PREDICTED,
                          imp_src + (make_obs(1, (), None, None, unattempted=True),
                                     make_obs(2, (), None, None, unattempted=True)),
                          arrival=75)
        self.assertEqual(res_src["observed"]["paths"]["read"]["questions"]["edit"], "withheld")

        # S4: Duplicate JSON object keys must be rejected at every nesting level.
        dup_ok = (
            '{"observations": [{"question": "edit", "recipient": "editor", '
            + '"scope": ' + json.dumps(asdict(portfolio.SET)) + ', '
            + '"separate": ' + json.dumps(PORTFOLIO[0].separate) + ', '
            + '"shared": ' + json.dumps(PORTFOLIO[0].shared) + ', '
            + '"sources": ' + json.dumps([asdict(s) for s in SOURCES]) + ', '
            + '"outcome": "refuted", "expires": 360, '
            + '"requests": [{"kind": "receipt", "ok": false, "ok": true, '
            + '"tokens": 1, "seconds": 5}]}]}'
        )
        dup_sources = (
            '{"observations": [{"question": "edit", "recipient": "editor", '
            + '"scope": ' + json.dumps(asdict(portfolio.SET)) + ', '
            + '"separate": ' + json.dumps(PORTFOLIO[0].separate) + ', '
            + '"shared": ' + json.dumps(PORTFOLIO[0].shared) + ', '
            + '"sources": [{"ref": "x", "project": "blue", "revision": "r0"}], '
            + '"sources": ' + json.dumps([asdict(s) for s in SOURCES]) + ', '
            + '"outcome": "refuted", "expires": 360, '
            + '"requests": [{"kind": "receipt", "ok": true, "tokens": 1, "seconds": 5}]}]}'
        )
        for bad_dup in (dup_ok, dup_sources):
            with self.assertRaises(ValueError) as ctx:
                import_observations(bad_dup, PORTFOLIO, grants=GRANTS)
            self.assertEqual(str(ctx.exception), "duplicate JSON field")

        with self.assertRaises(ValueError) as ctx:
            ObservedRead(PORTFOLIO[0], "secret-bad-outcome", 360,
                         (RequestLog("receipt", True, tokens=1, seconds=10),))
        self.assertNotIn("secret-bad-outcome", str(ctx.exception))

        # N1: Unhashable/non-string outcome types raise static ValueError, not TypeError.
        for bad_outcome in ([], {}, 123):
            with self.assertRaises(ValueError):
                ObservedRead(PORTFOLIO[0], bad_outcome, 360, ())

        for bad in (
            json.dumps(dict(observations=[dict(
                question="edit", recipient="editor", **BINDING, outcome="refuted", expires=360,
                extra="nope", requests=[],
            )])),
            '{"observations": [{"question": "edit", "recipient": "editor", '
            + '"scope": ' + json.dumps(asdict(portfolio.SET)) + ', '
            + '"separate": ' + json.dumps(PORTFOLIO[0].separate) + ', '
            + '"shared": ' + json.dumps(PORTFOLIO[0].shared) + ', '
            + '"sources": ' + json.dumps([asdict(s) for s in SOURCES]) + ', '
            + '"outcome": "refuted", "expires": 360, '
            + '"requests": [{"kind": "receipt", "ok": true, "tokens": NaN}]}]}',
        ):
            with self.assertRaises(ValueError):
                import_observations(bad, PORTFOLIO, grants=GRANTS)

        with self.assertRaises(ValueError):
            RequestLog("private-kind", True, tokens=1, seconds=10)
        with self.assertRaises(ValueError):
            RequestLog("status", True, tokens=-1, seconds=10)
        with self.assertRaises(ValueError):
            RequestLog("status", True, tokens=True, seconds=10)
        with self.assertRaises(ValueError):
            RequestLog("status", True, tokens=1.5, seconds=10)
        with self.assertRaises(ValueError):
            RequestLog("status", True, tokens=1, seconds=float("inf"), time_unit="ms")
        with self.assertRaises(ValueError):
            ObservedRead(PORTFOLIO[0], None, None,
                         (RequestLog("status", True, 0, 5),), unattempted=True)

    def test_empty_portfolio_and_missing_allowance(self):
        empty = compare((), (), (), (), arrival=75)
        self.assertEqual(empty["observed"]["full_coverage"], [])
        self.assertIsNone(empty["comparison"]["ranking"]["observed_recommended"])
        self.assertIsNone(empty["comparison"]["ranking"]["predicted_recommended"])

        # S3: Missing allowance leaves reserve shortfall unknown and ranking indeterminate.
        no_quota = compare(
            PORTFOLIO, GRANTS, PREDICTED,
            import_observations(synthetic_exercises()["direct_receipt"], PORTFOLIO, grants=GRANTS),
            arrival=75, allowance=None,
        )
        self.assertEqual(no_quota["observed"]["paths"]["read"]["questions"],
                         dict.fromkeys(KEYS, "unknown allowance"))
        self.assertIsNone(no_quota["observed"]["exploration_tokens_after_reads"])
        self.assertIsNone(no_quota["comparison"]["per_path"]["read"]["priority_capacity"]["priority_tokens_protected"])
        rk = no_quota["comparison"]["ranking"]
        self.assertEqual(rk["status"], "unknown")
        self.assertEqual(len(rk["unranked_observed"]), len(PATHS))
        self.assertIsNone(rk["predicted_recommended"])
        self.assertIsNone(rk["observed_recommended"])
        self.assertIsNone(rk["ranking_changed"])
        self.assertIsNone(rk["recommended_changed"])
        for name in PATHS:
            self.assertIsNone(rk["rank_shifts"][name]["predicted_rank"])
            self.assertIsNone(rk["rank_shifts"][name]["observed_rank"])
            self.assertIsNone(rk["rank_shifts"][name]["shift"])
        self.assertEqual(list(PATHS), list(no_quota["comparison"]["per_path"]))


if __name__ == "__main__":
    unittest.main()
