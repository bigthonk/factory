"""Offline unit and CLI tests for integrations/github/review_holds."""

from __future__ import annotations

import ast
import copy
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

from integrations.github import outcomes as github_outcomes
from integrations.github.review_holds.gh_reader import GhFetchError, fetch_live_queue
from integrations.github.review_holds.replay import LABELS_FIXTURE, QUEUE_FIXTURE, run_replay
from integrations.github.review_holds.scanner import (
    AccessBoundaryError,
    SchemaError,
    format_text_report,
    load_json_file,
    load_json_strict,
    scan_export,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
PKG_DIR = Path(__file__).resolve().parent


_UNSET = object()


def _base_export(pulls: Any = _UNSET, **overrides: Any) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "authorized": True,
        "access_boundary": "public-synthetic",
        "repository": "example/synthetic-repo",
        "captured_at": "2026-01-15T12:00:00Z",
        "pulls": [] if pulls is _UNSET else pulls,
    }
    data.update(overrides)
    return data


def _base_pr(number: int = 10, **overrides: Any) -> Dict[str, Any]:
    pr: Dict[str, Any] = {
        "number": number,
        "state": "OPEN",
        "url": "https://github.com/example/synthetic-repo/pull/%d" % number,
        "base_ref": "main",
        "head_sha": "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
        "mergeable": "MERGEABLE",
        "review_decision": "",
        "checks_verdict": "passed",
        "author_association": "OWNER",
        "body": "Closes #%d\n\nSynthetic change." % (number + 100),
        "comments": [],
        "reviews": [],
        "review_comments": [],
    }
    pr.update(overrides)
    return pr


class ReplayVerificationTests(unittest.TestCase):
    def test_synthetic_replay_matches_all_hand_labels(self) -> None:
        ok, result = run_replay(QUEUE_FIXTURE, LABELS_FIXTURE)
        self.assertTrue(ok, msg="\n".join(result["mismatches"]))
        self.assertEqual(len(result["comparisons"]), 10)
        self.assertEqual(result["mismatches"], [])

    def test_sources_parse_under_python_39_grammar(self) -> None:
        for path in sorted(PKG_DIR.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(path), feature_version=(3, 9))


class AccessBoundaryAndRedactionTests(unittest.TestCase):
    def test_boundary_mismatch_fails_before_pr_diagnostics(self) -> None:
        # Malformed PR containing restricted marker must NOT leak in error message when boundary fails.
        payload = _base_export(
            access_boundary="restricted-synthetic",
            pulls=[
                {
                    "number": "RESTRICTED_SECRET_TITLE_XYZ",
                    "body": "RESTRICTED_SECRET_BODY_XYZ",
                }
            ],
        )
        with self.assertRaises(AccessBoundaryError) as ctx:
            scan_export(payload, expected_boundary="public-synthetic")
        msg = str(ctx.exception)
        self.assertNotIn("restricted-synthetic", msg)
        self.assertNotIn("RESTRICTED_SECRET_TITLE_XYZ", msg)
        self.assertNotIn("RESTRICTED_SECRET_BODY_XYZ", msg)

    def test_per_pr_boundary_mismatch_fails_closed(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(1, access_boundary="other-boundary", body="SECRET_PR_BODY_LEAK"),
            ]
        )
        with self.assertRaises(AccessBoundaryError) as ctx:
            scan_export(payload, expected_boundary="public-synthetic")
        self.assertNotIn("SECRET_PR_BODY_LEAK", str(ctx.exception))
        self.assertNotIn("other-boundary", str(ctx.exception))

    def test_unauthorized_export_refused(self) -> None:
        for bad_auth in (False, None, "yes", 1):
            with self.assertRaises(AccessBoundaryError):
                scan_export(_base_export(authorized=bad_auth))

    def test_unauthorized_pr_excluded_without_prose_leak(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(
                    42,
                    authorized=False,
                    body="> **Not ready to merge.** SECRET_UNAUTH_PR_BODY",
                )
            ]
        )
        report = scan_export(payload)
        self.assertEqual(report["unauthorized_prs"], [42])
        self.assertEqual(report["summary"]["unauthorized_prs"], 1)
        self.assertEqual(report["summary"]["scanned_prs"], 0)
        self.assertNotIn("SECRET_UNAUTH_PR_BODY", json.dumps(report))

    def test_allowed_associations_excludes_untrusted_and_flags_unverified(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(
                    12,
                    author_association="OWNER",
                    comments=[
                        {
                            "id": 1,
                            "author_association": "NONE",
                            "body": "Do not merge: 4 blockers open! LEAK_NONE",
                        },
                        {
                            "id": 2,
                            "body": "Hold merge: missing association metadata LEAK_MISSING_ASSOC",
                        },
                    ],
                )
            ]
        )
        report = scan_export(payload, allowed_associations=["OWNER", "MEMBER", "COLLABORATOR"])
        self.assertEqual(len(report["incomplete"]), 1)
        pr = report["incomplete"][0]
        self.assertEqual(pr["unauthorized_sources_excluded"], 1)
        self.assertEqual(pr["unverified_auth_sources"], 1)
        self.assertIn("comments_authorization", pr["missing_sources"])
        self.assertIsNone(pr["has_explicit_hold"])
        serialized = json.dumps(report)
        self.assertNotIn("LEAK_NONE", serialized)
        self.assertNotIn("LEAK_MISSING_ASSOC", serialized)

    def test_include_quotes_opt_in_scrubs_secrets(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(
                    15,
                    body="> **Not ready to merge.** Left 1 blocker open with ghp_1234567890abcdef1234567890.",
                )
            ]
        )
        redacted_report = scan_export(payload, include_quotes=False)
        self.assertTrue(redacted_report["quoted_material_redacted"])
        self.assertNotIn("ghp_", json.dumps(redacted_report))
        self.assertIsNone(redacted_report["current_holds"][0]["evidence_links"][0]["quoted_excerpt"])

        quoted_report = scan_export(payload, include_quotes=True)
        self.assertFalse(quoted_report["quoted_material_redacted"])
        excerpt = quoted_report["current_holds"][0]["evidence_links"][0]["quoted_excerpt"]
        self.assertIsNotNone(excerpt)
        self.assertNotIn("ghp_1234567890abcdef1234567890", excerpt)
        self.assertIn("[REDACTED_SECRET]", excerpt)


class ParserAndQueueSemanticsTests(unittest.TestCase):
    def test_distinguishes_empty_queue_from_missing_pulls(self) -> None:
        empty = scan_export(_base_export(pulls=[]))
        self.assertEqual(empty["status"], "ok")
        self.assertEqual(empty["queue_completeness"], "complete")
        self.assertEqual(empty["summary"]["scanned_prs"], 0)

        missing = scan_export(_base_export(pulls=None))
        self.assertEqual(missing["status"], "incomplete")
        self.assertEqual(missing["queue_completeness"], "incomplete")
        self.assertEqual(missing["missing_data"], ["pulls"])

    def test_missing_head_sha_never_downgrades_hold_to_outdated(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(
                    21,
                    head_sha=None,
                    body="> **Not ready to merge.** 1 blocker open at `1122334`.",
                )
            ]
        )
        report = scan_export(payload)
        self.assertEqual(len(report["current_holds"]), 1)
        self.assertEqual(len(report["outdated_holds"]), 0)
        pr = report["current_holds"][0]
        self.assertEqual(pr["head_match"], "unknown_current_head")
        self.assertEqual(pr["data_completeness"], "partial")
        self.assertIn("head_sha", pr["missing_sources"])

    def test_base_branch_sha_not_confused_for_cited_head(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(
                    22,
                    head_sha="abee1fec82703ed3291e06c45ba3edeb677eab83",
                    body=(
                        "## Codex review\n\n"
                        "Trial merge against `main` at f87a872 succeeded, "
                        "but round 5 left 1 blocker open at `abee1fe`.\n"
                    ),
                )
            ]
        )
        report = scan_export(payload)
        pr = report["current_holds"][0]
        self.assertEqual(pr["cited_head"], "abee1fe")
        self.assertEqual(pr["cited_heads"], ["abee1fe"])
        self.assertEqual(pr["head_match"], "current")

    def test_reverse_ordered_round_table_uses_highest_round(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(
                    23,
                    body=(
                        "## Codex review\n\n"
                        "| Round | Blockers | Should-fix | Nits | Status |\n"
                        "| --- | --- | --- | --- | --- |\n"
                        "| 3 | 0 | 0 | 0 | CLEAN |\n"
                        "| 2 | 1 | 2 | 0 | Fixed |\n"
                        "| 1 | 2 | 4 | 1 | Fixed |\n"
                    ),
                )
            ]
        )
        report = scan_export(payload)
        self.assertEqual(len(report["current_holds"]), 0)
        self.assertEqual(len(report["no_explicit_hold"]), 1)
        self.assertTrue(report["no_explicit_hold"][0]["historical_fixed_rounds_observed"])

    def test_earlier_interrupted_attempt_before_clean_round_not_missing_verdict(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(
                    24,
                    body=(
                        "## Claude review\n\n"
                        "The first attempt ended before returning a verdict due to a transient outage.\n\n"
                        "Round 2 returned **CLEAN** with no blockers or should-fix findings.\n"
                    ),
                )
            ]
        )
        report = scan_export(payload)
        self.assertEqual(len(report["current_holds"]), 0)
        self.assertEqual(len(report["no_explicit_hold"]), 1)
        self.assertFalse(report["no_explicit_hold"][0]["missing_verdict"])

    def test_documentation_table_in_summary_does_not_false_positive(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(
                    25,
                    body=(
                        "## Summary\n\n"
                        "Adds a schema table documenting finding severities:\n\n"
                        "| Finding | Severity | Description |\n"
                        "| --- | --- | --- |\n"
                        "| B1 | Blocker | Example blocking defect |\n"
                    ),
                )
            ]
        )
        report = scan_export(payload)
        self.assertEqual(len(report["current_holds"]), 0)
        self.assertEqual(len(report["no_explicit_hold"]), 1)

    def test_duplicate_finding_ids_across_body_and_comment_not_double_counted(self) -> None:
        head = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
        payload = _base_export(
            pulls=[
                _base_pr(
                    26,
                    head_sha=head,
                    body=(
                        "## Codex review\n\n"
                        "Round 5 open at `a1b2c3d`.\n\n"
                        "| Finding | Severity | Notes |\n"
                        "| --- | --- | --- |\n"
                        "| **B1** | Blocker | Failing check |\n"
                    ),
                    comments=[
                        {
                            "id": 101,
                            "url": "https://github.com/example/synthetic-repo/pull/26#issuecomment-101",
                            "body": (
                                "Repeating open finding at `a1b2c3d`:\n\n"
                                "| Finding | Severity | Notes |\n"
                                "| --- | --- | --- |\n"
                                "| **B1** | Blocker | Still failing |\n"
                                "| **S1** | Should-fix | Missing test |\n"
                            ),
                        }
                    ],
                )
            ]
        )
        report = scan_export(payload)
        pr = report["current_holds"][0]
        self.assertEqual(pr["unresolved_counts"], {"blocker": 1, "should_fix": 1, "nit": 0})
        self.assertEqual(pr["open_finding_ids"], ["B1", "S1"])

    def test_closed_prs_skipped_unless_include_closed(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(30, state="CLOSED", body="> **Not ready to merge.** 1 blocker open."),
                _base_pr(31, state="OPEN"),
            ]
        )
        live = scan_export(payload, include_closed=False)
        self.assertEqual(live["summary"]["scanned_prs"], 1)
        self.assertEqual(live["skipped_non_open_prs"], [{"number": 30, "state": "CLOSED"}])

        with_closed = scan_export(payload, include_closed=True)
        self.assertEqual(with_closed["summary"]["scanned_prs"], 2)
        self.assertEqual(with_closed["summary"]["current_hold_prs"], 1)

    def test_untrusted_url_schemes_stripped_from_evidence_links(self) -> None:
        payload = _base_export(
            pulls=[
                _base_pr(
                    32,
                    url="javascript:alert(1)",
                    comments=[
                        {
                            "id": 5,
                            "url": "https://evil.example/pull/32",
                            "body": "Blocker: unsafe URL must never appear in output.",
                        }
                    ],
                )
            ]
        )
        report = scan_export(payload)
        pr = report["current_holds"][0]
        self.assertIsNone(pr["url"])
        self.assertIsNone(pr["evidence_links"][0]["url"])
        self.assertEqual(pr["evidence_links"][0]["locator"], "pr#32:issue_comment:5")

    def test_strict_json_rejects_duplicate_keys_and_nan(self) -> None:
        with self.assertRaises(SchemaError):
            load_json_strict('{"a": 1, "a": 2}')
        with self.assertRaises(SchemaError):
            load_json_strict('{"a": NaN}')
        with self.assertRaises(SchemaError):
            scan_export(_base_export(pulls=[_base_pr(True)]))


class OutcomesIntegrationTests(unittest.TestCase):
    def _synthetic_snapshot(self, pr_head: str) -> Dict[str, Any]:
        return {
            "": {"items": {"default_branch": "main"}, "complete": True},
            "issues": {
                "items": {
                    "410": {
                        "number": 410,
                        "state": "open",
                        "state_reason": None,
                        "updated_at": "2026-01-15T10:00:00Z",
                    }
                },
                "complete": True,
            },
            "issues/events": {"items": {}, "complete": True},
            "pulls": {
                "items": {
                    "118": {
                        "number": 118,
                        "state": "open",
                        "created_at": "2026-01-15T09:00:00Z",
                        "updated_at": "2026-01-15T10:00:00Z",
                        "merged_at": None,
                        "merge_commit": None,
                        "head": pr_head,
                        "base": "main",
                        "closes": [410],
                        "replaces": [],
                        "mentions": [],
                    }
                },
                "complete": True,
            },
            "pulls/118/commits": {"items": {pr_head: {"sha": pr_head}}, "complete": True},
            "commits/%s/check-runs" % pr_head: {
                "items": {
                    "1": {
                        "id": 1,
                        "name": "tests",
                        "suite": 1,
                        "revision": pr_head,
                        "status": "completed",
                        "conclusion": "success",
                    }
                },
                "complete": True,
            },
            "commits": {"items": {}, "complete": True},
        }

    def test_demonstrates_outcomes_missing_behavior_and_head_conflict_guard(self) -> None:
        head = "abee1fec82703ed3291e06c45ba3edeb677eab83"
        snapshot = self._synthetic_snapshot(head)
        reconstructed = github_outcomes.reconstruct(snapshot)
        # Existing outcomes.py sees green checks and open PR, with no visibility into prose holds.
        self.assertEqual(reconstructed["pulls"][118]["checks"]["verdict"], "passed")
        self.assertEqual(reconstructed["pulls"][118]["state"], "open")

        checkpoint = {
            "version": 1,
            "repository": "example/synthetic-repo",
            "resume_after": 0,
            "reading": {},
            "snapshot": snapshot,
        }
        payload = _base_export(
            pulls=[
                _base_pr(
                    118,
                    head_sha=head,
                    checks_verdict=None,
                    body="> **Not ready to merge.** Round 5 left 1 blocker open at `abee1fe`.",
                )
            ]
        )
        report = scan_export(payload, outcomes_data=checkpoint)
        pr = report["current_holds"][0]
        self.assertEqual(pr["checks_verdict"], "passed")
        self.assertEqual(pr["clearance"], "not_inferred")
        self.assertFalse(pr["revision_metadata_conflict"])
        self.assertEqual(pr["unresolved_counts"]["blocker"], 1)

        # If outcomes snapshot disagrees with export head_sha, never downgrade hold to outdated.
        stale_payload = _base_export(
            pulls=[
                _base_pr(
                    118,
                    head_sha="9999999999999999999999999999999999999999",
                    body="> **Not ready to merge.** Round 5 left 1 blocker open at `abee1fe`.",
                )
            ]
        )
        conflict_report = scan_export(stale_payload, outcomes_data=checkpoint)
        self.assertEqual(len(conflict_report["current_holds"]), 1)
        self.assertEqual(len(conflict_report["outdated_holds"]), 0)
        self.assertTrue(conflict_report["current_holds"][0]["revision_metadata_conflict"])
        self.assertEqual(conflict_report["current_holds"][0]["head_match"], "unknown_current_head")


class GhReaderTests(unittest.TestCase):
    def test_read_only_gh_calls_and_partial_failure_as_missing_data(self) -> None:
        recorded_cmds: List[List[str]] = []

        def fake_runner(cmd: Sequence[str], timeout: int) -> Tuple[int, str, str]:
            recorded_cmds.append(list(cmd))
            endpoint = cmd[-1]
            if endpoint.startswith("/repos/example/repo/pulls?state=open"):
                # Return slurped paginated output with a duplicate PR #50 across pages.
                page1 = [
                    {
                        "number": 50,
                        "state": "open",
                        "html_url": "https://github.com/example/repo/pull/50",
                        "head": {"sha": "abc1234567890def1234567890abcdef12345678"},
                        "base": {"ref": "main"},
                        "author_association": "OWNER",
                        "body": "> **Not ready to merge.** Round 5 left 1 blocker open at `abc1234`.",
                    }
                ]
                page2 = copy.deepcopy(page1)
                return 0, json.dumps([page1, page2]), ""
            if endpoint == "/repos/example/repo/pulls/50":
                return 0, json.dumps({"mergeable": True, "head": {"sha": "abc1234567890def1234567890abcdef12345678"}}), ""
            if endpoint.startswith("/repos/example/repo/issues/50/comments"):
                return 0, json.dumps([[]]), ""
            if endpoint.startswith("/repos/example/repo/pulls/50/reviews"):
                return 0, json.dumps([[]]), ""
            if endpoint.startswith("/repos/example/repo/pulls/50/comments"):
                # Simulate HTTP 403 / permission error on inline review comments.
                return 1, "", "HTTP 403 Forbidden (token=secret_should_never_leak)"
            return 1, "", "unexpected endpoint"

        export = fetch_live_queue(
            "example/repo",
            access_boundary="live-ro-test",
            runner=fake_runner,
        )
        # Verify strictly read-only GET commands only.
        for cmd in recorded_cmds:
            self.assertEqual(cmd[:4], ["gh", "api", "--method", "GET"])
        self.assertEqual(len(export["pulls"]), 1)
        self.assertIsNone(export["pulls"][0]["review_comments"])

        report = scan_export(export, expected_boundary="live-ro-test", allowed_associations=["OWNER"])
        self.assertEqual(len(report["current_holds"]), 1)
        pr = report["current_holds"][0]
        self.assertEqual(pr["data_completeness"], "partial")
        self.assertEqual(pr["missing_sources"], ["review_comments"])
        self.assertEqual(pr["unresolved_counts"]["blocker"], 1)

    def test_gh_rejects_invalid_repo_before_running(self) -> None:
        called = False

        def fail_runner(cmd: Sequence[str], timeout: int) -> Tuple[int, str, str]:
            nonlocal called
            called = True
            return 0, "[]", ""

        with self.assertRaises(SchemaError):
            fetch_live_queue("../bad/repo", access_boundary="public", runner=fail_runner)
        self.assertFalse(called)

    def test_gh_error_does_not_leak_stderr(self) -> None:
        def error_runner(cmd: Sequence[str], timeout: int) -> Tuple[int, str, str]:
            return 1, "", "Authorization: Bearer ghp_sensitive_token_value"

        with self.assertRaises(GhFetchError) as ctx:
            fetch_live_queue("example/repo", access_boundary="public", runner=error_runner)
        self.assertNotIn("ghp_sensitive_token_value", str(ctx.exception))


class CliIsolatedHomeTests(unittest.TestCase):
    def _run_cli(self, args: List[str], *, env_home: str, stdin_text: str | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["HOME"] = env_home
        env["PYTHONNOUSERSITE"] = "1"
        return subprocess.run(
            [sys.executable, "-m", "integrations.github.review_holds", *args],
            cwd=str(REPO_ROOT),
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_cli_replay_and_scan_in_isolated_home(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            res_replay = self._run_cli(["replay"], env_home=home)
            self.assertEqual(res_replay.returncode, 0, msg=res_replay.stderr)
            self.assertIn("REPLAY PASSED: 10/10", res_replay.stdout)

            out_file = Path(home) / "report.json"
            res_scan = self._run_cli(
                [
                    "scan",
                    str(QUEUE_FIXTURE),
                    "--access-boundary",
                    "public-synthetic",
                    "--format",
                    "json",
                    "--out",
                    str(out_file),
                ],
                env_home=home,
            )
            self.assertEqual(res_scan.returncode, 0, msg=res_scan.stderr)
            parsed = load_json_file(out_file)
            self.assertEqual(parsed["summary"]["current_hold_prs"], 4)
            self.assertEqual(parsed["summary"]["outdated_hold_prs"], 1)

            # Text output from stdin works too.
            res_stdin = self._run_cli(
                ["scan", "-", "--format", "text"],
                env_home=home,
                stdin_text=QUEUE_FIXTURE.read_text(encoding="utf-8"),
            )
            self.assertEqual(res_stdin.returncode, 0, msg=res_stdin.stderr)
            self.assertIn("Outdated holds — head replaced, NOT cleared (1):", res_stdin.stdout)

    def test_cli_refuses_symlink_fifo_and_input_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            home_path = Path(home)
            inp = home_path / "export.json"
            inp.write_text(json.dumps(_base_export()), encoding="utf-8")

            # Refuse overwriting input file
            res_same = self._run_cli(["scan", str(inp), "--out", str(inp)], env_home=home)
            self.assertEqual(res_same.returncode, 2)
            self.assertIn("overwrite", res_same.stderr)

            # Refuse symlink destination
            target = home_path / "target.json"
            target.write_text("keep", encoding="utf-8")
            link = home_path / "link.json"
            link.symlink_to(target)
            res_link = self._run_cli(["scan", str(inp), "--out", str(link)], env_home=home)
            self.assertEqual(res_link.returncode, 2)
            self.assertEqual(target.read_text(encoding="utf-8"), "keep")

            # Refuse FIFO destination
            fifo = home_path / "pipe.json"
            os.mkfifo(fifo)
            res_fifo = self._run_cli(["scan", str(inp), "--out", str(fifo)], env_home=home)
            self.assertEqual(res_fifo.returncode, 2)
            self.assertTrue(stat.S_ISFIFO(os.lstat(fifo).st_mode))

    def test_cli_boundary_mismatch_exits_2_without_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            res = self._run_cli(
                ["scan", str(QUEUE_FIXTURE), "--access-boundary", "different-boundary"],
                env_home=home,
            )
            self.assertEqual(res.returncode, 2)
            self.assertEqual(res.stdout, "")
            self.assertIn("access boundary error", res.stderr)


if __name__ == "__main__":
    unittest.main()
