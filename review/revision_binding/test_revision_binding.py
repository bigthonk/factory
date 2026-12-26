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
        # B1 regression: colliding branch and tag named 'feature' at different commits.
        t1 = capture_target(self.repo, "refs/heads/main", "refs/heads/feature", access_boundary=self.boundary)
        old_review = self.make_review(t1, inputs={})
        old_check = self.make_check(t1, inputs={})

        # Pin a tag named 'feature' at approved head_v1, then advance branch 'feature' to unreviewed commit.
        self.git("tag", "feature", self.head_v1)
        self.commit({"app.py": "def calc():\n    return 77\n"}, "Unreviewed repair on branch")

        # Ambiguous short name 'feature' MUST fail closed as missing_data (never select the old tag!).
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

        # Explicit full ref resolves the moved branch and marks the old approval stale.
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
        # S5 regression: repo with custom merge driver must be rejected without running driver.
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

    def test_nondeterministic_exact_current_not_reported_as_reusable_and_incompatible_scopes_blocked(self):
        # S1 regression: exact-current deterministic=False is NOT reusable deterministic evidence.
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
        # Non-deterministic evidence alone cannot satisfy deterministic_status == 'current'.
        self.assertEqual(rep_nondet["deterministic_status"], "missing_data")
        self.assertEqual(rep_nondet["overall_status"], "missing_data")

        # S2 regression: weaker candidate_tree check cannot supersede stale revision-scoped check of same name.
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

    def test_changed_generated_inputs_and_missing_current_input(self):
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

        report_missing = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev],
            deterministic_evidence=[chk],
            generated_inputs={},
            access_boundary=self.boundary,
        )
        self.assertEqual(report_missing["overall_status"], "missing_data")
        self.assertEqual(report_missing["review_status"], "missing_data")
        self.assertEqual(report_missing["deterministic_status"], "missing_data")
        self.assertIn("missing_current_generated_input", report_missing["reviews"][0]["invalidation_reasons"])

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
            dismissals=[{"review_id": "rev-ext", "by": "lead", "reason": "needs fresh pass"}],
            generated_inputs=inputs,
            access_boundary=self.boundary,
        )
        self.assertEqual(report_ext["overall_status"], "refresh_required")
        self.assertEqual(report_ext["review_status"], "refresh_required")
        self.assertEqual(report_ext["deterministic_status"], "current")
        self.assertEqual(report_ext["reviews"][0]["status"], "dismissed")
        self.assertFalse(report_ext["reviews"][0]["counts_as_current"])
        self.assertTrue(report_ext["reviews"][0]["dismissed"])
        self.assertEqual(report_ext["reviews"][0]["dismissal"]["reason"], "needs fresh pass")

        rev_inline = self.make_review(t1, art_id="rev-in", state="dismissed")
        report_inline = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_inline],
            deterministic_evidence=[chk],
            generated_inputs=inputs,
            access_boundary=self.boundary,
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

        # 1. Genuine negative review alongside a positive review -> negative.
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

        # 2. S3 regression: incomplete negative review alongside a current approval -> missing_data!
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

        # 3. Genuine failed deterministic check -> negative.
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

        # 4. Inconclusive check -> missing_data, NOT negative!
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

        # 5. Unbound review (abbreviated SHA) -> missing_data, NOT negative!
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

        # 6. Conflicting deterministic checks (passed AND failed on identical target) -> missing_data.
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

    def test_access_boundaries_missing_target_boundary_and_symlink_root_containment(self):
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

        # B4 regression: omitted target boundary MUST NOT allow mixed repo-a / repo-b artifacts!
        rev_a = self.make_review(t1, art_id="rev-a", boundary="synthetic/repo-a", inputs={})
        chk_b = self.make_check(t1, art_id="chk-b", boundary="synthetic/repo-b", inputs={})
        rep_no_target_bnd = verify_binding(
            self.repo, "main", "feature",
            reviews=[rev_a],
            deterministic_evidence=[chk_b],
            access_boundary=None,
        )
        self.assertEqual(rep_no_target_bnd["overall_status"], "missing_data")
        self.assertEqual(rep_no_target_bnd["reviews"][0]["status"], "missing_data")
        self.assertIn("missing_target_access_boundary", rep_no_target_bnd["reviews"][0]["invalidation_reasons"])
        self.assertEqual(rep_no_target_bnd["deterministic_evidence"][0]["status"], "missing_data")

        # S4 regression: symlink as inputs_root (and symlink parent) MUST be rejected!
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

        # Path traversal, absolute path, file symlink, and .git path rejected.
        escape_link = self.inputs_dir / "link.txt"
        escape_link.symlink_to(outside_dir / "secret.txt")
        for bad_path in ("../outside/secret.txt", str(outside_dir / "secret.txt"), "link.txt", ".git/config"):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(ValueError):
                    hash_generated_inputs(self.inputs_dir, {"bad": bad_path})

    def test_historical_diff_cap_does_not_duplicate_report_entries(self):
        # S6 regression: GitUnavailable during historical diff is isolated per artifact; no duplicate IDs.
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

    def test_composition_binding_tracks_sibling_branches_merge_order_and_determinism(self):
        # B2 regression: sibling branch movement and merge-order changes invalidate composition check.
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
        bound_compose = bind_compose_report(
            compose_report,
            repo=wt,
            artifact_id="compose-1",
            base_branch="main",
            head_branch="feature",
            deterministic=True,
            access_boundary=self.boundary,
        )

        # 1. Valid when live composition input matches exact branches, tips, and merge order.
        comp_input_v1 = capture_composition_input(wt, "main", ["feature", "sibling"])
        rep_ok = verify_binding(
            wt, "main", "feature",
            reviews=[self.make_review(t1, inputs={})],
            deterministic_evidence=[bound_compose],
            generated_inputs=comp_input_v1,
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_ok["overall_status"], "current")

        # 2. Omitting live composition input fails closed as missing_data.
        rep_missing = verify_binding(
            wt, "main", "feature",
            reviews=[self.make_review(t1, inputs={})],
            deterministic_evidence=[bound_compose],
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_missing["deterministic_status"], "missing_data")

        # 3. Changing merge order invalidates the composition artifact even if all tips match.
        comp_input_reordered = capture_composition_input(wt, "main", ["sibling", "feature"])
        rep_order = verify_binding(
            wt, "main", "feature",
            reviews=[self.make_review(t1, inputs={})],
            deterministic_evidence=[bound_compose],
            generated_inputs=comp_input_reordered,
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_order["deterministic_status"], "refresh_required")
        self.assertEqual(rep_order["deterministic_evidence"][0]["status"], "stale")

        # 4. Advancing sibling branch while leaving main and feature untouched invalidates composition!
        self.git("checkout", "sibling")
        self.commit({"sibling.py": "S = 2\n"}, "Sibling v2")
        comp_input_v2 = capture_composition_input(wt, "main", ["feature", "sibling"])
        rep_sib = verify_binding(
            wt, "main", "feature",
            reviews=[self.make_review(t1, inputs={})],
            deterministic_evidence=[bound_compose],
            generated_inputs=comp_input_v2,
            access_boundary=self.boundary,
        )
        self.assertEqual(rep_sib["deterministic_status"], "refresh_required")
        self.assertIn("generated_input_changed", rep_sib["deterministic_evidence"][0]["invalidation_reasons"])

        # 5. Non-deterministic compose declaration is never reported as reusable, and
        # fabricated sibling OIDs not in repo are rejected.
        bound_nondet = bind_compose_report(
            compose_report,
            repo=wt,
            artifact_id="compose-nd",
            base_branch="main",
            head_branch="feature",
            deterministic=False,
            access_boundary=self.boundary,
        )
        self.assertFalse(bound_nondet["deterministic"])
        fabricated = dict(compose_report, revisions=dict(compose_report["revisions"], sibling="a" * 40))
        with self.assertRaises(ValueError):
            bind_compose_report(
                fabricated,
                repo=wt,
                artifact_id="compose-fake",
                base_branch="main",
                head_branch="feature",
                deterministic=True,
                access_boundary=self.boundary,
            )

    def test_route_projection_preserves_unresolved_findings_and_review_limit(self):
        # B5 regression: unresolved blocker on rev A survives a clean rev B review lacking 'fixed'.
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

        # Repair commit B receives a clean review WITHOUT evidence clearing 'lost-update'.
        self.commit({"app.py": "def calc():\n    return 42\n"}, "Repair B")
        t2 = capture_target(self.repo, "main", "feature", access_boundary=self.boundary)
        rep_b = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(t2, art_id="rev-b", reviewer="reviewer-b", inputs={})],
            deterministic_evidence=[self.make_check(t2, art_id="chk-b", inputs={})],
            access_boundary=self.boundary,
        )
        routed = evaluate_for_route("issue-128", "worker-a", rep_b, prior_events=prior_events, limit=5)
        self.assertTrue(routed["history_preserved"])
        # Blocker from rev A MUST remain unresolved -> router recommends 'fix', NOT 'operator decision'!
        self.assertEqual(routed["route_recommendation"], "fix")
        self.assertEqual(
            [f["id"] for f in routed["route_output"]["issues"]["issue-128"]["unresolved"]],
            ["lost-update"],
        )

        # Review-round limit across prior history + current review MUST trigger 'adjudicate'!
        routed_limit = evaluate_for_route("issue-128", "worker-a", rep_b, prior_events=prior_events, limit=2)
        self.assertEqual(routed_limit["route_recommendation"], "adjudicate")
        self.assertEqual(routed_limit["route_output"]["issues"]["issue-128"]["review_rounds"], 2)

        # When rev B's bound review explicitly provides independent 'fixed' evidence, router clears it!
        rep_b_fixed = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(
                t2,
                art_id="rev-b-fix",
                reviewer="reviewer-b",
                inputs={},
                fixed=[{"id": "lost-update", "evidence": {"command": "test-writers", "observed": "count=2"}}],
            )],
            deterministic_evidence=[self.make_check(t2, art_id="chk-b", inputs={})],
            access_boundary=self.boundary,
        )
        routed_fixed = evaluate_for_route("issue-128", "worker-a", rep_b_fixed, prior_events=prior_events, limit=5)
        self.assertEqual(routed_fixed["route_recommendation"], "operator decision")

        # Dismissing rev-b-fix on the same revision MUST override prior route.py events!
        rep_b_dismissed = verify_binding(
            self.repo, "main", "feature",
            reviews=[self.make_review(t2, art_id="rev-b-fix", reviewer="reviewer-b", inputs={})],
            deterministic_evidence=[self.make_check(t2, art_id="chk-b", inputs={})],
            dismissals=[{"review_id": "rev-b-fix", "by": "lead", "reason": "revoked"}],
            access_boundary=self.boundary,
        )
        routed_dismissed = evaluate_for_route(
            "issue-128", "worker-a", rep_b_dismissed, prior_events=routed_fixed["events"], limit=5
        )
        self.assertEqual(routed_dismissed["route_recommendation"], "review")
        self.assertIsNotNone(routed_dismissed["binding_override_reason"])

        # Demonstrate route gap directly.
        gap = demonstrate_route_gap(self.repo, "main", self.head_v1, "feature", access_boundary=self.boundary)
        self.assertEqual(gap["unbound_route_recommendation"], "operator decision")
        self.assertEqual(gap["bound_route_recommendation"], "review")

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

        # B3 & B4 CLI regression: artifacts.json contains saved top-level generated_inputs and access_boundary.
        art_file = self.root / "artifacts.json"
        art_file.write_text(json.dumps({
            "access_boundary": self.boundary,
            "generated_inputs": target["generated_inputs"],
            "authors": ["worker-a"],
            "reviews": [self.make_review(target)],
            "deterministic_evidence": [self.make_check(target)],
        }), encoding="utf-8")

        # 1. With independent --boundary and --input -> exit 0.
        ver_ok = subprocess.run(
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
        self.assertEqual(ver_ok.returncode, 0, ver_ok.stderr)
        self.assertIn("overall=current", ver_ok.stdout)

        # 2. B3: Modify file on disk and omit --input -> MUST NOT reuse saved generated_inputs -> exit 2!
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

        # 3. B4: Omit --boundary -> MUST NOT inherit access_boundary from artifacts.json -> exit 2!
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

        # 4. S7: Malformed dismissals: null exits cleanly with status 2 and no Python traceback!
        bad_file = self.root / "bad_dismissals.json"
        bad_file.write_text(json.dumps({"reviews": [], "dismissals": None}), encoding="utf-8")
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

        # 5. Amend -> repeated tree -> exit 1 with reused deterministic check.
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

        # 6. demo --brief -> exit 0.
        demo = subprocess.run(
            [sys.executable, "-m", "review.revision_binding", "demo", "--brief"],
            cwd=REPO_ROOT, env=cli_env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(demo.returncode, 0, demo.stderr)
        self.assertIn("force_push_route_gap: unbound_route=operator decision; bound_route=review", demo.stdout)


if __name__ == "__main__":
    unittest.main()
