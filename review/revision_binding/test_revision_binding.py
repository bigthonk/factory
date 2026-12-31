"""Offline unit and end-to-end tests for review.revision_binding using temporary Git repos."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from review.revision_binding import (
    bind_compose_report,
    capture_composition_input,
    capture_target,
    demonstrate_route_gap,
    evaluate_for_route,
    hash_generated_inputs,
    verify_binding,
)
from review.revision_binding.git_snapshot import GitUnavailable, ReadOnlyGitContext

REPO_ROOT = Path(__file__).resolve().parents[2]


class RevisionBindingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.remote = self.root / "remote.git"
        self.inputs_dir = self.root / "generated"
        self.inputs_dir.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {
            "PATH": os.defpath,
            "HOME": str(self.home),
            "TMPDIR": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        self.git("init", "-b", "main", "--template=")
        self.git("config", "user.name", "Synthetic Author")
        self.git("config", "user.email", "author@example.invalid")
        self.commit({"app.py": "def calc():\n    return 1\n", "docs.txt": "base\n"}, "Initial base")
        self.base_v1 = self.rev_parse("main")

        self.git("checkout", "-b", "feature")
        self.commit({"app.py": "def calc():\n    return 2\n"}, "Feature v1")
        self.head_v1 = self.rev_parse("feature")

        self.git("init", "--bare", "--template=", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "origin", "main", "feature")

        (self.inputs_dir / "review_packet.txt").write_text("packet-v1\n", encoding="utf-8")
        (self.inputs_dir / "codegen.json").write_text('{"v":1}\n', encoding="utf-8")
        self.boundary = "synthetic/factory-test"

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", *args],
            cwd=cwd or self.repo,
            env=self.env,
            stderr=subprocess.PIPE,
        ).decode("utf-8").strip()

    def rev_parse(self, rev):
        return self.git("rev-parse", rev)

    def commit(self, files, message):
        for rel, content in files.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", message)

    def repo_snapshot(self):
        return {
            path.relative_to(self.root): path.read_bytes()
            for folder in (self.repo, self.remote)
            for path in folder.rglob("*")
            if path.is_file()
        }

    def current_inputs(self):
        return hash_generated_inputs(
            self.inputs_dir,
            {"review_packet": "review_packet.txt", "codegen": "codegen.json"},
            applies_to={"review_packet": "review", "codegen": "all"},
        )

    def make_review(self, target, *, art_id="rev-1", reviewer="reviewer-a", verdict="approved",
                    inputs=None, boundary=None, **extra):
        art = {
            "id": art_id,
            "reviewer": reviewer,
            "verdict": verdict,
            "access_boundary": self.boundary if boundary is None else boundary,
            "base": target["base"],
            "head": target["head"],
            "candidate_tree": target["candidate_tree"],
            "generated_inputs": (
                {k: v["sha256"] for k, v in target["generated_inputs"].items()}
                if inputs is None
                else inputs
            ),
        }
        art.update(extra)
        return art

    def make_check(self, target, *, art_id="chk-1", name="unit-tests", scope="candidate_tree",
                   deterministic=True, outcome="passed", inputs=None, boundary=None, **extra):
        art = {
            "id": art_id,
            "name": name,
            "deterministic": deterministic,
            "binding_scope": scope,
            "outcome": outcome,
            "access_boundary": self.boundary if boundary is None else boundary,
            "base": target["base"],
            "head": target["head"],
            "candidate_tree": target["candidate_tree"],
            "head_tree": target["head_tree"],
            "generated_inputs": (
                {"codegen": target["generated_inputs"]["codegen"]["sha256"]}
                if inputs is None and "codegen" in target["generated_inputs"]
                else (inputs if inputs is not None else {})
            ),
        }
        art.update(extra)
        return art

    def test_exact_current_binding_and_read_only_repo_invariant(self):
        hook = self.repo / ".git/hooks/pre-commit"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        (self.repo / "untracked.txt").write_text("local scratch\n", encoding="utf-8")
        (self.repo / "docs.txt").write_text("dirty edit\n", encoding="utf-8")

        inputs = self.current_inputs()
        before = self.repo_snapshot()
        target = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        self.assertEqual(target["git_status"], "ok")
        self.assertEqual(target["base"], self.base_v1)
        self.assertEqual(target["head"], self.head_v1)
        self.assertEqual(target["candidate_tree"], target["head_tree"])
        self.assertEqual(target["changed_paths"], ["app.py"])

        report = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(target)],
            deterministic_evidence=[
                self.make_check(target, art_id="chk-unit", name="unit-tests", scope="candidate_tree"),
                self.make_check(target, art_id="chk-dco", name="dco-signoff", scope="revision"),
            ],
            generated_inputs=inputs,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(before, self.repo_snapshot())
        self.assertEqual(report["mode"], "verification_only")
        self.assertEqual(report["overall_status"], "current")
        self.assertEqual(report["review_status"], "current")
        self.assertEqual(report["deterministic_status"], "current")
        self.assertEqual(report["recommendation"], "operator decision")
        self.assertNotIn("approved", report)
        self.assertFalse(report["refresh_required"]["reviews_must_repeat"])
        self.assertEqual(report["refresh_required"]["current_reviews"], ["rev-1"])
        self.assertEqual(len(report["refresh_required"]["reusable_deterministic_evidence"]), 2)

    def test_ambiguous_branch_and_tag_name_fails_closed(self):
        t1 = capture_target(self.repo, "refs/heads/main", "refs/heads/feature", access_boundary=self.boundary)
        old_review = self.make_review(t1, inputs={})
        old_check = self.make_check(t1, inputs={})

        self.git("tag", "feature", self.head_v1)
        self.commit({"app.py": "def calc():\n    return 77\n"}, "Unreviewed repair on branch")

        rep_ambig = verify_binding(
            self.repo, "main", "feature",
            reviews=[old_review],
            deterministic_evidence=[old_check],
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_ambig["git_status"], "missing_data")
        self.assertEqual(rep_ambig["overall_status"], "missing_data")
        self.assertEqual(rep_ambig["target"]["reason"], "ambiguous_revision")
        self.assertFalse(rep_ambig["reviews"][0]["counts_as_current"])

        rep_exact = verify_binding(
            self.repo, "refs/heads/main", "refs/heads/feature",
            reviews=[old_review],
            deterministic_evidence=[old_check],
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_exact["git_status"], "ok")
        self.assertEqual(rep_exact["overall_status"], "refresh_required")
        self.assertEqual(rep_exact["reviews"][0]["status"], "stale")

    def test_custom_merge_driver_rejected_without_executing_or_mutating_repo(self):
        marker = self.repo / "driver-ran.marker"
        self.git("config", "merge.custom.driver", f"touch {marker.name}")
        self.commit({".gitattributes": "app.py merge=custom\n"}, "Add merge driver attr")
        self.git("checkout", "main")
        self.commit({"app.py": "def calc():\n    return 1\n# base change\n"}, "Divergent base")
        self.git("checkout", "feature")
        self.commit({"app.py": "def calc():\n    return 2\n# feature change\n"}, "Divergent feature")

        before = self.repo_snapshot()
        target = capture_target(self.repo, "refs/heads/main", "refs/heads/feature", access_boundary=self.boundary)
        self.assertEqual(before, self.repo_snapshot())
        self.assertFalse(marker.exists())
        self.assertEqual(target["git_status"], "missing_data")
        self.assertEqual(target["reason"], "unsupported_merge_driver")

    def test_repair_commit_invalidates_old_head_approval_and_reports_changed_paths(self):
        inputs = self.current_inputs()
        t1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        old_review = self.make_review(t1)
        old_check = self.make_check(t1)

        self.commit({"app.py": "def calc():\n    return 3\n", "extra.py": "x = 1\n"}, "Repair commit")
        report = verify_binding(
            self.repo, "main", "feature",
            reviews=[old_review],
            deterministic_evidence=[old_check],
            generated_inputs=inputs,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(report["overall_status"], "refresh_required")
        self.assertEqual(report["review_status"], "refresh_required")
        self.assertEqual(report["deterministic_status"], "refresh_required")
        self.assertTrue(report["refresh_required"]["reviews_must_repeat"])

        rev = report["reviews"][0]
        self.assertEqual(rev["status"], "stale")
        self.assertFalse(rev["counts_as_current"])
        self.assertEqual(rev["changes_since"]["head_relation"], "fast_forward")
        self.assertFalse(rev["changes_since"]["base_changed"])
        self.assertTrue(rev["changes_since"]["head_changed"])
        self.assertTrue(rev["changes_since"]["candidate_tree_changed"])
        self.assertEqual(rev["changes_since"]["changed_paths_since_review"], ["app.py", "extra.py"])
        self.assertIn("head_changed", rev["invalidation_reasons"])
        self.assertIn("candidate_tree_changed", rev["invalidation_reasons"])

    def test_rebase_onto_moved_base_invalidates_review_and_checks(self):
        inputs = self.current_inputs()
        t1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        old_review = self.make_review(t1)
        old_unit = self.make_check(t1, scope="candidate_tree")
        old_dco = self.make_check(t1, art_id="chk-dco", name="dco", scope="revision")

        self.git("checkout", "main")
        self.commit({"base_module.py": "BASE = 2\n"}, "Advance main")
        self.git("checkout", "feature")
        self.git("rebase", "main")

        report = verify_binding(
            self.repo, "main", "feature",
            reviews=[old_review],
            deterministic_evidence=[old_unit, old_dco],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(report["overall_status"], "refresh_required")
        self.assertTrue(report["refresh_required"]["reviews_must_repeat"])
        rev = report["reviews"][0]
        self.assertEqual(rev["status"], "stale")
        self.assertFalse(rev["counts_as_current"])
        self.assertTrue(rev["changes_since"]["base_changed"])
        self.assertEqual(rev["changes_since"]["base_relation"], "fast_forward")
        self.assertEqual(rev["changes_since"]["base_changed_paths"], ["base_module.py"])
        self.assertTrue(rev["changes_since"]["head_changed"])
        self.assertEqual(rev["changes_since"]["head_relation"], "rewritten_or_diverged")
        self.assertTrue(rev["changes_since"]["candidate_tree_changed"])
        self.assertEqual(rev["changes_since"]["changed_paths_since_review"], ["base_module.py"])
        self.assertIn("head_rewritten", rev["invalidation_reasons"])
        self.assertEqual(len(report["refresh_required"]["deterministic_evidence_to_refresh"]), 2)
        self.assertEqual(report["refresh_required"]["reusable_deterministic_evidence"], [])

    def test_base_moves_without_rebasing_head_changes_candidate_tree_read_only(self):
        inputs = self.current_inputs()
        t1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        old_review = self.make_review(t1)
        old_unit = self.make_check(t1, scope="candidate_tree")
        old_head_only = self.make_check(t1, art_id="chk-ht", name="head-lint", scope="head_tree")

        self.git("checkout", "main")
        self.commit({"other.py": "X = 1\n"}, "Advance main without rebase")
        self.git("checkout", "feature")

        before = self.repo_snapshot()
        report = verify_binding(
            self.repo, "main", "feature",
            reviews=[old_review],
            deterministic_evidence=[old_unit, old_head_only],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(before, self.repo_snapshot())
        self.assertEqual(report["target"]["head"], self.head_v1)
        self.assertNotEqual(report["target"]["candidate_tree"], report["target"]["head_tree"])
        self.assertEqual(report["overall_status"], "refresh_required")
        rev = report["reviews"][0]
        self.assertEqual(rev["status"], "stale")
        self.assertFalse(rev["changes_since"]["head_changed"])
        self.assertTrue(rev["changes_since"]["base_changed"])
        self.assertTrue(rev["changes_since"]["candidate_tree_changed"])
        self.assertEqual(rev["changes_since"]["changed_paths_since_review"], ["other.py"])
        checks = {c["name"]: c for c in report["deterministic_evidence"]}
        self.assertEqual(checks["unit-tests"]["status"], "stale")
        self.assertEqual(checks["head-lint"]["status"], "stale")
        self.assertIn("head_tree_does_not_match_candidate_tree", checks["head-lint"]["invalidation_reasons"])

    def test_force_push_and_pruned_old_head_cannot_count_as_current(self):
        inputs = self.current_inputs()
        t1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        old_review = self.make_review(t1)
        old_check = self.make_check(t1)

        self.commit({"app.py": "def calc():\n    return 99\n"}, "Rewritten patch")
        self.git("reset", "--soft", "main")
        self.git("commit", "-m", "Squashed force-pushed feature")
        self.git("push", "--force", "origin", "feature")

        report_present = verify_binding(
            self.repo, "main", "feature",
            reviews=[old_review],
            deterministic_evidence=[old_check],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        rev_present = report_present["reviews"][0]
        self.assertEqual(rev_present["status"], "stale")
        self.assertFalse(rev_present["counts_as_current"])
        self.assertEqual(rev_present["changes_since"]["head_relation"], "rewritten_or_diverged")
        self.assertIn("head_rewritten", rev_present["invalidation_reasons"])
        self.assertEqual(rev_present["changes_since"]["changed_paths_since_review"], ["app.py"])

        self.git("reflog", "expire", "--expire=now", "--all")
        self.git("gc", "--prune=now")
        report_pruned = verify_binding(
            self.repo, "main", "feature",
            reviews=[old_review],
            deterministic_evidence=[old_check],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        rev_pruned = report_pruned["reviews"][0]
        self.assertEqual(rev_pruned["status"], "stale")
        self.assertFalse(rev_pruned["counts_as_current"])
        self.assertEqual(rev_pruned["changes_since"]["head_relation"], "reviewed_commit_unavailable")
        self.assertFalse(rev_pruned["changes_since"]["reviewed_head_in_repo"])
        self.assertIsNone(rev_pruned["changes_since"]["changed_paths_since_review"])
        self.assertEqual(rev_pruned["changes_since"]["diff_unavailable_reason"], "reviewed_tree_not_in_repo")

    def test_repeated_tree_reuses_tree_deterministic_check_but_repeats_review_and_commit_check(self):
        inputs = self.current_inputs()
        t1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        old_review = self.make_review(t1)
        tree_check = self.make_check(t1, art_id="chk-unit", name="unit-tests", scope="candidate_tree")
        commit_check = self.make_check(t1, art_id="chk-dco", name="dco-signoff", scope="revision")
        nondet_check = self.make_check(
            t1, art_id="chk-flaky", name="nondet-probe", scope="candidate_tree", deterministic=False
        )

        self.git("commit", "--amend", "-m", "Feature v1 with edited message")
        head_v2 = self.rev_parse("feature")
        self.assertNotEqual(head_v2, self.head_v1)

        report = verify_binding(
            self.repo, "main", "feature",
            reviews=[old_review],
            deterministic_evidence=[tree_check, commit_check, nondet_check],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(report["target"]["candidate_tree"], t1["candidate_tree"])
        self.assertEqual(report["overall_status"], "refresh_required")
        self.assertEqual(report["review_status"], "refresh_required")
        self.assertTrue(report["refresh_required"]["reviews_must_repeat"])

        rev = report["reviews"][0]
        self.assertEqual(rev["status"], "stale")
        self.assertFalse(rev["counts_as_current"])
        self.assertTrue(rev["must_repeat"])
        self.assertTrue(rev["changes_since"]["tree_repeated"])
        self.assertEqual(rev["changes_since"]["changed_paths_since_review"], [])
        self.assertIn("repeated_tree_with_new_head", rev["invalidation_reasons"])

        checks = {c["name"]: c for c in report["deterministic_evidence"]}
        self.assertEqual(checks["unit-tests"]["status"], "current_valid")
        self.assertTrue(checks["unit-tests"]["remains_valid"])
        self.assertTrue(checks["unit-tests"]["reusable"])
        self.assertTrue(checks["unit-tests"]["reused_across_revision_change"])
        self.assertFalse(checks["unit-tests"]["needs_refresh"])
        self.assertEqual(checks["dco-signoff"]["status"], "stale")
        self.assertTrue(checks["dco-signoff"]["needs_refresh"])
        self.assertEqual(checks["nondet-probe"]["status"], "stale")
        self.assertIn("non_deterministic_evidence", checks["nondet-probe"]["invalidation_reasons"])

        reusable = report["refresh_required"]["reusable_deterministic_evidence"]
        self.assertEqual([c["name"] for c in reusable], ["unit-tests"])
        self.assertTrue(reusable[0]["reused_across_revision_change"])
        refresh_names = [c["name"] for c in report["refresh_required"]["deterministic_evidence_to_refresh"]]
        self.assertEqual(sorted(refresh_names), ["dco-signoff", "nondet-probe"])

    def test_blocking_findings_in_approved_review_rejected_and_routed_to_fix(self):
        # B1 regression: approved verdict carrying an in-scope blocker MUST NOT be current!
        t1 = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        blocker_finding = {
            "id": "lost-update",
            "severity": "blocker",
            "scope": "in",
            "claim": "Concurrent writes lose updates",
        }
        contradictory_rev = self.make_review(
            t1, art_id="rev-blocker", verdict="approved", inputs={}, findings=[blocker_finding]
        )
        chk = self.make_check(t1, inputs={})
        rep = verify_binding(
            self.repo, "main", "feature",
            reviews=[contradictory_rev],
            deterministic_evidence=[chk],
            access_boundary=self.boundary,
        )
        self.assertEqual(rep["overall_status"], "negative")
        self.assertEqual(rep["review_status"], "negative")
        self.assertEqual(rep["reviews"][0]["status"], "current_negative")
        self.assertIn("blocking_findings_present", rep["reviews"][0]["invalidation_reasons"])
        self.assertEqual(rep["reviews"][0]["blocking_finding_ids"], ["lost-update"])

        # Router projection must also recommend 'fix'.
        routed = evaluate_for_route("issue-b1", "worker-a", rep, prior_events=[])
        self.assertEqual(routed["route_recommendation"], "fix")

        # Contradictory unresolved_findings=0 alongside a blocker finding -> missing_data.
        bad_count_rev = self.make_review(
            t1, art_id="rev-bad-count", verdict="approved", inputs={},
            findings=[blocker_finding], unresolved_findings=0,
        )
        rep_bad = verify_binding(
            self.repo, "main", "feature",
            reviews=[bad_count_rev],
            deterministic_evidence=[chk],
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_bad["overall_status"], "missing_data")
        self.assertIn("contradictory_unresolved_findings_count", rep_bad["reviews"][0]["invalidation_reasons"])

        # CLI must exit 1 (negative), never 0.
        art_file = self.root / "blocker_art.json"
        art_file.write_text(json.dumps({
            "reviews": [contradictory_rev],
            "deterministic_evidence": [chk],
            "dismissals": [],
        }), encoding="utf-8")
        cli = subprocess.run(
            [
                sys.executable, "-m", "review.revision_binding", "verify",
                "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                "--artifacts", str(art_file), "--boundary", self.boundary,
            ],
            cwd=REPO_ROOT, env=dict(self.env, PYTHONPATH=str(REPO_ROOT)),
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(cli.returncode, 1)
        self.assertEqual(json.loads(cli.stdout)["overall_status"], "negative")

    def test_nondeterministic_exact_current_same_name_missing_and_incompatible_scopes(self):
        inputs = self.current_inputs()
        t1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        rev = self.make_review(t1)
        nondet = self.make_check(
            t1, art_id="chk-nondet", name="smoke", scope="revision", deterministic=False, outcome="passed"
        )
        rep_nondet = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev],
            deterministic_evidence=[nondet],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_nondet["deterministic_evidence"][0]["status"], "current_non_deterministic")
        self.assertFalse(rep_nondet["deterministic_evidence"][0]["reusable"])
        self.assertEqual(rep_nondet["refresh_required"]["reusable_deterministic_evidence"], [])
        self.assertEqual(
            [c["id"] for c in rep_nondet["refresh_required"]["current_non_deterministic_evidence"]],
            ["chk-nondet"],
        )
        self.assertEqual(rep_nondet["deterministic_status"], "missing_data")
        self.assertEqual(rep_nondet["overall_status"], "missing_data")

        # B2 regression: same-name pass MUST NOT mask an incomplete failed or pending check!
        pass_unit = self.make_check(t1, art_id="u-pass", name="unit-tests", inputs={})
        incomplete_fail = self.make_check(t1, art_id="u-inc-fail", name="unit-tests", outcome="failed", inputs={})
        del incomplete_fail["candidate_tree"]
        rep_b2_fail = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(t1, inputs={})],
            deterministic_evidence=[pass_unit, incomplete_fail],
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_b2_fail["deterministic_status"], "missing_data")
        self.assertEqual(rep_b2_fail["overall_status"], "missing_data")
        self.assertEqual(rep_b2_fail["refresh_required"]["reusable_deterministic_evidence"], [])
        self.assertEqual(
            [m["id"] for m in rep_b2_fail["refresh_required"]["missing_data_evidence"]["deterministic"]],
            ["u-inc-fail"],
        )

        pending_unit = self.make_check(t1, art_id="u-pend", name="unit-tests", outcome="pending", inputs={})
        rep_b2_pend = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(t1, inputs={})],
            deterministic_evidence=[pass_unit, pending_unit],
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_b2_pend["deterministic_status"], "missing_data")
        self.assertEqual(rep_b2_pend["overall_status"], "missing_data")

        # B4 regression: empty {} and partial generated_inputs on checks/reviews produce missing_data
        # and CANNOT be masked by passing peers!
        c1_ok = self.make_check(t1, art_id="c1-ok", name="unit-tests", outcome="passed")
        c2_empty = self.make_check(t1, art_id="c2-empty", name="unit-tests", outcome="failed", inputs={})
        rep_b4_chk = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev],
            deterministic_evidence=[c1_ok, c2_empty],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_b4_chk["deterministic_status"], "missing_data")
        self.assertEqual(rep_b4_chk["overall_status"], "missing_data")
        self.assertEqual(rep_b4_chk["refresh_required"]["reusable_deterministic_evidence"], [])

        partial_neg_rev = self.make_review(
            t1, art_id="rev-partial-neg", reviewer="reviewer-b", verdict="changes_requested",
            inputs={"codegen": inputs["codegen"]["sha256"]},  # missing review_packet
        )
        rep_b4_rev = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev, partial_neg_rev],
            deterministic_evidence=[c1_ok],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_b4_rev["review_status"], "missing_data")
        self.assertEqual(rep_b4_rev["overall_status"], "missing_data")

        # S3 regression: explicit null findings/fixed fail closed as missing_data!
        null_findings_rev = self.make_review(
            t1, art_id="rev-null-f", verdict="approved", findings=None, fixed=None
        )
        rep_s3 = verify_binding(
            self.repo, "main", "feature",
            reviews=[null_findings_rev],
            deterministic_evidence=[c1_ok],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_s3["overall_status"], "missing_data")
        self.assertIn("invalid_findings", rep_s3["reviews"][0]["invalidation_reasons"])
        self.assertIn("invalid_fixed", rep_s3["reviews"][0]["invalidation_reasons"])

        # S5 regression: non-deterministic head_tree check must still satisfy head_tree scope!
        self.git("checkout", "main")
        self.commit({"disjoint_s5.txt": "base moved\n"}, "Advance main for S5")
        self.git("checkout", "feature")
        t_div = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        self.assertNotEqual(t_div["head_tree"], t_div["candidate_tree"])
        nd_ht_missing = self.make_check(
            t_div, art_id="nd-ht-miss", name="head-probe", scope="head_tree", deterministic=False, outcome="passed"
        )
        del nd_ht_missing["head_tree"]
        rep_s5_miss = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(t_div)],
            deterministic_evidence=[self.make_check(t_div, art_id="det-ok"), nd_ht_missing],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_s5_miss["deterministic_status"], "missing_data")
        self.assertIn("missing_head_tree", rep_s5_miss["deterministic_evidence"][1]["invalidation_reasons"])

        nd_ht_present = self.make_check(
            t_div, art_id="nd-ht-pres", name="head-probe", scope="head_tree", deterministic=False, outcome="passed"
        )
        rep_s5_div = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(t_div)],
            deterministic_evidence=[self.make_check(t_div, art_id="det-ok"), nd_ht_present],
            generated_inputs=inputs,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(rep_s5_div["deterministic_status"], "refresh_required")
        self.assertIn("head_tree_does_not_match_candidate_tree", rep_s5_div["deterministic_evidence"][1]["invalidation_reasons"])

        # Restore main back to base_v1 for remaining assertions in this test.
        self.git("checkout", "main")
        self.git("reset", "--hard", self.base_v1)
        self.git("checkout", "feature")

        # S2 regression: weaker candidate_tree check cannot supersede stale revision-scoped check.
        old_dco = self.make_check(t1, art_id="dco-rev", name="dco", scope="revision", inputs={})
        weak_dco = self.make_check(t1, art_id="dco-tree", name="dco", scope="candidate_tree", inputs={})
        self.git("commit", "--amend", "-m", "Amended commit message")
        t2 = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        rep_scope = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(t2, inputs={})],
            deterministic_evidence=[old_dco, weak_dco],
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_scope["deterministic_status"], "missing_data")
        self.assertEqual(rep_scope["overall_status"], "missing_data")
        self.assertEqual(rep_scope["refresh_required"]["reusable_deterministic_evidence"], [])
        for chk in rep_scope["deterministic_evidence"]:
            self.assertEqual(chk["status"], "missing_data")
            self.assertIn("incompatible_check_definitions", chk["invalidation_reasons"])

    def test_changed_generated_inputs_and_mixed_missing_data_precedence(self):
        inputs_v1 = self.current_inputs()
        t1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs_v1
        )
        rev = self.make_review(t1)
        chk = self.make_check(t1)

        (self.inputs_dir / "review_packet.txt").write_text("packet-v2\n", encoding="utf-8")
        inputs_v2 = self.current_inputs()
        report_rev_only = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev],
            deterministic_evidence=[chk],
            generated_inputs=inputs_v2,
            access_boundary=self.boundary,
        )
        self.assertEqual(report_rev_only["review_status"], "refresh_required")
        self.assertEqual(report_rev_only["deterministic_status"], "current")
        self.assertEqual(report_rev_only["reviews"][0]["status"], "stale")
        self.assertEqual(
            report_rev_only["reviews"][0]["generated_inputs_check"]["changed"], ["review_packet"]
        )
        self.assertEqual(report_rev_only["deterministic_evidence"][0]["status"], "current_valid")

        # S6 regression: one generated input changed AND another bound input missing -> missing_data
        # while preserving BOTH independent reasons!
        only_packet_changed = {"review_packet": inputs_v2["review_packet"]}
        report_mixed_input = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev],
            deterministic_evidence=[chk],
            generated_inputs=only_packet_changed,
            access_boundary=self.boundary,
        )
        self.assertEqual(report_mixed_input["overall_status"], "missing_data")
        self.assertEqual(report_mixed_input["reviews"][0]["status"], "missing_data")
        self.assertIn("generated_input_changed", report_mixed_input["reviews"][0]["invalidation_reasons"])
        self.assertIn("missing_current_generated_input", report_mixed_input["reviews"][0]["invalidation_reasons"])

        (self.inputs_dir / "codegen.json").write_text('{"v":2}\n', encoding="utf-8")
        inputs_v3 = self.current_inputs()
        report_all = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev],
            deterministic_evidence=[chk],
            generated_inputs=inputs_v3,
            access_boundary=self.boundary,
        )
        self.assertEqual(report_all["review_status"], "refresh_required")
        self.assertEqual(report_all["deterministic_status"], "refresh_required")
        self.assertIn("generated_input_changed", report_all["deterministic_evidence"][0]["invalidation_reasons"])

        # S6 regression: stale review + zero deterministic checks -> overall_status='missing_data' (not refresh_required).
        self.commit({"app.py": "def calc():\n    return 88\n"}, "Repair for S6")
        report_stale_no_checks = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev],
            deterministic_evidence=[],
            generated_inputs=inputs_v1,
            access_boundary=self.boundary,
        )
        self.assertEqual(report_stale_no_checks["review_status"], "refresh_required")
        self.assertEqual(report_stale_no_checks["deterministic_status"], "missing_data")
        self.assertEqual(report_stale_no_checks["overall_status"], "missing_data")

    def test_dismissed_review_inline_and_external_cannot_count_as_current(self):
        inputs = self.current_inputs()
        t1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        chk = self.make_check(t1)

        rev_ext = self.make_review(t1, art_id="rev-ext")
        report_ext = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_ext],
            deterministic_evidence=[chk],
            dismissals=[{
                "review_id": "rev-ext",
                "access_boundary": self.boundary,
                "by": "lead",
                "reason": "needs fresh pass",
            }],
            generated_inputs=inputs,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(report_ext["overall_status"], "refresh_required")
        self.assertEqual(report_ext["review_status"], "refresh_required")
        self.assertEqual(report_ext["deterministic_status"], "current")
        self.assertEqual(report_ext["reviews"][0]["status"], "dismissed")
        self.assertFalse(report_ext["reviews"][0]["counts_as_current"])
        self.assertTrue(report_ext["reviews"][0]["dismissed"])
        self.assertEqual(report_ext["reviews"][0]["dismissal"]["reason"], "needs fresh pass")

        # B1 (round 4) regression: foreign-boundary dismissal MUST NOT suppress local negative review!
        pos_rev = self.make_review(t1, art_id="r1-ok", reviewer="reviewer-a", verdict="approved")
        neg_rev = self.make_review(t1, art_id="r2-neg", reviewer="reviewer-b", verdict="changes_requested")
        rep_foreign_dismiss = verify_binding(
            self.repo, "main", "feature",
            reviews=[pos_rev, neg_rev],
            deterministic_evidence=[chk],
            dismissals=[{"review_id": "r2-neg", "access_boundary": "synthetic/other-boundary"}],
            generated_inputs=inputs,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(rep_foreign_dismiss["overall_status"], "negative")
        self.assertEqual(rep_foreign_dismiss["review_status"], "negative")
        self.assertEqual(rep_foreign_dismiss["dismissed_review_ids"], [])
        self.assertEqual(
            [d["review_id"] for d in rep_foreign_dismiss["refresh_required"]["boundary_rejected_evidence"]["dismissals"]],
            ["r2-neg"],
        )

        # Unattributed dismissal (missing access_boundary) MUST NOT suppress local negative review,
        # and fails closed as missing_data against a positive review.
        rep_unattr_dismiss = verify_binding(
            self.repo, "main", "feature",
            reviews=[pos_rev],
            deterministic_evidence=[chk],
            dismissals=[{"review_id": "r1-ok"}],
            generated_inputs=inputs,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(rep_unattr_dismiss["overall_status"], "missing_data")
        self.assertEqual(
            [d["review_id"] for d in rep_unattr_dismiss["refresh_required"]["missing_data_evidence"]["dismissals"]],
            ["r1-ok"],
        )

        rev_inline = self.make_review(t1, art_id="rev-in", state="dismissed")
        report_inline = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_inline],
            deterministic_evidence=[chk],
            generated_inputs=inputs,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(report_inline["reviews"][0]["status"], "dismissed")
        self.assertFalse(report_inline["reviews"][0]["counts_as_current"])

    def test_distinguish_missing_data_from_negative_result_and_unmasked_incomplete_review(self):
        inputs = self.current_inputs()
        t1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        pos_rev = self.make_review(t1, art_id="rev-ok", reviewer="reviewer-a", verdict="approved")
        neg_rev = self.make_review(t1, art_id="rev-neg", reviewer="reviewer-b", verdict="changes_requested")
        pass_chk = self.make_check(t1, art_id="chk-ok", outcome="passed")
        fail_chk = self.make_check(t1, art_id="chk-fail", name="lint", outcome="failed")
        inconc_chk = self.make_check(t1, art_id="chk-inc", name="lint", outcome="inconclusive")

        r_neg_rev = verify_binding(
            self.repo, "main", "feature",
            reviews=[pos_rev, neg_rev],
            deterministic_evidence=[pass_chk],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(r_neg_rev["overall_status"], "negative")
        self.assertEqual(r_neg_rev["review_status"], "negative")
        self.assertEqual(r_neg_rev["recommendation"], "fix")
        self.assertEqual(r_neg_rev["refresh_required"]["negative_evidence"]["reviews"], ["rev-neg"])

        incomplete_neg = dict(neg_rev, id="rev-inc-neg")
        del incomplete_neg["candidate_tree"]
        r_unmasked = verify_binding(
            self.repo, "main", "feature",
            reviews=[pos_rev, incomplete_neg],
            deterministic_evidence=[pass_chk],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(r_unmasked["review_status"], "missing_data")
        self.assertEqual(r_unmasked["overall_status"], "missing_data")
        self.assertEqual(r_unmasked["recommendation"], "supply missing data")

        r_neg_chk = verify_binding(
            self.repo, "main", "feature",
            reviews=[pos_rev],
            deterministic_evidence=[pass_chk, fail_chk],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(r_neg_chk["overall_status"], "negative")
        self.assertEqual(r_neg_chk["deterministic_status"], "negative")
        self.assertEqual(r_neg_chk["recommendation"], "fix")

        r_missing_chk = verify_binding(
            self.repo, "main", "feature",
            reviews=[pos_rev],
            deterministic_evidence=[pass_chk, inconc_chk],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(r_missing_chk["overall_status"], "missing_data")
        self.assertEqual(r_missing_chk["deterministic_status"], "missing_data")
        self.assertEqual(r_missing_chk["recommendation"], "supply missing data")

        unbound_rev = dict(pos_rev, id="rev-unbound", candidate_tree=t1["candidate_tree"][:12])
        r_unbound = verify_binding(
            self.repo, "main", "feature",
            reviews=[unbound_rev],
            deterministic_evidence=[pass_chk],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(r_unbound["overall_status"], "missing_data")
        self.assertEqual(r_unbound["reviews"][0]["status"], "missing_data")
        self.assertIn("non_exact_candidate_tree", r_unbound["reviews"][0]["invalidation_reasons"])

        r_conflict_chk = verify_binding(
            self.repo, "main", "feature",
            reviews=[pos_rev],
            deterministic_evidence=[
                self.make_check(t1, art_id="c1", name="flaky", outcome="passed"),
                self.make_check(t1, art_id="c2", name="flaky", outcome="failed"),
            ],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(r_conflict_chk["overall_status"], "missing_data")
        self.assertEqual(r_conflict_chk["deterministic_status"], "missing_data")
        self.assertEqual(r_conflict_chk["refresh_required"]["reusable_deterministic_evidence"], [])

    def test_access_boundaries_both_absent_malformed_authors_symlink_and_fifo(self):
        inputs = self.current_inputs()
        t1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs
        )
        foreign_rev = self.make_review(t1, art_id="rev-foreign", boundary="other-org/private-repo")
        no_boundary_rev = self.make_review(t1, art_id="rev-nobnd", boundary=None)
        del no_boundary_rev["access_boundary"]
        self_rev = self.make_review(t1, art_id="rev-self", reviewer="  Worker-A ")
        foreign_chk = self.make_check(t1, art_id="chk-foreign", boundary="other-org/private-repo")

        report = verify_binding(
            self.repo, "main", "feature",
            reviews=[foreign_rev, no_boundary_rev, self_rev],
            deterministic_evidence=[foreign_chk],
            generated_inputs=inputs,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(report["overall_status"], "missing_data")
        by_id = {r["id"]: r for r in report["reviews"]}
        self.assertEqual(by_id["rev-foreign"]["status"], "boundary_rejected")
        self.assertEqual(by_id["rev-nobnd"]["status"], "missing_data")
        self.assertEqual(by_id["rev-self"]["status"], "boundary_rejected")
        self.assertIn("non_independent_reviewer", by_id["rev-self"]["invalidation_reasons"])
        self.assertEqual(report["deterministic_evidence"][0]["status"], "boundary_rejected")

        # B5 regression: BOTH target and artifacts omitting access_boundary MUST fail closed as missing_data!
        no_bnd_rev = self.make_review(t1, art_id="rev-none", inputs={})
        del no_bnd_rev["access_boundary"]
        no_bnd_chk = self.make_check(t1, art_id="chk-none", inputs={})
        del no_bnd_chk["access_boundary"]
        rep_both_absent = verify_binding(
            self.repo, "main", "feature",
            reviews=[no_bnd_rev],
            deterministic_evidence=[no_bnd_chk],
            access_boundary=None,
        )
        self.assertEqual(rep_both_absent["overall_status"], "missing_data")
        self.assertIn("missing_target_access_boundary", rep_both_absent["reviews"][0]["invalidation_reasons"])
        self.assertIn("missing_target_access_boundary", rep_both_absent["deterministic_evidence"][0]["invalidation_reasons"])

        # S5 regression: malformed author entries raise ValueError instead of silently disabling checks.
        with self.assertRaises(ValueError):
            verify_binding(
                self.repo, "main", "feature",
                reviews=[self_rev],
                deterministic_evidence=[self.make_check(t1)],
                generated_inputs=inputs,
                access_boundary=self.boundary,
                authors=[{"login": "worker-a"}],
            )

        # S3 regression: symlink root and symlink intermediate directory rejected via O_NOFOLLOW traversal.
        outside_dir = self.root / "outside"
        outside_dir.mkdir()
        (outside_dir / "secret.txt").write_text("do-not-read\n", encoding="utf-8")
        symlink_root = self.root / "symlink_generated"
        symlink_root.symlink_to(outside_dir)
        with self.assertRaises(ValueError):
            hash_generated_inputs(symlink_root, {"bad": "secret.txt"})

        nested_under_symlink = symlink_root / "sub"
        (outside_dir / "sub").mkdir()
        (outside_dir / "sub" / "x.txt").write_text("secret\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            hash_generated_inputs(nested_under_symlink, {"bad": "x.txt"})

        escape_link = self.inputs_dir / "link.txt"
        escape_link.symlink_to(outside_dir / "secret.txt")
        for bad_path in ("../outside/secret.txt", str(outside_dir / "secret.txt"), "link.txt", ".git/config"):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(ValueError):
                    hash_generated_inputs(self.inputs_dir, {"bad": bad_path})

        # S4 (round 3) regression: .git directory passed directly as inputs_root is rejected.
        with self.assertRaises(ValueError):
            hash_generated_inputs(self.repo / ".git", {"packet": "config"})

        # S4 (round 2) regression: FIFO/named pipe inside inputs_dir fails fast without hanging (bounded timeout).
        fifo_path = self.inputs_dir / "pipe.txt"
        os.mkfifo(fifo_path)
        fifo_res = subprocess.run(
            [
                sys.executable, "-m", "review.revision_binding", "capture",
                "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                "--boundary", self.boundary,
                "--inputs-root", str(self.inputs_dir),
                "--input", "pipe=pipe.txt:all",
            ],
            cwd=REPO_ROOT, env=dict(self.env, PYTHONPATH=str(REPO_ROOT)),
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(fifo_res.returncode, 2)
        self.assertIn("regular file", fifo_res.stderr)

    def test_historical_diff_cap_does_not_duplicate_report_entries(self):
        t1 = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        old_rev = self.make_review(t1, art_id="rev-old", inputs={})
        self.commit({"app.py": "def calc():\n    return 5\n"}, "Repair")
        t2 = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        cur_rev = self.make_review(t2, art_id="rev-cur", inputs={})
        cur_chk = self.make_check(t2, art_id="chk-cur", inputs={})

        orig_diff = ReadOnlyGitContext.diff_tree_paths

        def fail_historical_diff(ctx_self, tree_a, tree_b):
            if tree_a == t1["candidate_tree"] and tree_b == t2["candidate_tree"]:
                raise GitUnavailable("diff_too_large", "changed path count exceeds observation cap")
            return orig_diff(ctx_self, tree_a, tree_b)

        with mock.patch.object(ReadOnlyGitContext, "diff_tree_paths", autospec=True, side_effect=fail_historical_diff):
            rep = verify_binding(
                self.repo, "main", "feature",
                reviews=[cur_rev, old_rev],
                deterministic_evidence=[cur_chk],
                access_boundary=self.boundary,
                authors=["worker-a"],
            )

        ids = [r["id"] for r in rep["reviews"]]
        self.assertEqual(ids, ["rev-cur", "rev-old"])
        self.assertEqual(rep["overall_status"], "current")
        self.assertEqual(rep["reviews"][1]["status"], "stale")
        self.assertIsNone(rep["reviews"][1]["changes_since"]["changed_paths_since_review"])
        self.assertEqual(rep["reviews"][1]["changes_since"]["diff_unavailable_reason"], "diff_too_large")

    def test_merge_conflict_unrelated_history_shallow_and_forged_tree(self):
        t1 = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        forged_tree = "0" * 40 if t1["candidate_tree"] != "0" * 40 else "1" * 40
        forged_rev = self.make_review(t1, art_id="rev-forged", candidate_tree=forged_tree, inputs={})
        r_forged = verify_binding(
            self.repo, "main", "feature",
            reviews=[forged_rev],
            deterministic_evidence=[self.make_check(t1, inputs={})],
            access_boundary=self.boundary,
        )
        self.assertEqual(r_forged["reviews"][0]["status"], "stale")
        self.assertIn("candidate_tree_mismatch_for_claimed_revisions", r_forged["reviews"][0]["invalidation_reasons"])

        self.git("checkout", "main")
        self.commit({"app.py": "def calc():\n    return 500\n"}, "Conflicting main")
        r_conflict = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(t1, inputs={})],
            deterministic_evidence=[self.make_check(t1, inputs={})],
            access_boundary=self.boundary,
        )
        self.assertEqual(r_conflict["git_status"], "conflict")
        self.assertEqual(r_conflict["overall_status"], "conflict")
        self.assertEqual(r_conflict["target"]["conflicted_paths"], ["app.py"])
        self.assertIsNone(r_conflict["target"]["candidate_tree"])
        self.assertEqual(r_conflict["recommendation"], "resolve conflict")

        orphan = self.git("commit-tree", self.base_v1 + "^{tree}", "-m", "Orphan")
        self.git("branch", "orphan", orphan)
        r_orphan = verify_binding(self.repo, "main", "orphan", access_boundary=self.boundary)
        self.assertEqual(r_orphan["git_status"], "missing_data")
        self.assertEqual(r_orphan["target"]["reason"], "unrelated_histories")

        (self.repo / ".git/shallow").write_text(self.base_v1 + "\n", encoding="utf-8")
        r_shallow = verify_binding(self.repo, "main", "feature", access_boundary=self.boundary)
        self.assertEqual(r_shallow["git_status"], "missing_data")
        self.assertEqual(r_shallow["target"]["reason"], "shallow_repository")

    def test_composition_binding_local_branches_only_and_status_contract(self):
        self.git("checkout", "-b", "sibling", "main")
        self.commit({"sibling.py": "S = 1\n"}, "Sibling v1")
        sibling_v1 = self.rev_parse("sibling")
        self.git("checkout", "main")

        wt = self.root / "linked-wt"
        self.git("worktree", "add", str(wt), "feature")
        t1 = capture_target(wt, "main", "feature", access_boundary=self.boundary)

        compose_report = {
            "branches": ["feature", "sibling"],
            "status": "clean",
            "exit": 0,
            "base": "main",
            "revisions": {"main": t1["base"], "feature": t1["head"], "sibling": sibling_v1},
            "subsets": [],
            "pair": None,
        }

        # S7 regression: contradictory clean report with exit=1 MUST be rejected!
        bad_compose = dict(compose_report, exit=1)
        with self.assertRaises(ValueError):
            bind_compose_report(
                bad_compose, repo=wt, artifact_id="c-bad", base_branch="main",
                head_branch="feature", deterministic=True, access_boundary=self.boundary,
            )

        bound_compose = bind_compose_report(
            compose_report,
            repo=wt,
            artifact_id="compose-1",
            base_branch="main",
            head_branch="feature",
            deterministic=True,
            access_boundary=self.boundary,
        )

        comp_input_v1 = capture_composition_input(wt, "main", ["feature", "sibling"])
        rep_ok = verify_binding(
            wt, "main", "feature",
            reviews=[self.make_review(t1, inputs={})],
            deterministic_evidence=[bound_compose],
            generated_inputs=comp_input_v1,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(rep_ok["overall_status"], "current")

        # B4 regression: deleting local branch 'sibling' while leaving a tag named 'sibling' MUST fail!
        self.git("tag", "sibling", sibling_v1)
        self.git("branch", "-D", "sibling")
        with self.assertRaises(ValueError):
            capture_composition_input(wt, "main", ["feature", "sibling"])

        # Recreate sibling as symbolic branch -> rejected (matches compose.py).
        self.git("symbolic-ref", "refs/heads/sibling", "refs/heads/feature")
        with self.assertRaises(ValueError):
            capture_composition_input(wt, "main", ["feature", "sibling"])
        self.git("update-ref", "-d", "--no-deref", "refs/heads/sibling")

        # Recreate sibling at same commit as feature -> duplicate tip rejected (matches compose.py).
        self.git("branch", "sibling", t1["head"])
        with self.assertRaises(ValueError):
            capture_composition_input(wt, "main", ["feature", "sibling"])
        self.git("branch", "-D", "sibling")

        # Recreate sibling at distinct commit and test merge-order + sibling advancement invalidation.
        self.git("branch", "sibling", sibling_v1)
        comp_input_reordered = capture_composition_input(wt, "main", ["sibling", "feature"])
        rep_order = verify_binding(
            wt, "main", "feature",
            reviews=[self.make_review(t1, inputs={})],
            deterministic_evidence=[bound_compose],
            generated_inputs=comp_input_reordered,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(rep_order["deterministic_status"], "refresh_required")

        self.git("checkout", "sibling")
        self.commit({"sibling.py": "S = 2\n"}, "Sibling v2")
        comp_input_v2 = capture_composition_input(wt, "main", ["feature", "sibling"])
        rep_sib = verify_binding(
            wt, "main", "feature",
            reviews=[self.make_review(t1, inputs={})],
            deterministic_evidence=[bound_compose],
            generated_inputs=comp_input_v2,
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(rep_sib["deterministic_status"], "refresh_required")
        self.assertIn("generated_input_changed", rep_sib["deterministic_evidence"][0]["invalidation_reasons"])

        fabricated = dict(compose_report, revisions=dict(compose_report["revisions"], sibling="a" * 40))
        with self.assertRaises(ValueError):
            bind_compose_report(
                fabricated, repo=wt, artifact_id="compose-fake",
                base_branch="main", head_branch="feature", deterministic=True,
                access_boundary=self.boundary,
            )

    def route_report(self, target, reviews, *, dismissals=(), authors=("worker-a",), outcome="passed"):
        return verify_binding(
            self.repo, "main", "feature", access_boundary=self.boundary, authors=authors,
            reviews=reviews, dismissals=dismissals,
            deterministic_evidence=[self.make_check(target, outcome=outcome)],
        )

    def project(self, report, history=()):
        return evaluate_for_route("issue-128", "worker-a", report, prior_events=history)

    def test_route_unknown_clearance_cannot_hide_negative_evidence(self):
        target = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        fixed = [{"id": "no-such", "evidence": {"command": "check", "observed": "passed"}}]
        clearance = self.make_review(target, art_id="clearance", fixed=fixed)
        negative = self.make_review(
            target, art_id="negative", verdict="changes_requested",
            findings=[{"id": "real-bug", "severity": "blocker", "scope": "in", "claim": "Data loss"}],
        )
        clean = self.route_report(target, [self.make_review(target, art_id="fresh")])
        for reviews in ([clearance, negative], [negative, clearance], [dict(negative, fixed=fixed)]):
            with self.subTest(ids=[r["id"] for r in reviews]):
                report = self.route_report(target, reviews)
                routed = self.project(report)
                self.assertEqual(routed["unknown_fixed_findings"], ["no-such"])
                self.assertEqual(routed["route_recommendation"], "fix")
                self.assertEqual(self.project(report, routed["events"])["events"], routed["events"])
                replay = self.project(clean, routed["events"])
                self.assertEqual(replay["route_recommendation"], "fix")
                unresolved = replay["raw_route_output"]["issues"]["issue-128"]["unresolved"]
                self.assertEqual([f["id"] for f in unresolved], ["real-bug"])
        failed = self.route_report(target, [clearance], outcome="failed")
        self.assertEqual(self.project(failed)["route_recommendation"], "fix")

        # A later report of the missing finding must not rewrite an earlier
        # review's clearance or turn an identical replay into a conflict.
        later = self.make_review(target, art_id="later",
                                 findings=[dict(negative["findings"][0], id="no-such")])
        mixed = self.route_report(target, [dict(negative, fixed=fixed), later])
        history = self.project(mixed)["events"]
        self.assertEqual(self.project(mixed, history)["events"], history)
        changed = self.route_report(target, [dict(clearance, id="fresh")])
        with self.assertRaisesRegex(ValueError, "conflicting review artifact"):
            self.project(changed, self.project(clean)["events"])

    def test_route_dismissed_approval_cannot_be_replayed_from_cache(self):
        target = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        approval = self.make_review(target, art_id="team::clean")
        cached = self.route_report(target, [approval])
        original = self.project(cached)
        self.assertEqual(original["route_recommendation"], "operator decision")
        dismissal = {"review_id": approval["id"], "access_boundary": self.boundary}
        # The first observation can already carry a dismissal. Do not invent a
        # review round just to retain the revocation.
        first = self.project(self.route_report(target, [dict(approval, dismissed=True)]))
        self.assertEqual(self.project(cached, first["events"])["route_recommendation"], "review")
        self.assertFalse(any(ev["kind"] == "review" for ev in first["events"]))
        for report in (
            self.route_report(target, [dict(approval, dismissed=True)]),
            verify_binding(self.repo, "main", "absent", access_boundary=self.boundary,
                           dismissals=[dismissal], authors=["worker-a"]),
        ):
            with self.subTest(git_status=report["git_status"]):
                revoked = self.project(report, original["events"])
                replay = self.project(cached, json.loads(json.dumps(revoked["events"])))
                self.assertEqual(replay["route_recommendation"], "review")
                self.assertEqual(replay["events"], revoked["events"])
                fresh = self.route_report(target, [approval, self.make_review(target, art_id="fresh")])
                self.assertEqual(self.project(fresh, replay["events"])["route_recommendation"],
                                 "operator decision")

    def test_route_validates_projected_issue_revision_and_review_source(self):
        target = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        approval = self.make_review(target, art_id="team::clean")
        history = self.project(self.route_report(target, [approval]))["events"]
        dismissed = self.route_report(target, [dict(approval, dismissed=True)])
        for index, event in enumerate(history):
            parts = event["id"].split(":")
            for field, replacement in ((2, "wrong-issue"), (3, parts[3] + "%23occ%3D2"),
                                       (3, parts[3].replace("synthetic", "foreign"))):
                with self.subTest(kind=event["kind"], field=field, value=replacement):
                    changed = parts.copy()
                    changed[field] = replacement
                    bad = history.copy()
                    bad[index] = dict(event, id=":".join(changed))
                    with self.assertRaises(ValueError):
                        self.project(dismissed, bad)
        for suffix in ("", "team::clean", "%FF"):
            event = history[-1]
            malformed = dict(event, id=event["id"].rsplit(":", 1)[0] + ":" + suffix)
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                self.project(dismissed, history[:-1] + [malformed])

    def test_route_missing_target_boundary_never_echoes_unverified_history(self):
        report = verify_binding(self.repo, "main", "feature")
        self.assertEqual(self.project(report)["route_recommendation"], "supply missing data")
        for fields in ({"issue": "foreign"}, {"issue": "issue-128", "access_boundary": "foreign"},
                       {"issue": "issue-128"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.project(report, [dict(fields, kind="started", id="prior", minute=0)])

    def test_route_change_request_blocks_with_only_nonblocking_findings(self):
        target = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        fresh = self.route_report(target, [self.make_review(target, art_id="fresh")])
        for severity, scope in (("nit", "in"), ("blocker", "out"), ("blocker", "in")):
            with self.subTest(severity=severity, scope=scope):
                finding = {"id": "item", "severity": severity, "scope": scope, "claim": "Check this"}
                request = self.make_review(target, verdict="changes_requested", findings=[finding])
                routed = self.project(self.route_report(target, [request]))
                self.assertIn(finding, routed["events"][-1]["findings"])
                self.assertEqual(self.project(fresh, routed["events"])["route_recommendation"], "fix")
                changed = self.route_report(target, [dict(request, verdict="approved")])
                with self.assertRaisesRegex(ValueError, "conflicting review artifact"):
                    self.project(changed, routed["events"])

    def test_route_coauthor_can_report_but_cannot_clear_a_finding(self):
        first = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        blocker = {"id": "lost-update", "severity": "blocker", "scope": "in", "claim": "Data loss"}
        prior = self.project(self.route_report(first, [self.make_review(first, findings=[blocker])]))
        self.commit({"repair.txt": "attempt\n"}, "Repair")
        target = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        coauthor = self.make_review(
            target, art_id="coauthor", reviewer=" Worker-B ", verdict="changes_requested",
            findings=[dict(blocker, id="another")],
            fixed=[{"id": "lost-update", "evidence": {"command": "check", "observed": "passed"}}],
        )
        report = self.route_report(target, [coauthor], authors=["worker-a", "worker-b"])
        self.assertEqual(report["reviews"][0]["status"], "current_negative")
        routed = self.project(report, prior["events"])
        fresh = self.route_report(target, [self.make_review(target, art_id="fresh")])
        replay = self.project(fresh, routed["events"])
        unresolved = replay["raw_route_output"]["issues"]["issue-128"]["unresolved"]
        self.assertEqual({f["id"] for f in unresolved}, {"lost-update", "another"})
        self.assertFalse(routed["events"][-1].get("fixed"))
        self.assertFalse(report["reviews"][0]["fixed"])

    def test_route_projection_revokes_dismissed_clearance_is_idempotent_and_handles_a_b_a(self):
        t1 = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        rev_a_id = f"{t1['base']}:{t1['head']}:{t1['candidate_tree']}"
        prior_events = [
            {"id": "e1", "minute": 0, "issue": "issue-128", "kind": "started", "author": "worker-a", "revision": rev_a_id},
            {"id": "e2", "minute": 1, "issue": "issue-128", "kind": "passed", "revision": rev_a_id},
            {
                "id": "e3",
                "minute": 2,
                "issue": "issue-128",
                "kind": "review",
                "reviewer": "reviewer-a",
                "revision": rev_a_id,
                "findings": [{
                    "id": "lost-update",
                    "severity": "blocker",
                    "scope": "in",
                    "claim": "Concurrent write loses update",
                    "evidence": {"command": "test-writers", "observed": "count=1 expected=2"},
                }],
            },
        ]

        # Repair commit B with review ID containing '::' (B2 regression) marking 'lost-update' fixed.
        self.commit({"app.py": "def calc():\n    return 42\n"}, "Repair B")
        t2 = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        rev_r1 = self.make_review(
            t2,
            art_id="team::r1",
            reviewer="reviewer-b",
            inputs={},
            fixed=[{"id": "lost-update", "evidence": {"command": "test-writers", "observed": "count=2"}}],
        )
        chk_b = self.make_check(t2, art_id="chk-b", inputs={})
        rep_r1 = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r1], deterministic_evidence=[chk_b],
            access_boundary=self.boundary, authors=["worker-a"],
        )
        # B2 (round 4): legacy prior_events lacking boundary attribution require explicit attestation.
        with self.assertRaises(ValueError):
            evaluate_for_route("issue-128", "worker-a", rep_r1, prior_events=prior_events, limit=5)

        routed_r1 = evaluate_for_route(
            "issue-128", "worker-a", rep_r1,
            prior_events=prior_events, legacy_history_boundary=self.boundary, limit=5,
        )
        self.assertEqual(routed_r1["route_recommendation"], "operator decision")
        self.assertFalse(routed_r1["raw_route_output_overridden"])

        # S1 (round 2) regression: replaying identical report does NOT manufacture an extra review round!
        routed_replay = evaluate_for_route(
            "issue-128", "worker-a", rep_r1,
            prior_events=routed_r1["events"], legacy_history_boundary=self.boundary, limit=2,
        )
        self.assertEqual(routed_replay["raw_route_output"]["issues"]["issue-128"]["review_rounds"], 2)
        self.assertEqual(len(routed_replay["events"]), len(routed_r1["events"]))

        # S4 (round 4) regression: conflicting review content under reused immutable review ID raises ValueError!
        rev_r1_modified = self.make_review(t2, art_id="team::r1", reviewer="reviewer-b", inputs={})
        rep_r1_mod = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r1_modified], deterministic_evidence=[chk_b],
            access_boundary=self.boundary, authors=["worker-a"],
        )
        with self.assertRaises(ValueError):
            evaluate_for_route(
                "issue-128", "worker-a", rep_r1_mod,
                prior_events=routed_r1["events"], legacy_history_boundary=self.boundary, limit=5,
            )

        # B2 & B3 regression: dismiss 'team::r1' with artifact present + clean R2 -> blocker returns -> 'fix'!
        rev_r2 = self.make_review(t2, art_id="r2-clean", reviewer="reviewer-c", inputs={})
        rep_dismiss_r1_with_r2 = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r1, rev_r2],
            deterministic_evidence=[chk_b],
            dismissals=[{
                "review_id": "team::r1",
                "access_boundary": self.boundary,
                "by": "lead",
                "reason": "evidence revoked",
            }],
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(rep_dismiss_r1_with_r2["overall_status"], "current")
        routed_b3 = evaluate_for_route(
            "issue-128", "worker-a", rep_dismiss_r1_with_r2,
            prior_events=routed_r1["events"], legacy_history_boundary=self.boundary, limit=5,
        )
        self.assertEqual(routed_b3["revoked_clearance_reviews"], ["team::r1"])
        self.assertEqual(routed_b3["route_recommendation"], "fix")
        self.assertEqual(
            [f["id"] for f in routed_b3["raw_route_output"]["issues"]["issue-128"]["unresolved"]],
            ["lost-update"],
        )

        # B1 (round 3) regression: external dismissal when original review artifact 'team::r1' is ABSENT!
        rep_ext_dismiss_absent = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r2],
            deterministic_evidence=[chk_b],
            dismissals=[{
                "review_id": "team::r1",
                "access_boundary": self.boundary,
                "by": "lead",
                "reason": "revoked externally",
            }],
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertIn("team::r1", rep_ext_dismiss_absent["dismissed_review_ids"])
        routed_b1_ext = evaluate_for_route(
            "issue-128", "worker-a", rep_ext_dismiss_absent,
            prior_events=routed_r1["events"], legacy_history_boundary=self.boundary, limit=5,
        )
        self.assertEqual(routed_b1_ext["revoked_clearance_reviews"], ["team::r1"])
        self.assertEqual(routed_b1_ext["route_recommendation"], "fix")

        # S1 (round 4) regression: dismissal processed EVEN when Git is temporarily unavailable!
        rep_outage_dismiss = verify_binding(
            self.root / "missing-repo-temporarily", "main", "feature",
            reviews=[],
            deterministic_evidence=[],
            dismissals=[{
                "review_id": "team::r1",
                "access_boundary": self.boundary,
                "by": "lead",
                "reason": "revoked during outage",
            }],
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(rep_outage_dismiss["git_status"], "missing_data")
        routed_outage = evaluate_for_route(
            "issue-128", "worker-a", rep_outage_dismiss,
            prior_events=routed_r1["events"], legacy_history_boundary=self.boundary, limit=5,
        )
        self.assertEqual(routed_outage["revoked_clearance_reviews"], ["team::r1"])
        # After Git returns, a clean R2 WITHOUT repeating the dismissal still sees 'lost-update' open!
        rep_r2_only = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r2], deterministic_evidence=[chk_b],
            access_boundary=self.boundary, authors=["worker-a"],
        )
        routed_after_outage = evaluate_for_route(
            "issue-128", "worker-a", rep_r2_only,
            prior_events=routed_outage["events"], legacy_history_boundary=self.boundary, limit=5,
        )
        self.assertEqual(routed_after_outage["route_recommendation"], "fix")

        # B2 (round 4) regression: spoofing access_boundary field on events embedded with boundary A
        # and foreign-issue history MUST both be rejected!
        t2_other = capture_target(self.repo, "main", "feature", access_boundary="synthetic/other-boundary")
        rep_other_bnd = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(t2_other, art_id="r-other", boundary="synthetic/other-boundary", inputs={})],
            deterministic_evidence=[self.make_check(t2_other, art_id="c-other", boundary="synthetic/other-boundary", inputs={})],
            access_boundary="synthetic/other-boundary",
            authors=["worker-a"],
        )
        with self.assertRaises(ValueError):
            evaluate_for_route("issue-128", "worker-a", rep_other_bnd, prior_events=routed_r1["events"], limit=5)

        spoofed_events = [dict(ev, access_boundary="synthetic/other-boundary") for ev in routed_r1["events"]]
        with self.assertRaises(ValueError):
            evaluate_for_route("issue-128", "worker-a", rep_other_bnd, prior_events=spoofed_events, limit=5)

        foreign_issue_events = routed_r1["events"] + [{
            "id": "rb-start:bnd=synthetic%2Ffactory-test:other-issue:x",
            "minute": 99, "issue": "other-issue", "kind": "started", "author": "worker-x", "revision": "x",
        }]
        with self.assertRaises(ValueError):
            evaluate_for_route(
                "issue-128", "worker-a", rep_r1,
                prior_events=foreign_issue_events, legacy_history_boundary=self.boundary, limit=5,
            )

        # S1 (round 3) & S2 (round 4) regressions: passed -> failed -> pending -> missing -> passed!
        chk_b_fail = self.make_check(t2, art_id="chk-b-fail", outcome="failed", inputs={})
        chk_b_pend = self.make_check(t2, art_id="chk-b-pend", outcome="pending", inputs={})
        rep_s1_pass1 = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r2], deterministic_evidence=[chk_b],
            access_boundary=self.boundary, authors=["worker-a"],
        )
        step_p1 = evaluate_for_route("issue-p2f2p", "worker-a", rep_s1_pass1, prior_events=[], limit=5)
        self.assertEqual(step_p1["route_recommendation"], "operator decision")

        rep_s1_fail = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r2], deterministic_evidence=[chk_b_fail],
            access_boundary=self.boundary, authors=["worker-a"],
        )
        step_fail = evaluate_for_route(
            "issue-p2f2p", "worker-a", rep_s1_fail, prior_events=step_p1["events"], limit=5
        )
        self.assertEqual(step_fail["route_recommendation"], "fix")

        # S2 (round 4): failed -> pending and failed -> missing report 'supply missing data', NOT 'fix'!
        rep_s2_pend = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r2], deterministic_evidence=[chk_b_pend],
            access_boundary=self.boundary, authors=["worker-a"],
        )
        step_pend = evaluate_for_route(
            "issue-p2f2p", "worker-a", rep_s2_pend, prior_events=step_fail["events"], limit=5
        )
        self.assertEqual(step_pend["route_recommendation"], "supply missing data")
        self.assertTrue(step_pend["raw_route_output_overridden"])

        rep_s2_missing = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r2], deterministic_evidence=[],
            access_boundary=self.boundary, authors=["worker-a"],
        )
        step_missing = evaluate_for_route(
            "issue-p2f2p", "worker-a", rep_s2_missing, prior_events=step_fail["events"], limit=5
        )
        self.assertEqual(step_missing["route_recommendation"], "supply missing data")
        self.assertTrue(step_missing["raw_route_output_overridden"])

        rep_s1_pass2 = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r2], deterministic_evidence=[chk_b],
            access_boundary=self.boundary, authors=["worker-a"],
        )
        step_p2 = evaluate_for_route(
            "issue-p2f2p", "worker-a", rep_s1_pass2, prior_events=step_fail["events"], limit=5
        )
        self.assertEqual(step_p2["route_recommendation"], "operator decision")

        # S2 (round 3) & S3 (round 4): checks-only input change AND scope-only ('review' -> 'all')
        # change with identical digest do NOT manufacture an extra review round!
        (self.inputs_dir / "check_only.txt").write_text("chk-v1\n", encoding="utf-8")
        (self.inputs_dir / "scope_pkt.txt").write_text("same-bytes\n", encoding="utf-8")
        chk_inputs_v1 = hash_generated_inputs(
            self.inputs_dir,
            {"check_only": "check_only.txt", "scope_pkt": "scope_pkt.txt"},
            applies_to={"check_only": "checks", "scope_pkt": "review"},
        )
        t_ck1 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=chk_inputs_v1
        )
        rev_ck = self.make_review(
            t_ck1, art_id="rev-ck", inputs={"scope_pkt": chk_inputs_v1["scope_pkt"]["sha256"]}
        )
        chk_ck1 = self.make_check(
            t_ck1, art_id="chk-ck1", inputs={"check_only": chk_inputs_v1["check_only"]["sha256"]}
        )
        rep_ck1 = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_ck], deterministic_evidence=[chk_ck1],
            generated_inputs=chk_inputs_v1, access_boundary=self.boundary, authors=["worker-a"],
        )
        step_ck1 = evaluate_for_route("issue-ck", "worker-a", rep_ck1, prior_events=[], limit=2)
        self.assertEqual(step_ck1["route_recommendation"], "operator decision")

        # Change check_only bytes AND change scope_pkt from 'review' to 'all' (same bytes!).
        (self.inputs_dir / "check_only.txt").write_text("chk-v2\n", encoding="utf-8")
        chk_inputs_v2 = hash_generated_inputs(
            self.inputs_dir,
            {"check_only": "check_only.txt", "scope_pkt": "scope_pkt.txt"},
            applies_to={"check_only": "checks", "scope_pkt": "all"},
        )
        t_ck2 = capture_target(
            self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=chk_inputs_v2
        )
        chk_ck2 = self.make_check(
            t_ck2,
            art_id="chk-ck2",
            inputs={
                "check_only": chk_inputs_v2["check_only"]["sha256"],
                "scope_pkt": chk_inputs_v2["scope_pkt"]["sha256"],
            },
        )
        rep_ck2 = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_ck], deterministic_evidence=[chk_ck2],
            generated_inputs=chk_inputs_v2, access_boundary=self.boundary, authors=["worker-a"],
        )
        step_ck2 = evaluate_for_route("issue-ck", "worker-a", rep_ck2, prior_events=step_ck1["events"], limit=2)
        self.assertEqual(step_ck2["route_recommendation"], "operator decision")
        self.assertEqual(step_ck2["raw_route_output"]["issues"]["issue-ck"]["review_rounds"], 1)

        # S5 (round 4) regression: cold-start clearance referencing unknown finding returns incomplete history!
        rev_unknown_fix = self.make_review(
            t2,
            art_id="rev-unk-fix",
            reviewer="reviewer-b",
            inputs={},
            fixed=[{"id": "missing-finding", "evidence": {"command": "synthetic-check", "observed": "passed"}}],
        )
        rep_unk_fix = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_unknown_fix], deterministic_evidence=[chk_b],
            access_boundary=self.boundary, authors=["worker-a"],
        )
        self.assertEqual(rep_unk_fix["overall_status"], "current")
        routed_unk = evaluate_for_route("issue-cold", "worker-a", rep_unk_fix, prior_events=[], limit=5)
        self.assertEqual(routed_unk["route_recommendation"], "supply missing data")
        self.assertEqual(routed_unk["unknown_fixed_findings"], ["missing-finding"])
        self.assertTrue(routed_unk["raw_route_output_overridden"])

        # S8 regression: same-revision dismissal without replacement sets raw_route_output_overridden=True.
        rep_dismiss_only = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r1],
            deterministic_evidence=[chk_b],
            dismissals=[{
                "review_id": "team::r1",
                "access_boundary": self.boundary,
                "by": "lead",
                "reason": "revoked",
            }],
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        routed_s8 = evaluate_for_route(
            "issue-128", "worker-a", rep_dismiss_only,
            prior_events=routed_r1["events"], legacy_history_boundary=self.boundary, limit=5,
        )
        self.assertEqual(routed_s8["route_recommendation"], "fix")

        # Pure approval dismissal on a fresh issue (no prior blocker) triggers binding override cleanly.
        rep_clean_only = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r2], deterministic_evidence=[chk_b],
            access_boundary=self.boundary, authors=["worker-a"],
        )
        routed_clean = evaluate_for_route("issue-s8", "worker-a", rep_clean_only, prior_events=[], limit=5)
        self.assertEqual(routed_clean["route_recommendation"], "operator decision")
        rep_clean_dismissed = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_r2], deterministic_evidence=[chk_b],
            dismissals=[{
                "review_id": "r2-clean",
                "access_boundary": self.boundary,
                "by": "lead",
                "reason": "revoked",
            }],
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        routed_overridden = evaluate_for_route(
            "issue-s8", "worker-a", rep_clean_dismissed, prior_events=routed_clean["events"], limit=5
        )
        self.assertEqual(routed_overridden["route_recommendation"], "review")
        self.assertTrue(routed_overridden["raw_route_output_overridden"])
        self.assertIsNotNone(routed_overridden["binding_override_reason"])

        # S2 regression: A -> B -> A return (both commit revert and generated-input restoration) never crashes!
        inputs_v1 = self.current_inputs()
        self.git("reset", "--hard", self.head_v1)
        ta = capture_target(self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs_v1)
        rep_a1 = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(ta, art_id="ra1")],
            deterministic_evidence=[self.make_check(ta, art_id="ca1")],
            generated_inputs=inputs_v1, access_boundary=self.boundary, authors=["worker-a"],
        )
        step_a1 = evaluate_for_route("issue-aba", "worker-a", rep_a1, prior_events=[], limit=5)

        (self.inputs_dir / "codegen.json").write_text('{"v":2}\n', encoding="utf-8")
        inputs_v2 = self.current_inputs()
        tb = capture_target(self.repo, "main", "feature", access_boundary=self.boundary, generated_inputs=inputs_v2)
        rep_b = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(tb, art_id="rb1")],
            deterministic_evidence=[self.make_check(tb, art_id="cb1")],
            generated_inputs=inputs_v2, access_boundary=self.boundary, authors=["worker-a"],
        )
        step_b = evaluate_for_route("issue-aba", "worker-a", rep_b, prior_events=step_a1["events"], limit=5)

        (self.inputs_dir / "codegen.json").write_text('{"v":1}\n', encoding="utf-8")
        inputs_v1_restored = self.current_inputs()
        rep_a2 = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(ta, art_id="ra2")],
            deterministic_evidence=[self.make_check(ta, art_id="ca1")],
            generated_inputs=inputs_v1_restored, access_boundary=self.boundary, authors=["worker-a"],
        )
        step_a2 = evaluate_for_route("issue-aba", "worker-a", rep_a2, prior_events=step_b["events"], limit=5)
        self.assertIn("#occ=2", step_a2["bound_revision_id"])
        self.assertEqual(step_a2["route_recommendation"], "operator decision")

        # Demonstrate route gap directly.
        self.commit({"app.py": "def calc():\n    return 99\n"}, "Repair for gap demo")
        gap = demonstrate_route_gap(self.repo, "main", self.head_v1, "feature", access_boundary=self.boundary)
        self.assertEqual(gap["unbound_route_recommendation"], "operator decision")
        self.assertEqual(gap["bound_route_recommendation"], "review")

    def test_moving_refs_during_inspection_rejected_and_cannot_synthesize_phantom_pair(self):
        # S6 (round 4) regression: refs begin at (B0, H1), atomically move to (B1, H0) between
        # base and head lookup -> must fail closed as missing_data (moving_refs), NEVER current!
        t_b0_h0 = capture_target(self.repo, "refs/heads/main", "refs/heads/feature", access_boundary=self.boundary)
        b0, h0 = t_b0_h0["base"], t_b0_h0["head"]
        old_review = self.make_review(t_b0_h0, art_id="rev-b0-h0", inputs={})
        old_check = self.make_check(t_b0_h0, art_id="chk-b0-h0", inputs={})

        # Create H1 on feature and B1 on main (leaving refs at B0, H1 initially).
        self.commit({"app.py": "def calc():\n    return 11\n"}, "Feature H1")
        h1 = self.rev_parse("feature")
        self.git("checkout", "main")
        self.commit({"base_next.txt": "B1\n"}, "Main B1")
        b1 = self.rev_parse("main")
        # Set live refs to (B0, H1).
        self.git("update-ref", "refs/heads/main", b0)
        self.git("update-ref", "refs/heads/feature", h1)

        orig_resolve = ReadOnlyGitContext.resolve_commit
        moved = {"done": False}

        def resolve_with_race(ctx_self, rev):
            oid = orig_resolve(ctx_self, rev)
            if rev == "refs/heads/main" and not moved["done"]:
                moved["done"] = True
                # Atomically move refs to (B1, H0) right after base B0 was read!
                self.git("update-ref", "refs/heads/main", b1)
                self.git("update-ref", "refs/heads/feature", h0)
            return oid

        with mock.patch.object(ReadOnlyGitContext, "resolve_commit", autospec=True, side_effect=resolve_with_race):
            rep = verify_binding(
                self.repo, "refs/heads/main", "refs/heads/feature",
                reviews=[old_review],
                deterministic_evidence=[old_check],
                access_boundary=self.boundary,
                authors=["worker-a"],
            )
        self.assertEqual(rep["git_status"], "missing_data")
        self.assertEqual(rep["overall_status"], "missing_data")
        self.assertEqual(rep["target"]["reason"], "moving_refs")
        self.assertFalse(rep["reviews"][0]["counts_as_current"])

    def test_sequential_ref_revalidation_documents_residual_torn_read(self):
        self.commit({"new.txt": "patch\n"}, "Feature H1")
        h1 = self.rev_parse("feature")
        self.git("checkout", "main")
        self.commit({"base.txt": "base\n"}, "Base B1")
        states = [(self.base_v1, self.head_v1), (self.rev_parse("main"), h1)]
        observations = iter(states * 2)

        def resolve(rev):
            return next(observations)[("main", "feature").index(rev)]

        with mock.patch.object(ReadOnlyGitContext, "resolve_commit", side_effect=resolve):
            target = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        self.assertEqual(target["git_status"], "ok")
        self.assertNotIn((target["base"], target["head"]), states)
        guide = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        self.assertIn("torn read", guide.split("## Limitations")[-1].lower())

    def test_superseding_refreshed_check_clears_refresh_list(self):
        t1 = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        old_chk = self.make_check(t1, art_id="chk-old", name="unit-tests", inputs={})
        self.commit({"app.py": "def calc():\n    return 10\n"}, "Repair v2")
        t2 = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        new_chk = self.make_check(t2, art_id="chk-new", name="unit-tests", inputs={})
        new_rev = self.make_review(t2, art_id="rev-new", inputs={})

        rep = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(t1, art_id="rev-old", inputs={}), new_rev],
            deterministic_evidence=[old_chk, new_chk],
            access_boundary=self.boundary,
            authors=["worker-a"],
        )
        self.assertEqual(rep["overall_status"], "current")
        self.assertEqual(rep["refresh_required"]["deterministic_evidence_to_refresh"], [])
        self.assertEqual(rep["deterministic_evidence"][0]["superseded_by"], "chk-new")
        self.assertEqual(rep["reviews"][0]["superseded_by"], "rev-new")

    def test_cli_capture_verify_self_validation_blocked_malformed_json_and_demo(self):
        cli_env = dict(self.env, PYTHONPATH=str(REPO_ROOT))
        cap = subprocess.run(
            [
                sys.executable, "-m", "review.revision_binding", "capture",
                "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                "--boundary", self.boundary,
                "--inputs-root", str(self.inputs_dir),
                "--input", "review_packet=review_packet.txt:review",
                "--input", "codegen=codegen.json:all",
            ],
            cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(cap.returncode, 0, cap.stderr)
        target = json.loads(cap.stdout)

        art_file = self.root / "artifacts.json"
        art_file.write_text(json.dumps({
            "access_boundary": self.boundary,
            "generated_inputs": target["generated_inputs"],
            "reviews": [self.make_review(target)],
            "deterministic_evidence": [self.make_check(target)],
        }), encoding="utf-8")

        # B3 (round 3) regression: artifact-level 'authors' attempting to suppress a negative review
        # MUST be rejected by CLI (exit 2), and even when a reviewer is in authors, a negative review
        # is never silently suppressed into 'current'!
        suppress_file = self.root / "suppress_neg.json"
        suppress_file.write_text(json.dumps({
            "authors": ["reviewer-b"],
            "reviews": [
                self.make_review(target, art_id="r-ok", reviewer="reviewer-a", verdict="approved"),
                self.make_review(
                    target, art_id="r-neg", reviewer="reviewer-b", verdict="changes_requested",
                    findings=[{"id": "b1", "severity": "blocker", "scope": "in", "claim": "Real defect"}],
                ),
            ],
            "deterministic_evidence": [self.make_check(target)],
        }), encoding="utf-8")
        ver_suppress = subprocess.run(
            [
                sys.executable, "-m", "review.revision_binding", "verify",
                "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                "--artifacts", str(suppress_file),
                "--boundary", self.boundary,
                "--author", "worker-a",
                "--inputs-root", str(self.inputs_dir),
                "--input", "review_packet=review_packet.txt:review",
                "--input", "codegen=codegen.json:all",
            ],
            cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(ver_suppress.returncode, 2)
        self.assertIn("--author", ver_suppress.stderr)

        # B3 (round 4) regression: omitting --author MUST NOT allow self-approval (or any positive review)
        # to return exit 0 / overall_status == 'current'!
        ver_no_author = subprocess.run(
            [
                sys.executable, "-m", "review.revision_binding", "verify",
                "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                "--artifacts", str(art_file),
                "--boundary", self.boundary,
                "--inputs-root", str(self.inputs_dir),
                "--input", "review_packet=review_packet.txt:review",
                "--input", "codegen=codegen.json:all",
            ],
            cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(ver_no_author.returncode, 2)
        parsed_no_author = json.loads(ver_no_author.stdout)
        self.assertEqual(parsed_no_author["overall_status"], "missing_data")
        self.assertFalse(parsed_no_author["reviewer_independence_verified"])
        self.assertIn("missing_author_observations", parsed_no_author["reviews"][0]["invalidation_reasons"])

        ver_ok = subprocess.run(
            [
                sys.executable, "-m", "review.revision_binding", "verify",
                "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                "--artifacts", str(art_file),
                "--boundary", self.boundary,
                "--author", "worker-a",
                "--inputs-root", str(self.inputs_dir),
                "--input", "review_packet=review_packet.txt:review",
                "--input", "codegen=codegen.json:all",
                "--brief",
            ],
            cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(ver_ok.returncode, 0, ver_ok.stderr)
        self.assertIn("overall=current", ver_ok.stdout)

        # Independent --author catches self-review even if artifacts.json omits authors.
        self_review_file = self.root / "self_review.json"
        self_review_file.write_text(json.dumps({
            "reviews": [self.make_review(target, reviewer="reviewer-a")],
            "deterministic_evidence": [self.make_check(target)],
        }), encoding="utf-8")
        ver_self = subprocess.run(
            [
                sys.executable, "-m", "review.revision_binding", "verify",
                "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                "--artifacts", str(self_review_file),
                "--boundary", self.boundary,
                "--author", "reviewer-a",
                "--inputs-root", str(self.inputs_dir),
                "--input", "review_packet=review_packet.txt:review",
                "--input", "codegen=codegen.json:all",
            ],
            cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(ver_self.returncode, 2)
        self.assertEqual(json.loads(ver_self.stdout)["reviews"][0]["status"], "boundary_rejected")

        # B3: Modify file on disk and omit --input -> exit 2.
        (self.inputs_dir / "review_packet.txt").write_text("packet-modified\n", encoding="utf-8")
        ver_no_inputs = subprocess.run(
            [
                sys.executable, "-m", "review.revision_binding", "verify",
                "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                "--artifacts", str(art_file),
                "--boundary", self.boundary,
            ],
            cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(ver_no_inputs.returncode, 2, ver_no_inputs.stderr)
        self.assertEqual(json.loads(ver_no_inputs.stdout)["overall_status"], "missing_data")
        (self.inputs_dir / "review_packet.txt").write_text("packet-v1\n", encoding="utf-8")

        # B4/B5: Omit --boundary -> exit 2.
        ver_no_bnd = subprocess.run(
            [
                sys.executable, "-m", "review.revision_binding", "verify",
                "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                "--artifacts", str(art_file),
                "--inputs-root", str(self.inputs_dir),
                "--input", "review_packet=review_packet.txt:review",
                "--input", "codegen=codegen.json:all",
            ],
            cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(ver_no_bnd.returncode, 2, ver_no_bnd.stderr)
        self.assertEqual(json.loads(ver_no_bnd.stdout)["overall_status"], "missing_data")

        # S7/S5: Malformed dismissals: null and malformed authors exit cleanly with status 2.
        for bad_payload in (
            {"reviews": [], "dismissals": None},
            {"reviews": [], "authors": [{"login": "worker-a"}]},
        ):
            bad_file = self.root / "bad.json"
            bad_file.write_text(json.dumps(bad_payload), encoding="utf-8")
            ver_bad = subprocess.run(
                [
                    sys.executable, "-m", "review.revision_binding", "verify",
                    "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                    "--artifacts", str(bad_file),
                ],
                cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(ver_bad.returncode, 2)
            self.assertIn("error:", ver_bad.stderr)
            self.assertNotIn("Traceback", ver_bad.stderr)

        # Amend -> repeated tree -> exit 1 with reused deterministic check.
        self.git("commit", "--amend", "-m", "Amended message")
        ver_stale = subprocess.run(
            [
                sys.executable, "-m", "review.revision_binding", "verify",
                "--repo", str(self.repo), "--base", "refs/heads/main", "--head", "refs/heads/feature",
                "--artifacts", str(art_file),
                "--boundary", self.boundary,
                "--inputs-root", str(self.inputs_dir),
                "--input", "review_packet=review_packet.txt:review",
                "--input", "codegen=codegen.json:all",
                "--brief",
            ],
            cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(ver_stale.returncode, 1, ver_stale.stderr)
        self.assertIn("reusable_checks=unit-tests(reused)", ver_stale.stdout)

        demo = subprocess.run(
            [sys.executable, "-m", "review.revision_binding", "demo", "--brief"],
            cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(demo.returncode, 0, demo.stderr)
        self.assertIn("force_push_route_gap: unbound_route=operator decision; bound_route=review", demo.stdout)


if __name__ == "__main__":
    unittest.main()
