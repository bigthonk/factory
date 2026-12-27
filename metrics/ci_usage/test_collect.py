import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import ci_usage
import collect


HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
RAW_BEFORE = FIXTURES / "raw_before.json"
RAW_AFTER = FIXTURES / "raw_after.json"


CI_RUNS = "repos/sample/public/actions/workflows/457391709/runs?created="
REPORT = CI_RUNS + "2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1"
CONTEXT = (CI_RUNS + "2025-02-01T23:56:00Z..2025-02-02T04:04:00Z"
           "&event=push&branch=main&per_page=100&page=1")


class CollectTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        self.before_raw = json.loads(RAW_BEFORE.read_text(encoding="utf-8"))
        self.after_raw = json.loads(RAW_AFTER.read_text(encoding="utf-8"))

    def standalone_jobs(self):
        jobs = copy.deepcopy(self.before_raw["web_runs"][0]["pages"][0]["jobs"])
        for job in jobs:
            for field in ("created_at", "started_at", "completed_at"):
                job[field] = collect.format_utc(ci_usage.timestamp(job[field]) + timedelta(days=1, hours=1))
        return jobs

    def compare_raw(self, min_samples=1):
        before = collect.annotate_export(self.before_raw)
        after = collect.annotate_export(self.after_raw)
        return before, after, ci_usage.compare(before, after, min_samples=min_samples)

    def group_for(self, comparison, route, change_class, version=collect.WORKFLOW_VERSION):
        for group in comparison["groups"]:
            if (group["route"] == route
                    and group["change_class"] == change_class
                    and group["workflow_version"] == version):
                return group
        self.fail(f"missing group {(version, route, change_class)}")

    def audit_for(self, annotated, run_id):
        for entry in annotated["collector"]["runs"]:
            if entry["run_id"] == run_id:
                return entry
        self.fail(f"missing collector audit for run {run_id}")

    def test_synthetic_fixture_end_to_end_and_separate_wait_vs_runner(self):
        before, after, comparison = self.compare_raw()
        self.assertTrue(before["collector"]["synthetic"])
        self.assertTrue(after["collector"]["synthetic"])
        self.assertTrue(comparison["synthetic"])

        # Editorial: +2790s gross runner savings, +15s classifier, +2775s net,
        # but -60s end-to-end wait because Required checks queued after editorial checks.
        editorial = self.group_for(comparison, "editorial", "editorial")
        self.assertEqual(editorial["before"]["eligible"], 1)
        self.assertEqual(editorial["after"]["eligible"], 1)
        self.assertEqual(editorial["modeled"], dict(
            gross_per_run_s=2790,
            classifier_delta_s=15,
            net_per_run_s=2775,
            net_total_s=2775,
            required_saved_per_run_s=-60,
        ))
        audit_3001 = self.audit_for(after, 3001)
        self.assertEqual(audit_3001["observed_route"], "editorial")
        self.assertEqual(audit_3001["revision_route"], "editorial")
        self.assertEqual(len(audit_3001["skip_reasons"]), 5)
        self.assertTrue(all(v == "scoped_skip" for v in audit_3001["skip_reasons"].values()))
        self.assertEqual(audit_3001["holdouts"], [])

        # UI: 1 eligible before, 1 eligible after, plus 1 cancelled matrix excluded.
        ui = self.group_for(comparison, "ui", "ui")
        self.assertEqual(ui["before"]["eligible"], 1)
        self.assertEqual(ui["after"]["eligible"], 1)
        self.assertEqual(ui["after"]["cancelled_jobs"], 3)
        self.assertEqual(ui["after"]["cancelled_s"], 150)  # 90 + 60 + 0 never_started
        self.assertEqual(ui["modeled"], dict(
            gross_per_run_s=1610,
            classifier_delta_s=15,
            net_per_run_s=1595,
            net_total_s=1595,
            required_saved_per_run_s=415,
        ))

        # Full: measured negative net savings (-25s), distinct from missing data.
        full = self.group_for(comparison, "full", "full")
        self.assertEqual(full["modeled"], dict(
            gross_per_run_s=-10,
            classifier_delta_s=15,
            net_per_run_s=-25,
            net_total_s=-25,
            required_saved_per_run_s=-25,
        ))

        # Classifier fallback (workflow_dispatch on README.md) isolated in its own cohort.
        fallback = self.group_for(comparison, "full", "editorial_fallback")
        self.assertEqual(fallback["before"]["eligible"], 0)
        self.assertEqual(fallback["after"]["eligible"], 1)
        self.assertIsNone(fallback["modeled"])
        audit_3004 = self.audit_for(after, 3004)
        self.assertTrue(audit_3004["classifier_fallback"])
        self.assertEqual(audit_3004["fallback_reason"], "event:workflow_dispatch")

        # Cancelled matrix run kept observed execution while excluded from UI means.
        audit_3005 = self.audit_for(after, 3005)
        self.assertEqual(audit_3005["cancelled_matrix"],
                         dict(cancelled=3, succeeded=2, present=5, expected=5))

        # Renamed job run and mixed-regime run held out of the estimator.
        audit_3006 = self.audit_for(after, 3006)
        self.assertIn("renamed_or_unknown_jobs", audit_3006["holdouts"])
        self.assertEqual(audit_3006["unexpected_jobs"], ["rust workspace checks"])
        audit_3007 = self.audit_for(after, 3007)
        self.assertIn("mixed_regime_in_window", audit_3007["holdouts"])

        # Baseline unpaired CI run held out of the estimator.
        audit_1004 = self.audit_for(before, 1004)
        self.assertIn("missing_companion_web_run", audit_1004["holdouts"])

        # Emitted exports also pass ci_usage.report() cleanly.
        self.assertEqual(ci_usage.report(before)["total"]["jobs"], 3 * 12 + 7)
        self.assertGreater(ci_usage.report(after)["total"]["runner_s"], 0)

    def test_never_classifies_by_pr_title_and_tracks_renames(self):
        before, after, _ = self.compare_raw()
        self.assertEqual(self.audit_for(before, 1003)["revision_route"], "full")
        self.assertEqual(self.audit_for(after, 3001)["revision_route"], "editorial")
        self.after_raw["ci_runs"][0]["title"] = "completely different title"
        after_again = collect.annotate_export(self.after_raw)
        self.assertEqual(after, after_again)

    def test_incomplete_rename_evidence_is_held_out(self):
        raw = copy.deepcopy(self.before_raw)
        del raw["ci_runs"][2]["revision"]["files"][0]["previous_filename"]
        ann = collect.annotate_export(raw)
        audit = self.audit_for(ann, 1003)
        self.assertIn("incomplete_rename_evidence", audit["holdouts"])
        self.assertIsNone(audit["revision_route"])
        self.assertIsNone(ann["attempts"][2]["workflow_version"])

    def test_path_classification_matches_exograph_924_rules(self):
        for path in ("site/index.html", "README.md", "CONTRIBUTING.md", "demo/README.md",
                     "docs/GUIDE.md", "docs/BENCHMARKS.md", "docs/decisions/adr.md",
                     "docs/ui/ACCEPTANCE.md"):
            self.assertEqual(collect.classify_paths([path]), "editorial", path)
        for path in ("ui/src/a.tsx", "ui/e2e/a.spec.ts", "ui/public/x.svg", "ui/index.html"):
            self.assertEqual(collect.classify_paths([path]), "ui", path)
        for path in ("docs/ui/DESIGN.md", "docs/EVAL.md", "docs/ASSUMPTIONS.md",
                     ".github/workflows/ci.yml", "scripts/ci-scope/scope.py",
                     "src/lib.rs", "ui/package-lock.json"):
            self.assertEqual(collect.classify_paths([path]), "full", path)
        self.assertEqual(collect.classify_paths(["site/index.html", "ui/src/a.tsx"]), "full")
        self.assertEqual(collect.classify_paths([]), "full")

    def test_classifier_fallback_from_stale_pr_base_and_silent_full_route(self):
        run = copy.deepcopy(self.after_raw["ci_runs"][2])  # full jobs
        run["run_id"] = 3099
        run["revision"]["files"] = [{"filename": "docs/GUIDE.md", "status": "modified"}]

        stale = copy.deepcopy(self.after_raw["ci_runs"][2])
        stale["run_id"] = 3098
        stale["event"] = "pull_request"
        stale["pr"] = 99
        stale["ref"] = "refs/pull/99/merge"
        stale["revision"]["pr"] = 99
        stale["revision"]["merge_parents"] = [
            "0123456789abcdef0123456789abcdef01234567",
            stale["head_sha"],
        ]
        stale["revision"]["files"] = [{"filename": "ui/index.html", "status": "modified"}]
        self.after_raw["ci_runs"] = [run, stale]
        annotated = collect.annotate_export(self.after_raw)
        a_silent = self.audit_for(annotated, 3099)
        self.assertTrue(a_silent["classifier_fallback"])
        self.assertEqual(a_silent["fallback_reason"], "classifier_fell_back_from_editorial")
        self.assertEqual(annotated["attempts"][0]["route"], "full")
        self.assertEqual(annotated["attempts"][0]["change_class"], "editorial_fallback")
        a_stale = self.audit_for(annotated, 3098)
        self.assertTrue(a_stale["classifier_fallback"])
        self.assertEqual(a_stale["fallback_reason"], "stale_pr_base")
        self.assertEqual(annotated["attempts"][1]["change_class"], "ui_fallback")

    def test_revision_identity_binding_pr_refs_and_merge_parent_validation(self):
        # 1. Mismatched push revision.head_sha held out.
        raw = copy.deepcopy(self.before_raw)
        raw["ci_runs"][0]["revision"]["head_sha"] = raw["ci_runs"][1]["head_sha"]
        ann = collect.annotate_export(raw)
        self.assertIn("mismatched_revision_head", self.audit_for(ann, 1001)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        # 2. Unverified saved push range (missing push_range_verified: true) held out.
        raw = copy.deepcopy(self.before_raw)
        del raw["ci_runs"][0]["revision"]["push_range_verified"]
        ann = collect.annotate_export(raw)
        self.assertIn("unverified_push_range", self.audit_for(ann, 1001)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        # 3. Contradictory PR ref (run.pr=55, revision.pr=55, ref=refs/pull/999/merge) held out (S1).
        raw = copy.deepcopy(self.after_raw)
        pr_run = copy.deepcopy(raw["ci_runs"][4])
        pr_run["ref"] = "refs/pull/999/merge"
        raw["ci_runs"] = [pr_run]
        ann = collect.annotate_export(raw)
        self.assertIn("mismatched_revision_pr", self.audit_for(ann, 3005)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        # 4. revision.pr present while run.pr is absent -> held out (S1).
        raw = copy.deepcopy(self.after_raw)
        pr_run = copy.deepcopy(raw["ci_runs"][4])
        pr_run["pr"] = None
        raw["ci_runs"] = [pr_run]
        ann = collect.annotate_export(raw)
        self.assertIn("mismatched_revision_pr", self.audit_for(ann, 3005)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        # 5. Mismatched PR number and mismatched second merge parent held out.
        raw = copy.deepcopy(self.after_raw)
        pr_run = copy.deepcopy(raw["ci_runs"][4])
        pr_run["revision"]["pr"] = 999
        raw["ci_runs"] = [pr_run]
        ann = collect.annotate_export(raw)
        self.assertIn("mismatched_revision_pr", self.audit_for(ann, 3005)["holdouts"])

        raw = copy.deepcopy(self.after_raw)
        pr_run = copy.deepcopy(raw["ci_runs"][4])
        pr_run["revision"]["merge_parents"] = [
            pr_run["revision"]["base_sha"],
            "1234567890abcdef1234567890abcdef12345678",
        ]
        raw["ci_runs"] = [pr_run]
        ann = collect.annotate_export(raw)
        self.assertIn("mismatched_merge_parent", self.audit_for(ann, 3005)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        # 6. Missing merge_parents on PR run held out (unverified_pr_merge_snapshot).
        raw = copy.deepcopy(self.after_raw)
        pr_run = copy.deepcopy(raw["ci_runs"][4])
        del pr_run["revision"]["merge_parents"]
        raw["ci_runs"] = [pr_run]
        ann = collect.annotate_export(raw)
        self.assertIn("unverified_pr_merge_snapshot", self.audit_for(ann, 3005)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        # 7. B2: Null/missing base_sha + [null, head_sha] merge_parents and absent revision.pr held out.
        raw = copy.deepcopy(self.after_raw)
        ui_pr = copy.deepcopy(raw["ci_runs"][1])  # successful UI run 3002
        ui_pr.update(event="pull_request", pr=88, ref="refs/pull/88/merge")
        ui_pr["revision"].update(
            source="pull_request", pr=88, base_sha=None,
            merge_parents=[None, ui_pr["head_sha"]],
        )
        raw["ci_runs"] = [ui_pr]
        ann = collect.annotate_export(raw)
        self.assertIn("missing_or_invalid_pr_base", self.audit_for(ann, 3002)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        ui_pr2 = copy.deepcopy(raw["ci_runs"][0])
        ui_pr2["revision"]["base_sha"] = "a" * 40
        ui_pr2["revision"]["merge_parents"] = [None, ui_pr2["head_sha"]]
        raw["ci_runs"] = [ui_pr2]
        ann2 = collect.annotate_export(raw)
        self.assertIn("mismatched_merge_parent", self.audit_for(ann2, 3002)["holdouts"])
        self.assertIsNone(ann2["attempts"][0]["workflow_version"])

        ui_pr3 = copy.deepcopy(ui_pr2)
        ui_pr3["revision"]["merge_parents"] = ["a" * 40, ui_pr3["head_sha"]]
        del ui_pr3["revision"]["pr"]
        raw["ci_runs"] = [ui_pr3]
        ann3 = collect.annotate_export(raw)
        self.assertIn("mismatched_revision_pr", self.audit_for(ann3, 3002)["holdouts"])
        self.assertIsNone(ann3["attempts"][0]["workflow_version"])

    def test_verified_push_requires_consistent_nonzero_range(self):
        for base in (None, "0" * 40, "invalid", "1" * 40):
            with self.subTest(base=base):
                raw = copy.deepcopy(self.before_raw)
                revision = raw["ci_runs"][0]["revision"]
                if base is None:
                    del revision["base_sha"]
                else:
                    revision["base_sha"] = base
                ann = collect.annotate_export(raw)
                reason = "contradictory_push_range" if base == "1" * 40 else "missing_or_invalid_push_base"
                self.assertIn(reason, self.audit_for(ann, 1001)["holdouts"])
                self.assertIsNone(ann["attempts"][0]["workflow_version"])
        run = self.after_raw["ci_runs"][2]
        run["head_sha"] = run["revision"]["head_sha"] = "0" * 40
        self.assertEqual(collect.classify_revision(run)["holdout"], "invalid_head_sha")

    def test_saved_pr_requires_matching_merge_ref(self):
        run = self.after_raw["ci_runs"][1]
        run.update(event="pull_request", pr=88)
        run["revision"].update(pr=88, merge_parents=[run["revision"]["base_sha"], run["head_sha"]])
        for ref, reason in ((None, "missing_pr_ref"), ("refs/pull/88/head", "invalid_pr_ref"),
                            ("refs/pull/89/merge", "mismatched_revision_pr"),
                            ("refs/pull/88/merge", None)):
            with self.subTest(ref=ref):
                run["ref"] = ref
                self.assertEqual(collect.classify_revision(run)["holdout"], reason)

    def test_declared_and_observed_workflow_identities_must_agree(self):
        for runs in ("ci_runs", "web_runs"):
            raw = copy.deepcopy(self.before_raw)
            raw[runs][0]["workflow_id"] = 99
            with self.assertRaisesRegex(collect.CollectionError, "declared workflow"):
                collect.annotate_export(raw)
        raw = self.before_raw
        raw["web_runs"][0]["workflow_id"] = raw["ci_workflow"]["id"]
        with self.assertRaisesRegex(collect.CollectionError, "declared workflow"):
            collect.annotate_export(raw)
        del raw["web_workflow"]
        with self.assertRaisesRegex(collect.CollectionError, "conflicting CI and Web"):
            collect.annotate_export(raw)

    def test_missing_or_unavailable_web_inventory_blocks_estimation(self):
        before = collect.annotate_export(self.before_raw)
        for status, present in (("resolved", False), ("unavailable", True), (None, False)):
            with self.subTest(status=status, present=present):
                raw = copy.deepcopy(self.after_raw)
                if not present:
                    del raw["web_runs"]
                if status:
                    raw["web_inventory_status"] = status
                after = collect.annotate_export(raw)
                self.assertFalse(after["complete"])
                groups = ci_usage.compare(before, after)["groups"]
                self.assertTrue(all(row["modeled"] is None for row in groups))
                self.assertGreater(sum(row["after"]["runner_s"] for row in groups), 0)

    def test_impossible_routed_dependencies_preserve_execution_outside_means(self):
        for index, name, field, time in (
            (0, collect.CLASSIFIER_JOB, "completed_at", "00:26:00"),
            (0, collect.CONTENT_JOB, "started_at", "00:10:19"),
            (2, collect.DEMO_JOB, "started_at", "01:00:19"),
            (0, collect.AGGREGATE_JOB, "started_at", "00:17:19"),
        ):
            with self.subTest(job=name):
                raw = copy.deepcopy(self.after_raw)
                run = raw["ci_runs"][index]
                raw["ci_runs"] = [run]
                job = next(job for job in run["pages"][0]["jobs"] if job["name"] == name)
                job[field] = f"2025-02-02T{time}Z"
                ann = collect.annotate_export(raw)
                self.assertIn("impossible_job_timeline", ann["collector"]["runs"][0]["holdouts"])
                self.assertIsNone(ann["attempts"][0]["workflow_version"])
                self.assertGreater(ci_usage.report(ann)["total"]["runner_s"], 0)

    def test_job_ownership_validation_rejects_foreign_and_null_fields(self):
        # Routed CI job with mismatched OR explicitly null run_id, run_attempt, or head_sha (B4, S2).
        for field, bad_value in (
            ("run_id", 9999), ("run_id", None),
            ("run_attempt", 2), ("run_attempt", None),
            ("head_sha", "0" * 40), ("head_sha", None),
        ):
            with self.subTest(scope="routed", field=field, value=bad_value):
                raw = copy.deepcopy(self.after_raw)
                raw["ci_runs"][0]["pages"][0]["jobs"][1][field] = bad_value
                with self.assertRaisesRegex(collect.CollectionError, "does not belong"):
                    collect.annotate_export(raw)

        # Baseline Web job with mismatched OR explicitly null ownership fields.
        for field, bad_value in (
            ("run_id", 9999), ("run_id", None),
            ("run_attempt", 2), ("run_attempt", None),
            ("head_sha", "0" * 40), ("head_sha", None),
        ):
            with self.subTest(scope="baseline_web", field=field, value=bad_value):
                raw = copy.deepcopy(self.before_raw)
                raw["web_runs"][0]["pages"][0]["jobs"][0][field] = bad_value
                with self.assertRaisesRegex(collect.CollectionError, "does not belong"):
                    collect.annotate_export(raw)

    def test_unpaired_retried_and_replayed_web_execution_accounting(self):
        # 1. Remove CI run 1001 while keeping Web run 2001 (1600s execution).
        raw = copy.deepcopy(self.before_raw)
        raw["ci_runs"] = [r for r in raw["ci_runs"] if r["run_id"] != 1001]
        ann = collect.annotate_export(raw)
        self.assertEqual(ann["collector"]["unpaired_web_runs"], [2001])
        rep = ci_usage.report(ann)
        self.assertEqual(rep["total"]["runner_s"], 3440 + 3440 + 1840 + 1600)
        comp = ci_usage.compare(ann, collect.annotate_export(self.after_raw))
        web_group = next(g for g in comp["groups"] if g["workflow"] == "466324692")
        self.assertEqual(web_group["before"]["eligible"], 0)
        self.assertEqual(web_group["before"]["runner_s"], 1600)

        # 2. Identical replay of standalone Web run 2001 emits exactly ONE attempt (N1);
        # conflicting replay is rejected.
        dup_raw = copy.deepcopy(raw)
        dup_raw["web_runs"].append(copy.deepcopy(dup_raw["web_runs"][0]))
        dup_ann = collect.annotate_export(dup_raw)
        standalone_emitted = [a for a in dup_ann["attempts"] if a["run_id"] == 2001]
        self.assertEqual(len(standalone_emitted), 1)
        self.assertEqual(len(dup_ann["collector"]["standalone_web_attempts"]), 1)

        conflict_raw = copy.deepcopy(dup_raw)
        conflict_raw["web_runs"][-1]["conclusion"] = "failure"
        with self.assertRaisesRegex(collect.CollectionError, "conflicting Web attempt"):
            collect.annotate_export(conflict_raw)

        # B3: Conflicting paired Web run_id across different SHAs rejected BEFORE pairing.
        paired_conflict = copy.deepcopy(self.before_raw)
        paired_conflict["web_runs"][1]["run_id"] = 2001  # same run_id as web_runs[0], different SHA
        with self.assertRaisesRegex(collect.CollectionError, "conflicting Web run metadata"):
            collect.annotate_export(paired_conflict)

        # B3: Identical CI replay deduplicates cleanly; conflicting CI replay is rejected.
        ci_dup = copy.deepcopy(self.before_raw)
        ci_dup["ci_runs"].append(copy.deepcopy(ci_dup["ci_runs"][0]))
        self.assertEqual(len(collect.annotate_export(ci_dup)["attempts"]), 4)
        ci_dup["ci_runs"][-1]["conclusion"] = "failure"
        with self.assertRaisesRegex(collect.CollectionError, "conflicting CI attempt"):
            collect.annotate_export(ci_dup)

        # 3. Add Web retry (run 2001 attempt 2) with a cancelled 90s job.
        raw = copy.deepcopy(self.before_raw)
        raw["web_runs"].append({
            "run_id": 2001,
            "run_attempt": 2,
            "workflow_id": 466324692,
            "name": "Web",
            "event": "push",
            "head_branch": "main",
            "head_sha": raw["web_runs"][0]["head_sha"],
            "requested_at": "2025-02-01T00:25:00Z",
            "status": "completed",
            "conclusion": "cancelled",
            "pages": [{
                "total_count": 1,
                "jobs": [{
                    "id": 200199,
                    "name": "web (checks)",
                    "status": "completed",
                    "conclusion": "cancelled",
                    "created_at": "2025-02-01T00:25:00Z",
                    "started_at": "2025-02-01T00:25:10Z",
                    "completed_at": "2025-02-01T00:26:40Z",
                }],
            }],
        })
        ann = collect.annotate_export(raw)
        comp = ci_usage.compare(ann, collect.annotate_export(self.after_raw))
        editorial = self.group_for(comp, "editorial", "editorial")
        self.assertEqual(editorial["before"]["eligible"], 1)
        web_group = next(g for g in comp["groups"] if g["workflow"] == "466324692")
        self.assertEqual(web_group["before"]["eligible"], 0)
        self.assertEqual(web_group["before"]["runner_s"], 90)
        self.assertEqual(web_group["before"]["cancelled_s"], 90)
        self.assertEqual(web_group["before"]["cancelled_jobs"], 1)

    def test_baseline_pairing_requires_matching_pr_and_shared_trigger(self):
        # 1. Different PRs (41 vs 42) with identical event, branch, and head_sha must NOT pair (B4).
        raw = copy.deepcopy(self.before_raw)
        ci_pr = copy.deepcopy(raw["ci_runs"][0])
        web_pr = copy.deepcopy(raw["web_runs"][0])
        ci_pr.update(event="pull_request", head_branch="feat/shared", pr=41)
        ci_pr["revision"].update(
            source="pull_request", pr=41,
            merge_parents=[ci_pr["revision"]["base_sha"], ci_pr["head_sha"]],
        )
        web_pr.update(event="pull_request", head_branch="feat/shared", pr=42)
        raw["ci_runs"] = [ci_pr]
        raw["web_runs"] = [web_pr]
        ann = collect.annotate_export(raw)
        self.assertIn("missing_companion_web_run", self.audit_for(ann, 1001)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])
        # Both CI (1840s) and Web (1600s) execution totals stay preserved.
        self.assertEqual(ci_usage.report(ann)["total"]["runner_s"], 1840 + 1600)

        # 2. Independent workflow_dispatch runs on same SHA must NOT pair (B4).
        raw = copy.deepcopy(self.before_raw)
        raw["ci_runs"] = [copy.deepcopy(raw["ci_runs"][0])]
        raw["web_runs"] = [copy.deepcopy(raw["web_runs"][0])]
        raw["ci_runs"][0]["event"] = "workflow_dispatch"
        raw["web_runs"][0]["event"] = "workflow_dispatch"
        ann = collect.annotate_export(raw)
        self.assertIn("unpairable_event", self.audit_for(ann, 1001)["holdouts"])
        self.assertEqual(ci_usage.report(ann)["total"]["runner_s"], 1840 + 1600)

        # 3. Push CI and Web runs hours apart on same SHA must NOT pair (B4).
        raw = copy.deepcopy(self.before_raw)
        raw["ci_runs"] = [copy.deepcopy(raw["ci_runs"][0])]
        raw["web_runs"] = [copy.deepcopy(raw["web_runs"][0])]
        raw["web_runs"][0]["requested_at"] = "2025-02-01T02:10:00Z"
        ann = collect.annotate_export(raw)
        self.assertIn("unrelated_trigger_time", self.audit_for(ann, 1001)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])
        self.assertEqual(ci_usage.report(ann)["total"]["runner_s"], 1840 + 1600)

        # 4. S1: Web jobs predating Web's own request (00:10:50 vs 00:10:10) held out
        # even when CI request (00:10:00) is earlier and within 60s proximity.
        raw = copy.deepcopy(self.before_raw)
        raw["ci_runs"] = [copy.deepcopy(raw["ci_runs"][0])]
        raw["web_runs"] = [copy.deepcopy(raw["web_runs"][0])]
        raw["web_runs"][0]["requested_at"] = "2025-02-01T00:10:50Z"
        ann = collect.annotate_export(raw)
        self.assertIn("job_predates_source_request", self.audit_for(ann, 1001)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])
        self.assertEqual(ci_usage.report(ann)["total"]["runner_s"], 3440)

    def test_baseline_window_boundary_checked_before_merging_web(self):
        raw = copy.deepcopy(self.before_raw)
        raw["end"] = "2025-02-01T00:10:01Z"
        raw["web_runs"][0]["requested_at"] = "2025-02-01T00:10:01Z"
        ann = collect.annotate_export(raw)
        audit = self.audit_for(ann, 1001)
        self.assertIn("window_boundary_pair", audit["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])
        self.assertEqual(ci_usage.report(ann)["total"]["runner_s"], 1840)

        raw = copy.deepcopy(self.before_raw)
        raw["start"] = "2025-02-01T00:10:00Z"
        raw["web_runs"][0]["requested_at"] = "2025-02-01T00:09:59Z"
        ann = collect.annotate_export(raw)
        self.assertIn("window_boundary_pair", self.audit_for(ann, 1001)["holdouts"])
        self.assertEqual(len(ann["attempts"][0]["pages"][0]["jobs"]), 7)

    def test_baseline_validates_ci_and_web_inventories_independently(self):
        raw = copy.deepcopy(self.before_raw)
        extra_job = copy.deepcopy(raw["ci_runs"][0]["pages"][0]["jobs"][0])
        extra_job["id"] = 299999
        raw["web_runs"][0]["pages"][0]["jobs"].append(extra_job)
        raw["web_runs"][0]["pages"][0]["total_count"] = 6
        ann = collect.annotate_export(raw)
        audit = self.audit_for(ann, 1001)
        self.assertIn("duplicate_job_names", audit["holdouts"])
        self.assertIn("renamed_or_unknown_jobs", audit["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

    def test_skip_reasons_distinguish_dependency_and_classifier_failures(self):
        dep_fail = copy.deepcopy(self.after_raw["ci_runs"][2])
        dep_fail["run_id"] = 3101
        dep_fail["conclusion"] = "failure"
        for job in dep_fail["pages"][0]["jobs"]:
            if job["name"] == collect.RUST_JOB:
                job["conclusion"] = "failure"
            elif job["name"] == collect.DEMO_JOB:
                job["conclusion"] = "skipped"
                job["started_at"] = None
            elif job["name"] == collect.AGGREGATE_JOB:
                job["conclusion"] = "failure"

        cls_fail = copy.deepcopy(self.after_raw["ci_runs"][0])
        cls_fail["run_id"] = 3102
        cls_fail["conclusion"] = "failure"
        for job in cls_fail["pages"][0]["jobs"]:
            if job["name"] == collect.CLASSIFIER_JOB:
                job["conclusion"] = "failure"
            elif job["name"] in (collect.CONTENT_JOB, collect.EDITORIAL_CHECKS_JOB):
                job["conclusion"] = "skipped"
                job["started_at"] = None
            elif job["name"] == collect.AGGREGATE_JOB:
                job["conclusion"] = "failure"

        bad_skip = copy.deepcopy(self.after_raw["ci_runs"][0])
        bad_skip["run_id"] = 3103
        for job in bad_skip["pages"][0]["jobs"]:
            if job["name"] == "cargo-deny (licences, advisories, sources)":
                job["conclusion"] = "skipped"
                job["started_at"] = None

        self.after_raw["ci_runs"] = [dep_fail, cls_fail, bad_skip]
        annotated = collect.annotate_export(self.after_raw)
        a_dep = self.audit_for(annotated, 3101)
        self.assertEqual(a_dep["observed_route"], "full")
        self.assertEqual(a_dep["skip_reasons"][collect.DEMO_JOB], "dependency_failed_or_cancelled")
        self.assertEqual(a_dep["skip_reasons"][collect.CONTENT_JOB], "scoped_skip")

        a_cls = self.audit_for(annotated, 3102)
        self.assertIsNone(a_cls["observed_route"])
        self.assertIn("classifier_not_successful", a_cls["holdouts"])
        self.assertEqual(a_cls["skip_reasons"][collect.CONTENT_JOB], "classifier_not_successful")

        a_bad = self.audit_for(annotated, 3103)
        self.assertIsNone(a_bad["observed_route"])
        self.assertIn("mixed_or_ambiguous_jobs", a_bad["holdouts"])

    def test_observed_route_contradicting_revision_is_held_out(self):
        run = copy.deepcopy(self.after_raw["ci_runs"][0])
        run["revision"]["files"] = [{"filename": "src/lib.rs", "status": "modified"}]
        self.after_raw["ci_runs"] = [run]
        annotated = collect.annotate_export(self.after_raw)
        audit = self.audit_for(annotated, 3001)
        self.assertIn("observed_route_contradicts_revision", audit["holdouts"])
        self.assertIsNone(annotated["attempts"][0]["workflow_version"])
        self.assertIsNone(annotated["attempts"][0]["route"])

    def test_mixed_regime_window_holds_all_out_but_preserves_classifier_and_route(self):
        # S4: Mixed auto window holds every run out of modeled means while preserving
        # observed_route, skip_reasons, and classifier_s on identifiable routed runs.
        self.after_raw["regime"] = "auto"
        annotated = collect.annotate_export(self.after_raw)
        self.assertEqual(annotated["collector"]["effective_regime"], "mixed")
        for attempt in annotated["attempts"]:
            self.assertIsNone(attempt["workflow_version"])
        for entry in annotated["collector"]["runs"]:
            self.assertIn("mixed_regime_window", entry["holdouts"])
        audit_3001 = self.audit_for(annotated, 3001)
        self.assertEqual(audit_3001["observed_route"], "editorial")
        self.assertEqual(len(audit_3001["skip_reasons"]), 5)
        self.assertEqual(annotated["attempts"][0]["classifier_jobs"], [collect.CLASSIFIER_JOB])
        comp = ci_usage.compare(collect.annotate_export(self.before_raw), annotated)
        group_3001 = next(
            g for g in comp["groups"]
            if g["workflow_version"] is None and g["route"] == "editorial" and g["change_class"] == "editorial"
        )
        self.assertEqual(group_3001["after"]["eligible"], 0)
        self.assertEqual(group_3001["after"]["attempts"][0]["classifier_s"], 15)

    def test_partial_routed_retry_and_individually_mixed_run_classifier(self):
        # S5: Partial routed retry with only install scripts in auto window must NOT
        # turn an otherwise routed window mixed.
        raw = copy.deepcopy(self.after_raw)
        raw["regime"] = "auto"
        raw["ci_runs"] = [copy.deepcopy(raw["ci_runs"][0])]  # editorial 3001/1
        retry = copy.deepcopy(raw["ci_runs"][0])
        retry["run_attempt"] = 2
        retry["requested_at"] = "2025-02-02T00:30:00Z"
        retry["pages"] = [{
            "total_count": 1,
            "jobs": [{
                "id": 300199,
                "name": "install scripts (shellcheck)",
                "status": "completed",
                "conclusion": "success",
                "created_at": "2025-02-02T00:30:00Z",
                "started_at": "2025-02-02T00:30:05Z",
                "completed_at": "2025-02-02T00:30:15Z",
            }],
        }]
        raw["ci_runs"].append(retry)
        ann = collect.annotate_export(raw)
        self.assertEqual(ann["collector"]["effective_regime"], "routed")
        self.assertEqual(ann["attempts"][0]["workflow_version"], collect.WORKFLOW_VERSION)
        self.assertEqual(ann["collector"]["runs"][0]["holdouts"], [])
        self.assertEqual(ann["collector"]["runs"][1]["detected_regime"], "routed")

        # S6: Individually mixed run (routed 3001 + baseline web (checks)) is excluded
        # from means while preserving its observed 15s CI scope classifier execution.
        mixed = copy.deepcopy(self.after_raw)
        mixed["regime"] = "auto"
        run = copy.deepcopy(mixed["ci_runs"][0])
        run["pages"][0]["jobs"].append({
            "id": 300198,
            "name": "web (checks)",
            "status": "completed",
            "conclusion": "success",
            "created_at": "2025-02-02T00:10:20Z",
            "started_at": "2025-02-02T00:10:20Z",
            "completed_at": "2025-02-02T00:11:20Z",
        })
        run["pages"][0]["total_count"] += 1
        mixed["ci_runs"] = [run]
        ann_m = collect.annotate_export(mixed)
        self.assertEqual(ann_m["collector"]["runs"][0]["detected_regime"], "mixed")
        self.assertEqual(ann_m["attempts"][0]["classifier_jobs"], [collect.CLASSIFIER_JOB])
        comp_m = ci_usage.compare(collect.annotate_export(self.before_raw), ann_m)
        mixed_group = next(g for g in comp_m["groups"] if g["after"]["attempts"])
        self.assertEqual(mixed_group["after"]["eligible"], 0)
        self.assertEqual(mixed_group["after"]["attempts"][0]["classifier_s"], 15)

    def test_missing_or_truncated_or_stale_revision_held_out(self):
        sha = self.after_raw["ci_runs"][0]["head_sha"]
        cases = [
            ("missing", None, "missing_or_partial_revision"),
            ("incomplete", {"head_sha": sha, "base_sha": "9" * 40, "files": [{"filename": "README.md"}],
                            "files_complete": False, "push_range_verified": True},
             "missing_or_partial_revision"),
            ("truncated", {"head_sha": sha, "base_sha": "9" * 40, "files": [{"filename": "README.md"}],
                           "changed_files": 2, "files_complete": True,
                           "push_range_verified": True}, "truncated_revision_files"),
            ("push_ambiguous", {"head_sha": sha, "files": [{"filename": "README.md"}],
                                "files_complete": True, "push_range_ambiguous": True},
             "unverified_push_range"),
        ]
        for label, rev, expected_holdout in cases:
            with self.subTest(case=label):
                raw = copy.deepcopy(self.after_raw)
                raw["ci_runs"] = [copy.deepcopy(raw["ci_runs"][0])]
                raw["ci_runs"][0]["revision"] = rev
                ann = collect.annotate_export(raw)
                self.assertIn(expected_holdout, ann["collector"]["runs"][0]["holdouts"])
                self.assertIsNone(ann["attempts"][0]["workflow_version"])

        raw = copy.deepcopy(self.after_raw)
        pr_run = copy.deepcopy(raw["ci_runs"][4])
        pr_run["revision"]["pr_head_sha"] = "0" * 40
        raw["ci_runs"] = [pr_run]
        ann = collect.annotate_export(raw)
        self.assertIn("stale_pr_head", ann["collector"]["runs"][0]["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

    def test_baseline_companion_web_run_edge_cases_held_out(self):
        raw = copy.deepcopy(self.before_raw)
        dup_web = copy.deepcopy(raw["web_runs"][0])
        dup_web["run_id"] = 2999
        raw["web_runs"].append(dup_web)
        ann = collect.annotate_export(raw)
        self.assertIn("ambiguous_companion_web_run", self.audit_for(ann, 1001)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        for edit in ({"conclusion": "failure"}, {"status": None, "conclusion": None}):
            with self.subTest(web_edit=edit):
                raw = copy.deepcopy(self.before_raw)
                raw["web_runs"][0].update(edit)
                ann = collect.annotate_export(raw)
                after_ann = collect.annotate_export(self.after_raw)
                comp = ci_usage.compare(ann, after_ann)
                editorial = self.group_for(comp, "editorial", "editorial")
                self.assertEqual(editorial["before"]["eligible"], 0)
                self.assertEqual(editorial["before"]["runner_s"], 3440)
                self.assertIsNone(editorial["modeled"])

        raw = copy.deepcopy(self.before_raw)
        raw["web_runs"][0]["pages"][0]["jobs"][0]["name"] = "web (legacy combined)"
        ann = collect.annotate_export(raw)
        audit = self.audit_for(ann, 1001)
        self.assertIn("renamed_or_unknown_jobs", audit["holdouts"])
        self.assertIn("web (legacy combined)", audit["unexpected_jobs"])

        raw = copy.deepcopy(self.before_raw)
        raw["web_runs"][0]["run_attempt"] = 2
        ann = collect.annotate_export(raw)
        self.assertIn("retried_or_missing_first_attempt_web_run",
                      self.audit_for(ann, 1001)["holdouts"])

    def test_insufficient_comparable_samples_threshold(self):
        _, _, comparison = self.compare_raw(min_samples=2)
        self.assertEqual(comparison["min_samples"], 2)
        for group in comparison["groups"]:
            self.assertIsNone(group["modeled"])

    def test_skipped_job_with_real_runner_is_not_stripped(self):
        raw = copy.deepcopy(self.after_raw)
        raw["ci_runs"] = [copy.deepcopy(raw["ci_runs"][0])]
        skipped = next(j for j in raw["ci_runs"][0]["pages"][0]["jobs"]
                       if j["name"] == collect.RUST_JOB)
        skipped["runner_id"] = 42
        ann = collect.annotate_export(raw)
        before_ann = collect.annotate_export(self.before_raw)
        comp = ci_usage.compare(before_ann, ann)
        editorial = self.group_for(comp, "editorial", "editorial")
        self.assertEqual(editorial["after"]["eligible"], 0)
        self.assertIn("unknown execution", editorial["after"]["attempts"][0]["excluded"])

        skipped["completed_at"] = "2025-02-02T00:11:21Z"
        ann = collect.annotate_export(raw)
        self.assertIn("execution_on_skipped_job", self.audit_for(ann, 3001)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])
        self.assertEqual(ci_usage.report(ann)["total"]["runner_s"], 665 + 60)

    def test_gh_access_boundaries_and_http_error_parsing(self):
        for wf in ("..", "../other", "nested/workflow.yml"):
            with self.assertRaisesRegex(collect.CollectionError, "workflow filename"):
                collect.collect_gh("sample/public", self.after_raw["start"], self.after_raw["end"],
                                   ci_workflow=wf, runner=lambda *a, **kw: self.fail("unexpected API call"))
        for bad in ("../etc", "owner/..", "./repo", "owner/repo?foo=1", "owner/repo/extra", "noslash", ""):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(collect.CollectionError, "owner/name"):
                    collect.collect_gh(bad, "2025-02-01T00:00:00Z", "2025-02-01T01:00:00Z")

        for payload in ({"private": True, "visibility": "private"}, {}, {"visibility": "internal"}):
            with self.subTest(repo_meta=payload):
                def meta_runner(cmd, **kwargs):
                    self.assertEqual(cmd[:4], ["gh", "api", "-X", "GET"])
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

                with self.assertRaisesRegex(collect.CollectionError, "not confirmed public"):
                    collect.collect_gh("sample/private", "2025-02-01T00:00:00Z",
                                       "2025-02-01T01:00:00Z", runner=meta_runner)

        # In auto mode, HTTP 403 AND transport errors containing "404 ms" must fail closed (S5, S6).
        for err_msg, expected_pattern in (
            ("gh: Forbidden (HTTP 403)", "forbidden"),
            ("connection failed after 404 ms", "request failed"),
        ):
            with self.subTest(web_err=err_msg):
                def web_fail_runner(cmd, **kwargs):
                    ep = cmd[4]
                    if ep == "repos/sample/public":
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"private": False, "visibility": "public"}), stderr="")
                    if ep == "repos/sample/public/actions/workflows/ci.yml":
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": 457391709, "name": "CI"}), stderr="")
                    if ep.startswith("repos/sample/public/actions/workflows/457391709/runs"):
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"total_count": 0, "workflow_runs": []}), stderr="")
                    if ep == "repos/sample/public/actions/workflows/web.yml":
                        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=err_msg)
                    raise AssertionError(f"unexpected endpoint {ep}")

                with self.assertRaisesRegex(collect.CollectionError, expected_pattern):
                    collect.collect_gh("sample/public", "2025-02-01T00:00:00Z",
                                       "2025-02-01T01:00:00Z", regime="auto", runner=web_fail_runner)

        def missing_gh(cmd, **kwargs):
            raise FileNotFoundError("gh")

        with self.assertRaisesRegex(collect.CollectionError, "gh CLI not found"):
            collect.collect_gh("sample/public", "2025-02-01T00:00:00Z",
                               "2025-02-01T01:00:00Z", runner=missing_gh)

        secret_token = "example-redacted-secret-marker"
        for err_text, pattern in (
            (f"gh: Bad credentials (HTTP 401) token={secret_token}", "unauthenticated"),
            (f"gh: API rate limit exceeded (HTTP 403) {secret_token}", "rate limit"),
            (f"gh: Forbidden (HTTP 403) {secret_token}", "forbidden"),
            (f"gh: Not Found (HTTP 404) {secret_token}", "not found"),
        ):
            with self.subTest(pattern=pattern):
                def fail_runner(cmd, **kwargs):
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=err_text)

                with self.assertRaises(collect.CollectionError) as ctx:
                    collect.collect_gh("sample/public", "2025-02-01T00:00:00Z",
                                       "2025-02-01T01:00:00Z", runner=fail_runner)
                self.assertRegex(str(ctx.exception), pattern)
                self.assertNotIn(secret_token, str(ctx.exception))

    def test_pagination_requires_consistent_totals_and_counts(self):
        def missing_total_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"workflow_runs": [{"id": 1}]}), stderr=""
            )

        _, _, total, truncated = collect.paginate_list(
            "repos/sample/public/actions/workflows/1/runs", "workflow_runs",
            runner=missing_total_runner,
        )
        self.assertIsNone(total)
        self.assertTrue(truncated)

        def inconsistent_runner(cmd, **kwargs):
            if cmd[4].endswith("&page=1"):
                batch = [{"id": i} for i in range(1, 101)]
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"total_count": 150, "workflow_runs": batch}), stderr=""
                )
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"total_count": 101, "workflow_runs": [{"id": 101}]}), stderr=""
            )

        _, _, total, truncated = collect.paginate_list(
            "repos/sample/public/actions/workflows/1/runs", "workflow_runs",
            runner=inconsistent_runner,
        )
        self.assertIsNone(total)
        self.assertTrue(truncated)

    def test_conflicting_live_replay_rejected_identical_replay_counted_once(self):
        runs = [{"id": 3001, "run_attempt": 1}, {"id": 3001, "run_attempt": 2}]

        def replay(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"total_count": 1, "workflow_runs": runs}))

        with self.assertRaisesRegex(collect.CollectionError, "conflicting paginated record"):
            collect.paginate_list(CI_RUNS, "workflow_runs", runner=replay)
        runs[1]["run_attempt"] = 1
        items, _, _, truncated = collect.paginate_list(CI_RUNS, "workflow_runs", runner=replay)
        self.assertEqual(items, runs[:1])
        self.assertFalse(truncated)

    def test_push_competitors_outside_both_boundaries_prevent_verification(self):
        sha = "a" * 40
        for inside, event, outside in (
            ("02T00:00:00", "01T23:58:00", "01T23:56:00"),
            ("02T03:59:59", "02T04:01:59", "02T04:03:59"),
        ):
            run = dict(id=1, head_sha=sha, created_at=f"2025-02-{inside}Z",
                       event="push", head_branch="main")
            competitor = dict(run, id=2, created_at=f"2025-02-{outside}Z")
            responses = {
                "repos/sample/public": {"private": False},
                "repos/sample/public/actions/workflows/ci.yml": {"id": 457391709},
                REPORT: {"total_count": 1, "workflow_runs": [run]},
                CONTEXT: {"total_count": 2, "workflow_runs": [run, competitor]},
                "repos/sample/public/events?per_page=100&page=1": [
                    dict(id="e", type="PushEvent", created_at=f"2025-02-{event}Z",
                         payload=dict(ref="refs/heads/main", head=sha, before="b" * 40))],
                "repos/sample/public/actions/runs/1/attempts/1": run,
                "repos/sample/public/actions/runs/1/attempts/1/jobs?per_page=100&page=1":
                    {"total_count": 0, "jobs": []},
                "repos/sample/public/actions/workflows/web.yml": {"id": 2},
                REPORT.replace("457391709", "2"): {"total_count": 0, "workflow_runs": []},
            }

            def mock_runner(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(responses[cmd[4]]))

            with self.subTest(inside=inside):
                raw = collect.collect_gh("sample/public", self.after_raw["start"], self.after_raw["end"],
                                         regime="routed", runner=mock_runner)
                self.assertTrue(raw["complete"])
                self.assertEqual(len(raw["ci_runs"]), 1)
                self.assertFalse(raw["ci_runs"][0]["revision"]["push_range_verified"])

    def test_gh_push_event_handles_rewind_multi_commit_and_missing_files(self):
        # B1 & S3: Main advances A->B (src/lib.rs), resets to A, then pushes B+C (README.md).
        # PushEvent for C carries before=A (NOT historical B), so compare/A...C classifies as full.
        sha_a = "1" * 40
        sha_b = "2" * 40
        sha_c = "3" * 40
        run_obj = copy.deepcopy(self.after_raw["ci_runs"][2])  # full routed jobs
        run_obj["head_sha"] = sha_c
        raw_jobs = copy.deepcopy(run_obj["pages"][0]["jobs"])
        responses = {
            "repos/sample/public": {"private": False, "visibility": "public"},
            "repos/sample/public/actions/workflows/ci.yml": {"id": 457391709, "name": "CI"},
            "repos/sample/public/actions/workflows/457391709/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 3003, "run_attempt": 1, "event": "push", "head_branch": "main",
                    "head_sha": sha_c, "created_at": run_obj["requested_at"],
                    "pull_requests": [],
                }],
            },
            "repos/sample/public/events?per_page=100&page=1": [
                {"id": "ev1", "type": "PushEvent", "created_at": "2025-02-02T00:20:00Z",
                 "payload": {"ref": "refs/heads/main", "before": sha_a, "head": sha_b}},
                {"id": "ev2", "type": "PushEvent", "created_at": "2025-02-02T00:49:59Z",
                 "payload": {"ref": "refs/heads/main", "before": sha_a, "head": sha_c}},
            ],
            f"repos/sample/public/compare/{sha_a}...{sha_c}": {
                "status": "ahead",
                "merge_base_commit": {"sha": sha_a},
                "files": [
                    {"filename": "src/lib.rs", "status": "modified"},
                    {"filename": "README.md", "status": "modified"},
                ],
            },
            "repos/sample/public/actions/runs/3003/attempts/1": {
                "id": 3003, "name": "CI", "created_at": run_obj["requested_at"],
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/3003/attempts/1/jobs?per_page=100&page=1": {
                "total_count": len(raw_jobs), "jobs": raw_jobs,
            },
            "repos/sample/public/actions/workflows/web.yml": {"id": 466324692, "name": "Web"},
            "repos/sample/public/actions/workflows/466324692/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 0, "workflow_runs": [],
            },
        }

        def mock_runner(cmd, **kwargs):
            ep = REPORT if cmd[4] == CONTEXT else cmd[4]
            if ep not in responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gh: Not Found (HTTP 404)")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(responses[ep]), stderr="")

        raw = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        ann = collect.annotate_export(raw)
        self.assertEqual(ann["attempts"][0]["route"], "full")
        self.assertEqual(ann["attempts"][0]["change_class"], "full")
        self.assertFalse(ann["collector"]["runs"][0]["classifier_fallback"])
        self.assertEqual(ann["collector"]["runs"][0]["holdouts"], [])

        # B1 inverse: ONE PushEvent matching TWO distinct main push runs (10:00 and 10:01)
        # on same head SHA -> BOTH runs held out as unverified_push_range.
        responses["repos/sample/public/actions/workflows/457391709/runs"
                  "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1"] = {
            "total_count": 2,
            "workflow_runs": [
                {"id": 3003, "run_attempt": 1, "event": "push", "head_branch": "main",
                 "head_sha": sha_c, "created_at": "2025-02-02T00:50:00Z", "pull_requests": []},
                {"id": 3008, "run_attempt": 1, "event": "push", "head_branch": "main",
                 "head_sha": sha_c, "created_at": "2025-02-02T00:51:00Z", "pull_requests": []},
            ],
        }
        responses["repos/sample/public/actions/runs/3008/attempts/1"] = {
            "id": 3008, "name": "CI", "created_at": "2025-02-02T00:51:00Z",
            "status": "completed", "conclusion": "success",
        }
        raw_jobs_2 = copy.deepcopy(raw_jobs)
        for j in raw_jobs_2:
            j["id"] += 1000
        responses["repos/sample/public/actions/runs/3008/attempts/1/jobs?per_page=100&page=1"] = {
            "total_count": len(raw_jobs_2), "jobs": raw_jobs_2,
        }
        responses["repos/sample/public/events?per_page=100&page=1"] = [
            {"id": "ev2", "type": "PushEvent", "created_at": "2025-02-02T00:50:00Z",
             "payload": {"ref": "refs/heads/main", "before": sha_a, "head": sha_c}},
        ]
        raw_one_ev = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        ann_one_ev = collect.annotate_export(raw_one_ev)
        self.assertEqual(len(ann_one_ev["attempts"]), 2)
        for idx in (0, 1):
            self.assertIn("unverified_push_range", ann_one_ev["collector"]["runs"][idx]["holdouts"])
            self.assertIsNone(ann_one_ev["attempts"][idx]["workflow_version"])

        # Restore single-run response for remaining subtests.
        responses["repos/sample/public/actions/workflows/457391709/runs"
                  "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1"] = {
            "total_count": 1,
            "workflow_runs": [{
                "id": 3003, "run_attempt": 1, "event": "push", "head_branch": "main",
                "head_sha": sha_c, "created_at": run_obj["requested_at"],
                "pull_requests": [],
            }],
        }

        # Repeated PushEvents for same head SHA within matching window -> ambiguous -> held out (B1).
        responses["repos/sample/public/events?per_page=100&page=1"] = [
            {"id": "ev2", "type": "PushEvent", "created_at": "2025-02-02T00:49:55Z",
             "payload": {"ref": "refs/heads/main", "before": sha_a, "head": sha_c}},
            {"id": "ev3", "type": "PushEvent", "created_at": "2025-02-02T00:49:59Z",
             "payload": {"ref": "refs/heads/main", "before": sha_b, "head": sha_c}},
        ]
        raw_amb = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        ann_amb = collect.annotate_export(raw_amb)
        self.assertIn("unverified_push_range", ann_amb["collector"]["runs"][0]["holdouts"])
        self.assertIsNone(ann_amb["attempts"][0]["workflow_version"])

        # S3: Missing or null "files" in compare response must NOT become empty_diff fallback;
        # genuine empty [] list DOES produce empty_diff fallback.
        responses["repos/sample/public/events?per_page=100&page=1"] = [
            {"id": "ev2", "type": "PushEvent", "created_at": "2025-02-02T00:49:59Z",
             "payload": {"ref": "refs/heads/main", "before": sha_a, "head": sha_c}},
        ]
        for label, comp_payload, expect_holdout in (
            ("missing_files_key", {"status": "ahead", "merge_base_commit": {"sha": sha_a}}, "unverified_push_range"),
            ("null_files_key", {"status": "ahead", "merge_base_commit": {"sha": sha_a}, "files": None}, "unverified_push_range"),
            ("genuine_empty_files", {"status": "ahead", "merge_base_commit": {"sha": sha_a}, "files": []}, None),
        ):
            with self.subTest(compare_case=label):
                responses[f"repos/sample/public/compare/{sha_a}...{sha_c}"] = comp_payload
                raw_c = collect.collect_gh(
                    "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
                    regime="routed", runner=mock_runner,
                )
                ann_c = collect.annotate_export(raw_c)
                if expect_holdout is not None:
                    self.assertIn(expect_holdout, ann_c["collector"]["runs"][0]["holdouts"])
                    self.assertIsNone(ann_c["attempts"][0]["workflow_version"])
                else:
                    self.assertEqual(ann_c["collector"]["runs"][0]["holdouts"], [])
                    self.assertTrue(ann_c["collector"]["runs"][0]["classifier_fallback"])
                    self.assertEqual(ann_c["collector"]["runs"][0]["fallback_reason"], "empty_diff")

    def test_gh_live_pr_base_movement_and_snapshot_race_held_out(self):
        # B2: Live PR runs do not expose historical refs/pull/<n>/merge parents, so base
        # movement or same-count snapshot changes cannot misclassify a PR as editorial.
        run_obj = copy.deepcopy(self.after_raw["ci_runs"][0])
        run_obj["event"] = "pull_request"
        run_obj["pr"] = 77
        raw_jobs = copy.deepcopy(run_obj["pages"][0]["jobs"])
        responses = {
            "repos/sample/public": {"private": False, "visibility": "public"},
            "repos/sample/public/actions/workflows/ci.yml": {"id": 457391709, "name": "CI"},
            "repos/sample/public/actions/workflows/457391709/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 3077, "run_attempt": 1, "event": "pull_request",
                    "head_branch": "feat/moved-base", "head_sha": run_obj["head_sha"],
                    "created_at": run_obj["requested_at"],
                    "pull_requests": [{"number": 77}],
                }],
            },
            "repos/sample/public/pulls/77": {
                "number": 77, "state": "open", "merged_at": None, "changed_files": 1,
                "base": {"sha": "8" * 40}, "head": {"sha": run_obj["head_sha"]},
            },
            "repos/sample/public/actions/runs/3077/attempts/1": {
                "id": 3077, "name": "CI", "created_at": run_obj["requested_at"],
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/3077/attempts/1/jobs?per_page=100&page=1": {
                "total_count": len(raw_jobs), "jobs": raw_jobs,
            },
            "repos/sample/public/actions/workflows/web.yml": {"id": 466324692, "name": "Web"},
            "repos/sample/public/actions/workflows/466324692/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 0, "workflow_runs": [],
            },
        }

        def mock_runner(cmd, **kwargs):
            ep = cmd[4]
            if ep not in responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gh: Not Found (HTTP 404)")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(responses[ep]), stderr="")

        raw = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        ann = collect.annotate_export(raw)
        self.assertIn("unverified_pr_merge_snapshot", ann["collector"]["runs"][0]["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])
        self.assertEqual(ann["attempts"][0]["route"], "editorial")
        self.assertIsNone(ann["attempts"][0]["change_class"])

    def test_retry_execution_alone_or_equal_prior_finish_is_uncertain(self):
        listed = "2025-02-02T03:00:00Z"
        finished = "2025-02-02T03:50:00Z"
        started = "2025-02-02T04:05:00Z"
        prev = (ci_usage.timestamp(listed), None, ci_usage.timestamp(finished))
        stamp, uncertain = collect.resolve_attempt_requested_at(
            1, {"created_at": "2025-02-02T03:00:01Z"}, None, [], listed)
        self.assertEqual(stamp, listed)
        self.assertFalse(uncertain)
        for created in (None, finished, "2025-02-02T03:59:00Z"):
            with self.subTest(created=created):
                pages = [{"jobs": [{"started_at": started, "created_at": created}]}]
                stamp, uncertain = collect.resolve_attempt_requested_at(
                    2, {"created_at": listed}, prev, pages, listed)
                self.assertEqual(uncertain, created in (None, finished))
                self.assertEqual(stamp, started if uncertain else created)

    def test_gh_routed_window_discovers_standalone_web_and_retry_window_timestamps(self):
        # B3 & S5: Explicit routed window discovers standalone workflow_dispatch Web run (1600s),
        # AND a retry whose attempt-2 response retains attempt-1's created_at (00:10) while
        # starting at 05:00 is excluded from [00:00, 04:00) instead of leaking into the window.
        run_obj = copy.deepcopy(self.after_raw["ci_runs"][0])
        raw_jobs = copy.deepcopy(run_obj["pages"][0]["jobs"])
        web_jobs = self.standalone_jobs()
        parent_sha = "9" * 40
        responses = {
            "repos/sample/public": {"private": False, "visibility": "public"},
            "repos/sample/public/actions/workflows/ci.yml": {"id": 457391709, "name": "CI"},
            "repos/sample/public/actions/workflows/457391709/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 3001, "run_attempt": 2, "event": "push", "head_branch": "main",
                    "head_sha": run_obj["head_sha"], "created_at": run_obj["requested_at"],
                    "pull_requests": [],
                }],
            },
            "repos/sample/public/events?per_page=100&page=1": [
                {"id": "ev1", "type": "PushEvent", "created_at": "2025-02-02T00:09:59Z",
                 "payload": {"ref": "refs/heads/main", "before": parent_sha, "head": run_obj["head_sha"]}},
            ],
            f"repos/sample/public/compare/{parent_sha}...{run_obj['head_sha']}": {
                "status": "ahead",
                "merge_base_commit": {"sha": parent_sha},
                "files": [{"filename": "site/index.html", "status": "modified"}],
            },
            "repos/sample/public/actions/runs/3001/attempts/1": {
                "id": 3001, "name": "CI", "created_at": run_obj["requested_at"],
                "run_started_at": "2025-02-02T00:10:05Z",
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/3001/attempts/1/jobs?per_page=100&page=1": {
                "total_count": len(raw_jobs), "jobs": raw_jobs,
            },
            # S2: Attempt 2 retains BOTH attempt-1 created_at (00:10:00) AND run_started_at (00:10:05),
            # while its actual jobs are created at 05:00:00 (after window end 04:00:00).
            "repos/sample/public/actions/runs/3001/attempts/2": {
                "id": 3001, "name": "CI", "created_at": run_obj["requested_at"],
                "run_started_at": "2025-02-02T00:10:05Z",
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/3001/attempts/2/jobs?per_page=100&page=1": {
                "total_count": 1,
                "jobs": [{
                    "id": 300199, "name": "CI scope", "status": "completed", "conclusion": "success",
                    "created_at": "2025-02-02T05:00:00Z", "started_at": "2025-02-02T05:00:05Z",
                    "completed_at": "2025-02-02T05:05:05Z",
                }],
            },
            "repos/sample/public/actions/workflows/web.yml": {"id": 466324692, "name": "Web"},
            "repos/sample/public/actions/workflows/466324692/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 4001, "run_attempt": 1, "event": "workflow_dispatch",
                    "head_branch": "main", "head_sha": run_obj["head_sha"],
                    "created_at": "2025-02-02T01:00:00Z", "pull_requests": [],
                }],
            },
            "repos/sample/public/actions/runs/4001/attempts/1": {
                "id": 4001, "name": "Web", "created_at": "2025-02-02T01:00:00Z",
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/4001/attempts/1/jobs?per_page=100&page=1": {
                "total_count": 5, "jobs": web_jobs,
            },
        }

        def mock_runner(cmd, **kwargs):
            ep = REPORT if cmd[4] == CONTEXT else cmd[4]
            if ep not in responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gh: Not Found (HTTP 404)")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(responses[ep]), stderr="")

        raw = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        self.assertTrue(raw["complete"])
        # Attempt 2 resolved to 05:00:00Z (outside [00:00, 04:00)), so excluded from window totals.
        self.assertEqual(raw["ci_runs"][1]["requested_at"], "2025-02-02T05:00:00Z")
        ann = collect.annotate_export(raw)
        # Only CI attempt 1 (665s) + standalone Web run 4001 (1600s) appear in window totals.
        self.assertEqual(len(ann["attempts"]), 2)
        self.assertEqual(ci_usage.report(ann)["total"]["runner_s"], 665 + 1600)
        self.assertEqual(ann["collector"]["standalone_web_attempts"][0]["reason"], "standalone_routed_web_run")

        # Standalone work with contradictory timing remains visible and excluded.
        web_jobs[0]["started_at"] = "2025-02-02T00:59:59Z"
        inconsistent = collect.collect_gh(
            "sample/public", self.after_raw["start"], self.after_raw["end"],
            regime="routed", runner=mock_runner,
        )
        annotated = collect.annotate_export(inconsistent)
        comparison = ci_usage.compare(collect.annotate_export(self.before_raw), annotated)
        web_group = next(g for g in comparison["groups"] if g["workflow"] == "466324692"
                         and g["after"]["attempts"])
        self.assertIn("job predates request", web_group["after"]["attempts"][0]["excluded"])
        self.assertEqual(web_group["after"]["eligible"], 0)
        web_jobs[0].update(self.standalone_jobs()[0])

        # If attempt 2 has NO retry-specific timestamp > attempt 1, mark complete=False (S5).
        responses["repos/sample/public/actions/runs/3001/attempts/2"]["run_started_at"] = run_obj["requested_at"]
        responses["repos/sample/public/actions/runs/3001/attempts/2/jobs?per_page=100&page=1"] = {
            "total_count": 0, "jobs": [],
        }
        raw_unc = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        self.assertFalse(raw_unc["complete"])
        self.assertEqual(raw_unc["inventory_scope"], "created_in_window_only")

    def test_gh_retry_lookback_and_web_workflow_404_fallback_or_incomplete(self):
        # S3: Pre-window run created at 23:55 and retried at 00:15 is discovered when
        # retry_lookback_hours=1, and S4: renamed Web workflow resolved via /actions/workflows
        # OR missing/empty Web workflow forces complete=False & web_inventory_status="unavailable".
        web_jobs = self.standalone_jobs()
        responses = {
            "repos/sample/public": {"private": False, "visibility": "public"},
            "repos/sample/public/actions/workflows/ci.yml": {"id": 457391709, "name": "CI"},
            "repos/sample/public/actions/workflows/457391709/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 0, "workflow_runs": [],
            },
            "repos/sample/public/actions/workflows/457391709/runs"
            "?created=2025-02-01T23:00:00Z..2025-02-02T00:00:00Z&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 2995, "run_attempt": 2, "event": "push", "head_branch": "main",
                    "head_sha": "a" * 40, "created_at": "2025-02-01T23:55:00Z",
                    "updated_at": "2025-02-02T00:20:00Z", "pull_requests": [],
                }],
            },
            "repos/sample/public/actions/runs/2995/attempts/1": {
                "id": 2995, "name": "CI", "created_at": "2025-02-01T23:55:00Z",
                "run_started_at": "2025-02-01T23:55:05Z",
                "status": "completed", "conclusion": "failure",
            },
            "repos/sample/public/actions/runs/2995/attempts/1/jobs?per_page=100&page=1": {
                "total_count": 1,
                "jobs": [{
                    "id": 29951, "name": "CI scope", "status": "completed", "conclusion": "failure",
                    "created_at": "2025-02-01T23:55:00Z", "started_at": "2025-02-01T23:55:05Z",
                    "completed_at": "2025-02-01T23:56:00Z",
                }],
            },
            "repos/sample/public/actions/runs/2995/attempts/2": {
                "id": 2995, "name": "CI", "created_at": "2025-02-02T00:15:00Z",
                "run_started_at": "2025-02-02T00:15:05Z",
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/2995/attempts/2/jobs?per_page=100&page=1": {
                "total_count": 1,
                "jobs": [{
                    "id": 29952, "name": "CI scope", "status": "completed", "conclusion": "success",
                    "created_at": "2025-02-02T00:15:00Z", "started_at": "2025-02-02T00:15:05Z",
                    "completed_at": "2025-02-02T00:15:25Z",
                }],
            },
            # web.yml returns 404, so collector lists /actions/workflows and resolves historical "Web".
            "repos/sample/public/actions/workflows?per_page=100&page=1": {
                "total_count": 2,
                "workflows": [
                    {"id": 457391709, "name": "CI", "path": ".github/workflows/ci.yml"},
                    {"id": 466324692, "name": "Web", "path": ".github/workflows/legacy-web.yml"},
                ],
            },
            "repos/sample/public/actions/workflows/466324692/runs"
            "?created=2025-02-01T23:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 4002, "run_attempt": 1, "event": "workflow_dispatch",
                    "head_branch": "main", "head_sha": "a" * 40,
                    "created_at": "2025-02-02T01:00:00Z", "pull_requests": [],
                }],
            },
            "repos/sample/public/actions/runs/4002/attempts/1": {
                "id": 4002, "name": "Web", "created_at": "2025-02-02T01:00:00Z",
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/4002/attempts/1/jobs?per_page=100&page=1": {
                "total_count": 5, "jobs": web_jobs,
            },
        }

        def mock_runner(cmd, **kwargs):
            ep = cmd[4]
            if ep not in responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gh: Not Found (HTTP 404)")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(responses[ep]), stderr="")

        raw = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", retry_lookback_hours=1, runner=mock_runner,
        )
        self.assertTrue(raw["complete"])
        self.assertEqual(raw["inventory_scope"], "created_in_window_plus_1h_retry_lookback")
        self.assertEqual(raw["web_inventory_status"], "resolved")
        ann = collect.annotate_export(raw)
        # Retry 2995/2 (20s) + historical standalone Web run 4002 (1600s) both preserved!
        self.assertEqual(ci_usage.report(ann)["total"]["runner_s"], 20 + 1600)

        # S4: When Web workflow cannot be resolved (404 and absent from /actions/workflows)
        # OR --web-workflow "" is passed, complete MUST be False.
        responses["repos/sample/public/actions/workflows?per_page=100&page=1"] = {
            "total_count": 1,
            "workflows": [{"id": 457391709, "name": "CI", "path": ".github/workflows/ci.yml"}],
        }
        raw_missing_web = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        self.assertFalse(raw_missing_web["complete"])
        self.assertEqual(raw_missing_web["web_inventory_status"], "unavailable")

        raw_empty_web = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", web_workflow="", runner=mock_runner,
        )
        self.assertFalse(raw_empty_web["complete"])
        self.assertEqual(raw_empty_web["web_inventory_status"], "unavailable")

    def test_gh_workflow_dispatch_and_absent_runner_id_and_web_retries(self):
        run_obj = copy.deepcopy(self.after_raw["ci_runs"][3])  # workflow_dispatch
        raw_jobs = copy.deepcopy(run_obj["pages"][0]["jobs"])
        raw_jobs[1]["conclusion"] = "cancelled"
        raw_jobs[1]["started_at"] = "2025-02-02T01:20:25Z"
        raw_jobs[1]["completed_at"] = "2025-02-02T01:20:20Z"
        raw_jobs[1]["steps"] = []
        raw_jobs[1].pop("runner_id", None)
        responses = {
            "repos/sample/public": {"private": False, "visibility": "public"},
            "repos/sample/public/actions/workflows/ci.yml": {"id": 457391709, "name": "CI"},
            "repos/sample/public/actions/workflows/457391709/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 3004, "run_attempt": 1, "event": "workflow_dispatch", "head_branch": "main",
                    "head_sha": run_obj["head_sha"], "created_at": run_obj["requested_at"],
                    "pull_requests": [],
                }],
            },
            "repos/sample/public/actions/runs/3004/attempts/1": {
                "id": 3004, "name": "CI", "created_at": run_obj["requested_at"],
                "status": "completed", "conclusion": "cancelled",
            },
            "repos/sample/public/actions/runs/3004/attempts/1/jobs?per_page=100&page=1": {
                "total_count": len(raw_jobs), "jobs": raw_jobs,
            },
            "repos/sample/public/actions/workflows/web.yml": {"id": 466324692, "name": "Web"},
            "repos/sample/public/actions/workflows/466324692/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 0, "workflow_runs": [],
            },
        }

        def mock_runner(cmd, **kwargs):
            ep = cmd[4]
            if ep not in responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gh: Not Found (HTTP 404)")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(responses[ep]), stderr="")

        raw = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        self.assertNotIn("runner_id", raw["ci_runs"][0]["pages"][0]["jobs"][1])
        self.assertFalse(raw["ci_runs"][0]["revision"]["files_complete"])
        ann = collect.annotate_export(raw)
        self.assertNotIn("never_started", ann["attempts"][0]["pages"][0]["jobs"][1])
        self.assertTrue(ann["collector"]["runs"][0]["classifier_fallback"])
        self.assertEqual(ann["collector"]["runs"][0]["fallback_reason"], "event:workflow_dispatch")
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        # Live baseline collector fetches all Web attempts (attempt 1 and attempt 2 retry).
        b_ci = self.before_raw["ci_runs"][0]
        b_web = self.before_raw["web_runs"][0]
        w_start = "2025-01-31T23:55:00Z"
        w_end = "2025-02-01T04:05:00Z"
        b_responses = {
            "repos/sample/public": {"private": False, "visibility": "public"},
            "repos/sample/public/actions/workflows/ci.yml": {"id": 457391709, "name": "CI"},
            "repos/sample/public/actions/workflows/web.yml": {"id": 466324692, "name": "Web"},
            "repos/sample/public/actions/workflows/457391709/runs"
            "?created=2025-02-01T00:00:00Z..2025-02-01T04:00:00Z&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 1001, "run_attempt": 1, "event": "push", "head_branch": "main",
                    "head_sha": b_ci["head_sha"], "created_at": b_ci["requested_at"],
                    "pull_requests": [],
                }],
            },
            "repos/sample/public/events?per_page=100&page=1": [
                {"id": "evb1", "type": "PushEvent", "created_at": "2025-02-01T00:09:59Z",
                 "payload": {"ref": "refs/heads/main", "before": b_ci["revision"]["base_sha"], "head": b_ci["head_sha"]}},
            ],
            f"repos/sample/public/compare/{b_ci['revision']['base_sha']}...{b_ci['head_sha']}": {
                "status": "ahead",
                "merge_base_commit": {"sha": b_ci["revision"]["base_sha"]},
                "files": b_ci["revision"]["files"],
            },
            "repos/sample/public/actions/runs/1001/attempts/1": {
                "id": 1001, "name": "CI", "created_at": b_ci["requested_at"],
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/1001/attempts/1/jobs?per_page=100&page=1": {
                "total_count": 7, "jobs": b_ci["pages"][0]["jobs"],
            },
            f"repos/sample/public/actions/workflows/466324692/runs"
            f"?created={w_start}..{w_end}&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 2001, "run_attempt": 2, "event": "push", "head_branch": "main",
                    "head_sha": b_web["head_sha"], "created_at": b_web["requested_at"],
                    "pull_requests": [],
                }],
            },
            "repos/sample/public/actions/runs/2001/attempts/1": {
                "id": 2001, "name": "Web", "created_at": b_web["requested_at"],
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/2001/attempts/1/jobs?per_page=100&page=1": {
                "total_count": 5, "jobs": b_web["pages"][0]["jobs"],
            },
            "repos/sample/public/actions/runs/2001/attempts/2": {
                "id": 2001, "name": "Web", "created_at": "2025-02-01T00:25:00Z",
                "status": "completed", "conclusion": "cancelled",
            },
            "repos/sample/public/actions/runs/2001/attempts/2/jobs?per_page=100&page=1": {
                "total_count": 1,
                "jobs": [{
                    "id": 200199, "name": "web (checks)", "status": "completed",
                    "conclusion": "cancelled", "created_at": "2025-02-01T00:25:00Z",
                    "started_at": "2025-02-01T00:25:10Z", "completed_at": "2025-02-01T00:26:40Z",
                }],
            },
        }

        def baseline_runner(cmd, **kwargs):
            ep = cmd[4]
            if ep == (CI_RUNS + "2025-01-31T23:56:00Z..2025-02-01T04:04:00Z"
                      "&event=push&branch=main&per_page=100&page=1"):
                ep = CI_RUNS + "2025-02-01T00:00:00Z..2025-02-01T04:00:00Z&per_page=100&page=1"
            if ep not in b_responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gh: Not Found (HTTP 404)")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(b_responses[ep]), stderr="")

        raw_b = collect.collect_gh(
            "sample/public", "2025-02-01T00:00:00Z", "2025-02-01T04:00:00Z",
            regime="baseline", runner=baseline_runner,
        )
        self.assertEqual([w["run_attempt"] for w in raw_b["web_runs"]], [1, 2])
        ann_b = collect.annotate_export(raw_b)
        rep_b = ci_usage.report(ann_b)
        self.assertEqual(rep_b["total"]["runner_s"], 3440 + 90)
        self.assertEqual(rep_b["total"]["cancelled_unknown_s"], 90)

    def test_gh_collector_read_only_get_and_strips_private_fields(self):
        calls = []
        run_obj = self.after_raw["ci_runs"][0]
        raw_jobs = copy.deepcopy(run_obj["pages"][0]["jobs"])
        for j in raw_jobs:
            j["runner_name"] = "private-runner-host"
        parent_sha = "9" * 40
        responses = {
            "repos/sample/public": {"private": False, "visibility": "public"},
            "repos/sample/public/actions/workflows/ci.yml": {
                "id": 457391709, "name": "CI", "path": ".github/workflows/ci.yml",
            },
            "repos/sample/public/actions/workflows/457391709/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 3001, "run_attempt": 1, "event": "push", "head_branch": "main",
                    "head_sha": run_obj["head_sha"], "created_at": run_obj["requested_at"],
                    "display_title": "SECRET TITLE SHOULD NOT BE STORED",
                    "actor": {"login": "operator-handle"},
                    "pull_requests": [],
                }],
            },
            "repos/sample/public/events?per_page=100&page=1": [
                {"id": "ev1", "type": "PushEvent", "created_at": "2025-02-02T00:09:59Z",
                 "actor": {"login": "operator-handle"},
                 "payload": {"ref": "refs/heads/main", "before": parent_sha, "head": run_obj["head_sha"]}},
            ],
            f"repos/sample/public/compare/{parent_sha}...{run_obj['head_sha']}": {
                "status": "ahead",
                "merge_base_commit": {"sha": parent_sha},
                "commits": [{"commit": {"message": "SECRET MESSAGE", "author": {"email": "a@b.invalid"}}}],
                "files": [{"filename": "site/index.html", "status": "modified"}],
            },
            "repos/sample/public/actions/runs/3001/attempts/1": {
                "id": 3001, "name": "CI", "created_at": run_obj["requested_at"],
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/3001/attempts/1/jobs?per_page=100&page=1": {
                "total_count": len(raw_jobs), "jobs": raw_jobs,
            },
            "repos/sample/public/actions/workflows/web.yml": {"id": 466324692, "name": "Web"},
            "repos/sample/public/actions/workflows/466324692/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 0, "workflow_runs": [],
            },
        }

        def mock_runner(cmd, **kwargs):
            self.assertEqual(cmd[:4], ["gh", "api", "-X", "GET"])
            endpoint = REPORT if cmd[4] == CONTEXT else cmd[4]
            calls.append(endpoint)
            if endpoint not in responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gh: Not Found (HTTP 404)")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(responses[endpoint]), stderr="")

        raw = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        serialized = json.dumps(raw)
        self.assertNotIn("SECRET TITLE", serialized)
        self.assertNotIn("SECRET MESSAGE", serialized)
        self.assertNotIn("operator-handle", serialized)
        self.assertNotIn("private-runner-host", serialized)
        self.assertTrue(raw["complete"])
        self.assertFalse(raw["synthetic"])
        ann = collect.annotate_export(raw)
        self.assertEqual(ann["attempts"][0]["route"], "editorial")
        self.assertEqual(ann["attempts"][0]["change_class"], "editorial")
        self.assertGreaterEqual(len(calls), 7)

    def test_offline_cli_saved_and_piped_to_ci_usage(self):
        home = Path(os.environ["HOME"])
        out_dir = home / "annotated"
        cmd = [sys.executable, str(HERE / "collect.py"), "--saved-compare",
               str(RAW_BEFORE), str(RAW_AFTER), "--emit-dir", str(out_dir)]
        output = subprocess.check_output(cmd, cwd=home, text=True)
        self.assertIn("Synthetic fixture data", output)
        self.assertIn("gross runner 2790.00", output)
        self.assertIn("end-to-end wait savings to required checks per run (s): -60.00", output)
        self.assertIn("net -25.00", output)
        self.assertIn("fallback=event:workflow_dispatch", output)
        self.assertIn("cancelled_matrix=3/5", output)

        ci_out = subprocess.check_output(
            [sys.executable, str(HERE / "ci_usage.py"), "--compare",
             str(out_dir / "before.json"), str(out_dir / "after.json")],
            cwd=home, text=True,
        )
        self.assertIn("Synthetic fixture data", ci_out)
        self.assertIn("gross runner 2790.00", ci_out)
        self.assertIn("end-to-end wait savings to required checks per run (s): -60.00", ci_out)
        self.assertIn("Savings unavailable: no comparable completed runs.", ci_out)

        min_out = subprocess.check_output(
            [sys.executable, str(HERE / "ci_usage.py"), "--compare",
             str(out_dir / "before.json"), str(out_dir / "after.json"),
             "--min-samples", "2"],
            cwd=home, text=True,
        )
        self.assertIn("insufficient comparable samples (before 1, after 1, minimum 2)", min_out)

        saved_json = subprocess.check_output(
            [sys.executable, str(HERE / "collect.py"), "--saved", str(RAW_AFTER)],
            cwd=home, text=True,
        )
        parsed = json.loads(saved_json)
        self.assertEqual(len(parsed["attempts"]), 7)

        cmp_json = json.loads(subprocess.check_output(
            [sys.executable, str(HERE / "collect.py"), "--saved-compare",
             str(RAW_BEFORE), str(RAW_AFTER), "--json"],
            cwd=home, text=True,
        ))
        self.assertTrue(cmp_json["synthetic"])
        self.assertTrue(cmp_json["comparison"]["synthetic"])
        self.assertEqual(len(cmp_json["collector"]["after"]["runs"]), 7)
