"""Synthetic checks only. All repositories, homes and CLI inputs are disposable."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from metrics.release_coverage import report
from metrics.release_coverage.demo import example, git


class CoverageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.repo = self.home / "repo"
        self.query, self.releases, self.receipt = example(self.repo)
        self.build = self.releases[1]["assets"][0]
        self.port = self.releases[2]["backport"]

    def rows(self):
        return report(self.repo, self.query, self.releases, self.receipt)

    def cli(self, invalid=False, raw=None):
        args = [sys.executable, "-m", "metrics.release_coverage", "--repo", self.repo]
        for name, obj in (("query", self.query), ("releases", self.releases),
                          ("receipt", self.receipt)):
            if obj is not None:
                path = self.home / name
                path.write_text(raw if name == "query" and raw else json.dumps(obj), encoding="ascii")
                args.extend(["--" + name, path])
        result = subprocess.run(args, capture_output=True, timeout=15,
                                env=dict(HOME=str(self.home), PATH=os.defpath,
                                         PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1"))
        if invalid:
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"Invalid arguments, scope or input. See --help.\n")
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertNotIn(b"acceptance/widgets", result.stdout)
        return json.loads(result.stdout)

    def test_old_new_and_cherry_pick_survive_cli_join(self):
        self.releases.reverse()
        old, new, port = self.cli()
        self.assertEqual([old["tag"], new["tag"], port["tag"]], self.query["tags"])
        self.assertIs(old["included_in_tag"], False)
        self.assertIs(old["artifact_verified"], True)
        self.assertIsNone(old["installed_working"])
        self.assertEqual(old["installed_reason"], "different_tag")
        self.assertEqual(new, dict(tag="v2", included_in_tag=True, tag_reason="ancestor",
                                   artifact_verified=True, artifact_reason="digest_match",
                                   withdrawn=False, installed_working=False, installed_reason="probe_failed"))
        self.assertIsNone(port["included_in_tag"])
        self.assertEqual(port["tag_reason"], "backport_missing_equivalence")
        self.assertTrue(port["artifact_verified"])
        self.assertIsNone(port["installed_working"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(git(self.repo, "branch", "--show-current"), "main")

    def test_backport_needs_attestation_and_reachable_target(self):
        self.port["evidence"] = "equivalence-7"
        row = self.rows()[2]
        self.assertTrue(row["included_in_tag"])
        self.assertEqual(row["tag_reason"], "attested_backport")
        self.port["target"] = self.releases[1]["revision"]
        row = self.rows()[2]
        self.assertIs(row["included_in_tag"], False)
        self.assertEqual(row["tag_reason"], "backport_not_in_tag")
        self.port["source"] = self.port["target"]
        self.cli(invalid=True)

    def test_digest_failure_unknown_verification_and_withdrawal_preserve_probe(self):
        self.receipt["passed"] = True
        self.build["withdrawn"] = True
        self.build["observed_sha256"] = "a" * 64
        row = self.rows()[1]
        self.assertTrue(row["withdrawn"])
        self.assertIs(row["artifact_verified"], False)
        self.assertEqual(row["artifact_reason"], "digest_mismatch")
        self.assertTrue(row["installed_working"])
        del self.build["observed_sha256"]
        row = self.rows()[1]
        self.assertIsNone(row["artifact_verified"])
        self.assertEqual(row["artifact_reason"], "verification_missing")
        self.assertTrue(row["installed_working"])

    def test_missing_release_asset_and_receipt_are_not_failures(self):
        self.receipt = None
        self.releases.pop(0)
        self.releases[0]["assets"] = []
        old, new, _ = self.cli()
        self.assertIs(old["included_in_tag"], False)
        self.assertIsNone(old["artifact_verified"])
        self.assertEqual(old["artifact_reason"], "release_missing")
        self.assertTrue(new["included_in_tag"])
        self.assertIsNone(new["artifact_verified"])
        self.assertIsNone(new["withdrawn"])
        self.assertEqual(new["artifact_reason"], "asset_missing")
        self.assertIsNone(new["installed_working"])
        self.assertEqual(new["installed_reason"], "receipt_missing")

    def test_platform_build_and_receipt_must_match(self):
        self.receipt["passed"] = True
        self.build["platform"] = "linux-x64"
        row = self.rows()[1]
        self.assertEqual(row["artifact_reason"], "platform_mismatch")
        self.assertIsNone(row["artifact_verified"])
        self.assertIsNone(row["installed_working"])
        self.releases[1]["assets"].append(dict(self.build, platform="linux-arm64"))
        self.receipt["platform"] = "linux-x64"
        row = self.rows()[1]
        self.assertTrue(row["artifact_verified"])
        self.assertEqual(row["installed_reason"], "platform_mismatch")
        self.assertIsNone(row["installed_working"])
        self.receipt["platform"] = "linux-arm64"
        self.receipt["sha256"] = "0" * 64
        row = self.rows()[1]
        self.assertEqual(row["installed_reason"], "different_build")
        self.assertIsNone(row["installed_working"])

    def test_wrong_revision_and_unknown_probe(self):
        self.build["revision"] = self.query["revision"]
        self.receipt["passed"] = None
        row = self.rows()[1]
        self.assertIs(row["artifact_verified"], False)
        self.assertEqual(row["artifact_reason"], "build_revision_mismatch")
        self.assertIsNone(row["installed_working"])
        self.assertEqual(row["installed_reason"], "result_missing")

    def test_receipt_for_old_client_does_not_credit_new_build(self):
        self.receipt.update(tag="v1", sha256=self.releases[0]["assets"][0]["sha256"])
        old, new, _ = self.rows()
        self.assertIs(old["installed_working"], False)
        self.assertTrue(new["included_in_tag"])
        self.assertIsNone(new["installed_working"])

    def test_older_installed_tag_outside_query_never_expands_git_scope(self):
        self.receipt.update(tag="v1", sha256=self.releases[0]["assets"][0]["sha256"])
        self.query["tags"] = ["v2"]
        self.releases = [self.releases[1]]
        row, = self.cli()
        self.assertEqual(row["tag"], "v2")
        self.assertTrue(row["included_in_tag"])
        self.assertTrue(row["artifact_verified"])
        self.assertIsNone(row["installed_working"])
        self.assertEqual(row["installed_reason"], "different_tag")
        with patch("metrics.release_coverage.inclusion", return_value=(True, "ancestor")) as check:
            self.assertEqual(self.rows(), [row])
            check.assert_called_once_with(self.repo, self.query["revision"], "v2", self.releases[0])

    def test_undeclared_pick_can_only_rule_out_direct_ancestry(self):
        del self.releases[2]["backport"]
        self.assertEqual(self.rows()[2]["tag_reason"], "not_ancestor_no_backport_claim")

    def test_moved_and_absent_tags_do_not_erase_other_stages(self):
        git(self.repo, "tag", "-f", "v1", "main")
        git(self.repo, "tag", "-d", "v2")
        old, new, _ = self.rows()
        self.assertEqual(old["tag_reason"], "tag_revision_mismatch")
        self.assertIsNone(old["included_in_tag"])
        self.assertEqual(new["tag_reason"], "history_unavailable")
        self.assertIsNone(new["included_in_tag"])
        self.assertTrue(new["artifact_verified"])
        self.assertIs(new["installed_working"], False)

    def test_missing_commit_and_git_failure_are_unknown(self):
        self.query["revision"] = self.receipt["revision"] = self.port["source"] = "1" * 40
        self.assertTrue(all(r["included_in_tag"] is None for r in self.rows()))
        with patch("subprocess.check_output", side_effect=OSError):
            self.assertIsNone(self.rows()[1]["included_in_tag"])

    def test_shallow_history_alternates_and_symbolic_refs_are_unknown(self):
        meta = self.repo / ".git"
        for path in (meta / "shallow", meta / "objects/info/alternates"):
            path.write_bytes(b"")
            self.assertTrue(all(r["included_in_tag"] is None for r in self.rows()))
            path.unlink()
        (meta / "refs/tags/v2").write_bytes(b"ref: refs/heads/main\n")
        self.assertIsNone(self.rows()[1]["included_in_tag"])

    def test_unreadable_parent_is_not_negative_ancestry(self):
        missing = self.releases[1]["revision"]
        git(self.repo, "commit", "-qm", "another", "--allow-empty")
        git(self.repo, "tag", "-f", "v2")
        self.releases[1]["revision"] = self.build["revision"] = git(self.repo, "rev-parse", "HEAD")
        (self.repo / ".git" / "objects" / missing[:2] / missing[2:]).unlink()
        row = self.rows()[1]
        self.assertIsNone(row["included_in_tag"])
        self.assertEqual(row["tag_reason"], "history_unavailable")
        self.assertTrue(row["artifact_verified"])
        self.assertIs(row["installed_working"], False)

    def test_packed_refs_and_objects_in_both_formats(self):
        for algorithm in ("sha1", "sha256"):
            repo = self.home / algorithm
            inputs = example(repo, algorithm)
            git(repo, "gc", "--quiet")
            self.assertEqual(report(repo, *inputs), self.rows())

    def test_no_ambient_git_context_or_replacement_refs(self):
        git(self.repo, "replace", self.releases[0]["revision"], self.query["revision"])
        with patch.dict(os.environ, GIT_DIR="elsewhere", GIT_OBJECT_DIRECTORY="elsewhere",
                        GIT_CONFIG_COUNT="1", GIT_ALLOW_PROTOCOL="file"):
            with patch("subprocess.check_output", wraps=subprocess.check_output) as commands:
                old, new, _ = self.rows()
        self.assertIs(old["included_in_tag"], False)
        self.assertTrue(new["included_in_tag"])
        for call in commands.call_args_list:
            self.assertIn(call.args[0][1], ("init", "rev-parse", "cat-file", "merge-base"))
            env = call.kwargs["env"]
            self.assertNotIn("GIT_CONFIG_COUNT", env)
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")

    def test_mismatched_scope_rejected_before_git(self):
        with patch("metrics.release_coverage.inclusion", side_effect=AssertionError):
            for key in ("project", "repository", "issue", "acceptance_id", "revision", "probe"):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    report(self.repo, self.query, self.releases, dict(self.receipt, **{key: "elsewhere"}))
            for key in ("project", "repository", "tag"):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    report(self.repo, self.query, [dict(self.releases[0], **{key: "elsewhere"})])
        self.receipt["project"] = "private-fixture"
        self.cli(invalid=True)

    def test_conflicts_bad_types_and_unapproved_expressions(self):
        for obj, key, value in ((self.receipt, "passed", 1), (self.receipt, "issue", True),
                                (self.receipt, "tag", "../v1"),
                                (self.build, "withdrawn", "false"), (self.build, "sha256", "short"),
                                (self.query, "tags", ["../main"]), (self.query, "revision", "HEAD"),
                                (self.query, "tags", ["v2", "v2"]),
                                (self.releases[1], "assets", [self.build, deepcopy(self.build)])):
            with self.subTest(key=key), patch.dict(obj, {key: value}), self.assertRaises(ValueError):
                self.rows()
        self.releases.append(deepcopy(self.releases[0]))
        self.cli(invalid=True)

    def test_acceptance_needs_evidence_and_json_keys_must_be_unique(self):
        self.cli(invalid=True, raw='{"project":"sample",' + json.dumps(self.query)[1:])
        del self.query["acceptance"]["evidence"]
        self.cli(invalid=True)

    def test_deep_json_gets_generic_diagnostic(self):
        self.cli(invalid=True, raw="[" * 10000)
