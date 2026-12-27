"""Unit tests for joining CI wait, repeated review, timeline, and verified delivery."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from metrics.check_pressure import pressure
from metrics.delivery_constraints import (
    ConstraintError,
    aggregate,
    build_from_inputs,
    join_outputs,
    load_json,
    load_jsonl,
    to_json,
    to_markdown,
)
from metrics.delivery_constraints.intervals import partition_window
from metrics.delivery_constraints.inputs import extract_timeline_intervals
from metrics.review_yield import report as review_yield
from metrics.timeline import timeline
from metrics.verified import report as verified

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).with_name("fixtures")
M = 60_000


def setUpModule():
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    isolation = patch.dict(os.environ, {"HOME": home.name})
    isolation.start()
    unittest.addModuleCleanup(isolation.stop)


def load_fixture_inputs():
    return dict(
        manifest_data=load_json(FIXTURES / "cohort.json"),
        cp_jobs=load_json(FIXTURES / "check_pressure_jobs.json"),
        cp_checks=load_json(FIXTURES / "check_pressure_checks.json"),
        ry_events=load_jsonl(FIXTURES / "review_yield_events.jsonl"),
        tl_events=load_jsonl(FIXTURES / "timeline_events.jsonl"),
        tl_spans=load_jsonl(FIXTURES / "timeline_spans.jsonl"),
        ver_outcomes=load_jsonl(FIXTURES / "verified_outcomes.jsonl"),
        ver_log=load_jsonl(FIXTURES / "verified_log.jsonl"),
    )


class CohortFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = load_fixture_inputs()
        cls.report = build_from_inputs(**cls.inputs)
        cls.by_issue = {row["issue"]: row for row in cls.report["issues"]}

    def test_reconciles_wall_clock_and_accepted_counts(self):
        rec = self.report["reconciliation"]
        self.assertTrue(rec["wall_clock_reconciled"])
        self.assertTrue(rec["accepted_counts_reconciled"])
        self.assertEqual(rec["discrepancies"], [])
        self.assertEqual(rec["cohort_accepted_issues"], 3)
        self.assertEqual(rec["verified_accepted_issues_in_cohort"], 3)
        self.assertEqual(rec["timeline_accepted_issues_in_cohort"], 3)
        self.assertEqual(rec["delivered_pulls_for_accepted_issues"], 4)
        self.assertEqual(rec["accepted_elapsed_ms"], 195 * M)
        self.assertEqual(rec["censored_active_elapsed_ms"], 105 * M)
        self.assertEqual(rec["post_abandonment_ms"], 45 * M)
        self.assertEqual(rec["timeline_total_elapsed_ms"], 345 * M)
        self.assertEqual(rec["naive_stage_sum_ms"], 330 * M)
        self.assertEqual(rec["double_counted_overlap_ms"], 45 * M)

        summary = self.report["summary"]
        acc = summary["accepted_wall_clock"]
        self.assertEqual(acc["elapsed_ms"], 195 * M)
        self.assertEqual(acc["sole_wait_ms"], 87 * M)
        self.assertEqual(acc["sole_work_ms"], 68 * M)
        self.assertEqual(acc["parallel_cross_stage_ms"], 40 * M)
        self.assertEqual(acc["unrecorded_ms"], 0)
        self.assertEqual(acc["sole_wait_by_stage"]["ci_queue"], 20 * M)
        self.assertEqual(acc["sole_wait_by_stage"]["review"], 52 * M)
        self.assertEqual(acc["sole_wait_by_stage"]["merge"], 15 * M)
        self.assertEqual(acc["parallel_activity"]["ci_and_review_ms"], 25 * M)
        self.assertEqual(acc["parallel_activity"]["multi_pr_overlap_ms"], 20 * M)
        self.assertEqual(acc["double_counted_overlap_ms"], 45 * M)

        cen = summary["censored_wall_clock"]
        self.assertEqual(cen["elapsed_ms"], 105 * M)
        self.assertEqual(cen["sole_wait_ms"], 58 * M)
        self.assertEqual(cen["sole_work_ms"], 32 * M)
        self.assertEqual(cen["parallel_cross_stage_ms"], 0)
        self.assertEqual(cen["unrecorded_ms"], 15 * M)

    def test_scenario_ci_finishing_during_review(self):
        row = self.by_issue["overlap-1"]
        self.assertEqual(row["delivery"]["status"], "accepted")
        self.assertEqual(row["delivery"]["delivered_pulls"], [101])
        self.assertEqual(row["confidence"]["level"], "high")
        wc = row["wall_clock"]
        self.assertEqual(wc["elapsed_ms"], 50 * M)
        self.assertEqual(wc["sole_work_ms"], 10 * M)
        self.assertEqual(wc["sole_wait_ms"], 20 * M)
        self.assertEqual(wc["parallel_cross_stage_ms"], 20 * M)
        self.assertEqual(wc["unrecorded_ms"], 0)
        self.assertEqual(wc["naive_stage_sum_ms"], 75 * M)
        self.assertEqual(wc["stage_overlap_excess_ms"], 25 * M)
        self.assertEqual(wc["sole_wait_by_stage"]["ci_queue"], 5 * M)
        self.assertEqual(wc["sole_wait_by_stage"]["review"], 10 * M)
        self.assertEqual(wc["sole_wait_by_stage"]["merge"], 5 * M)
        self.assertEqual(wc["binding_wait_by_stage"]["review"], 30 * M)
        pa = wc["parallel_activity"]
        self.assertEqual(pa["ci_and_review_ms"], 20 * M)
        self.assertEqual(pa["same_stage_ms"], 7 * M)
        self.assertEqual(pa["shadowed_by_stage"]["ci_execution"], 20 * M)
        self.assertEqual(pa["shadowed_by_stage"]["ci_queue"], 5 * M)
        eb = row["earliest_blocker"]
        self.assertEqual(eb["status"], "observed")
        self.assertEqual(eb["blocker"]["category"], "ci_queue")
        self.assertEqual(eb["blocker"]["at_ms"], 10 * M)
        self.assertFalse(eb["preceded_by_unrecorded_gap"])
        self.assertFalse(eb["may_be_earlier_unobserved"])

    def test_scenario_late_blocker_resetting_ci(self):
        row = self.by_issue["late-reset-2"]
        self.assertEqual(row["delivery"]["status"], "accepted")
        self.assertEqual(row["confidence"]["level"], "high")
        self.assertEqual(row["wall_clock"]["elapsed_ms"], 85 * M)
        self.assertEqual(row["wall_clock"]["sole_wait_ms"], 50 * M)
        self.assertEqual(row["wall_clock"]["sole_work_ms"], 35 * M)
        self.assertEqual(row["wall_clock"]["parallel_cross_stage_ms"], 0)
        self.assertEqual(row["review_yield"]["rounds"], 4)
        self.assertEqual(row["review_yield"]["late_blockers_reported"], 1)
        self.assertEqual(row["review_yield"]["late_blockers_verified"], 1)
        self.assertEqual(row["check_pressure"]["obsolete_jobs"], 3)
        self.assertEqual(row["check_pressure"]["required_jobs"], 1)

        resets = row["late_blocker_resets"]
        self.assertEqual(len(resets), 1)
        self.assertEqual(resets[0]["trigger_round"], 3)
        self.assertEqual(resets[0]["trigger_revision"], "r3")
        self.assertEqual(resets[0]["reset_revision"], "r4")
        self.assertEqual(resets[0]["finding_ids"], ["f-race"])
        self.assertEqual(resets[0]["verified_finding_ids"], ["f-race"])
        self.assertEqual(resets[0]["obsolete_ci_queue_s"], 120)
        self.assertEqual(resets[0]["obsolete_ci_runner_s"], 180)
        self.assertEqual(resets[0]["reset_ci_queue_s"], 240)
        self.assertEqual(resets[0]["reset_ci_runner_s"], 360)
        self.assertEqual(resets[0]["reset_ci_wall_ms"], 10 * M)
        self.assertEqual(row["earliest_blocker"]["blocker"]["category"], "ci_queue")
        self.assertEqual(row["earliest_blocker"]["blocker"]["at_ms"], 5 * M)

    def test_scenario_multiple_prs_delivering_one_issue(self):
        row = self.by_issue["multi-pr-3"]
        self.assertEqual(row["delivery"]["status"], "accepted")
        self.assertEqual(row["delivery"]["delivered_pulls"], [103, 104])
        self.assertEqual(row["delivery"]["pull_count"], 2)
        self.assertEqual(row["confidence"]["level"], "high")
        wc = row["wall_clock"]
        self.assertEqual(wc["elapsed_ms"], 60 * M)
        self.assertEqual(wc["sole_work_ms"], 23 * M)
        self.assertEqual(wc["sole_wait_ms"], 17 * M)
        self.assertEqual(wc["parallel_cross_stage_ms"], 20 * M)
        self.assertEqual(wc["unrecorded_ms"], 0)
        self.assertEqual(wc["naive_stage_sum_ms"], 80 * M)
        self.assertEqual(wc["stage_overlap_excess_ms"], 20 * M)
        self.assertEqual(wc["parallel_activity"]["multi_pr_overlap_ms"], 20 * M)
        self.assertEqual(wc["parallel_activity"]["ci_and_review_ms"], 5 * M)
        self.assertEqual(len(row["revisions"]), 2)
        self.assertEqual([r["pr"] for r in row["revisions"]], [103, 104])

    def test_scenario_abandoned_change_is_censored(self):
        row = self.by_issue["abandoned-4"]
        self.assertEqual(row["delivery"]["status"], "censored")
        self.assertEqual(row["delivery"]["censor_reason"], "abandoned")
        self.assertEqual(row["delivery"]["censored_at"], "2026-01-12T00:45:00Z")
        self.assertEqual(row["window"]["timeline_elapsed_ms"], 90 * M)
        self.assertEqual(row["post_abandonment_ms"], 45 * M)
        wc = row["wall_clock"]
        self.assertEqual(wc["elapsed_ms"], 45 * M)
        self.assertEqual(wc["sole_work_ms"], 22 * M)
        self.assertEqual(wc["sole_wait_ms"], 18 * M)
        self.assertEqual(wc["unrecorded_ms"], 5 * M)
        self.assertEqual(row["confidence"]["level"], "medium")
        eb = row["earliest_blocker"]
        self.assertEqual(eb["blocker"]["category"], "ci_queue")
        self.assertEqual(eb["blocker"]["at_ms"], 12 * M)
        self.assertFalse(eb["preceded_by_unrecorded_gap"])
        self.assertFalse(eb["may_be_earlier_unobserved"])
        categories = [b["category"] for b in eb["all_timed_blockers"]]
        self.assertIn("ci_failure", categories)
        self.assertIn("review_finding", categories)
        self.assertIn("abandoned", categories)

    def test_scenario_in_progress_censored_and_missing_coverage(self):
        row = self.by_issue["pending-5"]
        self.assertEqual(row["delivery"]["status"], "censored")
        self.assertEqual(row["delivery"]["censor_reason"], "in_progress")
        self.assertEqual(row["confidence"]["level"], "low")
        self.assertEqual(row["wall_clock"]["elapsed_ms"], 60 * M)
        self.assertEqual(row["wall_clock"]["sole_wait_ms"], 40 * M)
        self.assertEqual(row["wall_clock"]["unrecorded_ms"], 10 * M)
        # Missing data must be null/missing, never coerced to 0.
        self.assertIsNone(row["check_pressure"]["queue_s"])
        self.assertIsNone(row["check_pressure"]["runner_s"])
        self.assertEqual(row["check_pressure"]["unknown_queue"], 1)
        self.assertEqual(row["check_pressure"]["unknown_runner"], 1)
        self.assertIsNone(row["revisions"][0]["check_pressure"]["critical_queue_s"])
        self.assertIsNone(row["review_yield"]["rounds"])
        self.assertIsNone(row["review_yield"]["late_blockers_reported"])
        self.assertEqual(row["coverage"]["sources"]["review_yield"], "missing")
        self.assertEqual(row["coverage"]["sources"]["check_pressure"], "partial")
        self.assertEqual(row["coverage"]["excluded_non_outside_spans"], 1)
        self.assertIn("ci_execution", row["coverage"]["missing_implied_stages"])
        eb = row["earliest_blocker"]
        self.assertEqual(eb["blocker"]["category"], "review_wait")
        self.assertEqual(eb["blocker"]["at_ms"], 50 * M)
        self.assertTrue(eb["preceded_by_unrecorded_gap"])
        self.assertTrue(eb["may_be_earlier_unobserved"])

    def test_acceptance_confidence_and_censoring_bounds(self):
        deliv = self.report["summary"]["delivery"]
        self.assertEqual(deliv["accepted_issues"], 3)
        self.assertEqual(deliv["censored_issues"], 2)
        self.assertEqual(deliv["accepted_of_known_cohort"]["rate"], 0.6)
        self.assertEqual(deliv["accepted_of_known_cohort"]["ci_95"], [0.2307, 0.8824])
        self.assertEqual(deliv["accepted_of_terminal"]["rate"], 0.75)
        self.assertEqual(deliv["censoring_bounds"], {"min_possible_rate": 0.6, "max_possible_rate": 0.8})
        self.assertTrue(self.report["summary"]["confidence"]["small_sample_warning"])


class PrecomputedOutputsAndModesTests(unittest.TestCase):
    def test_precomputed_outputs_mode_reconciles_without_raw_spans(self):
        inputs = load_fixture_inputs()
        cp_out = pressure.report(inputs["cp_jobs"], inputs["cp_checks"])
        ry_out = review_yield.report(inputs["ry_events"])
        tl_out = timeline.build(inputs["tl_events"], inputs["tl_spans"], as_of=90)
        ver_out = verified.build(inputs["ver_outcomes"], inputs["ver_log"], as_of="2026-01-12T01:30:00Z")

        joined = join_outputs(
            inputs["manifest_data"],
            check_pressure=cp_out,
            review_yield=ry_out,
            timeline_report=tl_out,
            verified_report=ver_out,
        )
        self.assertTrue(joined["reconciliation"]["wall_clock_reconciled"])
        self.assertTrue(joined["reconciliation"]["accepted_counts_reconciled"])
        by_issue = {r["issue"]: r for r in joined["issues"]}
        self.assertEqual(by_issue["overlap-1"]["wall_clock"]["granularity"], "timeline_critical_path_only")
        self.assertEqual(by_issue["overlap-1"]["wall_clock"]["elapsed_ms"], 50 * M)
        # Summary-only granularity downgrades high confidence to medium honestly.
        self.assertEqual(by_issue["overlap-1"]["confidence"]["level"], "medium")
        self.assertIn("summary_only_timeline_intervals", by_issue["overlap-1"]["confidence"]["reasons"])
        self.assertEqual(len(by_issue["late-reset-2"]["late_blocker_resets"]), 1)

    def test_aggregate_strips_all_identifiers(self):
        report = build_from_inputs(**load_fixture_inputs())
        agg = aggregate(report)
        text = to_json(agg)
        for token in (
            "overlap-1",
            "late-reset-2",
            "multi-pr-3",
            "abandoned-4",
            "pending-5",
            "example/demo",
            "sha-101-r1",
            "f-race",
            "synthetic-cohort-2026-w03",
        ):
            self.assertNotIn(token, text)
        self.assertEqual(agg["mode"], "aggregate")
        self.assertEqual(agg["reconciliation"]["discrepancy_count"], 0)
        self.assertIn("Identifiers stripped", to_markdown(agg))

    def test_cli_runs_offline_in_default_and_precomputed_modes(self):
        proc = subprocess.run(
            [sys.executable, "-m", "metrics.delivery_constraints", "--format", "json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertTrue(data["reconciliation"]["wall_clock_reconciled"])

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            inputs = load_fixture_inputs()
            (tdir / "cp.json").write_text(
                json.dumps(pressure.report(inputs["cp_jobs"], inputs["cp_checks"])), encoding="utf-8"
            )
            (tdir / "ry.json").write_text(
                json.dumps(review_yield.report(inputs["ry_events"])), encoding="utf-8"
            )
            (tdir / "tl.json").write_text(
                json.dumps(timeline.build(inputs["tl_events"], inputs["tl_spans"], as_of=90)), encoding="utf-8"
            )
            (tdir / "ver.json").write_text(
                json.dumps(verified.build(inputs["ver_outcomes"], inputs["ver_log"], as_of="2026-01-12T01:30:00Z")),
                encoding="utf-8",
            )
            proc2 = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "metrics.delivery_constraints",
                    "--manifest",
                    str(FIXTURES / "cohort.json"),
                    "--check-pressure-output",
                    str(tdir / "cp.json"),
                    "--review-yield-output",
                    str(tdir / "ry.json"),
                    "--timeline-output",
                    str(tdir / "tl.json"),
                    "--verified-output",
                    str(tdir / "ver.json"),
                    "--format",
                    "json",
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=True,
            )
            data2 = json.loads(proc2.stdout)
            self.assertEqual(data2["reconciliation"]["cohort_accepted_issues"], 3)


class EdgeCasesAndBoundariesTests(unittest.TestCase):
    def test_distinguishes_missing_data_from_negative_result(self):
        manifest = dict(
            cohort_id="minimal-cohort",
            origin="2026-01-12T00:00:00Z",
            as_of="2026-01-12T00:10:00Z",
            issues=[dict(issue="a", repository="example/r", github_issue=1, revisions=[])],
        )
        # No upstream outputs at all -> missing, never 0 or reconciled=True.
        report = join_outputs(manifest)
        row = report["issues"][0]
        self.assertEqual(row["delivery"]["status"], "censored")
        self.assertEqual(row["delivery"]["censor_reason"], "missing_delivery_record")
        self.assertEqual(row["confidence"]["level"], "insufficient")
        self.assertEqual(row["earliest_blocker"]["status"], "unknown")
        self.assertIsNone(row["check_pressure"]["queue_s"])
        self.assertIsNone(row["review_yield"]["rounds"])
        self.assertIsNone(report["reconciliation"]["wall_clock_reconciled"])
        self.assertIsNone(report["reconciliation"]["accepted_counts_reconciled"])

    def test_timeline_accepted_without_verified_acceptance_is_censored_and_flagged(self):
        manifest = dict(
            cohort_id="discrepancy-cohort",
            origin="2026-01-12T00:00:00Z",
            as_of="2026-01-12T00:20:00Z",
            issues=[
                dict(
                    issue="unver-1",
                    repository="example/r",
                    github_issue=1,
                    revisions=[dict(revision="r1", pr=10, head_sha="sha-1")],
                )
            ],
        )
        tl_events = [
            dict(id="e1", minute=0, issue="unver-1", kind="started", attempt="a1"),
            dict(id="e2", minute=10, issue="unver-1", kind="stopped", attempt="a1"),
            dict(id="e3", minute=12, issue="unver-1", kind="landed", change="c1"),
            dict(id="e4", minute=12, issue="unver-1", kind="accepted", changes=["c1"]),
        ]
        ver_outcomes = [
            dict(
                repository="example/r",
                read_at="2026-01-12T00:20:00Z",
                outcomes=dict(
                    default_branch="main",
                    summary={},
                    issues={
                        "1": dict(
                            status="landed",
                            reopens=0,
                            associations=[dict(pull=10, strength="confirmed")],
                            unidentified_links=0,
                            unidentified_commits=[],
                        )
                    },
                    pulls={
                        "10": dict(
                            state="merged",
                            landing=dict(state="landed", at="2026-01-12T00:12:00Z", not_before="2026-01-12T00:12:00Z", via=10),
                            checks=dict(verdict="passed", other_green_revisions=[]),
                            unresolved_references=[],
                        )
                    },
                ),
            )
        ]
        # No acceptance evidence in verified log!
        ver_log = [dict(id="v1", repository="example/r", kind="watched", at="2026-01-12T00:20:00Z", recorded_at="2026-01-12T00:20:00Z")]
        report = build_from_inputs(
            manifest,
            tl_events=tl_events,
            ver_outcomes=ver_outcomes,
            ver_log=ver_log,
        )
        row = report["issues"][0]
        self.assertEqual(row["delivery"]["status"], "censored")
        self.assertEqual(row["delivery"]["censor_reason"], "unverified_landing")
        self.assertEqual(row["window"]["post_timeline_to_censor_ms"], 8 * M)
        self.assertEqual(row["coverage"]["sources"]["timeline"], "partial")
        self.assertIn("timeline_accepted_without_verified_acceptance", row["coverage"]["discrepancies"])
        self.assertFalse(report["reconciliation"]["accepted_counts_reconciled"])
        self.assertEqual(report["reconciliation"]["cohort_accepted_issues"], 0)

    def test_exact_tie_in_parallel_overlap_is_never_guessed(self):
        spans = [
            dict(id="s1", issue="tie", stage="ci_queue", start_ms=0, end_ms=10 * M, revision="r1", pr=1),
            dict(id="s2", issue="tie", stage="review", start_ms=0, end_ms=10 * M, revision="r1", pr=1),
        ]
        part = partition_window((0, 10 * M), spans)
        self.assertEqual(part["parallel_cross_stage_ms"], 10 * M)
        self.assertEqual(part["binding_tie_ms"], 10 * M)
        self.assertEqual(part["binding_wait_by_stage"]["ci_queue"], 0)
        self.assertEqual(part["binding_wait_by_stage"]["review"], 0)
        self.assertEqual(part["parallel_activity"]["intervals"][0]["binding_stage"], "tie")

    def test_rejects_url_or_path_traversal_identifiers(self):
        bad = dict(
            cohort_id="https://private.example/cohort",
            origin="2026-01-12T00:00:00Z",
            as_of="2026-01-12T00:10:00Z",
            issues=[dict(issue="ok", revisions=[])],
        )
        with self.assertRaises(ConstraintError):
            join_outputs(bad)

        bad_path = dict(
            cohort_id="ok",
            origin="2026-01-12T00:00:00Z",
            as_of="2026-01-12T00:10:00Z",
            issues=[dict(issue="../secret", revisions=[])],
        )
        with self.assertRaises(ConstraintError):
            join_outputs(bad_path)

    def test_clips_completed_interval_at_abandonment(self):
        manifest = dict(
            cohort_id="dated-abandon",
            origin="2026-01-12T00:00:00Z",
            as_of="2026-01-12T00:30:00Z",
            issues=[
                dict(
                    issue="x",
                    disposition="abandoned",
                    abandoned_at="2026-01-12T00:10:00Z",
                    revisions=[],
                )
            ],
        )
        tl_events = [
            dict(id="e1", minute=0, issue="x", kind="started", attempt="a1"),
            dict(id="e2", minute=15, issue="x", kind="stopped", attempt="a1"),
        ]
        tl_spans = [dict(kind="span", id="s1", issue="x", stage="inference", start_ms=0, end_ms=15 * M)]
        report = build_from_inputs(manifest, tl_events=tl_events, tl_spans=tl_spans)
        self.assertTrue(report["reconciliation"]["wall_clock_reconciled"])
        self.assertEqual(report["issues"][0]["wall_clock"]["sole_work_ms"], 10 * M)
        self.assertEqual(report["issues"][0]["post_abandonment_ms"], 20 * M)

    def test_cli_exits_2_on_invalid_input_without_partial_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text('{"cohort_id": "bad", "issues": []}', encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-m", "metrics.delivery_constraints", "--manifest", str(bad)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(proc.stdout, "")

    def test_flags_unmapped_upstream_records_and_unmapped_review_revisions(self):
        inputs = load_fixture_inputs()
        # Drop pending-5 from the cohort manifest -> it must surface in unmapped_upstream_records.
        trimmed = dict(inputs["manifest_data"], issues=inputs["manifest_data"]["issues"][:-1])
        report = build_from_inputs(**dict(inputs, manifest_data=trimmed))
        unmapped = report["unmapped_upstream_records"]
        self.assertEqual(unmapped["timeline_issues"], ["pending-5"])
        self.assertEqual(unmapped["verified_issues"], [{"repository": "example/demo", "issue": 5}])
        self.assertEqual(len(unmapped["check_pressure_revisions"]), 1)
        markdown = to_markdown(report)
        self.assertIn("Unmapped upstream records", markdown)
        self.assertIn("pending-5", markdown)
        self.assertNotIn("pending-5", to_markdown(aggregate(report)))

        # Drop revision r3 from late-reset-2 -> unmapped_review_revisions discrepancy surfaces.
        mod_issues = []
        for item in inputs["manifest_data"]["issues"]:
            if item["issue"] == "late-reset-2":
                item = dict(item, revisions=[r for r in item["revisions"] if r["revision"] != "r3"])
            mod_issues.append(item)
        report2 = build_from_inputs(**dict(inputs, manifest_data=dict(inputs["manifest_data"], issues=mod_issues)))
        l2 = next(r for r in report2["issues"] if r["issue"] == "late-reset-2")
        self.assertIn("unmapped_review_revisions", l2["coverage"]["discrepancies"])
        self.assertIn("unmapped_review_revisions", to_markdown(report2))


class JoinRegressionTests(unittest.TestCase):
    def setUp(self):
        self.inputs = load_fixture_inputs()
        self.manifest = self.inputs["manifest_data"]
        self.tl = timeline.build(self.inputs["tl_events"], self.inputs["tl_spans"], as_of=90)
        self.ry = review_yield.report(self.inputs["ry_events"])
        self.cp = pressure.report(self.inputs["cp_jobs"], self.inputs["cp_checks"])

    def test_summary_cannot_establish_exclusive_wait_or_exact_overlap(self):
        report = join_outputs(self.manifest, timeline_report=self.tl)
        wc = report["issues"][0]["wall_clock"]
        self.assertIsNone(wc["sole_wait_ms"])
        self.assertIsNone(wc["binding_wait_by_stage"]["review"])
        self.assertIsNone(wc["parallel_cross_stage_ms"])
        self.assertEqual(wc["stage_overlap_excess_ms"], 25 * M)
        self.assertEqual(wc["critical_wait_ms"] + wc["critical_work_ms"] +
                         wc["ambiguous_ms"] + wc["unrecorded_ms"], 50 * M)
        self.assertIsNone(report["reconciliation"]["accepted_counts_reconciled"])
        self.assertIn("Critical wait", to_markdown(report))

    def test_missing_stage_duration_and_incomplete_reset_counts(self):
        for report in (build_from_inputs(**self.inputs), join_outputs(self.manifest, timeline_report=self.tl)):
            self.assertIsNone(report["issues"][-1]["wall_clock"]["gross_by_stage"]["ci_execution"])
            self.assertIsNone(report["summary"]["cohort_wall_clock"]["gross_by_stage"]["ci_execution"])
            md = to_markdown(report)
            self.assertIn("Cohort total unknown", md)
            self.assertIn("Cohort total unknown", to_markdown(aggregate(report)))
            self.assertNotIn("Censored durations are lower bounds", md)
            self.assertTrue(md.endswith("\n"))
            self.assertFalse(md.endswith("\n\n"))

    def test_abandoned_ci_clips_running_and_completed_spans_equally(self):
        self.inputs["tl_spans"].append(dict(
            kind="span", id="after", issue="abandoned-4", stage="quota_wait", start_ms=50*M, end_ms=55*M
        ))
        for end in ({"end_ms": 50*M}, {}):
            crossing = dict(kind="span", id="crossing", issue="abandoned-4", stage="ci_execution",
                            start_ms=40*M, **end)
            inputs = dict(self.inputs, tl_spans=self.inputs["tl_spans"] + [crossing])
            report = build_from_inputs(**inputs)
            row = report["issues"][3]
            self.assertEqual(row["wall_clock"]["elapsed_ms"], 45*M)
            self.assertEqual(row["wall_clock"]["sole_work_ms"], 27*M)
            self.assertEqual(row["wall_clock"]["unrecorded_ms"], 0)
            self.assertEqual(row["wall_clock"]["gross_by_stage"]["quota_wait"], 0)
            self.assertTrue(report["reconciliation"]["wall_clock_reconciled"])
            self.assertTrue(all(b["at_ms"] <= 45*M for b in row["earliest_blocker"]["all_timed_blockers"]))

    def test_markdown_names_uncertainty_without_python_literals(self):
        md = to_markdown(join_outputs(self.manifest, timeline_report=self.tl))
        self.assertIn("summary only, earlier waits possible", md)
        self.assertIn("Accepted counts reconciled: unknown", md)
        self.assertNotIn("None", md)

    def test_cli_reconciliation_failure_is_static_and_has_no_stdout(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from metrics.delivery_constraints import __main__ as cli

        out, err = StringIO(), StringIO()
        with patch.object(cli, "build_from_inputs", side_effect=AssertionError("internal detail")):
            with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as raised:
                cli.main([])
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("reconciliation failed", err.getvalue())
        self.assertNotIn("internal detail", err.getvalue())

    def test_unmapped_delivered_pull_prevents_acceptance_reconciliation(self):
        ver = verified.build(self.inputs["ver_outcomes"], self.inputs["ver_log"], as_of=self.manifest["as_of"])
        ver["issues"][0]["pulls"].append(107)
        report = join_outputs(self.manifest, timeline_report=self.tl, verified_report=ver)
        self.assertFalse(report["reconciliation"]["accepted_counts_reconciled"])
        self.assertIn("delivered_pr_missing_from_cohort_revisions", to_markdown(report))

    def test_nonlate_trigger_and_unused_manifest_field(self):
        self.manifest["issues"][1]["revisions"][-1]["triggered_by_review"] = dict(
            finding_id="f-fmt", round=1, event="ry05"
        )
        report = build_from_inputs(**self.inputs)
        self.assertIn("trigger_not_late_blocker", report["issues"][1]["coverage"]["discrepancies"])
        self.assertFalse(report["late_blocker_resets"])
        with self.assertRaises(ConstraintError):
            join_outputs(dict(self.manifest, inputs={}))

    def test_invalid_or_mismatched_cutoffs_fail_even_when_inferred(self):
        with self.assertRaises(ConstraintError):
            join_outputs(self.manifest, timeline_report=self.tl, as_of="2026-01-12T01:29:00Z")
        with self.assertRaises(ConstraintError):
            join_outputs(self.manifest, verified_report={"issues": [], "as_of": "2026-01-12T01:29:00Z"})
        self.manifest.pop("as_of")
        self.inputs["ry_events"][-1]["minute"] = 91
        with self.assertRaises(ConstraintError):
            build_from_inputs(**self.inputs)
        self.inputs["ry_events"][-1]["minute"] = 85
        job = self.inputs["cp_jobs"]["attempts"][0]["pages"][0]["jobs"][0]
        job["completed_at"] = "2026-01-12T01:31:00Z"
        with self.assertRaises(ConstraintError):
            build_from_inputs(**self.inputs)

    def test_partial_reviews_and_checks_preserve_observed_subtotals(self):
        rnd = self.ry["issues"]["late-reset-2"]["rounds"][0]
        del rnd["findings"], rnd["minutes"]
        self.cp["jobs"][2]["runner_s"] = None
        report = join_outputs(self.manifest, review_yield=self.ry, check_pressure=self.cp)
        row = report["issues"][1]
        self.assertIsNone(row["review_yield"]["new_verified"])
        self.assertIsNone(row["review_yield"]["reviewer_minutes"])
        self.assertEqual(row["review_yield"]["observed_reviewer_minutes"], 12)
        self.assertIsNone(row["check_pressure"]["runner_s"])
        self.assertGreater(row["check_pressure"]["observed_runner_s"], 0)
        resets = report["summary"]["late_blocker_ci_resets"]
        self.assertIsNone(resets["count"])
        self.assertEqual(resets["observed_explicit_count"], 1)

    def test_reset_must_match_explicit_event_and_finding(self):
        rev = self.manifest["issues"][1]["revisions"][-1]
        rev["triggered_by_review"]["event"] = "another-event"
        report = build_from_inputs(**self.inputs)
        self.assertEqual(report["late_blocker_resets"], [])
        self.assertIn("unmatched_triggered_by_review", report["issues"][1]["coverage"]["discrepancies"])
        del rev["triggered_by_review"]
        inferred = build_from_inputs(**self.inputs)["late_blocker_resets"]
        self.assertEqual([r["attribution"] for r in inferred], ["inferred_sequence"])

    def test_ci_failure_is_observable_at_completion(self):
        row = build_from_inputs(**self.inputs)["issues"][3]
        failures = [b for b in row["earliest_blocker"]["all_timed_blockers"]
                    if b["category"] == "ci_failure"]
        self.assertEqual([b["at_ms"] for b in failures], [28 * M])
        report = join_outputs(self.manifest, check_pressure=self.cp)
        eb = report["issues"][0]["earliest_blocker"]
        self.assertEqual(eb["status"], "untimed_only")
        self.assertIsNone(eb["blocker"])
        self.assertTrue(eb["untimed_blockers"])
        aggregate(report)

    def test_missing_check_is_not_failure_and_author_review_does_not_block(self):
        self.cp["heads"][0]["checks"][0].update(result="missing", id=None)
        self.cp["jobs"] = []
        self.ry["issues"]["overlap-1"]["rounds"][0].update(by_author=True, verdict="changes-requested")
        report = join_outputs(self.manifest, review_yield=self.ry, check_pressure=self.cp)
        row = report["issues"][0]
        self.assertEqual(row["check_pressure"]["missing_or_ambiguous_checks"], 1)
        self.assertEqual(row["earliest_blocker"]["status"], "unknown")
        self.assertEqual(row["earliest_blocker"]["untimed_blockers"], [])

    def test_raw_interval_totals_and_tags_are_checked(self):
        intervals = extract_timeline_intervals(self.inputs["tl_events"], self.inputs["tl_spans"], 90)
        report = join_outputs(self.manifest, timeline_report=self.tl, intervals=intervals)
        self.assertTrue(report["reconciliation"]["wall_clock_reconciled"])
        intervals[0]["stage"] = "quota_wait"
        report = join_outputs(self.manifest, timeline_report=self.tl, intervals=intervals)
        self.assertFalse(report["reconciliation"]["wall_clock_reconciled"])
        intervals[0]["revision"] = "unlisted"
        with self.assertRaises(ConstraintError):
            join_outputs(self.manifest, timeline_report=self.tl, intervals=intervals)
        with self.assertRaises(ConstraintError):
            join_outputs(self.manifest, intervals=intervals)

    def test_unmapped_intervals_leave_multi_pr_overlap_unknown(self):
        rev = self.manifest["issues"][2]["revisions"][1]
        rev.pop("changes")
        report = build_from_inputs(**self.inputs)
        row = report["issues"][2]
        parallel = row["wall_clock"]["parallel_activity"]
        self.assertIsNone(parallel["multi_pr_overlap_ms"])
        self.assertEqual(parallel["multi_pr_overlap_min_ms"], 20 * M)
        self.assertEqual(row["coverage"]["unmapped_revision_intervals"], 1)
        self.assertIn("unmapped_interval_pr_or_revision", row["confidence"]["reasons"])

    def test_unmapped_heads_without_jobs_and_jobs_without_pr(self):
        self.cp["heads"][0]["head_sha"] = "no-jobs"
        self.cp["jobs"][0]["pr"] = None
        report = join_outputs(self.manifest, check_pressure=self.cp)
        unmapped = report["unmapped_upstream_records"]["check_pressure_revisions"]
        self.assertEqual([r["pr"] for r in unmapped], [None, 101])

    def test_reject_duplicate_review_links_and_unsafe_precomputed_labels(self):
        self.ry["issues"]["late-reset-2"]["rounds"][2]["findings"][0]["id"] = "invalid\nlabel"
        with self.assertRaises(ConstraintError):
            join_outputs(self.manifest, review_yield=self.ry)
        self.manifest["issues"][1]["revisions"][0]["review_issue"] = "overlap-1"
        with self.assertRaises(ConstraintError):
            join_outputs(self.manifest)

    def test_cli_rejects_ignored_intervals_and_malformed_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text('{"issues": {"a": {"state": []}}, "as_of_ms": 1}', encoding="utf-8")
            for flag in ("--intervals", "--timeline-output"):
                proc = subprocess.run([sys.executable, "-m", "metrics.delivery_constraints", flag, str(bad)],
                                      cwd=REPO_ROOT, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(proc.stdout, "")
                self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
