"""Offline unit and CLI tests for review/adjudication_packet in isolated homes."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
SCRIPT = HERE / "packet.py"
ROUTE_SCRIPT = HERE.parent / "route.py"
ROUTE_SAMPLE = HERE.parent / "events.jsonl"

sys.path.insert(0, str(HERE))
import packet as mod  # noqa: E402


def _error_codes(result):
    return {entry["code"] for entry in result["errors"]}


class ScenarioTests(unittest.TestCase):
    def test_journal_discrepancy_packet_and_decisions(self):
        folder = mod.FIXTURES_DIR / "journal_discrepancy"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        pkt = mod.build_packet(events, context)
        self.assertEqual(pkt["mode"], "adjudication_packet_only")
        self.assertEqual(pkt["issue"], "journal-discrepancy")
        self.assertEqual(pkt["revision_state"]["reviewed_revision"], "r5")
        self.assertEqual(pkt["revision_state"]["head_revision"], "r5")
        self.assertEqual(pkt["revision_state"]["base_status"], "unchanged")
        self.assertEqual(pkt["review_rounds"]["verdict_completeness"], "complete_with_unresolved")
        self.assertEqual(
            pkt["disposition_needed"]["required_finding_ids"],
            ["final-write-journal", "partial-export-header"],
        )
        self.assertEqual(pkt["owner_independence"]["authors"], ["worker-a"])
        self.assertEqual(
            pkt["owner_independence"]["reviewers"],
            ["reviewer-1", "reviewer-2", "reviewer-3", "reviewer-4", "reviewer-5"],
        )
        self.assertTrue(pkt["owner_independence"]["independence_complete"])

        blocker = pkt["unresolved_findings"][0]
        self.assertEqual(blocker["id"], "final-write-journal")
        self.assertEqual(blocker["severity"], "blocker")
        self.assertTrue(blocker["reproduced"])
        self.assertEqual([c["id"] for c in blocker["criteria"]], ["AC2"])
        self.assertEqual(len(blocker["reproduction_commands"]), 1)
        self.assertTrue(blocker["reproduction_commands"][0]["inert"])
        self.assertFalse(blocker["reproduction_commands"][0]["executable"])
        # Includes both rejected self-adjudication from route stream and explicit context response.
        actions = [resp["action"] for resp in blocker["prior_responses"]]
        self.assertIn("adjudication_dismiss_rejected", actions)
        self.assertIn("response", actions)
        self.assertEqual(len(pkt["non_blocking_context"]["rejected_attempts"]), 1)
        self.assertEqual(len(pkt["non_blocking_context"]["nits"]), 1)
        self.assertEqual(len(pkt["non_blocking_context"]["closed_findings"]), 3)

        # Author cannot clear blocker via decision artifact.
        author_res = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_author.json"))
        self.assertEqual(author_res["status"], "rejected")
        self.assertTrue(author_res["pending"])
        self.assertEqual(author_res["events"], [])
        self.assertIn("author_cannot_adjudicate", _error_codes(author_res))
        self.assertEqual(author_res["route_after"]["recommendation"], "adjudicate")

        # Author also cannot clear blocker via a review fixed entry on a newer revision.
        author_fix_events = list(events) + [
            {"id": "jd-17", "minute": 41, "issue": "journal-discrepancy", "kind": "revised", "author": "worker-a", "revision": "r6"},
            {"id": "jd-18", "minute": 42, "issue": "journal-discrepancy", "kind": "review", "reviewer": "worker-a", "revision": "r6",
             "fixed": [{"id": "final-write-journal", "evidence": {"command": "ledger --run-attempt", "observed": "ok"}}]},
        ]
        author_fix_ctx = copy.deepcopy(context)
        author_fix_ctx["reviewed_revision"] = "r6"
        author_fix_ctx["authorized_rounds"].append({
            "round": 6, "status": "completed", "event_id": "jd-18",
            "reviewer": "worker-a", "revision": "r6", "base_revision": "base-100",
        })
        pkt_after_author_fix = mod.build_packet(author_fix_events, author_fix_ctx)
        self.assertIn("final-write-journal", pkt_after_author_fix["disposition_needed"]["required_finding_ids"])
        self.assertEqual(pkt_after_author_fix["review_rounds"]["over_limit_rounds"], 1)

        # Incomplete verdict omitting partial-export-header stays pending.
        inc_res = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_incomplete.json"))
        self.assertEqual(inc_res["status"], "rejected")
        self.assertTrue(inc_res["pending"])
        self.assertEqual(inc_res["events"], [])
        self.assertIn("incomplete_coverage", _error_codes(inc_res))
        self.assertEqual(inc_res["route_after"]["recommendation"], "adjudicate")

        # Valid independent decision upholding both findings transitions to fix.
        valid_dec = mod.load_json(folder / "decision_valid.json")
        valid_dec["packet_digest"] = pkt["packet_digest"]
        val_res = mod.validate_and_translate(events, context, valid_dec)
        self.assertEqual(val_res["status"], "accepted")
        self.assertFalse(val_res["pending"])
        self.assertEqual(len(val_res["events"]), 1)
        self.assertEqual(val_res["events"][0]["kind"], "adjudication")
        self.assertEqual(val_res["route_before"]["recommendation"], "adjudicate")
        self.assertEqual(val_res["route_after"]["recommendation"], "fix")

        # Valid independent decision marking fixed (with evidence) + dismiss -> operator decision.
        clear_dec = copy.deepcopy(valid_dec)
        clear_dec["verdict"] = "clear_findings"
        clear_dec["decisions"] = [
            {
                "id": "final-write-journal",
                "decision": "fixed",
                "reason": "Verified fix on r5 with matching journal row check.",
                "evidence": {"command": "ledger --run-attempt --drop-row-before-commit", "observed": "exit 1, missing journal row detected"},
            },
            {
                "id": "partial-export-header",
                "decision": "dismiss",
                "reason": "Summary already includes explicit missing-observation count under AC3.",
            },
        ]
        clear_res = mod.validate_and_translate(events, context, clear_dec)
        self.assertEqual(clear_res["status"], "accepted")
        self.assertEqual(clear_res["route_after"]["recommendation"], "operator decision")

    def test_missing_fifth_verdict_distinguished_from_clean_review(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        pkt = mod.build_packet(events, context)
        # route.py alone saw only 4 review events and recommended "review".
        self.assertEqual(pkt["route_summary"]["review_rounds_in_stream"], 4)
        self.assertEqual(pkt["route_summary"]["recommendation"], "review")
        # Packet recognizes 5/5 authorized rounds with missing data (not a clean review).
        self.assertEqual(pkt["review_rounds"]["attempted"], 5)
        self.assertEqual(pkt["review_rounds"]["completed"], 4)
        self.assertEqual(pkt["review_rounds"]["missing_verdict_count"], 1)
        self.assertEqual(pkt["review_rounds"]["verdict_completeness"], "missing_data")
        self.assertEqual(pkt["disposition_needed"]["status"], "adjudication_required")
        self.assertEqual(pkt["disposition_needed"]["required_missing_verdict_rounds"], [5])
        self.assertIn("reviewer-5", pkt["owner_independence"]["ineligible_adjudicators"])
        self.assertTrue(any("authorized_rounds[5].verdict" == g["field"] for g in pkt["missing_data"]))

        # Round 5 reviewer cannot act as independent adjudicator even without a stream event.
        r5_attempt = mod.load_json(folder / "decision_valid.json")
        r5_attempt["adjudicator"] = "reviewer-5"
        r5_res = mod.validate_and_translate(events, context, r5_attempt)
        self.assertEqual(r5_res["status"], "rejected")
        self.assertIn("reviewer_cannot_adjudicate", _error_codes(r5_res))

        # Incomplete decision omitting round 5 stays pending.
        inc_res = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_incomplete.json"))
        self.assertEqual(inc_res["status"], "rejected")
        self.assertTrue(inc_res["pending"])
        self.assertIn("incomplete_missing_verdict_coverage", _error_codes(inc_res))

        # Valid decision dismissing missing verdict emits synthetic review + adjudication -> operator decision.
        val_res = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_valid.json"))
        self.assertEqual(val_res["status"], "accepted")
        self.assertEqual([e["kind"] for e in val_res["events"]], ["review", "adjudication"])
        self.assertEqual(val_res["route_after"]["recommendation"], "operator decision")
        self.assertEqual(val_res["route_after"]["review_rounds"], 5)

        # Valid decision upholding missing verdict transitions to fix.
        uphold_dec = mod.load_json(folder / "decision_valid.json")
        uphold_dec["verdict"] = "uphold_fixes_required"
        uphold_dec["missing_verdict_decisions"][0]["decision"] = "uphold"
        uphold_res = mod.validate_and_translate(events, context, uphold_dec)
        self.assertEqual(uphold_res["status"], "accepted")
        self.assertEqual(uphold_res["route_after"]["recommendation"], "fix")

    def test_repeated_nits_genuine_negative_result(self):
        folder = mod.FIXTURES_DIR / "repeated_nits"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        pkt = mod.build_packet(events, context)
        self.assertEqual(pkt["review_rounds"]["verdict_completeness"], "complete_no_unresolved")
        self.assertEqual(pkt["unresolved_findings"], [])
        self.assertEqual(pkt["missing_verdicts"], [])
        self.assertEqual(pkt["non_blocking_context"]["nits"][0]["repeats"], 4)
        self.assertEqual(len(pkt["non_blocking_context"]["out_of_scope"]), 1)
        self.assertTrue(pkt["disposition_needed"]["can_clear_findings"])
        self.assertEqual(pkt["missing_data"], [])

        res = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_valid.json"))
        self.assertEqual(res["status"], "accepted")
        self.assertEqual(res["route_before"]["recommendation"], "adjudicate")
        self.assertEqual(res["route_after"]["recommendation"], "operator decision")

        # Upholding only a nit cannot satisfy uphold_fixes_required because route.py does not hold on nits.
        nit_uphold = mod.load_json(folder / "decision_valid.json")
        nit_uphold["verdict"] = "uphold_fixes_required"
        nit_uphold["decisions"] = [
            {"id": "trailing-comma", "decision": "uphold", "reason": "Style preference"}
        ]
        nit_res = mod.validate_and_translate(events, context, nit_uphold)
        self.assertEqual(nit_res["status"], "rejected")
        self.assertIn("verdict_requires_upheld_blocker", _error_codes(nit_res))

        # Already-adjudicated head rejects redundant adjudication until a new revision or finding arrives.
        after_events = events + res["events"]
        pkt_done = mod.build_packet(after_events, context)
        self.assertEqual(pkt_done["disposition_needed"]["status"], "already_adjudicated")
        self.assertFalse(pkt_done["disposition_needed"]["adjudication_required"])
        dup_res = mod.validate_and_translate(after_events, context, mod.load_json(folder / "decision_valid.json"))
        self.assertEqual(dup_res["status"], "rejected")
        self.assertIn("already_adjudicated", _error_codes(dup_res))

        # Repeated nits with a changed base cannot clear until rebased.
        moved_ctx = copy.deepcopy(context)
        moved_ctx["current_base"] = "base-301"
        pkt_moved = mod.build_packet(events, moved_ctx)
        self.assertFalse(pkt_moved["disposition_needed"]["can_clear_findings"])
        self.assertEqual(pkt_moved["disposition_needed"]["allowed_verdicts"], [])
        moved_dec = mod.load_json(folder / "decision_valid.json")
        moved_dec["base_revision"] = "base-301"
        moved_res = mod.validate_and_translate(events, moved_ctx, moved_dec)
        self.assertEqual(moved_res["status"], "rejected")
        self.assertIn("changed_base_blocks_clearing", _error_codes(moved_res))

    def test_changed_base_blocks_clearing_and_allows_uphold_or_rebase(self):
        folder = mod.FIXTURES_DIR / "changed_base"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        pkt = mod.build_packet(events, context)
        self.assertEqual(pkt["revision_state"]["base_status"], "changed")
        self.assertTrue(pkt["revision_state"]["base_changed"])
        self.assertFalse(pkt["disposition_needed"]["can_clear_findings"])
        self.assertEqual(pkt["disposition_needed"]["status"], "stale_base_requires_rebase_or_uphold")
        self.assertNotIn("clear_findings", pkt["disposition_needed"]["allowed_verdicts"])

        # Stale base in decision artifact is rejected.
        stale = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_stale_base.json"))
        self.assertEqual(stale["status"], "rejected")
        self.assertIn("base_mismatch", _error_codes(stale))

        # Attempting to clear findings on an un-rebased revision is rejected.
        blocked = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_clear_blocked.json"))
        self.assertEqual(blocked["status"], "rejected")
        self.assertIn("changed_base_blocks_clearing", _error_codes(blocked))
        self.assertEqual(blocked["route_after"]["recommendation"], "adjudicate")

        # Upholding blocker with current base translates cleanly to fix.
        upheld = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_uphold.json"))
        self.assertEqual(upheld["status"], "accepted")
        self.assertEqual(upheld["route_after"]["recommendation"], "fix")

        # After rebasing onto main-base-2 with passing checks, clearing becomes allowed.
        rebased_events = list(events) + [
            {"id": "cb-10", "minute": 25, "issue": "changed-base", "kind": "revised", "author": "worker-d", "revision": "b3"},
            {"id": "cb-11", "minute": 26, "issue": "changed-base", "kind": "passed", "revision": "b3"},
        ]
        rebased_ctx = copy.deepcopy(context)
        rebased_ctx["reviewed_revision"] = "b3"
        rebased_ctx["reviewed_base"] = "main-base-2"
        rebased_ctx["current_base"] = "main-base-2"
        rebased_dec = mod.load_json(folder / "decision_clear_blocked.json")
        rebased_dec["revision"] = "b3"
        rebased_dec["decisions"][0]["decision"] = "fixed"
        rebased_dec["decisions"][0]["evidence"] = {
            "command": "queue --replay --strict",
            "observed": "exit 0, v2 envelope validated",
        }
        rebased_res = mod.validate_and_translate(rebased_events, rebased_ctx, rebased_dec)
        self.assertEqual(rebased_res["status"], "accepted")
        self.assertEqual(rebased_res["route_after"]["recommendation"], "operator decision")


class GuardrailAndEdgeCaseTests(unittest.TestCase):
    def _base_scenario(self):
        folder = mod.FIXTURES_DIR / "journal_discrepancy"
        return (
            mod.load_events(folder / "events.jsonl"),
            mod.load_json(folder / "context.json"),
            mod.load_json(folder / "decision_valid.json"),
        )

    def test_prohibited_verdicts_and_fields_rejected(self):
        events, context, decision = self._base_scenario()
        for bad_verdict in ("approve", "APPROVED", "merge", "auto_merge", "landed"):
            bad = copy.deepcopy(decision)
            bad["verdict"] = bad_verdict
            res = mod.validate_and_translate(events, context, bad)
            self.assertEqual(res["status"], "rejected", bad_verdict)
            self.assertIn("forbidden_verdict", _error_codes(res))

        bad_field = copy.deepcopy(decision)
        bad_field["auto_merge"] = True
        res = mod.validate_and_translate(events, context, bad_field)
        self.assertEqual(res["status"], "rejected")
        self.assertIn("forbidden_action_field", _error_codes(res))

    def test_access_boundary_and_digest_pinning(self):
        events, context, decision = self._base_scenario()

        mismatch = copy.deepcopy(decision)
        mismatch["access_boundary"] = "private-internal"
        res = mod.validate_and_translate(events, context, mismatch)
        self.assertEqual(res["status"], "rejected")
        self.assertIn("access_boundary_mismatch", _error_codes(res))

        missing_b = copy.deepcopy(decision)
        del missing_b["access_boundary"]
        res = mod.validate_and_translate(events, context, missing_b)
        self.assertEqual(res["status"], "rejected")
        self.assertIn("missing_access_boundary", _error_codes(res))

        bad_digest = copy.deepcopy(decision)
        bad_digest["packet_digest"] = "0" * 64
        res = mod.validate_and_translate(events, context, bad_digest)
        self.assertEqual(res["status"], "rejected")
        self.assertIn("packet_digest_mismatch", _error_codes(res))

    def test_missing_data_fails_closed_in_validation(self):
        events, context, decision = self._base_scenario()

        # Missing acceptance criteria vs empty list.
        ctx_missing_ac = copy.deepcopy(context)
        del ctx_missing_ac["acceptance_criteria"]
        del ctx_missing_ac["finding_criteria"]
        pkt_missing = mod.build_packet(events, ctx_missing_ac)
        self.assertEqual(pkt_missing["acceptance_criteria_status"], "missing")
        self.assertTrue(any(g["field"] == "acceptance_criteria" for g in pkt_missing["missing_data"]))
        res_missing = mod.validate_and_translate(events, ctx_missing_ac, decision)
        self.assertIn("missing_acceptance_criteria", _error_codes(res_missing))

        ctx_empty_ac = copy.deepcopy(context)
        ctx_empty_ac["acceptance_criteria"] = []
        del ctx_empty_ac["finding_criteria"]
        pkt_empty = mod.build_packet(events, ctx_empty_ac)
        self.assertEqual(pkt_empty["acceptance_criteria_status"], "empty")
        res_empty = mod.validate_and_translate(events, ctx_empty_ac, decision)
        self.assertIn("missing_acceptance_criteria", _error_codes(res_empty))

        # Missing base revision.
        ctx_no_base = copy.deepcopy(context)
        del ctx_no_base["current_base"]
        pkt_no_base = mod.build_packet(events, ctx_no_base)
        self.assertEqual(pkt_no_base["revision_state"]["base_status"], "missing")
        res_no_base = mod.validate_and_translate(events, ctx_no_base, decision)
        self.assertIn("missing_base_revision", _error_codes(res_no_base))

        # Missing reviewer identity on missing-verdict round blocks independence verification.
        folder_mv = mod.FIXTURES_DIR / "missing_fifth_verdict"
        mv_events = mod.load_events(folder_mv / "events.jsonl")
        mv_ctx = mod.load_json(folder_mv / "context.json")
        mv_ctx["authorized_rounds"][4]["reviewer"] = None
        mv_pkt = mod.build_packet(mv_events, mv_ctx)
        self.assertFalse(mv_pkt["owner_independence"]["independence_complete"])
        mv_res = mod.validate_and_translate(mv_events, mv_ctx, mod.load_json(folder_mv / "decision_valid.json"))
        self.assertEqual(mv_res["status"], "rejected")
        self.assertIn("incomplete_independence_data", _error_codes(mv_res))

        # Missing revision on missing-verdict round blocks translation.
        mv_ctx_no_rev = mod.load_json(folder_mv / "context.json")
        mv_ctx_no_rev["authorized_rounds"][4]["revision"] = None
        mv_res_no_rev = mod.validate_and_translate(
            mv_events, mv_ctx_no_rev, mod.load_json(folder_mv / "decision_valid.json")
        )
        self.assertEqual(mv_res_no_rev["status"], "rejected")
        self.assertIn("missing_round_revision", _error_codes(mv_res_no_rev))

    def test_missing_checks_stay_check_after_clearing_findings(self):
        folder = mod.FIXTURES_DIR / "repeated_nits"
        events = [e for e in mod.load_events(folder / "events.jsonl") if e["kind"] != "passed"]
        context = mod.load_json(folder / "context.json")
        pkt = mod.build_packet(events, context)
        self.assertEqual(pkt["revision_state"]["checks_on_head"], "missing")
        self.assertTrue(any(g["field"] == "checks" for g in pkt["missing_data"]))
        res = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_valid.json"))
        self.assertEqual(res["status"], "accepted")
        self.assertEqual(res["route_after"]["recommendation"], "check")

    def test_stale_revision_and_fixed_without_evidence_rejected(self):
        events, context, decision = self._base_scenario()

        # Stale decision revision.
        old_rev = copy.deepcopy(decision)
        old_rev["revision"] = "r4"
        res = mod.validate_and_translate(events, context, old_rev)
        self.assertIn("revision_mismatch", _error_codes(res))

        # Stale packet (head advanced past reviewed_revision).
        advanced_events = list(events) + [
            {"id": "jd-99", "minute": 50, "issue": "journal-discrepancy", "kind": "revised", "author": "worker-z", "revision": "r6"}
        ]
        pkt_stale = mod.build_packet(advanced_events, context)
        self.assertEqual(pkt_stale["revision_state"]["revision_status"], "stale")
        self.assertIn("worker-z", pkt_stale["owner_independence"]["authors"])
        res_stale = mod.validate_and_translate(advanced_events, context, decision)
        self.assertIn("stale_packet_revision", _error_codes(res_stale))

        # Fixed decision without evidence.
        no_ev = copy.deepcopy(decision)
        no_ev["verdict"] = "clear_findings"
        no_ev["decisions"][0]["decision"] = "fixed"
        no_ev["decisions"][1]["decision"] = "dismiss"
        res_no_ev = mod.validate_and_translate(events, context, no_ev)
        self.assertIn("missing_fix_evidence", _error_codes(res_no_ev))

    def test_unauthorized_review_event_and_duplicate_json_keys_fail_closed(self):
        events, context, _ = self._base_scenario()
        extra_events = list(events) + [
            {"id": "jd-unauth", "minute": 41, "issue": "journal-discrepancy", "kind": "review",
             "reviewer": "reviewer-9", "revision": "r5", "findings": []}
        ]
        with self.assertRaisesRegex(ValueError, "not in authorized_rounds"):
            mod.build_packet(extra_events, context)

        with tempfile.TemporaryDirectory() as tmp:
            dup = Path(tmp) / "dup.json"
            dup.write_text('{"issue": "a", "issue": "b"}\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
                mod.load_json(dup)

    def test_inert_reproduction_commands_never_execute_and_escape_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "should_not_exist"
            adversarial_cmd = f"tool --check; touch {sentinel}; echo `id` $(uname)"
            events = [
                {"id": "i1", "minute": 0, "issue": "inert-test", "kind": "started", "author": "worker-a", "revision": "r1"},
                {"id": "i2", "minute": 1, "issue": "inert-test", "kind": "passed", "revision": "r1"},
                {"id": "i3", "minute": 2, "issue": "inert-test", "kind": "review", "reviewer": "rev-1", "revision": "r1",
                 "findings": [{"id": "F1", "severity": "blocker", "scope": "in", "claim": "Shell chars in command",
                               "evidence": {"command": adversarial_cmd, "observed": "exit 1"}}]},
            ]
            context = {
                "issue": "inert-test",
                "limit": 1,
                "reviewed_revision": "r1",
                "reviewed_base": "b1",
                "current_base": "b1",
                "access_boundary": "public-synthetic",
                "acceptance_criteria": [{"id": "AC1", "text": "Never execute review commands."}],
                "authorized_rounds": [{"round": 1, "status": "completed", "event_id": "i3", "reviewer": "rev-1", "revision": "r1"}],
            }
            pkt = mod.build_packet(events, context)
            cmd_obj = pkt["unresolved_findings"][0]["reproduction_commands"][0]
            self.assertEqual(cmd_obj, {"text": adversarial_cmd, "revision": "r1", "inert": True, "executable": False})
            md = mod.render_markdown(pkt)
            self.assertIn(f"``{adversarial_cmd}``", md)
            self.assertFalse(sentinel.exists())

    def test_missing_verdict_tracking_id_avoids_collision(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        events[2]["findings"].append({
            "id": "missing-verdict-round-5",
            "severity": "nit",
            "scope": "in",
            "claim": "Unrelated existing finding with colliding ID",
        })
        context = mod.load_json(folder / "context.json")
        pkt = mod.build_packet(events, context)
        self.assertEqual(pkt["missing_verdicts"][0]["tracking_id"], "missing-verdict-round-5-2")
        res = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_valid.json"))
        self.assertEqual(res["status"], "accepted")
        self.assertEqual(res["events"][0]["findings"][0]["id"], "missing-verdict-round-5-2")

    def test_multi_issue_route_sample_compatibility(self):
        events = mod.load_events(ROUTE_SAMPLE)
        context = {
            "issue": "late-blocker",
            "limit": 5,
            "reviewed_revision": "a2",
            "reviewed_base": "main-1",
            "current_base": "main-1",
            "access_boundary": "public-synthetic",
            "acceptance_criteria": [{"id": "AC1", "text": "Handle empty tables without crashing."}],
            "authorized_rounds": [
                {"round": 1, "status": "completed", "event_id": "e09"},
                {"round": 2, "status": "completed", "event_id": "e17"},
                {"round": 3, "status": "completed", "event_id": "e19"},
                {"round": 4, "status": "completed", "event_id": "e21"},
                {"round": 5, "status": "completed", "event_id": "e23"},
            ],
            "finding_criteria": {"empty-input": ["AC1"]},
        }
        decision = {
            "artifact_version": 1,
            "issue": "late-blocker",
            "adjudicator": "adjudicator-9",
            "revision": "a2",
            "base_revision": "main-1",
            "access_boundary": "public-synthetic",
            "verdict": "uphold_fixes_required",
            "summary": "Uphold empty-input crash against AC1.",
            "decisions": [
                {"id": "empty-input", "decision": "uphold", "reason": "Empty table crashes with division by zero."}
            ],
            "missing_verdict_decisions": [],
        }
        res = mod.validate_and_translate(events, context, decision)
        self.assertEqual(res["status"], "accepted")
        self.assertEqual(res["route_before"]["recommendation"], "adjudicate")
        self.assertEqual(res["route_after"]["recommendation"], "fix")
        # Translated event minute respects global max minute across all issues in review/events.jsonl.
        self.assertGreaterEqual(res["events"][0]["minute"], max(e["minute"] for e in events))


class CliIsolationTests(unittest.TestCase):
    def _run_cli(self, args, home):
        env = {
            "PATH": os.defpath,
            "HOME": str(home),
            "TMPDIR": str(home),
            "PYTHONNOUSERSITE": "1",
        }
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=home,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_cli_generate_validate_replay_and_immutability(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
            ev_path = folder / "events.jsonl"
            ctx_path = folder / "context.json"
            dec_ok = folder / "decision_valid.json"
            dec_bad = folder / "decision_incomplete.json"

            before = {p: p.read_bytes() for p in (ev_path, ctx_path, dec_ok, dec_bad)}

            md_out = home / "packet.md"
            gen = self._run_cli(
                ["generate", "--events", str(ev_path), "--context", str(ctx_path), "--format", "markdown", "--out", str(md_out)],
                home,
            )
            self.assertEqual(gen.returncode, 0, gen.stderr)
            self.assertIn("Missing Verdicts", md_out.read_text(encoding="utf-8"))

            # Incomplete decision exits 1 and writes no emitted events.
            emitted_bad = home / "should_not_write.jsonl"
            val_bad = self._run_cli(
                ["validate", "--events", str(ev_path), "--context", str(ctx_path),
                 "--decision", str(dec_bad), "--emit-events", str(emitted_bad)],
                home,
            )
            self.assertEqual(val_bad.returncode, 1)
            self.assertFalse(emitted_bad.exists())

            # Valid decision exits 0, writes combined stream, and replays cleanly in review/route.py!
            combined = home / "combined.jsonl"
            val_ok = self._run_cli(
                ["validate", "--events", str(ev_path), "--context", str(ctx_path),
                 "--decision", str(dec_ok), "--emit-stream", str(combined)],
                home,
            )
            self.assertEqual(val_ok.returncode, 0, val_ok.stderr)
            self.assertTrue(combined.exists())

            routed = subprocess.run(
                [sys.executable, str(ROUTE_SCRIPT), str(combined)],
                cwd=home,
                env={"PATH": os.defpath, "HOME": str(home), "TMPDIR": str(home)},
                capture_output=True,
                text=True,
                timeout=20,
                check=True,
            )
            routed_json = json.loads(routed.stdout)
            self.assertEqual(
                routed_json["issues"]["missing-fifth-verdict"]["recommendation"],
                "operator decision",
            )
            self.assertEqual(routed_json["issues"]["missing-fifth-verdict"]["rejected"], [])

            # Refuses to overwrite an input file.
            overwrite = self._run_cli(
                ["generate", "--events", str(ev_path), "--context", str(ctx_path), "--out", str(ctx_path)],
                home,
            )
            self.assertEqual(overwrite.returncode, 2)
            self.assertIn("refusing to overwrite", overwrite.stderr)

            # Replay subcommand exercises all four scenarios.
            rep = self._run_cli(["replay", "--format", "json"], home)
            self.assertEqual(rep.returncode, 0, rep.stderr)
            rep_json = json.loads(rep.stdout)
            self.assertEqual(
                set(rep_json["scenarios"].keys()),
                {"journal_discrepancy", "missing_fifth_verdict", "repeated_nits", "changed_base"},
            )

            # Input fixture files remained byte-for-byte untouched.
            after = {p: p.read_bytes() for p in (ev_path, ctx_path, dec_ok, dec_bad)}
            self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
