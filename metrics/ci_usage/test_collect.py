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
        # Reversed-second unstarted skipped job normalized without losing eligibility.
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
        # Run 1003 has title "docs: misleading..." and renamed src/old.rs -> site/moved.html.
        # Run 3001 has title "feat: rewrite compiler..." and changed site/index.html + README.md.
        before, after, _ = self.compare_raw()
        self.assertEqual(self.audit_for(before, 1003)["revision_route"], "full")
        self.assertEqual(self.audit_for(after, 3001)["revision_route"], "editorial")
        # Changing title has zero effect on output.
        self.after_raw["ci_runs"][0]["title"] = "completely different title"
        after_again = collect.annotate_export(self.after_raw)
        self.assertEqual(after, after_again)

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
        # Silent fallback: push to main with editorial paths, but observed jobs ran full.
        run = copy.deepcopy(self.after_raw["ci_runs"][2])  # full jobs
        run["run_id"] = 3099
        run["revision"]["files"] = [{"filename": "docs/GUIDE.md", "status": "modified"}]
        # Stale PR base fallback: merge_parents[0] != base_sha.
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

    def test_skip_reasons_distinguish_dependency_and_classifier_failures(self):
        # 1. rust fails -> demo skipped => dependency_failed_or_cancelled (not scoped_skip).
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

        # 2. CI scope fails -> downstream jobs skipped => classifier_not_successful.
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

        # 3. Mixed/unexpected skip: cargo-deny skipped on an editorial run.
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
        # Contains routed runs (3001..3006) AND baseline run (3007).
        annotated = collect.annotate_export(self.after_raw)
        self.assertEqual(annotated["collector"]["effective_regime"], "mixed")
        for attempt in annotated["attempts"]:
            self.assertIsNone(attempt["workflow_version"])
        for entry in annotated["collector"]["runs"]:
            self.assertIn("mixed_regime_window", entry["holdouts"])

    def test_missing_or_truncated_or_stale_revision_held_out(self):
        cases = [
            ("missing", None, "missing_or_partial_revision"),
            ("incomplete", {"files": [{"filename": "README.md"}], "files_complete": False},
             "missing_or_partial_revision"),
            ("truncated", {"files": [{"filename": "README.md"}], "changed_files": 2,
                           "files_complete": True}, "truncated_revision_files"),
            ("push_ambiguous", {"files": [{"filename": "README.md"}], "files_complete": True,
                                "push_range_ambiguous": True}, "partial_push_range"),
        ]
        for label, rev, expected_holdout in cases:
            with self.subTest(case=label):
                raw = copy.deepcopy(self.after_raw)
                raw["ci_runs"] = [copy.deepcopy(raw["ci_runs"][0])]
                raw["ci_runs"][0]["revision"] = rev
                ann = collect.annotate_export(raw)
                self.assertIn(expected_holdout, ann["collector"]["runs"][0]["holdouts"])
                self.assertIsNone(ann["attempts"][0]["workflow_version"])

        # Stale PR head SHA mismatch.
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

        # 2. Failed or unknown-status companion Web run keeps runner time visible
        # in its cohort while ci_usage excludes it from eligible means.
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

        # 3. Renamed Web job in baseline (pre-shard web.yml) held out.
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
        # Reversed timestamps WITH a real runner_id should NOT be normalized away.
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
        # Reject invalid repository strings (path traversal / query injection).
        for bad in ("../etc", "owner/..", "./repo", "owner/repo?foo=1", "owner/repo/extra", "noslash", ""):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(collect.CollectionError, "owner/name"):
                    collect.collect_gh(bad, "2025-02-01T00:00:00Z", "2025-02-01T01:00:00Z")

        # Refuse private repo by default.
        def private_runner(cmd, **kwargs):
            self.assertEqual(cmd[:4], ["gh", "api", "-X", "GET"])
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"private": True, "visibility": "private"}), stderr=""
            )

        with self.assertRaisesRegex(collect.CollectionError, "not public"):
            collect.collect_gh("sample/private", "2025-02-01T00:00:00Z",
                               "2025-02-01T01:00:00Z", runner=private_runner)

        # Missing gh binary -> explicit missing-data error, never 0 runs.
        def missing_gh(cmd, **kwargs):
            raise FileNotFoundError("gh")

        with self.assertRaisesRegex(collect.CollectionError, "gh CLI not found"):
            collect.collect_gh("sample/public", "2025-02-01T00:00:00Z",
                               "2025-02-01T01:00:00Z", runner=missing_gh)

        # 401/403/404 errors never echo secret tokens from stderr.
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

    def test_gh_collector_read_only_get_and_strips_private_fields(self):
        calls = []
        run_obj = self.after_raw["ci_runs"][0]
        raw_jobs = copy.deepcopy(run_obj["pages"][0]["jobs"])
        for j in raw_jobs:
            j["runner_name"] = "private-runner-host"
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
                "parents": [{"sha": "9" * 40}],
                "commit": {"message": "SECRET MESSAGE", "author": {"email": "a@b.invalid"}},
                "files": [{"filename": "site/index.html", "status": "modified"}],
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
        self.assertEqual(len(calls), 6)

    def test_offline_cli_saved_and_piped_to_ci_usage(self):
        home = Path(os.environ["HOME"])
        out_dir = home / "annotated"
        # 1. --saved-compare writes annotated #180 files and prints clear labels.
        cmd = [sys.executable, str(HERE / "collect.py"), "--saved-compare",
               str(RAW_BEFORE), str(RAW_AFTER), "--emit-dir", str(out_dir)]
        output = subprocess.check_output(cmd, cwd=home, text=True)
        self.assertIn("Synthetic fixture data", output)
        self.assertIn("gross runner 2790.00", output)
        self.assertIn("end-to-end wait savings to required checks per run (s): -60.00", output)
        self.assertIn("net -25.00", output)
        self.assertIn("fallback=event:workflow_dispatch", output)
        self.assertIn("cancelled_matrix=3/5", output)

        # 2. Emitted files feed directly into ci_usage.py --compare.
        ci_out = subprocess.check_output(
            [sys.executable, str(HERE / "ci_usage.py"), "--compare",
             str(out_dir / "before.json"), str(out_dir / "after.json")],
            cwd=home, text=True,
        )
        self.assertIn("gross runner 2790.00", ci_out)
        self.assertIn("end-to-end wait savings to required checks per run (s): -60.00", ci_out)
        self.assertIn("Savings unavailable: no comparable completed runs.", ci_out)

        # 3. --min-samples 2 reports insufficient comparable samples.
        min_out = subprocess.check_output(
            [sys.executable, str(HERE / "ci_usage.py"), "--compare",
             str(out_dir / "before.json"), str(out_dir / "after.json"),
             "--min-samples", "2"],
            cwd=home, text=True,
        )
        self.assertIn("insufficient comparable samples (before 1, after 1, minimum 2)", min_out)

        # 4. --saved emits valid JSON directly.
        saved_json = subprocess.check_output(
            [sys.executable, str(HERE / "collect.py"), "--saved", str(RAW_AFTER)],
            cwd=home, text=True,
        )
        parsed = json.loads(saved_json)
        self.assertEqual(len(parsed["attempts"]), 7)

        # 5. --saved-compare --json returns structured collector + comparison payload.
        cmp_json = json.loads(subprocess.check_output(
            [sys.executable, str(HERE / "collect.py"), "--saved-compare",
             str(RAW_BEFORE), str(RAW_AFTER), "--json"],
            cwd=home, text=True,
        ))
        self.assertTrue(cmp_json["synthetic"])
        self.assertEqual(len(cmp_json["collector"]["after"]["runs"]), 7)
