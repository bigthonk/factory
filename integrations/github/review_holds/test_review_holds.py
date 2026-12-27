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
from typing import Any, Dict, List, Optional, Sequence, Tuple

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
    def test_withheld_source_cannot_be_a_complete_negative(self) -> None:
        cases = [
            _base_pr(body_authorized=False, body="Do not merge. HIDDEN"),
            _base_pr(author_association="CONTRIBUTOR", body="Do not merge. HIDDEN"),
            _base_pr(comments=[{"author_association": "NONE", "body": "Blocker: HIDDEN"}]),
        ]
        for pr in cases:
            report = scan_export(_base_export([pr]), allowed_associations=["OWNER"], include_quotes=True)
            self.assertNotIn("HIDDEN", json.dumps(report))
            self.assertIsNone(report["incomplete"][0]["has_explicit_hold"])
        for pr in cases[1:]:
            self.assertTrue(scan_export(_base_export([pr]))["current_holds"])

    def test_nested_boundary_precedes_diagnostics_even_for_later_entries(self) -> None:
        for key in ("comments", "reviews", "review_comments"):
            with self.subTest(key=key):
                pulls = [_base_pr(1, state="invalid"), _base_pr(2, **{key: [{"access_boundary": "other"}]})]
                with self.assertRaises(AccessBoundaryError):
                    scan_export(_base_export(pulls))

    def test_explicit_authorization_cannot_bypass_association_filter(self) -> None:
        report = scan_export(_base_export([_base_pr(
            comments=[{"authorized": True, "author_association": "NONE", "body": "Do not merge."}],
            reviews=[{"authorized": None, "author_association": "OWNER", "state": "CHANGES_REQUESTED"}],
        )]), allowed_associations=["OWNER"])
        self.assertFalse(report["current_holds"])
        self.assertEqual(report["incomplete"][0]["unauthorized_sources_excluded"], 1)
        self.assertEqual(report["incomplete"][0]["unverified_auth_sources"], 1)

    def test_no_heading_or_arbitrary_url_or_id_in_redacted_evidence(self) -> None:
        pr = _base_pr(body="## Review status HIDDEN\n\nDo not merge.", comments=[
            {"id": "HIDDEN", "body": "Blocker: HIDDEN", "url": url} for url in (
                "https://github.com/example/HIDDEN/pull/10",
                "https://github.com/example/synthetic-repo/pull/10#HIDDEN",
                "https://github.com/example/synthetic-repo/pull/10?HIDDEN",
            )
        ])
        report = scan_export(_base_export([pr]))
        self.assertNotIn("hidden", json.dumps(report).lower())
        links = report["current_holds"][0]["evidence_links"]
        self.assertEqual(len(links), 4)
        self.assertTrue(all(link["url"] == pr["url"] for link in links))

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
        marker = "ghp_" + "x" * 20
        payload = _base_export(
            pulls=[
                _base_pr(
                    15,
                    body="> **Not ready to merge.** Left 1 blocker open with " + marker,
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
        self.assertNotIn(marker, excerpt)
        self.assertIn("[REDACTED_SECRET]", excerpt)


class ParserAndQueueSemanticsTests(unittest.TestCase):
    def test_feature_descriptions_and_check_status_are_not_review_holds(self) -> None:
        for body in [
            "The worker reached the limit of 3 retries.",
            "This branch cannot merge until the synthetic checks finish.",
            "This change fixes open blockers from the sample parser.",
            "## Missing verdict handling\n\nDescribe the parser and recovery.",
            "## Review hold scanner\n\nAdds a queue for independent adjudication.",
            "## Summary\n\nBlocker: a field in the sample export.",
            "## Review\n\nBlocker: fixed in abc1234.",
            "## Review\n\nBlocker-free after the last round.",
            "## Review\n\nThe first attempt ended before returning a verdict.\n\nCLEAN",
            "## Review\n\nThe first attempt ended before returning a verdict.\n**CLEAN**",
        ]:
            with self.subTest(body=body):
                report = scan_export(_base_export([_base_pr(body=body)]))
                self.assertEqual(len(report["no_explicit_hold"]), 1)
                self.assertEqual(report["no_explicit_hold"][0]["clearance"], "not_inferred")

    def test_explicit_review_verdict_is_untrusted_and_distinct_from_github_state(self) -> None:
        for verdict in ("CHANGES REQUESTED", "**CHANGES REQUESTED**", "Verdict: CHANGES REQUESTED"):
            body = "## Grok review\n\nSummary of the last round.\n" + verdict
            report = scan_export(_base_export([_base_pr(body=body)]))
            hold = report["current_holds"][0]["current_holds"][0]
            self.assertEqual(hold["hold_kinds"], ["changes_requested_verdict"])
            self.assertEqual(hold["trust_level"], "untrusted_prose_evidence")
            self.assertIsNone(hold["unresolved_counts"]["blocker"])
        for body in ("The changes requested by the previous review were fixed.", "~~~\nCHANGES REQUESTED\n~~~"):
            self.assertTrue(scan_export(_base_export([_base_pr(body=body)]))["no_explicit_hold"])

    def test_review_body_and_comment_tags_with_status_words(self) -> None:
        text = "Blocker: the fixed-size buffer overflows.\n- **Should-fix:** closed files leak."
        for fields in ({"body": "## Grok review\n\n" + text}, {"comments": [{"body": text}]}):
            report = scan_export(_base_export([_base_pr(**fields)]))
            self.assertEqual(report["current_holds"][0]["unresolved_counts"],
                             {"blocker": 1, "should_fix": 1, "nit": None})

    def test_uncited_banner_is_not_downgraded_by_stale_table(self) -> None:
        body = ("Not ready to merge.\n\n## Review\n\n| Round | Blockers | Status |\n"
                "| --- | --- | --- |\n| 5 | 3 | Open at 1122334 |")
        pr = scan_export(_base_export([_base_pr(head_sha="9988776", body=body)]))["current_holds"][0]
        self.assertEqual(pr["head_match"], "uncited")
        self.assertIsNone(pr["unresolved_counts"]["blocker"])
        self.assertEqual(pr["outdated_holds"][0]["cited_head"], "1122334")
        self.assertEqual(pr["outdated_holds"][0]["unresolved_counts"]["blocker"], 3)

    def test_aggregate_change_request_without_individual_review(self) -> None:
        for key in ("reviewDecision", "review_decision"):
            fields = _base_pr()
            del fields["review_decision"]
            fields[key] = "CHANGES_REQUESTED"
            report = scan_export(_base_export([fields]))
            record = report["current_holds"][0]
            self.assertIsNone(record["cited_head"])
            self.assertEqual(record["hold_kinds"], ["changes_requested_review"])
            self.assertEqual(record["evidence_links"][0]["source"], "review_decision")
            self.assertTrue(all(c is None for c in record["unresolved_counts"].values()))
            fields["reviews"] = [{"commit_id": "123abcd", "state": "CHANGES_REQUESTED", "body": ""}]
            mixed = scan_export(_base_export([fields]))["current_holds"][0]
            self.assertEqual(len(mixed["outdated_holds"]), 1)
            fields["reviews"][0]["commit_id"] = "a1b2c3d"
            current = scan_export(_base_export([fields]))["current_holds"][0]
            self.assertEqual(len(current["current_holds"]), 1)
            self.assertEqual(current["cited_head"], "a1b2c3d")

    def test_finding_headers_and_word_boundaries(self) -> None:
        for header in ("Issue", "Bug", "Defect", "#", "Finding ID"):
            body = ("## Review\n\n| " + header + " | Severity | Statement | Status |\n"
                    "| --- | --- | --- | --- |\n| B1 | Blocker | Fixed | Open |")
            pr = scan_export(_base_export([_base_pr(body=body)]))["current_holds"][0]
            self.assertEqual(pr["open_finding_ids"], ["B1"])
        body = "## Review\n\n| Candidate | Status |\n| --- | --- |\n| B1 | Open |"
        self.assertTrue(scan_export(_base_export([_base_pr(body=body)]))["no_explicit_hold"])
        body = ("## Review\n\n| Round | Blockers | Should-fix | Initial | Notes |\n"
                "| --- | --- | --- | --- | --- |\n| 5 | 1 | 2 | 9 | Open |")
        pr = scan_export(_base_export([_base_pr(body=body)]))["current_holds"][0]
        self.assertEqual(pr["unresolved_counts"], {"blocker": 1, "should_fix": 2, "nit": None})

    def test_shield_comments_and_indented_code_in_document_order(self) -> None:
        payload = _base_export([
            _base_pr(1, body="<!--\nNot ready to merge. 3 blockers open at abee1fe."),
            _base_pr(2, body="    Not ready to merge.\n    1 blocker open."),
            _base_pr(3, body="~~~\n<!--\n~~~\nDo not merge."),
            _base_pr(4, body="<!-- first -->Do not merge.<!-- second -->"),
        ])
        report = scan_export(payload)
        self.assertEqual(report["incomplete"][0]["missing_sources"], ["unclosed_html_comment"])
        self.assertEqual([r["number"] for r in report["no_explicit_hold"]], [2])
        self.assertEqual([r["number"] for r in report["current_holds"]], [3, 4])

    def test_inline_comment_uses_original_revision_after_repositioning(self) -> None:
        item = {"body": "Blocker: missing validation", "commit_id": "a1b2c3d", "original_commit_id": "123abcd"}
        report = scan_export(_base_export([_base_pr(review_comments=[item])]))
        self.assertEqual(report["outdated_holds"][0]["cited_head"], "123abcd")

    def test_negation_and_earlier_attempt_in_same_paragraph(self) -> None:
        for body in [
            "This is not a review hold.",
            "Not an explicit hold.",
            "The first attempt ended before returning a verdict.\nRound 2 returned **CLEAN**.",
            "The first attempt ended before returning a verdict. Round 2 returned CLEAN.",
            "## Review\n\n| Round | Blockers | Status |\n| --- | --- | --- |\n| 5 | 1 | Fixed |",
        ]:
            with self.subTest(body=body):
                pr = scan_export(_base_export([_base_pr(body=body)]))["no_explicit_hold"][0]
                self.assertEqual(pr["clearance"], "not_inferred")

    def test_unclosed_fence_is_incomplete_and_not_parsed_as_prose(self) -> None:
        report = scan_export(_base_export([_base_pr(body="~~~\nExample\nDo not merge.")]))
        self.assertIn("unclosed_fence", report["incomplete"][0]["missing_sources"])
        self.assertFalse(report["current_holds"])

    def test_alphabetic_hex_head(self) -> None:
        body = "Not ready to merge. 1 blocker open at deadbee."
        pr = scan_export(_base_export([_base_pr(body=body)]))["outdated_holds"][0]
        self.assertEqual(pr["cited_head"], "deadbee")

    def test_later_approval_only_supersedes_matching_review_state(self) -> None:
        request = {"state": "CHANGES_REQUESTED", "commit_id": "a1b2c3d", "reviewer_key": 4,
                   "submitted_at": "2026-01-15T10:00:00Z", "body": ""}
        approval = dict(request, state="APPROVED", submitted_at="2026-01-15T11:00:00Z")
        for change in [{"reviewer_key": 5}, {"commit_id": "123abcd"}, {"authorized": False},
                       {"submitted_at": None}, {"submitted_at": request["submitted_at"]}]:
            reviews = [request, dict(approval, **change)]
            self.assertTrue(scan_export(_base_export([_base_pr(reviews=reviews)]))["current_holds"])
        report = scan_export(_base_export([_base_pr(reviews=[approval, request])]))
        self.assertEqual(report["no_explicit_hold"][0]["clearance"], "not_inferred")
        request["body"] = "Do not merge."
        report = scan_export(_base_export([_base_pr(reviews=[request, approval])]))
        self.assertEqual(report["current_holds"][0]["hold_kinds"], ["explicit_not_ready"])

    def test_missing_fields_prevent_negative_observation(self) -> None:
        for fields, expected in [
            ({"state": None}, "state"),
            ({"comments": [{}]}, "issue_comment_item_body"),
            ({"reviews": [{"body": ""}]}, "review_item_state"),
            ({"review_comments": [{"body": None}]}, "review_comment_item_body"),
        ]:
            with self.subTest(expected=expected):
                report = scan_export(_base_export([_base_pr(**fields)]))
                self.assertEqual(report["status"], "incomplete")
                self.assertIn(expected, report["incomplete"][0]["missing_sources"])
                self.assertIsNone(report["incomplete"][0]["has_explicit_hold"])

    def test_mixed_zero_and_positive_severities(self) -> None:
        report = scan_export(_base_export([
            _base_pr(1, body="Round 5 left zero blockers and 0 should-fix findings open."),
            _base_pr(2, body="Round 5 left 0 blockers and 2 should-fix findings open."),
        ]))
        self.assertEqual(report["no_explicit_hold"][0]["number"], 1)
        self.assertEqual(report["current_holds"][0]["unresolved_counts"],
                         {"blocker": 0, "should_fix": 2, "nit": None})

    def test_multiple_tables_and_negated_resolutions(self) -> None:
        table = "| Finding | Status |\n| --- | --- |\n"
        for heading in ("Review", "Grok review"):
            body = ("## " + heading + "\n\n" + table + "| B1 | Not fixed |\n| B2 | Fixed |\n\n"
                    + table + "| B3 | Not resolved |\n| S1 | Not addressed |\n")
            pr = scan_export(_base_export([_base_pr(body=body)]))["current_holds"][0]
            self.assertEqual(pr["open_finding_ids"], ["B1", "B3", "S1"])
            self.assertEqual(pr["unresolved_counts"], {"blocker": 2, "should_fix": 1, "nit": 0})

    def test_oversized_table_cell_yields_incomplete_observation(self) -> None:
        body = "## Review\n\n| Round | Blockers |\n| --- | --- |\n| 5 | " + "9" * 5000 + " |"
        report = scan_export(_base_export([_base_pr(body=body)]))
        self.assertIn("malformed_numeric_cell", report["incomplete"][0]["missing_sources"])

    def test_different_revisions_in_one_body_stay_separate(self) -> None:
        body = ("## Review\n\nRound 4 left 4 blockers open at 123abcd.\n\n"
                "Round 5 left 1 blocker open at a1b2c3d.")
        pr = scan_export(_base_export([_base_pr(body=body)]))["current_holds"][0]
        self.assertEqual(pr["unresolved_counts"]["blocker"], 1)
        self.assertEqual(pr["outdated_holds"][0]["unresolved_counts"]["blocker"], 4)

    def test_same_paragraph_revision_counts_in_bodies_and_comments(self) -> None:
        body = "Round 4 left 4 blockers open at 123abcd. Round 5 left 1 blocker open at a1b2c3d."
        for fields in [
            {"body": body},
            {"comments": [{"body": body}]},
            {"review_comments": [{"commit_id": "a1b2c3d", "body": body}]},
            {"reviews": [{"commit_id": "a1b2c3d", "state": "CHANGES_REQUESTED", "body": body}]},
        ]:
            with self.subTest(source=list(fields)):
                pr = scan_export(_base_export([_base_pr(**fields)]))["current_holds"][0]
                self.assertEqual(pr["unresolved_counts"]["blocker"], 1)
                self.assertEqual(pr["outdated_holds"][0]["unresolved_counts"]["blocker"], 4)

    def test_review_table_with_standalone_revision(self) -> None:
        body = "## Review\n\nReview on 123abcd\n\n| Finding | Status |\n| --- | --- |\n| B1 | Open |"
        pr = scan_export(_base_export([_base_pr(body=body)]))["outdated_holds"][0]
        self.assertEqual(pr["cited_head"], "123abcd")
        self.assertEqual(pr["open_finding_ids"], ["B1"])

    def test_changes_requested_commit_preserved_against_conflicting_prose(self) -> None:
        review = {"state": "CHANGES_REQUESTED", "commit_id": "a1b2c3d",
                  "body": "Review attempt on 123abcd ended before returning a verdict."}
        pr = scan_export(_base_export([_base_pr(reviews=[review])]))["current_holds"][0]
        self.assertEqual(pr["hold_kinds"], ["changes_requested_review"])
        self.assertTrue(pr["current_holds"][0]["prose_citation_conflict"])
        self.assertTrue(pr["outdated_holds"][0]["missing_verdict"])
        self.assertEqual(pr["outdated_holds"][0]["cited_head"], "123abcd")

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

        payload["pulls"][0]["comments"].append({"body": "Two open blockers remain."})
        mixed = scan_export(payload)["current_holds"][0]
        self.assertEqual(mixed["unresolved_counts"]["blocker"], 3)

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
    def test_supplemental_data_requires_matching_provenance(self) -> None:
        payload = _base_export([_base_pr()])
        for invalid in [
            {"pulls": {}},
            _base_export({}, authorized=False),
            _base_export({}, repository="example/other"),
            _base_export({}, access_boundary="other"),
            _base_export({"10": {"access_boundary": "other"}}),
            _base_export(outcomes={"pulls": {}, "authorized": False}),
        ]:
            with self.assertRaises(AccessBoundaryError):
                scan_export(payload, outcomes_data=invalid)
        checkpoint = {"repository": payload["repository"], "version": 1, "snapshot": None}
        report = scan_export(payload, outcomes_data=checkpoint)
        self.assertIsNone(report["incomplete"][0]["has_explicit_hold"])
        self.assertEqual(report["status"], "incomplete")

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
    def test_rest_null_bodies_distinct_from_absent_fields(self) -> None:
        def runner(cmd: Sequence[str], timeout: int) -> Tuple[int, str, str]:
            if "state=open" in cmd[-1]:
                data = [{"number": 10, "state": "open", "head": {"sha": "a1b2c3d"},
                         "mergeable": True, "body": None}]
            elif "reviews?" in cmd[-1]:
                data = [{"state": "CHANGES_REQUESTED", "body": None}]
            else:
                data = [{"body": None}, {}]
            return 0, json.dumps(data), ""

        export = fetch_live_queue("example/repo", access_boundary="sample", runner=runner)
        pr = scan_export(export)["current_holds"][0]
        self.assertEqual(pr["missing_sources"], ["issue_comment_item_body", "review_comment_item_body"])
        self.assertEqual(pr["hold_kinds"], ["changes_requested_review"])
        self.assertIsNone(pr["unresolved_counts"]["blocker"])

    def test_default_live_sources_and_review_supersession(self) -> None:
        from integrations.github.review_holds.__main__ import build_parser

        options = build_parser().parse_args(["gh", "--repo", "example/repo", "--access-boundary", "sample"])
        self.assertIsNone(options.allowed_associations)

        def runner(cmd: Sequence[str], timeout: int) -> Tuple[int, str, str]:
            endpoint = cmd[-1]
            if "state=open" in endpoint:
                data = [{"number": 10, "state": "open", "head": {"sha": "a1b2c3d"}, "mergeable": True,
                         "author_association": "CONTRIBUTOR", "body": "Do not merge."}]
            elif "reviews?" in endpoint:
                request = {"state": "CHANGES_REQUESTED", "commit_id": "a1b2c3d", "user": {"id": 55555},
                           "submitted_at": "2026-01-15T10:00:00Z", "body": "", "author_association": "MEMBER"}
                data = [request, dict(request, state="APPROVED", submitted_at="2026-01-15T10:01:00Z")]
            elif "/pulls/10/comments?" in endpoint:
                data = [{"author_association": "NONE", "body": "Blocker: check the sample."}]
            else:
                data = []
            return 0, json.dumps(data), ""

        export = fetch_live_queue(options.repo, access_boundary=options.access_boundary, runner=runner)
        self.assertNotIn("55555", json.dumps(export))
        report = scan_export(export)
        self.assertNotIn("reviewer_key", json.dumps(report))
        self.assertEqual(report["current_holds"][0]["hold_kinds"], ["explicit_not_ready", "unresolved_findings"])

    def test_live_head_movement_cannot_be_masked_by_outcomes(self) -> None:
        def runner(cmd: Sequence[str], timeout: int) -> Tuple[int, str, str]:
            if "state=open" in cmd[-1]:
                return 0, json.dumps([{"number": 10, "state": "open", "head": {"sha": "1111111"},
                                       "body": "Do not merge at 2222222."}]), ""
            if cmd[-1].endswith("/pulls/10"):
                return 0, json.dumps({"head": {"sha": "2222222"}}), ""
            return 0, "[]", ""

        export = fetch_live_queue("example/synthetic-repo", access_boundary="public-synthetic", runner=runner)
        outcomes = _base_export({"10": {"checks": {"revision": "1111111", "verdict": "passed"}}})
        report = scan_export(export, outcomes_data=outcomes)
        pr = report["current_holds"][0]
        self.assertTrue(pr["head_moved_during_read"])
        self.assertEqual(pr["head_match"], "unknown_current_head")
        self.assertEqual(pr["cited_head"], "2222222")
        self.assertIsNone(pr["checks_verdict"])
        self.assertEqual(report["status"], "incomplete")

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
    def _run_cli(self, args: List[str], *, env_home: str, stdin_text: Optional[str] = None) -> subprocess.CompletedProcess:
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
            # PR 206 deliberately omits two sources. Replay succeeds, scan reports incomplete.
            self.assertEqual(res_scan.returncode, 1, msg=res_scan.stderr)
            parsed = load_json_file(out_file)
            self.assertEqual(parsed["status"], "incomplete")
            self.assertEqual(parsed["summary"]["current_hold_prs"], 4)
            self.assertEqual(parsed["summary"]["outdated_hold_prs"], 1)

            # Text output from stdin works too.
            res_stdin = self._run_cli(
                ["scan", "-", "--format", "text"],
                env_home=home,
                stdin_text=QUEUE_FIXTURE.read_text(encoding="utf-8"),
            )
            self.assertEqual(res_stdin.returncode, 1, msg=res_stdin.stderr)
            self.assertIn("Outdated holds — head replaced, NOT cleared (1):", res_stdin.stdout)
            complete = self._run_cli(["scan", "-"], env_home=home, stdin_text=json.dumps(_base_export()))
            self.assertEqual(complete.returncode, 0)

    def test_cli_refuses_regular_stdin_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            source = Path(home) / "export.json"
            content = json.dumps(_base_export())
            source.write_text(content, encoding="utf-8")
            with source.open() as stdin:
                result = subprocess.run(
                    [sys.executable, "-m", "integrations.github.review_holds", "scan", "-", "--out", str(source)],
                    cwd=REPO_ROOT, env=dict(os.environ, HOME=home, PYTHONNOUSERSITE="1"),
                    stdin=stdin, capture_output=True, text=True,
                )
            self.assertEqual(result.returncode, 2)
            self.assertEqual(source.read_text(encoding="utf-8"), content)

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
            with self.assertRaises(SchemaError):
                load_json_file(fifo)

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
