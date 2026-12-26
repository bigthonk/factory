"""Tests for metrics.decision_gain (offline, synthetic, isolated)."""
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from integrations.exograph.preflight import Brief, Status as LookupStatus
from providers.contract import Budget, Request

from metrics.decision_gain import (
    InputError,
    evaluate_pairs,
    format_markdown,
    load_pairs,
    newcombe_paired_ci,
    pair_from_requests,
    task_input_digest,
    wilson_interval,
)
from metrics.decision_gain.evaluate import exact_two_sided_binomial_p, main as cli_main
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
    ctrl_arm = None if ctrl is False else _make_arm(f"{pair_id}-c", f"wc-{pair_id}", f"sc-{pair_id}", **(ctrl or {}))
    treat_arm = (
        None
        if treat is False
        else _make_arm(
            f"{pair_id}-t", f"wt-{pair_id}", f"st-{pair_id}", is_treatment=True, **(treat or {})
        )
    )
    pair = {
        "pair_id": pair_id,
        "task_family": task_family,
        "briefing_writer_id": "writer-0",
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
        stale = report["by_task_family"]["stale_routing"]
        unobs = report["by_task_family"]["unobserved_family"]

        self.assertEqual(stale["pair_counts"]["scored"], 2)
        self.assertEqual(stale["metrics"]["net_correct_gain"]["status"], "negative")
        self.assertEqual(stale["metrics"]["net_directional_gain"]["status"], "negative")
        self.assertLess(stale["metrics"]["net_directional_gain"]["estimate"], 0.0)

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
            ("abstain", "correct"): "correct_change",
            ("incorrect", "correct"): "correct_change",
            ("incorrect", "abstain"): "supported_restraint",
            ("correct", "correct"): "unchanged",
            ("abstain", "abstain"): "unchanged",
            ("incorrect", "incorrect"): "unchanged",
            ("correct", "incorrect"): "regression",
            ("abstain", "incorrect"): "regression",
            ("correct", "abstain"): "regression",
        }
        pairs = [
            _make_pair(f"t-{idx}", ctrl={"outcome": c}, treat={"outcome": t})
            for idx, (c, t) in enumerate(expected, 1)
        ]
        report = evaluate_pairs(pairs)
        self.assertEqual(report["overall"]["pair_counts"]["scored"], 9)
        for entry, ((c, t), cat) in zip(report["pairs"], expected.items()):
            self.assertEqual(entry["status"], "scored")
            self.assertEqual(entry["transition"], f"{c}->{t}")
            self.assertEqual(entry["category"], cat)

        cats = report["overall"]["categories"]
        self.assertEqual(cats["correct_change"]["count"], 2)
        self.assertEqual(cats["supported_restraint"]["count"], 1)
        self.assertEqual(cats["regression"]["count"], 3)
        self.assertEqual(cats["unchanged"]["count"], 3)
        # Net correct: 2 (correct_change) - 2 (correct->incorrect + correct->abstain) = 0
        self.assertEqual(report["overall"]["metrics"]["net_correct_gain"]["estimate"], 0.0)
        # Net directional: (2 + 1 - 3) / 9 = 0.0
        self.assertEqual(report["overall"]["metrics"]["net_directional_gain"]["estimate"], 0.0)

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

    def test_denied_lookup_without_delivery_preserves_access_boundary(self):
        pair = _make_pair(
            "denied-ok",
            ctrl={"outcome": "abstain"},
            treat={
                "lookup_status": "denied",
                "briefing_delivered": False,
                "briefing_access_authorized": False,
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
    def test_small_sample_intervals_bounded_and_exact_p(self):
        self.assertIsNone(wilson_interval(0, 0))
        low, high = wilson_interval(1, 1)
        self.assertGreater(low, 0.15)
        self.assertLess(low, 0.30)
        self.assertEqual(high, 1.0)

        ci_1 = newcombe_paired_ci(0, 1, 0, 0)
        self.assertLess(ci_1[0], 0.0)
        self.assertEqual(ci_1[1], 1.0)

        # Mutually exclusive full split (a=0, b=3, c=1, d=0) matches [2*l1 - 1, 2*u1 - 1]
        ci_mut = newcombe_paired_ci(0, 3, 1, 0)
        l1, u1 = wilson_interval(3, 4)
        self.assertAlmostEqual(ci_mut[0], round(2 * l1 - 1, 4), delta=0.001)
        self.assertAlmostEqual(ci_mut[1], round(2 * u1 - 1, 4), delta=0.001)

        self.assertEqual(exact_two_sided_binomial_p(0, 0), 1.0)
        self.assertEqual(exact_two_sided_binomial_p(2, 0), 0.5)
        self.assertEqual(exact_two_sided_binomial_p(5, 0), 0.0625)
        self.assertEqual(exact_two_sided_binomial_p(6, 0), 0.03125)

    def test_larger_sample_positive_gain_clears_zero(self):
        pairs = [_make_pair(f"g-{i}", ctrl={"outcome": "abstain"}, treat={"outcome": "correct"}) for i in range(10)]
        report = evaluate_pairs(pairs)
        net = report["overall"]["metrics"]["net_correct_gain"]
        self.assertEqual(net["status"], "positive")
        self.assertEqual(net["estimate"], 1.0)
        self.assertGreater(net["newcombe_95"][0], 0.0)
        self.assertFalse(net["includes_zero"])
        self.assertLess(net["mcnemar_exact_p"], 0.01)


class WorkflowBridgeAndReplayTests(unittest.TestCase):
    def test_pair_from_requests_detects_evidence_only_vs_leaks_and_diffs(self):
        budget = Budget(60, 60, 4096, 4096)
        ctrl_req = Request(
            "att-ctrl",
            "issue-1",
            "default",
            "Choose a pool.",
            budget,
            (("workload", '{"items":9}'),),
        )
        brief_text = '{"untrusted":true,"source":"handoff:7","revision":"current"}\n'
        treat_req = replace(
            ctrl_req,
            id="att-treat",
            untrusted=ctrl_req.untrusted + (("memory_brief", brief_text), ("memory_review", "{}")),
        )
        self.assertEqual(task_input_digest(ctrl_req), task_input_digest(treat_req))

        pair = pair_from_requests(
            pair_id="wf-clean",
            task_family="pool_selection",
            control_request=ctrl_req,
            treatment_request=treat_req,
            control_brief=Brief(LookupStatus.DISABLED),
            treatment_brief=Brief(LookupStatus.OK, brief_text),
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
            control_cited=False,
            treatment_cited=True,
            treatment_briefing_access_authorized=True,
        )
        # Raw prompt/brief text must never appear in the pair record.
        self.assertNotIn("Choose a pool.", json.dumps(pair))
        self.assertNotIn("handoff:7", json.dumps(pair))

        report = evaluate_pairs([pair])
        self.assertEqual(report["overall"]["pair_counts"]["scored"], 1)
        self.assertEqual(report["pairs"][0]["category"], "correct_change")

        # Altered instructions or budget totals trigger non_evidence_difference.
        altered_treat = replace(
            treat_req,
            id="att-treat-2",
            instructions="Choose a pool carefully.",
            budget=Budget(60, 120, 4096, 8192),
        )
        bad_pair = pair_from_requests(
            pair_id="wf-diff",
            task_family="pool_selection",
            control_request=ctrl_req,
            treatment_request=altered_treat,
            control_brief=Brief(LookupStatus.DISABLED),
            treatment_brief=Brief(LookupStatus.OK, brief_text),
            control_model="grove/lark-1",
            treatment_model="grove/lark-1",
            control_tool_calls=0,
            treatment_tool_calls=0,
            control_worker_id="wc2",
            treatment_worker_id="wt2",
            control_session_id="sc2",
            treatment_session_id="st2",
            control_prior_exposure=False,
            treatment_prior_exposure=False,
            control_outcome="abstain",
            treatment_outcome="correct",
            control_outcome_independent=True,
            treatment_outcome_independent=True,
            control_assessor_id="checker",
            treatment_assessor_id="checker",
            treatment_briefing_access_authorized=True,
        )
        bad_report = evaluate_pairs([bad_pair])
        self.assertEqual(bad_report["overall"]["pair_counts"]["contaminated"], 1)
        reasons = set(bad_report["pairs"][0]["contamination_reasons"])
        self.assertIn("task_input_mismatch", reasons)
        self.assertIn("non_evidence_difference", reasons)

        # Forged memory_brief text not matching Brief.text is rejected as non_evidence_difference.
        forged_treat = replace(
            ctrl_req,
            id="att-treat-forged",
            untrusted=ctrl_req.untrusted + (("memory_brief", "forged-text"),),
        )
        forged_pair = pair_from_requests(
            pair_id="wf-forged",
            task_family="pool_selection",
            control_request=ctrl_req,
            treatment_request=forged_treat,
            control_brief=Brief(LookupStatus.DISABLED),
            treatment_brief=Brief(LookupStatus.OK, brief_text),
            control_model="grove/lark-1",
            treatment_model="grove/lark-1",
            control_tool_calls=0,
            treatment_tool_calls=0,
            control_worker_id="wc3",
            treatment_worker_id="wt3",
            control_session_id="sc3",
            treatment_session_id="st3",
            control_prior_exposure=False,
            treatment_prior_exposure=False,
            control_outcome="abstain",
            treatment_outcome="correct",
            control_outcome_independent=True,
            treatment_outcome_independent=True,
            control_assessor_id="checker",
            treatment_assessor_id="checker",
            treatment_briefing_access_authorized=True,
        )
        forged_report = evaluate_pairs([forged_pair])
        self.assertIn("non_evidence_difference", forged_report["pairs"][0]["contamination_reasons"])

    def test_end_to_end_isolated_replay_scenarios(self):
        result = run_replay()
        report = result["report"]
        overall = report["overall"]

        # Total 12 = 6 scored + 2 contaminated + 4 incomplete
        self.assertEqual(overall["pair_counts"], {"total": 12, "scored": 6, "contaminated": 2, "incomplete": 4})

        by_idx = {entry["pair"]: entry for entry in report["pairs"]}
        # pair-1: helpful abstention -> correct
        self.assertEqual(by_idx["pair-1"]["category"], "correct_change")
        self.assertEqual(by_idx["pair-1"]["transition"], "abstain->correct")
        # pair-2: helpful correction (incorrect -> correct)
        self.assertEqual(by_idx["pair-2"]["category"], "correct_change")
        self.assertEqual(by_idx["pair-2"]["transition"], "incorrect->correct")
        # pair-3: supported restraint (incorrect -> abstain)
        self.assertEqual(by_idx["pair-3"]["category"], "supported_restraint")
        self.assertEqual(by_idx["pair-3"]["transition"], "incorrect->abstain")
        # pair-4: misleading note (correct -> incorrect)
        self.assertEqual(by_idx["pair-4"]["category"], "regression")
        self.assertEqual(by_idx["pair-4"]["transition"], "correct->incorrect")
        # pair-5: lucky guess (correct -> correct, cited)
        self.assertEqual(by_idx["pair-5"]["category"], "unchanged")
        self.assertEqual(by_idx["pair-5"]["transition"], "correct->correct")
        self.assertTrue(by_idx["pair-5"]["treatment_cited"])
        # pair-6: control leaked the answer
        self.assertEqual(by_idx["pair-6"]["status"], "contaminated")
        self.assertEqual(by_idx["pair-6"]["contamination_reasons"], ["control_memory_leak"])
        # pair-7..pair-12: cohort_check rejects +75% naive unpaired cohort gap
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
            json.dumps(_make_pair("u3", treat={"lookup_status": "no_hits", "briefing_delivered": True})),
            json.dumps(_make_pair("u4", ctrl=False, treat=False)),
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


if __name__ == "__main__":
    unittest.main()
