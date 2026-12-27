import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ci_usage
import collect


HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
RAW_BEFORE = FIXTURES / "raw_before.json"
RAW_AFTER = FIXTURES / "raw_after.json"


class CollectTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        self.before_raw = json.loads(RAW_BEFORE.read_text(encoding="utf-8"))
        self.after_raw = json.loads(RAW_AFTER.read_text(encoding="utf-8"))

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
        # Removing previous_filename from a status="renamed" record must NOT yield editorial.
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
        stale["ref"] = "refs/pull/99/merge"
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

    def test_revision_identity_binding_and_merge_parent_validation(self):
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

        # 3. Mismatched PR number and mismatched second merge parent held out.
        raw = copy.deepcopy(self.after_raw)
        pr_run = copy.deepcopy(raw["ci_runs"][4])  # PR 55
        pr_run["revision"]["pr"] = 999
        raw["ci_runs"] = [pr_run]
        ann = collect.annotate_export(raw)
        self.assertIn("mismatched_revision_pr", self.audit_for(ann, 3005)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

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

    def test_job_ownership_validation_rejects_foreign_jobs(self):
        # Routed CI job with mismatched run_id, run_attempt, or head_sha.
        for field, bad_value in (("run_id", 9999), ("run_attempt", 2),
                                 ("head_sha", "0" * 40)):
            with self.subTest(scope="routed", field=field):
                raw = copy.deepcopy(self.after_raw)
                raw["ci_runs"][0]["pages"][0]["jobs"][1][field] = bad_value
                with self.assertRaisesRegex(collect.CollectionError, "does not belong"):
                    collect.annotate_export(raw)

        # Baseline Web job with mismatched run_id, run_attempt, or head_sha.
        for field, bad_value in (("run_id", 9999), ("run_attempt", 2),
                                 ("head_sha", "0" * 40)):
            with self.subTest(scope="baseline_web", field=field):
                raw = copy.deepcopy(self.before_raw)
                raw["web_runs"][0]["pages"][0]["jobs"][0][field] = bad_value
                with self.assertRaisesRegex(collect.CollectionError, "does not belong"):
                    collect.annotate_export(raw)

    def test_unpaired_and_retried_web_execution_preserved_in_observed_totals(self):
        # 1. Remove CI run 1001 while keeping Web run 2001 (1600s execution).
        raw = copy.deepcopy(self.before_raw)
        raw["ci_runs"] = [r for r in raw["ci_runs"] if r["run_id"] != 1001]
        ann = collect.annotate_export(raw)
        self.assertEqual(ann["collector"]["unpaired_web_runs"], [2001])
        # Total observed runner seconds must include Web run 2001's 1600s.
        rep = ci_usage.report(ann)
        self.assertEqual(rep["total"]["runner_s"], 3440 + 3440 + 1840 + 1600)
        comp = ci_usage.compare(ann, collect.annotate_export(self.after_raw))
        web_group = next(g for g in comp["groups"] if g["workflow"] == "466324692")
        self.assertEqual(web_group["before"]["eligible"], 0)
        self.assertEqual(web_group["before"]["runner_s"], 1600)

        # 2. Add Web retry (run 2001 attempt 2) with a cancelled 90s job.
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
        # Paired attempt 1 remains eligible for editorial.
        editorial = self.group_for(comp, "editorial", "editorial")
        self.assertEqual(editorial["before"]["eligible"], 1)
        # Attempt 2's 90s cancelled execution is preserved in observed totals outside means.
        web_group = next(g for g in comp["groups"] if g["workflow"] == "466324692")
        self.assertEqual(web_group["before"]["eligible"], 0)
        self.assertEqual(web_group["before"]["runner_s"], 90)
        self.assertEqual(web_group["before"]["cancelled_s"], 90)
        self.assertEqual(web_group["before"]["cancelled_jobs"], 1)

    def test_baseline_window_boundary_checked_before_merging_web(self):
        # 1. Web requested at exact end boundary (excluded from half-open [start, end)).
        raw = copy.deepcopy(self.before_raw)
        raw["end"] = "2025-02-01T00:10:01Z"
        raw["web_runs"][0]["requested_at"] = "2025-02-01T00:10:01Z"
        ann = collect.annotate_export(raw)
        audit = self.audit_for(ann, 1001)
        self.assertIn("window_boundary_pair", audit["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])
        # Out-of-window Web execution (1600s) must NOT enter this window's totals.
        self.assertEqual(ci_usage.report(ann)["total"]["runner_s"], 1840)

        # 2. Web requested before start boundary.
        raw = copy.deepcopy(self.before_raw)
        raw["start"] = "2025-02-01T00:10:00Z"
        raw["web_runs"][0]["requested_at"] = "2025-02-01T00:09:59Z"
        ann = collect.annotate_export(raw)
        self.assertIn("window_boundary_pair", self.audit_for(ann, 1001)["holdouts"])
        self.assertEqual(len(ann["attempts"][0]["pages"][0]["jobs"]), 7)

    def test_baseline_validates_ci_and_web_inventories_independently(self):
        # Add a duplicate CI job (cargo-deny) to Web run 2001 with new ID and total_count=6.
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
        run = copy.deepcopy(self.after_raw["ci_runs"][0])  # editorial jobs
        run["revision"]["files"] = [{"filename": "src/lib.rs", "status": "modified"}]
        self.after_raw["ci_runs"] = [run]
        annotated = collect.annotate_export(self.after_raw)
        audit = self.audit_for(annotated, 3001)
        self.assertIn("observed_route_contradicts_revision", audit["holdouts"])
        self.assertIsNone(annotated["attempts"][0]["workflow_version"])
        self.assertIsNone(annotated["attempts"][0]["route"])

    def test_mixed_regime_window_in_auto_mode_holds_all_out(self):
        self.after_raw["regime"] = "auto"
        annotated = collect.annotate_export(self.after_raw)
        self.assertEqual(annotated["collector"]["effective_regime"], "mixed")
        for attempt in annotated["attempts"]:
            self.assertIsNone(attempt["workflow_version"])
        for entry in annotated["collector"]["runs"]:
            self.assertIn("mixed_regime_window", entry["holdouts"])

    def test_missing_or_truncated_or_stale_revision_held_out(self):
        sha = self.after_raw["ci_runs"][0]["head_sha"]
        cases = [
            ("missing", None, "missing_or_partial_revision"),
            ("incomplete", {"head_sha": sha, "files": [{"filename": "README.md"}],
                            "files_complete": False, "push_range_verified": True},
             "missing_or_partial_revision"),
            ("truncated", {"head_sha": sha, "files": [{"filename": "README.md"}],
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
        pr_run = copy.deepcopy(raw["ci_runs"][0])
        pr_run["event"] = "pull_request"
        pr_run["revision"]["pr_head_sha"] = "0" * 40
        raw["ci_runs"] = [pr_run]
        ann = collect.annotate_export(raw)
        self.assertIn("stale_pr_head", ann["collector"]["runs"][0]["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

    def test_baseline_companion_web_run_edge_cases_held_out(self):
        # 1. Ambiguous (2) companion Web runs.
        raw = copy.deepcopy(self.before_raw)
        dup_web = copy.deepcopy(raw["web_runs"][0])
        dup_web["run_id"] = 2999
        raw["web_runs"].append(dup_web)
        ann = collect.annotate_export(raw)
        self.assertIn("ambiguous_companion_web_run", self.audit_for(ann, 1001)["holdouts"])
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        # 2. Failed or unknown-status companion Web run stays visible in its cohort
        # while ci_usage excludes it from eligible means.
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

        # 3. Renamed Web job in baseline held out.
        raw = copy.deepcopy(self.before_raw)
        raw["web_runs"][0]["pages"][0]["jobs"][0]["name"] = "web (legacy combined)"
        ann = collect.annotate_export(raw)
        audit = self.audit_for(ann, 1001)
        self.assertIn("renamed_or_unknown_jobs", audit["holdouts"])
        self.assertIn("web (legacy combined)", audit["unexpected_jobs"])

        # 4. Only run_attempt == 2 present for companion Web run.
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

    def test_gh_access_boundaries_and_missing_data_diagnostics(self):
        for bad in ("../etc", "owner/..", "./repo", "owner/repo?foo=1", "owner/repo/extra", "noslash", ""):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(collect.CollectionError, "owner/name"):
                    collect.collect_gh(bad, "2025-02-01T00:00:00Z", "2025-02-01T01:00:00Z")

        # Refuse private AND unconfirmed ({}) repo visibility by default.
        for payload in ({"private": True, "visibility": "private"}, {}, {"visibility": "internal"}):
            with self.subTest(repo_meta=payload):
                def meta_runner(cmd, **kwargs):
                    self.assertEqual(cmd[:4], ["gh", "api", "-X", "GET"])
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

                with self.assertRaisesRegex(collect.CollectionError, "not confirmed public"):
                    collect.collect_gh("sample/private", "2025-02-01T00:00:00Z",
                                       "2025-02-01T01:00:00Z", runner=meta_runner)

        # In auto mode, HTTP 403 on Web workflow discovery MUST fail closed (not complete=True).
        def forbidden_web_runner(cmd, **kwargs):
            ep = cmd[4]
            if ep == "repos/sample/public":
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"private": False, "visibility": "public"}), stderr="")
            if ep == "repos/sample/public/actions/workflows/ci.yml":
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"id": 457391709, "name": "CI"}), stderr="")
            if ep.startswith("repos/sample/public/actions/workflows/457391709/runs"):
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"total_count": 0, "workflow_runs": []}), stderr="")
            if ep == "repos/sample/public/actions/workflows/web.yml":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 403 forbidden")
            raise AssertionError(f"unexpected endpoint {ep}")

        with self.assertRaisesRegex(collect.CollectionError, "forbidden"):
            collect.collect_gh("sample/public", "2025-02-01T00:00:00Z",
                               "2025-02-01T01:00:00Z", regime="auto", runner=forbidden_web_runner)

        def missing_gh(cmd, **kwargs):
            raise FileNotFoundError("gh")

        with self.assertRaisesRegex(collect.CollectionError, "gh CLI not found"):
            collect.collect_gh("sample/public", "2025-02-01T00:00:00Z",
                               "2025-02-01T01:00:00Z", runner=missing_gh)

        secret_token = "example-redacted-secret-marker"
        for err_text, pattern in (
            (f"HTTP 401 authentication failed token={secret_token}", "unauthenticated"),
            (f"HTTP 403 API rate limit exceeded {secret_token}", "rate limit"),
            (f"HTTP 403 forbidden {secret_token}", "forbidden"),
            (f"HTTP 404 Not Found {secret_token}", "not found"),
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
        # 1. Missing total_count must mark inventory truncated (incomplete).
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

        # 2. Inconsistent total_count across pages (150 on page 1, 101 on page 2) -> truncated.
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

    def test_gh_multi_commit_push_and_unverified_push_range(self):
        # Push contains Commit A (src/lib.rs, parent=base_tip) + Commit B (README.md, parent=A).
        # Only base_tip and Commit B have push workflow runs on main.
        base_tip = "1" * 40
        commit_a = "2" * 40
        commit_b = "3" * 40
        run_obj = copy.deepcopy(self.after_raw["ci_runs"][2])  # full routed jobs
        run_obj["head_sha"] = commit_b
        raw_jobs = copy.deepcopy(run_obj["pages"][0]["jobs"])
        responses = {
            "repos/sample/public": {"private": False, "visibility": "public"},
            "repos/sample/public/actions/workflows/ci.yml": {"id": 457391709, "name": "CI"},
            "repos/sample/public/actions/workflows/457391709/runs"
            "?created=2025-02-02T00:00:00Z..2025-02-02T04:00:00Z&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{
                    "id": 3003, "run_attempt": 1, "event": "push", "head_branch": "main",
                    "head_sha": commit_b, "created_at": run_obj["requested_at"],
                    "pull_requests": [],
                }],
            },
            f"repos/sample/public/commits/{commit_b}": {
                "parents": [{"sha": commit_a}],
                "files": [{"filename": "README.md", "status": "modified"}],
            },
            f"repos/sample/public/commits/{commit_a}": {
                "parents": [{"sha": base_tip}],
                "files": [{"filename": "src/lib.rs", "status": "modified"}],
            },
            f"repos/sample/public/actions/workflows/457391709/runs"
            f"?head_sha={commit_a}&event=push&branch=main&per_page=100&page=1": {
                "total_count": 0, "workflow_runs": [],
            },
            f"repos/sample/public/actions/workflows/457391709/runs"
            f"?head_sha={base_tip}&event=push&branch=main&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{"id": 2900, "created_at": "2025-02-02T00:01:00Z"}],
            },
            f"repos/sample/public/compare/{base_tip}...{commit_b}": {
                "status": "ahead",
                "merge_base_commit": {"sha": base_tip},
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
        }

        def mock_runner(cmd, **kwargs):
            ep = cmd[4]
            if ep not in responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 404")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(responses[ep]), stderr="")

        raw = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        ann = collect.annotate_export(raw)
        # Must classify as genuine full/full via compare(), NOT editorial or fallback.
        self.assertEqual(ann["attempts"][0]["route"], "full")
        self.assertEqual(ann["attempts"][0]["change_class"], "full")
        self.assertFalse(ann["collector"]["runs"][0]["classifier_fallback"])
        self.assertEqual(ann["collector"]["runs"][0]["holdouts"], [])

        # If prior push tip cannot be established, hold the run out as unverified_push_range.
        responses[
            f"repos/sample/public/actions/workflows/457391709/runs"
            f"?head_sha={base_tip}&event=push&branch=main&per_page=100&page=1"
        ] = {"total_count": 0, "workflow_runs": []}
        raw_unverified = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        ann_unverified = collect.annotate_export(raw_unverified)
        self.assertIn("unverified_push_range", ann_unverified["collector"]["runs"][0]["holdouts"])
        self.assertIsNone(ann_unverified["attempts"][0]["workflow_version"])

    def test_gh_workflow_dispatch_and_absent_runner_id_and_web_retries(self):
        # 1. workflow_dispatch must NOT fabricate files_complete=True, and absent runner_id
        # on a cancelled job with empty steps must NOT synthesize never_started=True.
        run_obj = copy.deepcopy(self.after_raw["ci_runs"][3])  # workflow_dispatch
        raw_jobs = copy.deepcopy(run_obj["pages"][0]["jobs"])
        # Cancelled job with empty steps, reversed timestamps, and NO runner_id key.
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
        }

        def mock_runner(cmd, **kwargs):
            ep = cmd[4]
            if ep not in responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 404")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(responses[ep]), stderr="")

        raw = collect.collect_gh(
            "sample/public", "2025-02-02T00:00:00Z", "2025-02-02T04:00:00Z",
            regime="routed", runner=mock_runner,
        )
        # No fabricated runner_id key, no fabricated files_complete=True.
        self.assertNotIn("runner_id", raw["ci_runs"][0]["pages"][0]["jobs"][1])
        self.assertFalse(raw["ci_runs"][0]["revision"]["files_complete"])
        ann = collect.annotate_export(raw)
        self.assertNotIn("never_started", ann["attempts"][0]["pages"][0]["jobs"][1])
        self.assertTrue(ann["collector"]["runs"][0]["classifier_fallback"])
        self.assertEqual(ann["collector"]["runs"][0]["fallback_reason"], "event:workflow_dispatch")
        self.assertIsNone(ann["attempts"][0]["workflow_version"])

        # 2. Live baseline collector fetches all Web attempts (attempt 1 and attempt 2 retry).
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
            f"repos/sample/public/commits/{b_ci['head_sha']}": {
                "parents": [{"sha": b_ci["revision"]["base_sha"]}],
                "files": b_ci["revision"]["files"],
            },
            f"repos/sample/public/actions/workflows/457391709/runs"
            f"?head_sha={b_ci['revision']['base_sha']}&event=push&branch=main&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{"id": 999, "created_at": "2025-02-01T00:01:00Z"}],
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
            if ep not in b_responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 404")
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
            f"repos/sample/public/commits/{run_obj['head_sha']}": {
                "parents": [{"sha": parent_sha}],
                "commit": {"message": "SECRET MESSAGE", "author": {"email": "a@b.invalid"}},
                "files": [{"filename": "site/index.html", "status": "modified"}],
            },
            f"repos/sample/public/actions/workflows/457391709/runs"
            f"?head_sha={parent_sha}&event=push&branch=main&per_page=100&page=1": {
                "total_count": 1,
                "workflow_runs": [{"id": 2999, "created_at": "2025-02-02T00:01:00Z"}],
            },
            "repos/sample/public/actions/runs/3001/attempts/1": {
                "id": 3001, "name": "CI", "created_at": run_obj["requested_at"],
                "status": "completed", "conclusion": "success",
            },
            "repos/sample/public/actions/runs/3001/attempts/1/jobs?per_page=100&page=1": {
                "total_count": len(raw_jobs), "jobs": raw_jobs,
            },
        }

        def mock_runner(cmd, **kwargs):
            self.assertEqual(cmd[:4], ["gh", "api", "-X", "GET"])
            endpoint = cmd[4]
            calls.append(endpoint)
            if endpoint not in responses:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 404")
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
        self.assertEqual(len(calls), 7)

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

        # Standalone ci_usage.py --compare MUST preserve the synthetic warning too (N1).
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
