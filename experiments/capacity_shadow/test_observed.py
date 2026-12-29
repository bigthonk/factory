"""Offline tests for observed-cost replay vs predicted #466 evidence reuse."""
from dataclasses import asdict, replace
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from examples.guarded_reader import __main__ as guarded
from experiments.proposal_intake.intake import Source
from scheduling.exploration.portfolio_replay.__main__ import GRANTS, PORTFOLIO, SOURCES
from scheduling.exploration.portfolio_replay import replay as portfolio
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
BINDING = dict(scope=asdict(portfolio.SET), sources=[asdict(src) for src in SOURCES])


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
        # Full-population rank shifts stay unknown (never misleading -3 across different sets).
        for name in PATHS:
            self.assertIsNone(rk["rank_shifts"][name]["observed_rank"])
            self.assertIsNone(rk["rank_shifts"][name]["shift"])
        # Comparable subset ranks the identical subset cleanly (shared=1->1 shift 0).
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
            self.assertEqual(per["observed"]["incomparable_units"], {"tokens": ["calls"]})
            cap = per["priority_capacity"]
            self.assertIsNone(cap["priority_tokens_protected"])
            self.assertIsNone(cap["priority_minute_protected_seconds"])
            self.assertIsNone(cap["remaining_window_seconds"])

        # Missing tokens with known seconds, and incomparable time units (ms).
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

        # Empty requests (not unattempted) never fabricate zero cost.
        empty_obs = (make_obs(0, (), outcome=None, expires=None),)
        res_empty = compare(PORTFOLIO, GRANTS, PREDICTED, empty_obs, arrival=75)
        self.assertIsNone(res_empty["observed"]["paths"]["read"]["tokens"])
        self.assertIsNone(res_empty["observed"]["paths"]["read"]["seconds"])
        self.assertIsNone(res_empty["observed"]["paths"]["read"]["failed_requests"])
        self.assertEqual(res_empty["observed"]["paths"]["read"]["questions"]["edit"], "missing")

    def test_omitted_observations_propagate_unknown_cost_vs_confirmed_unattempted(self):
        # Omitted observations for predicted reads must NOT fabricate 0 cost or run follow-up trials.
        omitted = compare(PORTFOLIO, GRANTS, PREDICTED, (), arrival=75)
        read_path = omitted["observed"]["paths"]["read"]
        self.assertEqual(read_path["questions"], dict.fromkeys(KEYS, "missing"))
        self.assertIsNone(read_path["tokens"])
        self.assertIsNone(read_path["seconds"])
        self.assertIsNone(read_path["failed_requests"])
        self.assertIn("missing_observation", read_path["unknown_reasons"])
        self.assertIsNone(omitted["observed"]["exploration_tokens_after_reads"])
        self.assertEqual(omitted["comparison"]["ranking"]["status"], "unknown")
        self.assertIsNone(omitted["comparison"]["ranking"]["observed_recommended"])
        self.assertEqual(omitted["observed"]["paths"]["read_then_shared"]["covered"], [])

        # Explicitly confirmed unattempted reads have confirmed 0 cost and allow follow-up trials.
        unattempted = tuple(make_obs(i, (), outcome=None, expires=None, unattempted=True)
                            for i in range(3))
        confirmed = compare(PORTFOLIO, GRANTS, PREDICTED, unattempted, arrival=75)
        self.assertEqual(confirmed["observed"]["paths"]["read"]["tokens"], 0)
        self.assertEqual(confirmed["observed"]["paths"]["read"]["seconds"], 0)
        self.assertEqual(confirmed["observed"]["paths"]["read"]["covered"], [])
        self.assertEqual(confirmed["observed"]["paths"]["read_then_shared"]["covered"], KEYS)
        self.assertEqual(confirmed["comparison"]["ranking"]["status"], "complete")

    def test_missing_or_ambiguous_predictions_never_fabricate_zero_admission_cost(self):
        direct = import_observations(synthetic_exercises()["direct_receipt"], PORTFOLIO, grants=GRANTS)
        # Empty predicted_reads with allowance=3 (0 headroom) must admit zero observed reads.
        undeclared = compare(PORTFOLIO, GRANTS, (), direct, arrival=75, allowance=3)
        self.assertEqual(undeclared["observed"]["paths"]["read"]["questions"],
                         dict.fromkeys(KEYS, "unknown predicted cost"))
        self.assertEqual(undeclared["observed"]["paths"]["read"]["tokens"], 0)
        self.assertEqual(undeclared["observed"]["paths"]["read"]["attempts"], [])

        # Duplicate predicted_reads withhold the ambiguous question.
        dup_pred = PREDICTED + (PREDICTED[0],)
        res_dup = compare(PORTFOLIO, GRANTS, dup_pred, direct, arrival=75)
        self.assertEqual(res_dup["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
        self.assertEqual(res_dup["observed"]["paths"]["read"]["covered"], ["review", "audit"])

        # Mismatched predicted_reads withhold that question.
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

    def test_failed_evidence_retrieval_cannot_establish_verified_answer(self):
        # Successful administrative check + failed receipt must be rejected.
        with self.assertRaises(ValueError):
            ObservedRead(
                PORTFOLIO[0], "refuted", 360,
                (RequestLog("status", True, 0, 5), RequestLog("receipt", False, 1, 5)),
            )
        # Successful index + failed source must be rejected.
        with self.assertRaises(ValueError):
            ObservedRead(
                PORTFOLIO[0], "refuted", 360,
                (RequestLog("index", True, 0, 5), RequestLog("source", False, 1, 5)),
            )
        # Administrative checks alone with no evidence read must be rejected.
        with self.assertRaises(ValueError):
            ObservedRead(
                PORTFOLIO[0], "refuted", 360,
                (RequestLog("status", True, 0, 5), RequestLog("permission", True, 0, 5)),
            )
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

        # B1: Malformed unauthorized record must be skipped before inspection without raising or leaking.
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

        # S5: Grant expiring or withdrawn during read keeps settled charge but suppresses metadata.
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

                # Also verify custom incomparable unit string cannot leak after late withdrawal.
                late_unit_obs = (
                    make_obs(0, [RequestLog("copy", True, tokens=2, seconds=65,
                                            token_unit="private-unit-marker")]),
                    base_obs[1],
                    base_obs[2],
                )
                res_unit = compare(PORTFOLIO, grants, PREDICTED, late_unit_obs, arrival=75)
                self.assertEqual(res_unit["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
                self.assertNotIn("private-unit-marker", json.dumps(res_unit))

        # Conflicting cleared views mark the shared measurement disputed.
        conflict = (base_obs[0], replace(base_obs[1], outcome="supported"), base_obs[2])
        res_conflict = compare(PORTFOLIO, GRANTS, PREDICTED, conflict, arrival=75)
        self.assertEqual(res_conflict["observed"]["paths"]["read"]["questions"],
                         dict.fromkeys(KEYS, "disputed"))

    def test_requires_explicit_source_pins_and_blocks_cross_revision_reuse(self):
        # B2: Missing sources field must fail, never silently inherit question.sources.
        no_sources = json.dumps([dict(
            question="edit", recipient="editor", scope=asdict(portfolio.SET),
            outcome="refuted", expires=360,
            requests=[dict(kind="receipt", ok=True, tokens=1, seconds=10)],
        )])
        with self.assertRaises(ValueError):
            import_observations(no_sources, PORTFOLIO, grants=GRANTS)

        # Observation pinned to r1 must NOT close a portfolio/grant pinned to r2.
        r2_sources = tuple(replace(src, revision="r2") for src in SOURCES)
        r2_portfolio = tuple(replace(q, sources=r2_sources) for q in PORTFOLIO)
        r2_grants = tuple(replace(g, question=q, readable=r2_sources)
                          for g, q in zip(GRANTS, r2_portfolio))
        r2_predicted = tuple(evidence.Read(q, cost, 10, "refuted", 360)
                             for q, cost in zip(r2_portfolio, (1, 0, 1)))
        r1_imported = import_observations(
            synthetic_exercises()["direct_receipt"], r2_portfolio, grants=r2_grants,
        )
        res = compare(r2_portfolio, r2_grants, r2_predicted, r1_imported, arrival=75)
        self.assertEqual(res["observed"]["paths"]["read"]["questions"],
                         dict.fromkeys(KEYS, "withheld"))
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
        )
        report = compare(PORTFOLIO, GRANTS, PREDICTED, obs, arrival=75)
        edit_q = report["comparison"]["per_question"]["edit"]
        self.assertEqual(edit_q["requests"], 9)
        self.assertIsNone(edit_q["failed_requests"])
        self.assertEqual(edit_q["repeated_requests"], 5)
        self.assertEqual(edit_q["unknown_reasons"],
                         ["incomparable_token_unit", "missing_seconds", "unknown_request_status"])
        self.assertEqual(edit_q["incomparable_units"], {"tokens": ["calls"]})
        self.assertEqual(report["comparison"]["ranking"]["status"], "unknown")
        self.assertIsNone(report["comparison"]["ranking"]["observed_recommended"])

        # S1: Complete profile with expired/disputed/missing outcomes never invents failures.
        complete_phase = {"by_purpose": {"screen": ["status", "index", "status"]}}
        for outcome in ("expired", "disputed", None):
            with self.subTest(outcome=outcome):
                adapted = from_guarded_profile(PORTFOLIO[0], complete_phase,
                                               outcome=outcome, expires=None)
                self.assertEqual(len(adapted.requests), 3)
                self.assertTrue(all(req.ok is None for req in adapted.requests))
                res = compare(PORTFOLIO, GRANTS, PREDICTED, (adapted,), arrival=75)
                q = res["comparison"]["per_question"]["edit"]
                self.assertEqual(q["requests"], 3)
                self.assertIsNone(q["failed_requests"])
                self.assertEqual(res["observed"]["paths"]["read"]["questions"]["edit"],
                                 "missing" if outcome is None else outcome)

        # S1: Empty call list emits zero calls and never fabricates a synthetic 'open' request.
        empty_phase = {"by_purpose": {"screen": []}}
        adapted_empty = from_guarded_profile(PORTFOLIO[0], empty_phase, outcome=None, expires=None)
        self.assertEqual(adapted_empty.requests, ())
        res_empty = compare(PORTFOLIO, GRANTS, PREDICTED, (adapted_empty,), arrival=75)
        self.assertEqual(res_empty["comparison"]["per_question"]["edit"]["requests"], 0)
        self.assertIsNone(res_empty["comparison"]["per_question"]["edit"]["failed_requests"])
        self.assertEqual(res_empty["observed"]["paths"]["read"]["questions"]["edit"], "missing")

    def test_importer_and_model_validation(self):
        bad_recipient = json.dumps([dict(
            question="edit", recipient="intruder", **BINDING, outcome="refuted", expires=360,
            requests=[dict(kind="receipt", ok=True, tokens=1, seconds=10)],
        )])
        imported = import_observations(bad_recipient, PORTFOLIO, grants=GRANTS)
        res = compare(PORTFOLIO, GRANTS, PREDICTED, imported, arrival=75)
        self.assertEqual(res["observed"]["paths"]["read"]["questions"]["edit"], "withheld")
        self.assertNotIn("intruder", json.dumps(res))

        bad_sources = json.dumps([dict(
            question="edit", recipient="editor", scope=asdict(portfolio.SET),
            sources=[dict(ref="decision-a", project="blue", revision="r99")],
            outcome="refuted", expires=360,
            requests=[dict(kind="receipt", ok=True, tokens=1, seconds=10)],
        )])
        res_src = compare(PORTFOLIO, GRANTS, PREDICTED,
                          import_observations(bad_sources, PORTFOLIO, grants=GRANTS), arrival=75)
        self.assertEqual(res_src["observed"]["paths"]["read"]["questions"]["edit"], "withheld")

        # Static error messages must never echo untrusted values.
        with self.assertRaises(ValueError) as ctx:
            ObservedRead(PORTFOLIO[0], "secret-bad-outcome", 360,
                         (RequestLog("receipt", True, tokens=1, seconds=10),))
        self.assertNotIn("secret-bad-outcome", str(ctx.exception))

        for bad in (
            json.dumps(dict(observations=[dict(
                question="edit", recipient="editor", **BINDING, outcome="refuted", expires=360,
                extra="nope", requests=[],
            )])),
            '{"observations": [{"question": "edit", "recipient": "editor", '
            + '"scope": ' + json.dumps(asdict(portfolio.SET)) + ', '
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

        no_quota = compare(
            PORTFOLIO, GRANTS, PREDICTED,
            import_observations(synthetic_exercises()["direct_receipt"], PORTFOLIO, grants=GRANTS),
            arrival=75, allowance=None,
        )
        self.assertEqual(no_quota["observed"]["paths"]["read"]["questions"],
                         dict.fromkeys(KEYS, "unknown allowance"))
        self.assertIsNone(no_quota["observed"]["exploration_tokens_after_reads"])
        self.assertIsNone(no_quota["comparison"]["per_path"]["read"]["priority_capacity"]["priority_tokens_protected"])
        self.assertEqual(list(PATHS), list(no_quota["comparison"]["per_path"]))


if __name__ == "__main__":
    unittest.main()
