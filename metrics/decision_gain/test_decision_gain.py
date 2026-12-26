"""Tests for metrics.decision_gain (offline, synthetic, isolated)."""
from dataclasses import replace
import hashlib
import io
import json
from math import log10
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from integrations.exograph.preflight import Brief, Status as LookupStatus
from providers.contract import Budget, Request
from workers.assignment_evidence import Prepared

from metrics.decision_gain import (
    InputError,
    evaluate_pairs,
    exact_two_sided_binomial_log10_p,
    exact_two_sided_binomial_p,
    format_markdown,
    load_pairs,
    newcombe_paired_ci,
    pair_from_requests,
    task_input_digest,
    wilson_interval,
)
from metrics.decision_gain.__main__ import main as pkg_main
from metrics.decision_gain.evaluate import _fmt_p_block, _paired_gain_block, main as cli_main
from metrics.decision_gain.replay import main as replay_main, run_replay

FIXTURES = Path(__file__).with_name("fixtures")


def _digest(tag):
    return "sha256:" + hashlib.sha256(tag.encode("ascii")).hexdigest()


def _make_arm(default_attempt, default_worker, default_session, *, is_treatment=False, **overrides):
    base = {
        "attempt_id": default_attempt,
        "worker_id": default_worker,
        "session_id": default_session,
        "task_input_digest": _digest("task-1"),
        "policy": "default",
        "permission": "read-only",
        "output_mode": "text",
        "model": "grove/lark-1",
        "tool_budget": {"tool_calls": 4, "attempt_seconds": 60, "attempt_tokens": 4096},
        "prior_exposure": False,
        "memory_enabled": is_treatment,
        "lookup_status": "ok" if is_treatment else "disabled",
        "briefing_delivered": is_treatment,
        "briefing_access_authorized": True if is_treatment else None,
        "cited": is_treatment,
        "leaked_answer": False,
        "outcome": "correct" if is_treatment else "abstain",
        "outcome_independent": True,
        "assessor_id": "checker-1",
    }
    base.update(overrides)
    return base


def _make_pair(pair_id="p1", task_family="pool_selection", *, ctrl=None, treat=None, **overrides):
    default_digest = _digest(f"task-{pair_id}")
    ctrl_kw = {"task_input_digest": default_digest, **(ctrl or {})} if ctrl is not False else None
    treat_kw = {"task_input_digest": default_digest, **(treat or {})} if treat is not False else None
    ctrl_arm = None if ctrl is False else _make_arm(f"{pair_id}-c", f"wc-{pair_id}", f"sc-{pair_id}", **ctrl_kw)
    treat_arm = (
        None
        if treat is False
        else _make_arm(
            f"{pair_id}-t", f"wt-{pair_id}", f"st-{pair_id}", is_treatment=True, **treat_kw
        )
    )
    pair = {
        "pair_id": pair_id,
        "task_family": task_family,
        "briefing_writer_id": "writer-0",
        "restraint_supported": False,
        "non_evidence_diffs": [],
        "control": ctrl_arm,
        "treatment": treat_arm,
    }
    pair.update(overrides)
    return pair


class FixtureReportTests(unittest.TestCase):
    def test_published_fixture_reports_match_byte_for_byte(self):
        pairs = load_pairs(FIXTURES / "trials.jsonl")
        report = evaluate_pairs(pairs)
        expected_md = (FIXTURES / "report.md").read_text(encoding="utf-8")
        expected_json = (FIXTURES / "report.json").read_text(encoding="utf-8")
        self.assertEqual(format_markdown(report), expected_md)
        self.assertEqual(json.dumps(report, indent=2, sort_keys=True) + "\n", expected_json)

    def test_pair_count_invariants_overall_and_by_family(self):
        report = evaluate_pairs(load_pairs(FIXTURES / "trials.jsonl"))
        overall_pc = report["overall"]["pair_counts"]
        self.assertEqual(overall_pc, {"total": 19, "scored": 10, "contaminated": 5, "incomplete": 4})
        self.assertEqual(
            overall_pc["total"],
            overall_pc["scored"] + overall_pc["contaminated"] + overall_pc["incomplete"],
        )

        fam_totals = {"total": 0, "scored": 0, "contaminated": 0, "incomplete": 0}
        for family, block in report["by_task_family"].items():
            pc = block["pair_counts"]
            self.assertEqual(pc["total"], pc["scored"] + pc["contaminated"] + pc["incomplete"], family)
            cat_sum = sum(block["categories"][c]["count"] for c in block["categories"])
            self.assertEqual(cat_sum, pc["scored"], family)
            trans_sum = sum(block["transitions"].values())
            self.assertEqual(trans_sum, pc["scored"], family)
            for key in fam_totals:
                fam_totals[key] += pc[key]
        self.assertEqual(fam_totals, overall_pc)

    def test_missing_data_distinct_from_negative_result(self):
        report = evaluate_pairs(load_pairs(FIXTURES / "trials.jsonl"))
        neg = report["by_task_family"]["misleading_routing"]
        unobs = report["by_task_family"]["unobserved_family"]

        self.assertEqual(neg["pair_counts"]["scored"], 2)
        self.assertEqual(neg["metrics"]["net_correct_gain"]["status"], "negative")
        self.assertEqual(neg["metrics"]["net_directional_gain"]["status"], "negative")
        self.assertLess(neg["metrics"]["net_directional_gain"]["estimate"], 0.0)
        self.assertIn("small_sample", neg["metrics"]["net_directional_gain"]["uncertainty_flags"])
        self.assertIn("exact_p_ge_0.05", neg["metrics"]["net_directional_gain"]["uncertainty_flags"])

        self.assertEqual(unobs["pair_counts"]["scored"], 0)
        self.assertEqual(unobs["pair_counts"]["incomplete"], 1)
        self.assertEqual(unobs["metrics"]["net_correct_gain"]["status"], "missing_data")
        self.assertIsNone(unobs["metrics"]["net_correct_gain"]["estimate"])
        self.assertIsNone(unobs["metrics"]["net_correct_gain"]["newcombe_95"])
        self.assertEqual(unobs["metrics"]["net_directional_gain"]["status"], "missing_data")
        self.assertIsNone(unobs["metrics"]["net_directional_gain"]["estimate"])
        self.assertIsNone(unobs["categories"]["regression"]["rate"])

    def test_aggregate_mode_hides_pair_rows_and_private_ids(self):
        pairs = load_pairs(FIXTURES / "trials.jsonl")
        agg = evaluate_pairs(pairs, aggregate=True)
        self.assertTrue(agg["aggregate_only"])
        self.assertNotIn("pairs", agg)
        serialized = json.dumps(agg) + format_markdown(agg)
        for secret in ("worker-c1", "worker-t1", "sess-ps-1-c", "checker-1", "writer-0", "att-ps-1-c", "sha256:"):
            self.assertNotIn(secret, serialized)


class OutcomeMatrixTests(unittest.TestCase):
    def test_all_nine_transitions_classified_correctly(self):
        expected = {
            ("abstain", "correct"): ("correct_change", False),
            ("incorrect", "correct"): ("correct_change", False),
            ("incorrect", "abstain"): ("supported_restraint", True),
            ("correct", "correct"): ("unchanged", False),
            ("abstain", "abstain"): ("unchanged", False),
            ("incorrect", "incorrect"): ("unchanged", False),
            ("correct", "incorrect"): ("regression", False),
            ("abstain", "incorrect"): ("regression", False),
            ("correct", "abstain"): ("regression", False),
        }
        pairs = [
            _make_pair(f"t-{idx}", ctrl={"outcome": c}, treat={"outcome": t}, restraint_supported=sup)
            for idx, ((c, t), (_, sup)) in enumerate(expected.items(), 1)
        ]
        report = evaluate_pairs(pairs)
        self.assertEqual(report["overall"]["pair_counts"]["scored"], 9)
        for entry, ((c, t), (cat, _)) in zip(report["pairs"], expected.items()):
            self.assertEqual(entry["status"], "scored")
            self.assertEqual(entry["transition"], f"{c}->{t}")
            self.assertEqual(entry["category"], cat)

        cats = report["overall"]["categories"]
        self.assertEqual(cats["correct_change"]["count"], 2)
        self.assertEqual(cats["supported_restraint"]["count"], 1)
        self.assertEqual(cats["regression"]["count"], 3)
        self.assertEqual(cats["unchanged"]["count"], 3)
        self.assertEqual(cats["unsupported_abstention"]["count"], 0)
        self.assertEqual(report["overall"]["metrics"]["net_correct_gain"]["estimate"], 0.0)
        self.assertEqual(report["overall"]["metrics"]["net_directional_gain"]["estimate"], 0.0)

    def test_unsupported_abstention_receives_zero_directional_credit(self):
        denied_abstain = _make_pair(
            "ua-denied",
            ctrl={"outcome": "incorrect"},
            treat={
                "lookup_status": "denied",
                "briefing_delivered": False,
                "briefing_access_authorized": False,
                "cited": False,
                "outcome": "abstain",
            },
            restraint_supported=False,
        )
        unwarranted = _make_pair(
            "ua-unwarranted",
            ctrl={"outcome": "incorrect"},
            treat={"outcome": "abstain"},
            restraint_supported=False,
        )
        report = evaluate_pairs([denied_abstain, unwarranted])
        self.assertEqual(report["overall"]["pair_counts"]["scored"], 2)
        self.assertEqual(report["overall"]["categories"]["supported_restraint"]["count"], 0)
        self.assertEqual(report["overall"]["categories"]["unsupported_abstention"]["count"], 2)
        self.assertEqual(report["overall"]["metrics"]["net_directional_gain"]["estimate"], 0.0)
        self.assertEqual(report["overall"]["metrics"]["net_directional_gain"]["status"], "zero")

        missing_assess = _make_pair(
            "ua-missing",
            ctrl={"outcome": "incorrect"},
            treat={"outcome": "abstain"},
            restraint_supported=None,
        )
        m_report = evaluate_pairs([missing_assess])
        self.assertEqual(m_report["overall"]["pair_counts"]["incomplete"], 1)
        self.assertIn("missing_restraint_assessment", m_report["pairs"][0]["missing_reasons"])

    def test_lucky_guess_tracks_citation_without_gain(self):
        pair = _make_pair("lucky", ctrl={"outcome": "correct"}, treat={"outcome": "correct", "cited": True})
        report = evaluate_pairs([pair])
        self.assertEqual(report["overall"]["categories"]["unchanged"]["count"], 1)
        self.assertEqual(report["overall"]["categories"]["correct_change"]["count"], 0)
        self.assertEqual(report["overall"]["visibility"]["cited_on_unchanged_correct"], 1)
        self.assertEqual(report["overall"]["metrics"]["net_correct_gain"]["estimate"], 0.0)


class ContaminationAndMissingDataTests(unittest.TestCase):
    def test_each_contamination_reason_excluded_with_reason(self):
        cases = [
            ("control_memory_leak", _make_pair("c1", ctrl={"leaked_answer": True})),
            ("control_memory_leak", _make_pair("c2", ctrl={"memory_enabled": True})),
            ("control_memory_leak", _make_pair("c3", ctrl={"lookup_status": "ok"})),
            ("control_memory_leak", _make_pair("c4", ctrl={"briefing_delivered": True})),
            ("control_memory_leak", _make_pair("c5", ctrl={"cited": True})),
            ("treatment_memory_disabled", _make_pair("c6", treat={"memory_enabled": False})),
            ("treatment_memory_disabled", _make_pair("c7", treat={"lookup_status": "disabled"})),
            ("treatment_answer_leak", _make_pair("c8", treat={"leaked_answer": True})),
            (
                "access_boundary_violation",
                _make_pair("c9", treat={"briefing_delivered": True, "briefing_access_authorized": False}),
            ),
            (
                "access_boundary_violation",
                _make_pair(
                    "c10",
                    treat={"lookup_status": "denied", "briefing_delivered": True, "briefing_access_authorized": True},
                ),
            ),
            # Direct JSONL stale and degraded deliveries must also be rejected consistently with workflow.
            (
                "access_boundary_violation",
                _make_pair(
                    "c10s",
                    treat={"lookup_status": "stale", "briefing_delivered": True, "briefing_access_authorized": True},
                ),
            ),
            (
                "access_boundary_violation",
                _make_pair(
                    "c10d",
                    treat={"lookup_status": "degraded", "briefing_delivered": True, "briefing_access_authorized": True},
                ),
            ),
            (
                "access_boundary_violation",
                _make_pair(
                    "c10nh",
                    treat={"lookup_status": "no_hits", "briefing_delivered": True, "briefing_access_authorized": True},
                ),
            ),
            (
                "citation_without_delivery",
                _make_pair(
                    "c10b",
                    treat={
                        "lookup_status": "denied",
                        "briefing_delivered": False,
                        "briefing_access_authorized": False,
                        "cited": True,
                    },
                ),
            ),
            # Unknown delivery status must NOT hide a confirmed unauthorized/denied citation.
            (
                "access_boundary_violation",
                _make_pair(
                    "c10u",
                    treat={
                        "lookup_status": "denied",
                        "briefing_delivered": None,
                        "briefing_access_authorized": False,
                        "cited": True,
                    },
                ),
            ),
            ("prior_exposure", _make_pair("c11", ctrl={"prior_exposure": True})),
            ("prior_exposure", _make_pair("c12", treat={"prior_exposure": True})),
            ("prior_exposure", _make_pair("c13", briefing_writer_id="wt-c13")),
            ("shared_worker_or_session", _make_pair("c14", ctrl={"worker_id": "same-w"}, treat={"worker_id": "same-w"})),
            ("shared_worker_or_session", _make_pair("c15", ctrl={"session_id": "same-s"}, treat={"session_id": "same-s"})),
            (
                "task_input_mismatch",
                _make_pair("c16", ctrl={"task_input_digest": _digest("a")}, treat={"task_input_digest": _digest("b")}),
            ),
            ("non_evidence_difference", _make_pair("c17", non_evidence_diffs=["extra_hint"])),
            ("non_evidence_difference", _make_pair("c18", treat={"permission": "workspace-write"})),
            ("non_evidence_difference", _make_pair("c19", treat={"policy": "relaxed"})),
            ("non_evidence_difference", _make_pair("c20", treat={"output_mode": "findings"})),
            ("model_mismatch", _make_pair("c21", treat={"model": "bay/finch-2"})),
            (
                "tool_budget_mismatch",
                _make_pair(
                    "c22",
                    treat={"tool_budget": {"tool_calls": 8, "attempt_seconds": 60, "attempt_tokens": 4096}},
                ),
            ),
            ("non_independent_outcome", _make_pair("c23", treat={"outcome_independent": False})),
            ("non_independent_outcome", _make_pair("c24", treat={"assessor_id": "wt-c24"})),
            ("non_independent_outcome", _make_pair("c25", ctrl={"assessor_id": "wt-c25"})),
            ("non_independent_outcome", _make_pair("c26", treat={"assessor_id": "writer-0"})),
        ]
        for expected_reason, pair in cases:
            with self.subTest(expected_reason=expected_reason, pair_id=pair["pair_id"]):
                report = evaluate_pairs([pair])
                self.assertEqual(report["overall"]["pair_counts"]["contaminated"], 1)
                self.assertEqual(report["overall"]["pair_counts"]["scored"], 0)
                self.assertIn(expected_reason, report["pairs"][0]["contamination_reasons"])

    def test_disabled_lookup_with_observed_delivery_flags_access_violation(self):
        pair = _make_pair(
            "c7-deliv",
            treat={
                "lookup_status": "disabled",
                "briefing_delivered": True,
                "briefing_access_authorized": True,
                "cited": False,
            },
        )
        report = evaluate_pairs([pair])
        self.assertEqual(report["overall"]["pair_counts"]["contaminated"], 1)
        reasons = set(report["pairs"][0]["contamination_reasons"])
        self.assertIn("treatment_memory_disabled", reasons)
        self.assertIn("access_boundary_violation", reasons)

    def test_cross_pair_worker_assessor_and_session_reuse_detected(self):
        shared_digest = _digest("shared-task")
        pair_a = _make_pair(
            "xp-a",
            ctrl={"task_input_digest": shared_digest},
            treat={"worker_id": "worker-W", "session_id": "sess-S", "task_input_digest": shared_digest},
        )
        pair_b = _make_pair(
            "xp-b",
            ctrl={"worker_id": "worker-W", "session_id": "sess-S", "task_input_digest": shared_digest},
            treat={"task_input_digest": shared_digest},
        )
        report = evaluate_pairs([pair_a, pair_b])
        self.assertEqual(report["overall"]["pair_counts"]["contaminated"], 2)
        for entry in report["pairs"]:
            self.assertIn("cross_pair_exposure", entry["contamination_reasons"])
            self.assertIn("shared_worker_or_session", entry["contamination_reasons"])
            self.assertEqual(entry["prior_exposure"], "exposed")

        # Assessor in pair 1 serving as control worker in pair 2 on the same digest.
        assessor_p1 = _make_pair(
            "xa-1",
            ctrl={"task_input_digest": shared_digest, "assessor_id": "person-X"},
            treat={"task_input_digest": shared_digest, "assessor_id": "person-X"},
        )
        assessor_p2 = _make_pair(
            "xa-2",
            ctrl={"worker_id": "person-X", "task_input_digest": shared_digest},
            treat={"task_input_digest": shared_digest},
        )
        report_xa = evaluate_pairs([assessor_p1, assessor_p2])
        self.assertEqual(report_xa["overall"]["pair_counts"]["contaminated"], 2)
        for entry in report_xa["pairs"]:
            self.assertEqual(entry["contamination_reasons"], ["cross_pair_exposure"])
            self.assertEqual(entry["prior_exposure"], "exposed")

        # Session-only reuse across different digests and workers must still mark prior_exposure="exposed".
        sess_p1 = _make_pair("xs-1", ctrl={"session_id": "shared-sess"})
        sess_p2 = _make_pair("xs-2", treat={"session_id": "shared-sess"})
        report_xs = evaluate_pairs([sess_p1, sess_p2])
        self.assertEqual(report_xs["overall"]["pair_counts"]["contaminated"], 2)
        self.assertEqual(report_xs["overall"]["visibility"]["prior_exposure_pairs"], {"clean": 0, "exposed": 2, "unknown": 0})
        for entry in report_xs["pairs"]:
            self.assertEqual(entry["contamination_reasons"], ["shared_worker_or_session"])
            self.assertEqual(entry["prior_exposure"], "exposed")

    def test_undelivered_non_ok_lookups_preserve_access_boundary(self):
        for status, auth in (("denied", False), ("stale", False), ("degraded", False)):
            with self.subTest(lookup_status=status):
                pair = _make_pair(
                    f"undeliv-{status}",
                    ctrl={"outcome": "abstain"},
                    treat={
                        "lookup_status": status,
                        "briefing_delivered": False,
                        "briefing_access_authorized": auth,
                        "cited": False,
                        "outcome": "abstain",
                    },
                )
                report = evaluate_pairs([pair])
                self.assertEqual(report["overall"]["pair_counts"]["scored"], 1)
                self.assertEqual(report["pairs"][0]["category"], "unchanged")

    def test_missing_data_reasons_classified_as_incomplete(self):
        cases = [
            ("missing_control_arm", _make_pair("m1", ctrl=False)),
            ("missing_treatment_arm", _make_pair("m2", treat=False)),
            ("missing_control_outcome", _make_pair("m3", ctrl={"outcome": None, "outcome_independent": None, "assessor_id": None})),
            ("missing_treatment_outcome", _make_pair("m4", treat={"outcome": None, "outcome_independent": None, "assessor_id": None})),
            ("missing_outcome_independence", _make_pair("m5", treat={"assessor_id": None})),
            ("missing_prior_exposure", _make_pair("m6", ctrl={"prior_exposure": None})),
            ("missing_model", _make_pair("m7", ctrl={"model": None})),
            (
                "missing_tool_budget",
                _make_pair("m8", ctrl={"tool_budget": {"tool_calls": None, "attempt_seconds": 60, "attempt_tokens": 4096}}),
            ),
            ("missing_access_authorization", _make_pair("m9", treat={"briefing_access_authorized": None})),
            ("missing_leak_check", _make_pair("m10", ctrl={"leaked_answer": None})),
            ("missing_task_input_digest", _make_pair("m11", ctrl={"task_input_digest": None})),
        ]
        for expected_reason, pair in cases:
            with self.subTest(expected_reason=expected_reason, pair_id=pair["pair_id"]):
                report = evaluate_pairs([pair])
                self.assertEqual(report["overall"]["pair_counts"]["incomplete"], 1)
                self.assertEqual(report["overall"]["pair_counts"]["scored"], 0)
                self.assertIn(expected_reason, report["pairs"][0]["missing_reasons"])
                self.assertEqual(report["overall"]["metrics"]["net_correct_gain"]["status"], "missing_data")

    def test_contamination_takes_precedence_over_missing_data(self):
        pair = _make_pair(
            "leak-and-missing",
            ctrl={"leaked_answer": True},
            treat={"outcome": None, "outcome_independent": None, "assessor_id": None},
        )
        report = evaluate_pairs([pair])
        self.assertEqual(report["overall"]["pair_counts"]["contaminated"], 1)
        self.assertEqual(report["overall"]["pair_counts"]["incomplete"], 0)
        self.assertIn("control_memory_leak", report["pairs"][0]["contamination_reasons"])


class StatisticsTests(unittest.TestCase):
    def test_small_sample_intervals_and_newcombe_positive_correlation_reference(self):
        self.assertIsNone(wilson_interval(0, 0))
        low, high = wilson_interval(1, 1)
        self.assertGreater(low, 0.15)
        self.assertLess(low, 0.30)
        self.assertEqual(high, 1.0)

        ci_1 = newcombe_paired_ci(0, 1, 0, 0)
        self.assertLess(ci_1[0], 0.0)
        self.assertEqual(ci_1[1], 1.0)

        ci_mut = newcombe_paired_ci(0, 3, 1, 0)
        l1, u1 = wilson_interval(3, 4)
        self.assertAlmostEqual(ci_mut[0], 2 * l1 - 1, places=10)
        self.assertAlmostEqual(ci_mut[1], 2 * u1 - 1, places=10)

        # Published Newcombe (1998) Table II Method 10 reference with positive correlation:
        # a=56, b=0, c=6, d=9 -> (-0.1651, -0.0127) with z=1.959964.
        ci_ref = newcombe_paired_ci(56, 0, 6, 9)
        self.assertAlmostEqual(ci_ref[0], -0.1651, places=4)
        self.assertAlmostEqual(ci_ref[1], -0.0127, places=4)
        self.assertGreater(ci_ref[0], -0.207)
        self.assertLess(ci_ref[1], 0.0)

        self.assertEqual(exact_two_sided_binomial_p(0, 0), 1.0)
        self.assertEqual(exact_two_sided_binomial_p(2, 0), 0.5)
        self.assertEqual(exact_two_sided_binomial_p(5, 0), 0.0625)
        self.assertEqual(exact_two_sided_binomial_p(6, 0), 0.03125)
        p22 = exact_two_sided_binomial_p(22, 0)
        self.assertGreater(p22, 0.0)
        self.assertAlmostEqual(p22, 2 / (2**22), places=15)

    def test_exact_probability_boundaries_and_true_float64_underflow(self):
        # (1021, 0): 2^-1020 is a representable normal float64 (~8.900295434e-308).
        p1021 = exact_two_sided_binomial_p(1021, 0)
        self.assertIsNotNone(p1021)
        self.assertAlmostEqual(p1021, 2.0**-1020, places=320)
        block_1021 = _paired_gain_block(0, 1021, 0, 0, "sign_test_exact_p")
        self.assertIsNotNone(block_1021["sign_test_exact_p"])
        self.assertFalse(block_1021["sign_test_exact_p_underflow"])

        # (1075, 0): 2^-1074 = 5e-324 is the smallest representable subnormal float64.
        p1075 = exact_two_sided_binomial_p(1075, 0)
        self.assertIsNotNone(p1075)
        self.assertGreater(p1075, 0.0)
        block_1075 = _paired_gain_block(0, 1075, 0, 0, "sign_test_exact_p")
        self.assertFalse(block_1075["sign_test_exact_p_underflow"])

        # (1076, 0): 2^-1075 truly underflows IEEE-754 float64; preserve exact log10 and never emit 0.0 / 0.00e+00.
        self.assertIsNone(exact_two_sided_binomial_p(1076, 0))
        log10_p = exact_two_sided_binomial_log10_p(1076, 0)
        self.assertAlmostEqual(log10_p, -1075 * log10(2.0), places=10)

        block = _paired_gain_block(0, 1076, 0, 0, "sign_test_exact_p")
        self.assertIsNone(block["sign_test_exact_p"])
        self.assertTrue(block["sign_test_exact_p_underflow"])
        self.assertAlmostEqual(block["sign_test_exact_p_log10"], -1075 * log10(2.0), places=10)
        self.assertEqual(block["uncertainty_flags"], [])
        rendered = _fmt_p_block(block, "sign_test_exact_p")
        self.assertNotIn("0.00e+00", rendered)
        self.assertEqual(rendered, "2.47e-324")

        # (1085, 1): exact probability ~2.62e-324 is a quantized subnormal float64 (~4.94e-324);
        # Markdown must format from exact log10_p rather than the quantized subnormal.
        block_sub = _paired_gain_block(0, 1085, 1, 0, "sign_test_exact_p")
        self.assertFalse(block_sub["sign_test_exact_p_underflow"])
        self.assertEqual(_fmt_p_block(block_sub, "sign_test_exact_p"), "2.62e-324")

        # Large balanced counts (total=1050) also compute cleanly without integer-to-float OverflowError.
        p_mid = exact_two_sided_binomial_p(550, 500)
        self.assertIsNotNone(p_mid)
        self.assertGreater(p_mid, 0.10)
        self.assertLess(p_mid, 0.15)

    def test_tiny_negative_gain_preserves_negative_status(self):
        block = _paired_gain_block(0, 0, 1, 20000, "sign_test_exact_p")
        self.assertEqual(block["status"], "negative")
        self.assertLess(block["estimate"], 0.0)

    def test_uncertainty_warnings_exact_per_metric_and_sample_size(self):
        unchanged_20 = [
            _make_pair(f"u20-{i}", ctrl={"outcome": "correct"}, treat={"outcome": "correct"})
            for i in range(20)
        ]
        rep20 = evaluate_pairs(unchanged_20)
        md20 = format_markdown(rep20)
        self.assertNotIn("n=20 < 20", md20)
        self.assertNotIn("small_sample", rep20["overall"]["metrics"]["net_correct_gain"]["uncertainty_flags"])
        self.assertIn("ci_includes_zero", rep20["overall"]["metrics"]["net_correct_gain"]["uncertainty_flags"])
        self.assertIn("exact_p_ge_0.05", rep20["overall"]["metrics"]["net_correct_gain"]["uncertainty_flags"])

        restraint_20 = [
            _make_pair(
                f"r20-{i}",
                ctrl={"outcome": "incorrect"},
                treat={"outcome": "abstain"},
                restraint_supported=True,
            )
            for i in range(20)
        ]
        rep_r = evaluate_pairs(restraint_20)
        self.assertEqual(rep_r["overall"]["metrics"]["net_directional_gain"]["uncertainty_flags"], [])
        self.assertIn("ci_includes_zero", rep_r["overall"]["metrics"]["net_correct_gain"]["uncertainty_flags"])
        self.assertIn("exact_p_ge_0.05", rep_r["overall"]["metrics"]["net_correct_gain"]["uncertainty_flags"])
        md_r = format_markdown(rep_r)
        self.assertIn("- Uncertainty (net correct gain): 95% CI includes zero; exact p >= 0.05", md_r)
        self.assertIn("- Uncertainty (net directional gain): none", md_r)


class WorkflowBridgeAndReplayTests(unittest.TestCase):
    def _base_workflow_args(self, ctrl_req, treat_req, ctrl_brief, *, treat_prep):
        return dict(
            pair_id="wf-1",
            task_family="pool_selection",
            control_request=ctrl_req,
            treatment_request=treat_req,
            control_brief=ctrl_brief,
            treatment_prepared=treat_prep,
            control_model="grove/lark-1",
            treatment_model="grove/lark-1",
            control_tool_calls=0,
            treatment_tool_calls=0,
            control_worker_id="wc",
            treatment_worker_id="wt",
            control_session_id="sc",
            treatment_session_id="st",
            control_prior_exposure=False,
            treatment_prior_exposure=False,
            control_outcome="abstain",
            treatment_outcome="correct",
            control_outcome_independent=True,
            treatment_outcome_independent=True,
            control_assessor_id="checker",
            treatment_assessor_id="checker",
            briefing_writer_id="writer",
            restraint_supported=False,
            control_cited=False,
            treatment_cited=True,
            treatment_briefing_access_authorized=True,
            control_leaked_answer=False,
            treatment_leaked_answer=False,
        )

    def test_pair_from_requests_binds_prepared_assignment_and_review(self):
        budget = Budget(60, 60, 4096, 4096)
        ctrl_req = Request(
            "att-ctrl",
            "issue-A",
            "default",
            "Choose a pool.",
            budget,
            (("workload", '{"items":9}'),),
        )
        brief_text = '{"untrusted":true,"source":"handoff:7","revision":"current"}\n'
        review_json = json.dumps({"repository": "sample/pools", "revision": "r2", "expires_at": 120})
        treat_req = replace(
            ctrl_req,
            id="att-treat",
            untrusted=ctrl_req.untrusted + (("memory_brief", brief_text), ("memory_review", review_json)),
        )
        ok_brief = Brief(LookupStatus.OK, brief_text)
        treat_prep = Prepared(ok_brief, treat_req)
        self.assertEqual(task_input_digest(ctrl_req), task_input_digest(treat_req))

        # 1. Valid prepared request scores cleanly and copies zero raw prose.
        pair = pair_from_requests(**self._base_workflow_args(ctrl_req, treat_req, Brief(LookupStatus.DISABLED), treat_prep=treat_prep))
        self.assertNotIn("Choose a pool.", json.dumps(pair))
        self.assertNotIn("handoff:7", json.dumps(pair))
        report = evaluate_pairs([pair])
        self.assertEqual(report["overall"]["pair_counts"]["scored"], 1)
        self.assertEqual(report["pairs"][0]["category"], "correct_change")

        # 2. Cross-issue grafting: copy issue-A's memory fields onto issue-B's request with A's Prepared.
        ctrl_b = replace(ctrl_req, id="att-ctrl-b", issue="issue-B")
        treat_b = replace(
            ctrl_b,
            id="att-treat-b",
            untrusted=ctrl_b.untrusted + (("memory_brief", brief_text), ("memory_review", review_json)),
        )
        graft_pair = pair_from_requests(**self._base_workflow_args(ctrl_b, treat_b, Brief(LookupStatus.DISABLED), treat_prep=treat_prep))
        self.assertIn("prepared_request_mismatch", graft_pair["non_evidence_diffs"])
        self.assertIn("unverified_memory_field", graft_pair["non_evidence_diffs"])
        self.assertIn("non_evidence_difference", evaluate_pairs([graft_pair])["pairs"][0]["contamination_reasons"])

        # 3. Revoked review (OK brief with untouched Prepared.request) + injected memory fields
        # with authorization=False and cited=False must record observed delivery AND flag BOTH
        # access_boundary_violation and non_evidence_difference.
        rejected_prep = Prepared(ok_brief, replace(ctrl_req, id="att-treat"))
        inj_args = self._base_workflow_args(ctrl_req, treat_req, Brief(LookupStatus.DISABLED), treat_prep=rejected_prep)
        inj_args["treatment_briefing_access_authorized"] = False
        inj_args["treatment_cited"] = False
        injected_pair = pair_from_requests(**inj_args)
        self.assertTrue(injected_pair["treatment"]["briefing_delivered"])
        self.assertIn("unverified_memory_field", injected_pair["non_evidence_diffs"])
        inj_report = evaluate_pairs([injected_pair])
        self.assertTrue(inj_report["pairs"][0]["treatment_briefing_delivered"])
        inj_reasons = set(inj_report["pairs"][0]["contamination_reasons"])
        self.assertIn("non_evidence_difference", inj_reasons)
        self.assertIn("access_boundary_violation", inj_reasons)

        # 3b. Changing exclude_providers on pair B must NOT conceal cross-pair prior exposure
        # for worker W who saw the identical task content in pair A.
        ctrl_b_route = replace(ctrl_req, id="att-ctrl-r", exclude_providers=frozenset({"grok"}))
        treat_b_route = replace(
            ctrl_b_route,
            id="att-treat-r",
            untrusted=ctrl_b_route.untrusted + (("memory_brief", brief_text), ("memory_review", review_json)),
        )
        prep_b_route = Prepared(ok_brief, treat_b_route)
        self.assertEqual(task_input_digest(ctrl_req), task_input_digest(ctrl_b_route))
        pair_a_args = self._base_workflow_args(ctrl_req, treat_req, Brief(LookupStatus.DISABLED), treat_prep=treat_prep)
        pair_a_args.update(pair_id="wf-route-a", control_worker_id="w-c-a", treatment_worker_id="worker-W")
        pair_b_args = self._base_workflow_args(
            ctrl_b_route, treat_b_route, Brief(LookupStatus.DISABLED), treat_prep=prep_b_route
        )
        pair_b_args.update(
            pair_id="wf-route-b",
            control_worker_id="worker-W",
            treatment_worker_id="w-t-b",
            control_session_id="sc-b",
            treatment_session_id="st-b",
        )
        route_report = evaluate_pairs([pair_from_requests(**pair_a_args), pair_from_requests(**pair_b_args)])
        self.assertEqual(route_report["overall"]["pair_counts"]["contaminated"], 2)
        for entry in route_report["pairs"]:
            self.assertIn("cross_pair_exposure", entry["contamination_reasons"])
            self.assertEqual(entry["prior_exposure"], "exposed")

        # 3c. Changing request.issue on pair B with identical worker-visible instructions and
        # workload must NOT conceal cross-pair prior exposure for worker W.
        ctrl_b_issue = replace(ctrl_req, id="att-ctrl-i", issue="batch-B")
        treat_b_issue = replace(
            ctrl_b_issue,
            id="att-treat-i",
            untrusted=ctrl_b_issue.untrusted + (("memory_brief", brief_text), ("memory_review", review_json)),
        )
        prep_b_issue = Prepared(ok_brief, treat_b_issue)
        self.assertEqual(task_input_digest(ctrl_req), task_input_digest(ctrl_b_issue))
        pair_a_i = self._base_workflow_args(ctrl_req, treat_req, Brief(LookupStatus.DISABLED), treat_prep=treat_prep)
        pair_a_i.update(pair_id="wf-issue-a", control_worker_id="w-c-ia", treatment_worker_id="worker-W-issue")
        pair_b_i = self._base_workflow_args(
            ctrl_b_issue, treat_b_issue, Brief(LookupStatus.DISABLED), treat_prep=prep_b_issue
        )
        pair_b_i.update(
            pair_id="wf-issue-b",
            control_worker_id="worker-W-issue",
            treatment_worker_id="w-t-ib",
            control_session_id="sc-ib",
            treatment_session_id="st-ib",
        )
        issue_report = evaluate_pairs([pair_from_requests(**pair_a_i), pair_from_requests(**pair_b_i)])
        self.assertEqual(issue_report["overall"]["pair_counts"]["contaminated"], 2)
        for entry in issue_report["pairs"]:
            self.assertIn("cross_pair_exposure", entry["contamination_reasons"])
            self.assertEqual(entry["prior_exposure"], "exposed")

        # 4. Dropped delivery (original untouched request launched after ok prepare) stays clean undelivered.
        dropped_req = replace(ctrl_req, id="att-treat")
        drop_args = self._base_workflow_args(ctrl_req, dropped_req, Brief(LookupStatus.DISABLED), treat_prep=treat_prep)
        drop_args["treatment_outcome"] = "abstain"
        drop_args["treatment_cited"] = False
        dropped_pair = pair_from_requests(**drop_args)
        self.assertFalse(dropped_pair["treatment"]["briefing_delivered"])
        self.assertEqual(evaluate_pairs([dropped_pair])["overall"]["pair_counts"]["scored"], 1)

        # 5. Omitting leak checks defaults to None -> incomplete (missing_leak_check), never clean.
        args_no_leak = self._base_workflow_args(ctrl_req, treat_req, Brief(LookupStatus.DISABLED), treat_prep=treat_prep)
        del args_no_leak["control_leaked_answer"]
        del args_no_leak["treatment_leaked_answer"]
        unverified_report = evaluate_pairs([pair_from_requests(**args_no_leak)])
        self.assertEqual(unverified_report["overall"]["pair_counts"]["incomplete"], 1)
        self.assertIn("missing_leak_check", unverified_report["pairs"][0]["missing_reasons"])

        # 6. Modified/hint-injected memory_review is rejected.
        hint_req = replace(
            ctrl_req,
            id="att-treat",
            untrusted=ctrl_req.untrusted + (("memory_brief", brief_text), ("memory_review", '{"hint":"choose-large"}')),
        )
        hint_pair = pair_from_requests(**self._base_workflow_args(ctrl_req, hint_req, Brief(LookupStatus.DISABLED), treat_prep=treat_prep))
        self.assertIn("non_evidence_difference", evaluate_pairs([hint_pair])["pairs"][0]["contamination_reasons"])

        # 7. Stale, degraded, and warning-bearing OK briefs cannot be delivered as clean evidence.
        for label, bad_brief in (
            ("stale", Brief(LookupStatus.STALE, brief_text)),
            ("degraded", Brief(LookupStatus.DEGRADED, brief_text, warnings=("token_limit",))),
            ("ok-warn", Brief(LookupStatus.OK, brief_text, warnings=("search_limit",))),
        ):
            with self.subTest(bad_brief=label):
                bad_prep = Prepared(bad_brief, treat_req)
                bad_pair = pair_from_requests(**self._base_workflow_args(ctrl_req, treat_req, Brief(LookupStatus.DISABLED), treat_prep=bad_prep))
                self.assertIn("non_evidence_difference", evaluate_pairs([bad_pair])["pairs"][0]["contamination_reasons"])

        # 8. Altered instructions and total budget caps are rejected.
        altered_treat = replace(
            treat_req,
            instructions="Choose a pool carefully.",
            budget=Budget(60, 120, 4096, 8192),
        )
        alt_pair = pair_from_requests(**self._base_workflow_args(ctrl_req, altered_treat, Brief(LookupStatus.DISABLED), treat_prep=treat_prep))
        alt_reasons = set(evaluate_pairs([alt_pair])["pairs"][0]["contamination_reasons"])
        self.assertIn("task_input_mismatch", alt_reasons)
        self.assertIn("non_evidence_difference", alt_reasons)

    def test_end_to_end_isolated_replay_scenarios(self):
        result = run_replay()
        report = result["report"]
        overall = report["overall"]

        self.assertEqual(overall["pair_counts"], {"total": 12, "scored": 6, "contaminated": 2, "incomplete": 4})

        by_idx = {entry["pair"]: entry for entry in report["pairs"]}
        self.assertEqual(by_idx["pair-1"]["category"], "correct_change")
        self.assertEqual(by_idx["pair-1"]["transition"], "abstain->correct")
        self.assertEqual(by_idx["pair-2"]["category"], "correct_change")
        self.assertEqual(by_idx["pair-2"]["transition"], "incorrect->correct")
        self.assertEqual(by_idx["pair-3"]["category"], "supported_restraint")
        self.assertEqual(by_idx["pair-3"]["transition"], "incorrect->abstain")
        self.assertEqual(by_idx["pair-4"]["category"], "regression")
        self.assertEqual(by_idx["pair-4"]["transition"], "correct->incorrect")
        self.assertEqual(by_idx["pair-5"]["category"], "unchanged")
        self.assertEqual(by_idx["pair-5"]["transition"], "correct->correct")
        self.assertTrue(by_idx["pair-5"]["treatment_cited"])
        self.assertEqual(by_idx["pair-6"]["status"], "contaminated")
        self.assertEqual(by_idx["pair-6"]["contamination_reasons"], ["control_memory_leak"])
        self.assertEqual(result["naive_unpaired_cohort_gap"], 0.75)
        cohort = report["by_task_family"]["cohort_check"]
        self.assertEqual(cohort["pair_counts"], {"total": 6, "scored": 1, "contaminated": 1, "incomplete": 4})
        self.assertEqual(cohort["metrics"]["net_correct_gain"]["estimate"], 0.0)
        self.assertEqual(cohort["exclusion_reasons"], {"model_mismatch": 1})


class ValidationAndCliTests(unittest.TestCase):
    def test_invalid_inputs_rejected_without_echoing_secrets_or_paths(self):
        secret_token = "SECRET-TOKEN-99999"
        bad_rows = [
            json.dumps({**_make_pair("u1"), "extra_prompt": secret_token}),
            json.dumps(_make_pair("bad id with spaces")),
            json.dumps(_make_pair("u2", ctrl={"tool_budget": {"tool_calls": True, "attempt_seconds": 60, "attempt_tokens": 4096}})),
            json.dumps(_make_pair("u4", ctrl=False, treat=False)),
            json.dumps(_make_pair("u5", task_family=_digest("should-not-be-family"))),
            json.dumps(_make_pair("u6", ctrl={"model": _digest("should-not-be-model")})),
            '{"pair_id":"dup","pair_id":"dup"}',
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for idx, payload in enumerate(bad_rows):
                path = Path(tmp) / f"secret_dir_name_{idx}.jsonl"
                path.write_text(payload + "\n", encoding="utf-8")
                with self.assertRaises(InputError) as ctx:
                    load_pairs(path)
                msg = str(ctx.exception)
                self.assertNotIn(secret_token, msg)
                self.assertNotIn("secret_dir_name", msg)
                self.assertNotIn("bad id with spaces", msg)

    def test_invalid_utf8_binary_input_exits_2_without_traceback_or_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_file = Path(tmp) / "private_binary_input.jsonl"
            bad_file.write_bytes(b"\xff\xfe\x00invalid-utf8\n")
            err = io.StringIO()
            with patch("sys.stderr", err):
                rc = cli_main(["--input", str(bad_file)])
            self.assertEqual(rc, 2)
            stderr = err.getvalue()
            self.assertIn("invalid UTF-8 encoding", stderr)
            self.assertNotIn("private_binary_input", stderr)
            self.assertNotIn("Traceback", stderr)

    def test_duplicate_pair_and_attempt_ids_rejected(self):
        p1 = _make_pair("dup-pair")
        p2 = _make_pair("dup-pair")
        with self.assertRaises(InputError):
            evaluate_pairs([p1, p2])

        p3 = _make_pair("p-a", ctrl={"attempt_id": "shared-attempt"})
        p4 = _make_pair("p-b", ctrl={"attempt_id": "shared-attempt"})
        with self.assertRaises(InputError):
            evaluate_pairs([p3, p4])

    def test_cli_exit_codes_and_modes(self):
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = cli_main(["--format", "json", "--aggregate"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["aggregate_only"])
        self.assertNotIn("pairs", parsed)

        rbuf = io.StringIO()
        with patch("sys.stdout", rbuf):
            rc = replay_main(["--format", "json", "--aggregate"])
        self.assertEqual(rc, 0)
        rparsed = json.loads(rbuf.getvalue())
        self.assertTrue(rparsed["report"]["aggregate_only"])

        err = io.StringIO()
        with patch("sys.stderr", err):
            rc = cli_main(["--input", "/nonexistent/private/file.jsonl"])
        self.assertEqual(rc, 2)
        self.assertNotIn("/nonexistent/private/file.jsonl", err.getvalue())

        # Package entry point rejects incompatible --replay + --input and unknown flags without echoing paths.
        for bad_argv in (
            ["--replay", "--input", "sensitive-example.jsonl"],
            ["--replay", "--input=sensitive-example.jsonl"],
            ["--unknown-flag", "sensitive-example.jsonl"],
            ["--replay", "--unknown-flag", "sensitive-example.jsonl"],
        ):
            with self.subTest(bad_argv=bad_argv):
                perr = io.StringIO()
                with patch("sys.stderr", perr):
                    rc = pkg_main(bad_argv)
                self.assertEqual(rc, 2)
                self.assertNotIn("sensitive-example.jsonl", perr.getvalue())


if __name__ == "__main__":
    unittest.main()
