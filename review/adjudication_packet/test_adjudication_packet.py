"""Offline unit and CLI tests for review/adjudication_packet in isolated homes."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "packet.py"
ROUTE_SCRIPT = HERE.parent / "route.py"
ROUTE_SAMPLE = HERE.parent / "events.jsonl"

sys.path.insert(0, str(HERE))
import packet as mod  # noqa: E402


def _error_codes(result):
    return {entry["code"] for entry in result["errors"]}


def _assert_no_raw_command_keys(testcase, obj, path="root"):
    """Recursively verify no raw 'command' key exists and every reproduction_command is inert."""
    if isinstance(obj, dict):
        testcase.assertNotIn("command", obj, f"raw 'command' key found at {path}")
        if "reproduction_command" in obj:
            rc = obj["reproduction_command"]
            testcase.assertIsInstance(rc, dict, f"bad reproduction_command at {path}")
            testcase.assertIs(rc.get("inert"), True, f"non-inert command at {path}")
            testcase.assertIs(rc.get("executable"), False, f"executable command at {path}")
        for key, value in obj.items():
            _assert_no_raw_command_keys(testcase, value, f"{path}.{key}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_raw_command_keys(testcase, item, f"{path}[{idx}]")


class ScenarioTests(unittest.TestCase):
    def test_journal_discrepancy_packet_and_decisions(self):
        folder = mod.FIXTURES_DIR / "journal_discrepancy"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        pkt = mod.build_packet(events, context)
        _assert_no_raw_command_keys(self, pkt)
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
        self.assertEqual(pkt["disposition_needed"]["blocking_prerequisites"], [])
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

        # S3: Historical adjudication evidence in regenerated packet uses inert command representation.
        pkt_after_clear = mod.build_packet(clear_res["reconciled_stream"], context)
        _assert_no_raw_command_keys(self, pkt_after_clear)
        hist_ev = pkt_after_clear["route_summary"]["adjudications"][0]["decisions"][0]["evidence"]
        self.assertTrue(hist_ev["reproduction_command"]["inert"])
        self.assertFalse(hist_ev["reproduction_command"]["executable"])

    def test_missing_fifth_verdict_distinguished_from_clean_review_and_roundtrips(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        pkt = mod.build_packet(events, context)
        self.assertEqual(pkt["route_summary"]["review_rounds_in_stream"], 4)
        self.assertEqual(pkt["route_summary"]["raw_stream_recommendation"], "review")
        self.assertEqual(pkt["route_summary"]["reconciled_review_rounds"], 5)
        self.assertEqual(pkt["route_summary"]["recommendation"], "adjudicate")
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

        # Valid decision dismissing missing verdict emits placeholder review + adjudication -> operator decision.
        val_res = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_valid.json"))
        self.assertEqual(val_res["status"], "accepted")
        self.assertTrue(val_res["append_only_safe"])
        self.assertEqual([e["kind"] for e in val_res["events"]], ["review", "adjudication"])
        self.assertEqual(val_res["route_after"]["recommendation"], "operator decision")
        self.assertEqual(val_res["route_after"]["review_rounds"], 5)

        # S1: Regenerating packet from translated stream with ORIGINAL context succeeds and preserves provenance.
        combined = events + val_res["events"]
        pkt_regen = mod.build_packet(combined, context)
        self.assertEqual(pkt_regen["review_rounds"]["verdict_completeness"], "missing_data")
        self.assertEqual(pkt_regen["missing_verdicts"][0]["materialized_event_id"], val_res["events"][0]["id"])
        self.assertEqual(pkt_regen["missing_verdicts"][0]["status"], "dismissed")
        self.assertEqual(pkt_regen["disposition_needed"]["status"], "already_adjudicated")
        self.assertEqual(pkt_regen["disposition_needed"]["required_missing_verdict_rounds"], [])
        self.assertEqual(pkt_regen["route_summary"]["recommendation"], "operator decision")

        # S1 tampering guard: modifying the placeholder event fails closed as unauthorized.
        tampered = copy.deepcopy(combined)
        tampered[-2]["findings"].append({
            "id": "extra-finding", "severity": "nit", "scope": "in", "claim": "Sneaked in"
        })
        with self.assertRaisesRegex(ValueError, "not in authorized_rounds"):
            mod.build_packet(tampered, context)

        # R3 S5 tampering guard: altering the placeholder event ID suffix (e.g. -999) fails closed.
        tampered_id = copy.deepcopy(combined)
        tampered_id[-2]["id"] = "missing-missing-fifth-verdict-round-5-999"
        with self.assertRaisesRegex(ValueError, "not in authorized_rounds"):
            mod.build_packet(tampered_id, context)

        # R4 N1 tampering guard: unexpected fields on placeholder event or its sole finding fail closed.
        tampered_top = copy.deepcopy(combined)
        tampered_top[-2]["extra"] = "injected"
        with self.assertRaisesRegex(ValueError, "not in authorized_rounds"):
            mod.build_packet(tampered_top, context)

        tampered_inner = copy.deepcopy(combined)
        tampered_inner[-2]["findings"][0]["extra"] = "injected"
        with self.assertRaisesRegex(ValueError, "not in authorized_rounds"):
            mod.build_packet(tampered_inner, context)

        # Valid decision upholding missing verdict transitions to fix.
        uphold_dec = mod.load_json(folder / "decision_valid.json")
        uphold_dec["verdict"] = "uphold_fixes_required"
        uphold_dec["missing_verdict_decisions"][0]["decision"] = "uphold"
        uphold_res = mod.validate_and_translate(events, context, uphold_dec)
        self.assertEqual(uphold_res["status"], "accepted")
        self.assertEqual(uphold_res["route_after"]["recommendation"], "fix")

    def test_repeated_nits_genuine_negative_result_and_failed_checks(self):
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

        # N2: Failed head check with clear_findings still routes to 'fix'.
        failed_events = [
            dict(e, kind="failed") if e["kind"] == "passed" else e for e in events
        ]
        failed_res = mod.validate_and_translate(failed_events, context, mod.load_json(folder / "decision_valid.json"))
        self.assertEqual(failed_res["status"], "accepted")
        self.assertEqual(failed_res["route_after"]["checks"], "failed")
        self.assertEqual(failed_res["route_after"]["recommendation"], "fix")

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
        after_events = res["reconciled_stream"]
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

        stale = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_stale_base.json"))
        self.assertEqual(stale["status"], "rejected")
        self.assertIn("base_mismatch", _error_codes(stale))

        blocked = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_clear_blocked.json"))
        self.assertEqual(blocked["status"], "rejected")
        self.assertIn("changed_base_blocks_clearing", _error_codes(blocked))
        self.assertEqual(blocked["route_after"]["recommendation"], "adjudicate")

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


class ChronologicalReconciliationTests(unittest.TestCase):
    def test_reopened_finding_needs_evidence_after_the_verified_fix(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")
        issue = context["issue"]
        fid = "lease-renewal-race"
        context["authorized_rounds"][-1] = {"round": 5, "status": "completed", "event_id": "mv-15"}
        events.extend([
            {"id": "mv-15", "minute": 39, "issue": issue, "kind": "review",
             "reviewer": "reviewer-5", "revision": "r5", "findings": []},
            {"id": "mv-16", "minute": 40, "issue": issue, "kind": "adjudication",
             "adjudicator": "independent", "revision": "r5",
             "decisions": [{"id": fid, "decision": "uphold", "reason": "Needs another check."}]},
        ])
        packet = mod.build_packet(events, context)
        finding, = packet["unresolved_findings"]
        self.assertFalse(finding["reproduced"])
        self.assertEqual(finding["evidence_status"], "historical_only")
        self.assertFalse(finding["reports"][0]["supports_current_rating"])
        self.assertEqual(finding["reproduction_commands"], [])
        self.assertEqual(finding["historical_reproduction_commands"][0]["text"], "ops-board --stale-lease")
        self.assertIn(f"finding:{fid}.evidence", [gap["field"] for gap in packet["missing_data"]])
        self.assertNotIn("lower-rated", mod.render_markdown(packet))

        # A late report against the old revision is still historical. Fresh evidence can support the reopen.
        for number, revision in ((6, "r1"), (7, "r5")):
            report = copy.deepcopy(events[2]["findings"][0])
            report["evidence"]["command"] = f"verify {revision}"
            event_id = f"followup-{number}"
            events.append({"id": event_id, "minute": 40 + number, "issue": issue, "kind": "review",
                           "reviewer": "reviewer-5", "revision": revision, "findings": [report]})
            context["authorized_rounds"].append({"round": number, "status": "completed", "event_id": event_id})
        refreshed, = mod.build_packet(events, context)["unresolved_findings"]
        self.assertEqual(refreshed["evidence_status"], "recorded")
        self.assertEqual([cmd["text"] for cmd in refreshed["reproduction_commands"]], ["verify r5"])

    def test_b2_missing_round_prevents_post_limit_reviewer_from_clearing_finding(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        # Remove cancelled-assignment fix from mv-12 (round 4).
        for ev in events:
            if ev["id"] == "mv-12":
                ev["fixed"] = []
        # Add round 6 independent review on r5 attempting to clear cancelled-assignment past limit.
        events.append({
            "id": "mv-15", "minute": 40, "issue": "missing-fifth-verdict",
            "kind": "review", "reviewer": "reviewer-6", "revision": "r5",
            "findings": [],
            "fixed": [{"id": "cancelled-assignment", "evidence": {"command": "ops-board --cancelled-attempt", "observed": "ok"}}],
        })
        context["authorized_rounds"].append({
            "round": 6, "status": "completed", "event_id": "mv-15",
            "reviewer": "reviewer-6", "revision": "r5", "base_revision": "base-200",
        })

        pkt = mod.build_packet(events, context)
        self.assertFalse(pkt["review_rounds"]["append_only_safe"])
        self.assertIn("cancelled-assignment", pkt["disposition_needed"]["required_finding_ids"])
        self.assertEqual(pkt["disposition_needed"]["required_missing_verdict_rounds"], [5])
        self.assertTrue(any("past the limit" in r["reason"] for r in pkt["route_summary"]["rejected"]))

        # Dismissing only missing round 5 without deciding cancelled-assignment stays pending.
        only_mv = mod.load_json(folder / "decision_valid.json")
        res_inc = mod.validate_and_translate(events, context, only_mv)
        self.assertEqual(res_inc["status"], "rejected")
        self.assertIn("incomplete_coverage", _error_codes(res_inc))

        # Deciding both cancelled-assignment and round 5 produces a valid reconciled stream.
        full_dec = copy.deepcopy(only_mv)
        full_dec["decisions"] = [{
            "id": "cancelled-assignment",
            "decision": "fixed",
            "reason": "Verified fix on r5 directly.",
            "evidence": {"command": "ops-board --cancelled-attempt", "observed": "excluded cancelled task"},
        }]
        res_ok = mod.validate_and_translate(events, context, full_dec)
        self.assertEqual(res_ok["status"], "accepted")
        self.assertFalse(res_ok["append_only_safe"])
        self.assertEqual(res_ok["route_after"]["recommendation"], "operator decision")
        # Replaying reconciled_stream through route.py directly yields the exact same result.
        direct = mod.ROUTE.route(res_ok["reconciled_stream"], limit=5)["issues"]["missing-fifth-verdict"]
        self.assertEqual(direct["recommendation"], "operator decision")

    def test_b3_missing_verdict_reviewer_cannot_clear_blocker_via_historical_adjudication(self):
        folder = mod.FIXTURES_DIR / "journal_discrepancy"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        # Change jd-16 adjudicator to reviewer-x and insert missing authorized round 5 by reviewer-x before jd-15.
        for ev in events:
            if ev["id"] == "jd-16":
                ev["adjudicator"] = "reviewer-x"

        round5_old = context["authorized_rounds"][4]
        round5_old["round"] = 6
        context["authorized_rounds"].insert(4, {
            "round": 5, "status": "missing_verdict", "event_id": None,
            "reviewer": "reviewer-x", "revision": "r5", "base_revision": "base-100",
            "reason": "Interrupted fifth review by reviewer-x.",
        })

        pkt = mod.build_packet(events, context)
        self.assertIn("reviewer-x", pkt["owner_independence"]["ineligible_adjudicators"])
        self.assertIn("final-write-journal", pkt["disposition_needed"]["required_finding_ids"])
        self.assertIn("schema-recheck", pkt["disposition_needed"]["required_finding_ids"])
        self.assertTrue(
            any(r["event"] == "jd-16" and "authored or reviewed" in r["reason"] for r in pkt["route_summary"]["rejected"])
        )

    def test_r2_b1_materialized_placeholder_colliding_with_genuine_blocker_rejected(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        base_events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")
        valid_dec = mod.load_json(folder / "decision_valid.json")

        # Generate the original fixture's round-5 placeholder (tracking ID: missing-verdict-round-5).
        orig_res = mod.validate_and_translate(base_events, context, valid_dec)
        placeholder_ev = orig_res["events"][0]
        self.assertEqual(placeholder_ev["findings"][0]["id"], "missing-verdict-round-5")

        # Now add an unresolved reproduced genuine blocker named "missing-verdict-round-5" to mv-12,
        # and append the old placeholder without adjudication.
        colliding_events = copy.deepcopy(base_events)
        for ev in colliding_events:
            if ev["id"] == "mv-12":
                ev["findings"].append({
                    "id": "missing-verdict-round-5",
                    "severity": "blocker",
                    "scope": "in",
                    "claim": "Genuine blocker sharing placeholder ID",
                    "evidence": {"command": "ops-board --check-collision", "observed": "exit 1, crash"},
                })
        colliding_events.append(placeholder_ev)

        # Must fail closed instead of merging the placeholder with the genuine blocker.
        with self.assertRaisesRegex(ValueError, "not in authorized_rounds"):
            mod.build_packet(colliding_events, context)
        with self.assertRaisesRegex(ValueError, "not in authorized_rounds"):
            mod.validate_and_translate(colliding_events, context, valid_dec)

    def test_r2_b2_reconciliation_never_retroactively_authorizes_rejected_adjudication(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        # Add unresolved blocker B to mv-12 (round 4) and an early independent adjudication at minute 38.
        for ev in events:
            if ev["id"] == "mv-12":
                ev["findings"].append({
                    "id": "blocker-b",
                    "severity": "blocker",
                    "scope": "in",
                    "claim": "Unresolved blocker introduced in round 4",
                    "evidence": {"command": "ops-board --check-b", "observed": "exit 1"},
                })
        events.append({
            "id": "adj-early",
            "minute": 38,
            "issue": "missing-fifth-verdict",
            "kind": "adjudication",
            "adjudicator": "adjudicator-early",
            "revision": "r5",
            "decisions": [{"id": "blocker-b", "decision": "dismiss", "reason": "Early attempt before round 5"}],
        })

        # Raw route.py rejects adj-early because only 4 reviews occurred.
        raw_row = mod.ROUTE.route(events, limit=5)["issues"]["missing-fifth-verdict"]
        self.assertEqual(raw_row["adjudications"], [])
        self.assertTrue(any(r["event"] == "adj-early" for r in raw_row["rejected"]))

        # Reconciliation must fail closed rather than retroactively authorizing adj-early.
        with self.assertRaisesRegex(ValueError, "retroactively authorize"):
            mod.build_packet(events, context)

    def test_r2_s1_reopening_closed_blocker_advertised_and_validated_on_unchanged_and_changed_base(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        # Replace round 5 with a completed clean review on r5 (closed blockers exist: lease-renewal-race, etc.).
        events.append({
            "id": "mv-15", "minute": 39, "issue": "missing-fifth-verdict",
            "kind": "review", "reviewer": "reviewer-5", "revision": "r5",
            "findings": [], "fixed": [],
        })
        context["authorized_rounds"][4] = {
            "round": 5, "status": "completed", "event_id": "mv-15",
            "reviewer": "reviewer-5", "revision": "r5", "base_revision": "base-200",
        }

        # Unchanged base: packet advertises reopenable_finding_ids and uphold_fixes_required/reject_change.
        pkt = mod.build_packet(events, context)
        self.assertIn("lease-renewal-race", pkt["disposition_needed"]["reopenable_finding_ids"])
        self.assertEqual(
            pkt["disposition_needed"]["allowed_verdicts"],
            ["clear_findings", "uphold_fixes_required", "reject_change"],
        )
        reopen_dec = {
            "artifact_version": 1,
            "issue": "missing-fifth-verdict",
            "adjudicator": "adjudicator-1",
            "revision": "r5",
            "base_revision": "base-200",
            "access_boundary": "public-synthetic",
            "verdict": "uphold_fixes_required",
            "summary": "Reopen lease-renewal-race after independent inspection.",
            "decisions": [{
                "id": "lease-renewal-race",
                "decision": "uphold",
                "reason": "Edge case still fails AC1 under concurrent renewal.",
            }],
            "missing_verdict_decisions": [],
        }
        res_unchanged = mod.validate_and_translate(events, context, reopen_dec)
        self.assertEqual(res_unchanged["status"], "accepted")
        self.assertEqual(res_unchanged["route_after"]["recommendation"], "fix")

        # Changed base: clear_findings is NOT advertised, while uphold_fixes_required/reject_change ARE.
        moved_ctx = copy.deepcopy(context)
        moved_ctx["current_base"] = "base-201"
        pkt_moved = mod.build_packet(events, moved_ctx)
        self.assertEqual(
            pkt_moved["disposition_needed"]["allowed_verdicts"],
            ["uphold_fixes_required", "reject_change"],
        )
        reopen_moved = copy.deepcopy(reopen_dec)
        reopen_moved["base_revision"] = "base-201"
        res_moved = mod.validate_and_translate(events, moved_ctx, reopen_moved)
        self.assertEqual(res_moved["status"], "accepted")
        self.assertEqual(res_moved["route_after"]["recommendation"], "fix")

        clear_moved = copy.deepcopy(reopen_moved)
        clear_moved["verdict"] = "clear_findings"
        clear_moved["decisions"] = []
        res_clear_moved = mod.validate_and_translate(events, moved_ctx, clear_moved)
        self.assertEqual(res_clear_moved["status"], "rejected")
        self.assertIn("changed_base_blocks_clearing", _error_codes(res_clear_moved))

    def test_r3_b1_open_missing_verdict_requires_coverage_after_base_change(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        # 1. Uphold round 5 on r5.
        uphold_r5 = mod.load_json(folder / "decision_valid.json")
        uphold_r5["verdict"] = "uphold_fixes_required"
        uphold_r5["missing_verdict_decisions"][0]["decision"] = "uphold"
        uphold_r5["missing_verdict_decisions"][0]["reason"] = "Round 5 interrupted; require follow-up."
        res_uphold = mod.validate_and_translate(events, context, uphold_r5)
        self.assertEqual(res_uphold["status"], "accepted")
        self.assertEqual(res_uphold["route_after"]["recommendation"], "fix")

        # 2. Change current_base to base-201 on the reconciled stream while staying on r5.
        moved_ctx = copy.deepcopy(context)
        moved_ctx["current_base"] = "base-201"
        pkt = mod.build_packet(res_uphold["reconciled_stream"], moved_ctx)
        self.assertTrue(pkt["disposition_needed"]["adjudication_required"])
        self.assertEqual(pkt["disposition_needed"]["required_missing_verdict_rounds"], [5])
        self.assertTrue(pkt["missing_verdicts"][0]["disposition_needed"]["required"])

        # 3. Incomplete decision reopening lease-renewal-race but omitting round 5 must stay pending.
        incomplete_after_move = {
            "artifact_version": 1,
            "issue": "missing-fifth-verdict",
            "adjudicator": "adjudicator-2",
            "revision": "r5",
            "base_revision": "base-201",
            "access_boundary": "public-synthetic",
            "verdict": "uphold_fixes_required",
            "summary": "Reopen closed blocker while omitting open missing-verdict round 5.",
            "decisions": [{
                "id": "lease-renewal-race",
                "decision": "uphold",
                "reason": "Needs re-verification against base-201.",
            }],
            "missing_verdict_decisions": [],
        }
        res_inc = mod.validate_and_translate(res_uphold["reconciled_stream"], moved_ctx, incomplete_after_move)
        self.assertEqual(res_inc["status"], "rejected")
        self.assertTrue(res_inc["pending"])
        self.assertEqual(res_inc["events"], [])
        self.assertIn("incomplete_missing_verdict_coverage", _error_codes(res_inc))

    def test_r3_s1_historical_review_closure_by_later_author_fails_closed(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        # reviewer-2 closed lease-renewal-race in mv-06, then later authors mv-13.
        for ev in events:
            if ev["id"] == "mv-13":
                ev["author"] = "reviewer-2"

        pkt = mod.build_packet(events, context)
        self.assertIn("reviewer-2", pkt["owner_independence"]["authors"])
        self.assertFalse(pkt["owner_independence"]["independence_complete"])
        self.assertTrue(
            any("lease-renewal-race" in err and "reviewer-2" in err
                for err in pkt["owner_independence"]["historical_independence_errors"])
        )
        self.assertEqual(pkt["disposition_needed"]["allowed_verdicts"], [])
        self.assertFalse(pkt["disposition_needed"]["can_clear_findings"])

        res = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_valid.json"))
        self.assertEqual(res["status"], "rejected")
        self.assertIn("historical_adjudication_not_independent", _error_codes(res))

    def test_r3_s4_markdown_renders_historical_missing_verdict_dispositions(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        distinctive_reason = "Independent inspection found an unverified ownership source."
        uphold_dec = mod.load_json(folder / "decision_valid.json")
        uphold_dec["verdict"] = "uphold_fixes_required"
        uphold_dec["missing_verdict_decisions"][0]["decision"] = "uphold"
        uphold_dec["missing_verdict_decisions"][0]["reason"] = distinctive_reason
        res = mod.validate_and_translate(events, context, uphold_dec)
        self.assertEqual(res["status"], "accepted")

        # Append a new revision r6 and regenerate Markdown.
        next_events = list(res["reconciled_stream"]) + [
            {"id": "mv-16", "minute": 40, "issue": "missing-fifth-verdict", "kind": "revised", "author": "worker-b", "revision": "r6"},
            {"id": "mv-17", "minute": 41, "issue": "missing-fifth-verdict", "kind": "passed", "revision": "r6"},
        ]
        next_ctx = copy.deepcopy(context)
        next_ctx["reviewed_revision"] = "r6"
        pkt = mod.build_packet(next_events, next_ctx)
        self.assertEqual(len(pkt["missing_verdicts"][0]["prior_responses"]), 1)
        md = mod.render_markdown(pkt)
        self.assertIn("Prior dispositions:", md)
        self.assertIn("`adjudicator-1`", md)
        self.assertIn("`adjudication_uphold`", md)
        self.assertIn(distinctive_reason, md)

    def test_r4_s1_cross_issue_placeholder_collision_roundtrips_in_both_full_and_isolated_streams(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        base_events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")
        valid_dec = mod.load_json(folder / "decision_valid.json")

        # Another issue occupies the -1 placeholder event ID.
        events = [
            {"id": "missing-missing-fifth-verdict-round-5-1", "minute": 0, "issue": "other",
             "kind": "started", "author": "worker-x", "revision": "x1"},
            *base_events,
        ]
        res = mod.validate_and_translate(events, context, valid_dec)
        self.assertEqual(res["status"], "accepted")
        # Full-stream translated event gets -2 to stay globally unique.
        self.assertEqual(res["events"][0]["id"], "missing-missing-fifth-verdict-round-5-2")
        # Issue-scoped reconciled_stream gets -1 so isolated regeneration succeeds cleanly.
        iso_placeholders = [e for e in res["reconciled_stream"] if e["id"].startswith("missing-missing-fifth-verdict-round-5-")]
        self.assertEqual(len(iso_placeholders), 1)
        self.assertEqual(iso_placeholders[0]["id"], "missing-missing-fifth-verdict-round-5-1")

        # Regeneration succeeds on BOTH full multi-issue stream AND isolated issue stream.
        pkt_full = mod.build_packet(events + res["events"], context)
        self.assertEqual(pkt_full["disposition_needed"]["status"], "already_adjudicated")
        pkt_iso = mod.build_packet(res["reconciled_stream"], context)
        self.assertEqual(pkt_iso["disposition_needed"]["status"], "already_adjudicated")

    def test_r4_s4_reopened_historical_closure_by_later_author_still_flagged(self):
        folder = mod.FIXTURES_DIR / "missing_fifth_verdict"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        # reviewer-2 closed lease-renewal-race in mv-06; mv-09 reopens it; reviewer-2 later authors mv-13.
        for ev in events:
            if ev["id"] == "mv-09":
                ev["findings"].append({
                    "id": "lease-renewal-race",
                    "severity": "blocker",
                    "scope": "in",
                    "claim": "Lease renewal race reproduced again on r3",
                    "evidence": {"command": "ops-board --stale-lease --retry", "observed": "reopened crash"},
                })
            if ev["id"] == "mv-13":
                ev["author"] = "reviewer-2"

        pkt = mod.build_packet(events, context)
        self.assertIn("lease-renewal-race", [f["id"] for f in pkt["unresolved_findings"]])
        self.assertFalse(pkt["owner_independence"]["independence_complete"])
        self.assertTrue(
            any("mv-06" in err and "lease-renewal-race" in err and "reviewer-2" in err
                for err in pkt["owner_independence"]["historical_independence_errors"])
        )
        self.assertEqual(pkt["disposition_needed"]["allowed_verdicts"], [])

    def test_r4_s3_per_finding_required_matches_packet_eligibility_for_already_adjudicated_below_limit_and_landed(self):
        folder = mod.FIXTURES_DIR / "journal_discrepancy"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        # 1. Already adjudicated (both findings upheld on r5).
        res = mod.validate_and_translate(events, context, mod.load_json(folder / "decision_valid.json"))
        pkt_adj = mod.build_packet(res["reconciled_stream"], context)
        self.assertEqual(pkt_adj["disposition_needed"]["status"], "already_adjudicated")
        self.assertFalse(pkt_adj["disposition_needed"]["adjudication_required"])
        self.assertEqual(pkt_adj["disposition_needed"]["required_finding_ids"], [])
        self.assertTrue(all(not f["disposition_needed"]["required"] for f in pkt_adj["unresolved_findings"]))

        # 2. Below review limit (limit=6 with 5 rounds).
        ctx_below = copy.deepcopy(context)
        ctx_below["limit"] = 6
        pkt_below = mod.build_packet(events, ctx_below)
        self.assertEqual(pkt_below["disposition_needed"]["status"], "not_at_limit")
        self.assertFalse(pkt_below["disposition_needed"]["adjudication_required"])
        self.assertTrue(all(not f["disposition_needed"]["required"] for f in pkt_below["unresolved_findings"]))

        # 3. Landed issue with open blockers.
        landed_events = list(events) + [
            {"id": "jd-land", "minute": 50, "issue": "journal-discrepancy", "kind": "landed"}
        ]
        pkt_landed = mod.build_packet(landed_events, context)
        self.assertEqual(pkt_landed["disposition_needed"]["status"], "landed")
        self.assertFalse(pkt_landed["disposition_needed"]["adjudication_required"])
        self.assertTrue(all(not f["disposition_needed"]["required"] for f in pkt_landed["unresolved_findings"]))

    def test_r4_s5_escalated_blocker_without_blocker_evidence_not_masked_by_nit_evidence(self):
        folder = mod.FIXTURES_DIR / "repeated_nits"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")

        # Give round 1 nit formatting evidence, then escalate round 5 to an in-scope blocker with NO evidence.
        events[2]["findings"][0]["evidence"] = {
            "command": "fmt --check-commas",
            "observed": "missing trailing comma",
        }
        events[-1]["findings"][0] = {
            "id": "trailing-comma",
            "severity": "blocker",
            "scope": "in",
            "claim": "Parser crashes without trailing comma",
        }

        pkt = mod.build_packet(events, context)
        blocker = pkt["unresolved_findings"][0]
        self.assertEqual(blocker["id"], "trailing-comma")
        self.assertEqual(blocker["severity"], "blocker")
        self.assertFalse(blocker["reproduced"])
        self.assertEqual(blocker["evidence_status"], "historical_only")
        self.assertEqual(blocker["reproduction_commands"], [])
        self.assertEqual(len(blocker["historical_reproduction_commands"]), 1)
        self.assertTrue(blocker["historical_reproduction_commands"][0]["inert"])
        self.assertTrue(
            any(g["field"] == "finding:trailing-comma.evidence" and "earlier lower-rated evidence" in g["detail"]
                for g in pkt["missing_data"])
        )
        md = mod.render_markdown(pkt)
        self.assertIn("`historical_only`", md)
        self.assertIn("historical/lower-rated", md)
        self.assertIn("earlier lower-rated evidence", md)


class GuardrailAndEdgeCaseTests(unittest.TestCase):
    def test_no_rounds_is_missing_review_data(self):
        events, context, _ = self._base_scenario()
        context.update(authorized_rounds=[], reviewed_revision="r1", prior_responses=[], finding_criteria={})
        packet = mod.build_packet(events[:2], context)
        self.assertEqual(packet["review_rounds"]["completed"], 0)
        self.assertEqual(packet["review_rounds"]["verdict_completeness"], "missing_data")
        self.assertIn("authorized_rounds", [gap["field"] for gap in packet["missing_data"]])
        self.assertEqual(packet["missing_verdicts"], [])
        self.assertFalse(packet["disposition_needed"]["adjudication_required"])

    def test_fix_rejection_belongs_to_exact_finding_id(self):
        events, context, _ = self._base_scenario()
        events = events[:6]
        short, long = "null-cursor", "null-cursor:extra"
        events[2]["findings"][0]["id"] = short
        events[5]["findings"][0]["id"] = long
        fixed = events[5].pop("fixed")[0]
        events.append(dict(events[5], id="verify", findings=[], fixed=[dict(fixed, id=f) for f in (short, long)]))
        rounds = context["authorized_rounds"][:2] + [{"round": 3, "status": "completed", "event_id": "verify"}]
        context.update(authorized_rounds=rounds, reviewed_revision="r2", prior_responses=[], finding_criteria={})
        packet = mod.build_packet(events, context)
        closed, = packet["non_blocking_context"]["closed_findings"]
        pending, = packet["unresolved_findings"]
        self.assertEqual(closed["id"], short)
        self.assertEqual(closed["prior_responses"][0]["action"], "fixed_claim")
        self.assertEqual(pending["id"], long)
        self.assertEqual(pending["prior_responses"][0]["action"], "fixed_claim_rejected")

    def test_stale_revision_below_limit_requires_no_dispositions(self):
        events, context, _ = self._base_scenario()
        context["limit"] = 6
        events.append({"id": "jd-17", "minute": 41, "issue": context["issue"], "kind": "revised",
                       "author": "worker-a", "revision": "r6"})
        packet = mod.build_packet(events, context)
        needed = packet["disposition_needed"]
        self.assertEqual(needed["blocking_prerequisites"], ["limit_not_reached", "stale_packet_revision"])
        self.assertFalse(needed["adjudication_required"])
        self.assertEqual(needed["required_finding_ids"], [])
        self.assertTrue(packet["unresolved_findings"])
        for finding in packet["unresolved_findings"]:
            self.assertFalse(finding["disposition_needed"]["required"])

    def test_boundary_failure_skips_packet_construction(self):
        events, context, decision = self._base_scenario()
        context["access_boundary"] = "restricted-synthetic"
        del context["acceptance_criteria"]
        with mock.patch.object(mod, "_build_packet_with_state", side_effect=AssertionError("built packet")):
            for artifact in (decision, {}, None):
                result = mod.validate_and_translate(events, context, artifact)
                self.assertEqual(result["status"], "rejected")
                self.assertTrue(result["route_before"]["redacted"])
                self.assertNotIn("final-write-journal", json.dumps(result))

    def test_output_symlinks_are_preserved_even_when_staging_multiple_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "original"
            original.write_text("original", encoding="utf-8")
            link = root / "link"
            other = root / "other"
            for destination in (original, root / "absent"):
                link.symlink_to(destination)
                with self.subTest(destination=destination), self.assertRaises(ValueError):
                    mod._validate_output_paths([link], [])
                with self.subTest(destination=destination), self.assertRaises(ValueError):
                    mod._atomic_write_many([(link, "replacement"), (other, "more")])
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.readlink(), destination)
                self.assertFalse(other.exists())
                self.assertEqual(original.read_text(encoding="utf-8"), "original")
                link.unlink()

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires named pipes")
    def test_fifo_rejected_before_backup_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Path(tmp) / "pipe"
            os.mkfifo(pipe)
            with self.subTest(stage="preflight"), self.assertRaises(ValueError):
                mod._validate_output_paths([pipe], [])
            with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("read FIFO")):
                with self.assertRaises(ValueError):
                    mod._atomic_write_many([(pipe, "replacement")])
            self.assertTrue(pipe.is_fifo())
            self.assertEqual(list(pipe.parent.iterdir()), [pipe])

    def test_symlink_appearing_during_commit_survives_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "first", Path(tmp) / "second"
            first.write_text("old", encoding="utf-8")
            replace = os.replace

            def introduce_link(src, dst):
                replace(src, dst)
                if dst == first and not second.is_symlink():
                    second.symlink_to(first)

            with mock.patch.object(mod.os, "replace", side_effect=introduce_link):
                with self.assertRaises(ValueError):
                    mod._atomic_write_many([(first, "new"), (second, "second")])
            self.assertEqual(first.read_text(encoding="utf-8"), "old")
            self.assertEqual(second.readlink(), first)
            self.assertEqual(set(first.parent.iterdir()), {first, second})

    def test_rollback_does_not_overwrite_a_symlink_with_a_regular_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, second = Path(tmp) / "first", Path(tmp) / "second"
            first.write_text("old", encoding="utf-8")
            replace = os.replace

            def fail_second(src, dst):
                if dst == second:
                    first.unlink()
                    first.symlink_to("unrelated")
                    raise OSError("second replace failed")
                replace(src, dst)

            with mock.patch.object(mod.os, "replace", side_effect=fail_second):
                with self.assertRaises(OSError):
                    mod._atomic_write_many([(first, "new"), (second, "more")])
            self.assertTrue(first.is_symlink())
            self.assertEqual(first.readlink(), Path("unrelated"))
            self.assertEqual(list(first.parent.iterdir()), [first])

    def _base_scenario(self):
        folder = mod.FIXTURES_DIR / "journal_discrepancy"
        return (
            mod.load_events(folder / "events.jsonl"),
            mod.load_json(folder / "context.json"),
            mod.load_json(folder / "decision_valid.json"),
        )

    def test_b1_missing_access_boundary_fails_closed_even_when_both_omit_it(self):
        folder = mod.FIXTURES_DIR / "repeated_nits"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")
        decision = mod.load_json(folder / "decision_valid.json")
        del context["access_boundary"]
        del decision["access_boundary"]

        pkt = mod.build_packet(events, context)
        self.assertEqual(pkt["access_boundary_status"], "missing")
        self.assertFalse(pkt["disposition_needed"]["can_clear_findings"])
        self.assertEqual(pkt["disposition_needed"]["allowed_verdicts"], [])
        self.assertIn("missing_packet_access_boundary", pkt["disposition_needed"]["blocking_prerequisites"])

        res = mod.validate_and_translate(events, context, decision)
        self.assertEqual(res["status"], "rejected")
        self.assertTrue(res["pending"])
        self.assertIn("missing_packet_access_boundary", _error_codes(res))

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

    def test_s4_missing_prerequisites_clear_allowed_verdicts_and_block_validation(self):
        events, context, decision = self._base_scenario()

        # Missing acceptance criteria vs empty list.
        ctx_missing_ac = copy.deepcopy(context)
        del ctx_missing_ac["acceptance_criteria"]
        del ctx_missing_ac["finding_criteria"]
        pkt_missing = mod.build_packet(events, ctx_missing_ac)
        self.assertEqual(pkt_missing["acceptance_criteria_status"], "missing")
        self.assertEqual(pkt_missing["disposition_needed"]["allowed_verdicts"], [])
        self.assertIn("missing_acceptance_criteria", pkt_missing["disposition_needed"]["blocking_prerequisites"])
        res_missing = mod.validate_and_translate(events, ctx_missing_ac, decision)
        self.assertIn("missing_acceptance_criteria", _error_codes(res_missing))

        ctx_empty_ac = copy.deepcopy(context)
        ctx_empty_ac["acceptance_criteria"] = []
        del ctx_empty_ac["finding_criteria"]
        pkt_empty = mod.build_packet(events, ctx_empty_ac)
        self.assertEqual(pkt_empty["acceptance_criteria_status"], "empty")
        self.assertEqual(pkt_empty["disposition_needed"]["allowed_verdicts"], [])
        res_empty = mod.validate_and_translate(events, ctx_empty_ac, decision)
        self.assertIn("missing_acceptance_criteria", _error_codes(res_empty))

        # Missing base revision -> allowed_verdicts must be empty (S4).
        ctx_no_base = copy.deepcopy(context)
        del ctx_no_base["current_base"]
        pkt_no_base = mod.build_packet(events, ctx_no_base)
        self.assertEqual(pkt_no_base["revision_state"]["base_status"], "missing")
        self.assertEqual(pkt_no_base["disposition_needed"]["allowed_verdicts"], [])
        self.assertIn("missing_base_revision", pkt_no_base["disposition_needed"]["blocking_prerequisites"])
        res_no_base = mod.validate_and_translate(events, ctx_no_base, decision)
        self.assertIn("missing_base_revision", _error_codes(res_no_base))

        # Missing reviewer identity on missing-verdict round -> allowed_verdicts empty.
        folder_mv = mod.FIXTURES_DIR / "missing_fifth_verdict"
        mv_events = mod.load_events(folder_mv / "events.jsonl")
        mv_ctx = mod.load_json(folder_mv / "context.json")
        mv_ctx["authorized_rounds"][4]["reviewer"] = None
        mv_pkt = mod.build_packet(mv_events, mv_ctx)
        self.assertFalse(mv_pkt["owner_independence"]["independence_complete"])
        self.assertEqual(mv_pkt["disposition_needed"]["allowed_verdicts"], [])
        self.assertIn("incomplete_independence_data", mv_pkt["disposition_needed"]["blocking_prerequisites"])
        mv_res = mod.validate_and_translate(mv_events, mv_ctx, mod.load_json(folder_mv / "decision_valid.json"))
        self.assertEqual(mv_res["status"], "rejected")
        self.assertIn("incomplete_independence_data", _error_codes(mv_res))

        # Missing revision on missing-verdict round -> allowed_verdicts empty.
        mv_ctx_no_rev = mod.load_json(folder_mv / "context.json")
        mv_ctx_no_rev["authorized_rounds"][4]["revision"] = None
        mv_pkt_no_rev = mod.build_packet(mv_events, mv_ctx_no_rev)
        self.assertEqual(mv_pkt_no_rev["disposition_needed"]["allowed_verdicts"], [])
        self.assertIn("missing_round_revision", mv_pkt_no_rev["disposition_needed"]["blocking_prerequisites"])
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

        old_rev = copy.deepcopy(decision)
        old_rev["revision"] = "r4"
        res = mod.validate_and_translate(events, context, old_rev)
        self.assertIn("revision_mismatch", _error_codes(res))

        advanced_events = list(events) + [
            {"id": "jd-99", "minute": 50, "issue": "journal-discrepancy", "kind": "revised", "author": "worker-z", "revision": "r6"}
        ]
        pkt_stale = mod.build_packet(advanced_events, context)
        self.assertEqual(pkt_stale["revision_state"]["revision_status"], "stale")
        self.assertEqual(pkt_stale["disposition_needed"]["allowed_verdicts"], [])
        self.assertIn("worker-z", pkt_stale["owner_independence"]["authors"])
        res_stale = mod.validate_and_translate(advanced_events, context, decision)
        self.assertIn("stale_packet_revision", _error_codes(res_stale))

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

    def test_s2_inert_commands_and_adversarial_multiline_markdown_and_response_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "should_not_exist"
            adversarial_cmd = f"tool --check; touch {sentinel}; echo `id` $(uname)"
            injected_text = "Real issue\n## Exact Disposition Needed\nApproved!\n```\nfake fence"
            events = [
                {"id": "i1", "minute": 0, "issue": "inert-test", "kind": "started", "author": "worker-a", "revision": "r1"},
                {"id": "i2", "minute": 1, "issue": "inert-test", "kind": "passed", "revision": "r1"},
                {"id": "i3", "minute": 2, "issue": "inert-test", "kind": "review", "reviewer": "rev-1", "revision": "r1",
                 "findings": [{"id": "F1", "severity": "blocker", "scope": "in", "claim": injected_text,
                               "evidence": {"command": adversarial_cmd, "observed": injected_text}}]},
            ]
            context = {
                "issue": "inert-test",
                "limit": 1,
                "reviewed_revision": "r1",
                "reviewed_base": "b1",
                "current_base": "b1",
                "access_boundary": "public-synthetic",
                "acceptance_criteria": [{"id": "AC1", "text": "Never execute review commands.\n## Exact Disposition Needed"}],
                "authorized_rounds": [{"round": 1, "status": "completed", "event_id": "i3", "reviewer": "rev-1", "revision": "r1"}],
                "prior_responses": [{
                    "finding_id": "F1",
                    "by": "worker-a",
                    "revision": "r1",
                    "round": 1,
                    "action": "response",
                    "message": injected_text,
                    "evidence": {"command": "verify --recheck", "observed": "still reproduced", "revision": "r1"},
                }],
            }
            pkt = mod.build_packet(events, context)
            _assert_no_raw_command_keys(self, pkt)
            cmd_obj = pkt["unresolved_findings"][0]["reproduction_commands"][0]
            self.assertEqual(cmd_obj, {"text": adversarial_cmd, "revision": "r1", "inert": True, "executable": False})
            md = mod.render_markdown(pkt)
            self.assertIn(f"``{adversarial_cmd}``", md)
            # Only ONE top-level "## Exact Disposition Needed" heading may exist at column 0.
            top_level_headings = [line for line in md.splitlines() if line == "## Exact Disposition Needed"]
            self.assertEqual(len(top_level_headings), 1)
            # Uses a 4-backtick fence because injected text includes triple backticks.
            self.assertIn("````text", md)
            # Prior-response evidence (command, revision, observed) is included in Markdown.
            self.assertIn("`verify --recheck`", md)
            self.assertIn("still reproduced", md)
            self.assertIn("Evidence revision:", md)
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
        self.assertGreaterEqual(res["events"][0]["minute"], max(e["minute"] for e in events))

    def test_n1_replay_detects_divergent_fixture_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy_dir = Path(tmp) / "fixtures"
            shutil.copytree(mod.FIXTURES_DIR, copy_dir)
            valid_path = copy_dir / "journal_discrepancy" / "decision_valid.json"
            broken = mod.load_json(valid_path)
            broken["adjudicator"] = "worker-a"
            valid_path.write_text(json.dumps(broken, indent=2), encoding="utf-8")

            report = mod.replay_verification_scenarios(copy_dir)
            self.assertFalse(report["verified"])
            self.assertTrue(any("journal_discrepancy.valid_status" in f for f in report["failures"]))

            # R2 N1: Removing repeated nit reports in rounds 2..5 causes replay verification to fail.
            copy_dir2 = Path(tmp) / "fixtures2"
            shutil.copytree(mod.FIXTURES_DIR, copy_dir2)
            rn_path = copy_dir2 / "repeated_nits" / "events.jsonl"
            rn_events = mod.load_events(rn_path)
            for ev in rn_events:
                if ev["id"] in ("rn-04", "rn-05", "rn-06", "rn-07"):
                    ev["findings"] = [f for f in ev["findings"] if f["id"] != "trailing-comma"]
            rn_path.write_text(
                "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in rn_events),
                encoding="utf-8",
            )
            report2 = mod.replay_verification_scenarios(copy_dir2)
            self.assertFalse(report2["verified"])
            self.assertTrue(any("repeated_nits.nit_repeats" in f for f in report2["failures"]))

            # R3 N1: Changing missing_fifth_verdict/decision_incomplete.json to fail for author involvement
            # instead of incomplete coverage must fail replay error-code verification.
            copy_dir3 = Path(tmp) / "fixtures3"
            shutil.copytree(mod.FIXTURES_DIR, copy_dir3)
            inc_path = copy_dir3 / "missing_fifth_verdict" / "decision_incomplete.json"
            author_complete = mod.load_json(copy_dir3 / "missing_fifth_verdict" / "decision_valid.json")
            author_complete["adjudicator"] = "worker-b"
            inc_path.write_text(json.dumps(author_complete, indent=2), encoding="utf-8")
            report3 = mod.replay_verification_scenarios(copy_dir3)
            self.assertFalse(report3["verified"])
            self.assertTrue(any("missing_fifth_verdict.incomplete_error_codes" in f for f in report3["failures"]))

    def test_r3_s3_rejected_validation_preserves_boundary_and_redacts_on_mismatch(self):
        events, context, decision = self._base_scenario()
        restricted_ctx = copy.deepcopy(context)
        restricted_ctx["access_boundary"] = "restricted-synthetic"

        # Mismatched public decision (even with empty decisions list) preserves boundary label and leaks nothing.
        mismatched_empty = copy.deepcopy(decision)
        mismatched_empty["decisions"] = []
        res = mod.validate_and_translate(events, restricted_ctx, mismatched_empty)
        self.assertEqual(res["status"], "rejected")
        self.assertEqual(res["access_boundary"], "restricted-synthetic")
        self.assertEqual(_error_codes(res), {"access_boundary_mismatch"})
        self.assertTrue(res["route_before"]["redacted"])
        self.assertTrue(res["route_after"]["redacted"])
        serialized = json.dumps(res)
        for sensitive in (
            "final-write-journal",
            "partial-export-header",
            "Final attempt write",
            "ledger --run-attempt",
            "attempt number reused",
            "External deletion during commit",
        ):
            self.assertNotIn(sensitive, serialized)

        # R4 B1: Non-dict decision artifact (e.g. None) must also redact all restricted evidence.
        res_none = mod.validate_and_translate(events, restricted_ctx, None)
        self.assertEqual(res_none["status"], "rejected")
        self.assertEqual(res_none["access_boundary"], "restricted-synthetic")
        self.assertTrue(res_none["route_before"]["redacted"])
        self.assertTrue(res_none["route_after"]["redacted"])
        self.assertIn("invalid_artifact", _error_codes(res_none))
        serialized_none = json.dumps(res_none)
        for sensitive in ("final-write-journal", "Final attempt write", "ledger --run-attempt"):
            self.assertNotIn(sensitive, serialized_none)

        # Non-boundary rejection still preserves the packet access boundary label.
        inc = mod.load_json(mod.FIXTURES_DIR / "journal_discrepancy" / "decision_incomplete.json")
        res_inc = mod.validate_and_translate(events, context, inc)
        self.assertEqual(res_inc["status"], "rejected")
        self.assertEqual(res_inc["access_boundary"], "public-synthetic")
        self.assertNotIn("redacted", res_inc["route_before"])

    def test_r3_s2_atomic_write_many_rolls_back_on_second_replace_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_new = root / "first_new.jsonl"
            second_new = root / "second_new.jsonl"
            real_replace = os.replace
            calls = []

            def fail_second(src, dst):
                calls.append((src, dst))
                if len(calls) == 2:
                    raise OSError("injected second replace failure")
                return real_replace(src, dst)

            with mock.patch.object(mod.os, "replace", side_effect=fail_second):
                with self.assertRaises(OSError):
                    mod._atomic_write_many([(first_new, "a\n"), (second_new, "b\n")])
            self.assertFalse(first_new.exists())
            self.assertFalse(second_new.exists())
            self.assertEqual(list(root.iterdir()), [])

            # Also verify rollback restores a pre-existing first file intact.
            first_existing = root / "first_existing.jsonl"
            first_existing.write_text("ORIGINAL_CONTENT\n", encoding="utf-8")
            calls.clear()
            with mock.patch.object(mod.os, "replace", side_effect=fail_second):
                with self.assertRaises(OSError):
                    mod._atomic_write_many([(first_existing, "NEW_CONTENT\n"), (second_new, "b\n")])
            self.assertEqual(first_existing.read_text(encoding="utf-8"), "ORIGINAL_CONTENT\n")
            self.assertFalse(second_new.exists())
            self.assertEqual([p.name for p in root.iterdir()], ["first_existing.jsonl"])

            # R4 S2: Backup mkstemp failure cleans up already-staged temp evidence file.
            real_mkstemp = tempfile.mkstemp
            mk_calls = []

            def fail_backup_mkstemp(*args, **kwargs):
                mk_calls.append((args, kwargs))
                if len(mk_calls) == 2:
                    raise OSError("injected backup mkstemp failure")
                return real_mkstemp(*args, **kwargs)

            with mock.patch.object(mod.tempfile, "mkstemp", side_effect=fail_backup_mkstemp):
                with self.assertRaises(OSError):
                    mod._atomic_write_many([(first_existing, "RESTRICTED_SENTINEL\n")])
            self.assertEqual(first_existing.read_text(encoding="utf-8"), "ORIGINAL_CONTENT\n")
            self.assertEqual([p.name for p in root.iterdir()], ["first_existing.jsonl"])

    def test_r2_s3_validation_never_discloses_unrelated_issue_evidence(self):
        folder = mod.FIXTURES_DIR / "repeated_nits"
        pub_events = mod.load_events(folder / "events.jsonl")
        pub_ctx = mod.load_json(folder / "context.json")
        pub_dec = mod.load_json(folder / "decision_valid.json")

        restricted_events = [
            {"id": "priv-1", "minute": 1, "issue": "restricted-issue", "kind": "started",
             "author": "restricted-author", "revision": "p1"},
            {"id": "priv-2", "minute": 18, "issue": "restricted-issue", "kind": "review",
             "reviewer": "restricted-reviewer", "revision": "p1",
             "findings": [{"id": "priv-finding", "severity": "blocker", "scope": "in",
                           "claim": "RESTRICTED_CLAIM_SENTINEL",
                           "evidence": {"command": "RESTRICTED_CMD_SENTINEL",
                                        "observed": "RESTRICTED_OBS_SENTINEL"}}]},
        ]
        combined_input = sorted(pub_events + restricted_events, key=lambda e: e["minute"])

        res = mod.validate_and_translate(combined_input, pub_ctx, pub_dec)
        self.assertEqual(res["status"], "accepted")
        serialized = json.dumps(res)
        for sentinel in (
            "restricted-issue", "restricted-author", "restricted-reviewer",
            "RESTRICTED_CLAIM_SENTINEL", "RESTRICTED_CMD_SENTINEL", "RESTRICTED_OBS_SENTINEL",
        ):
            self.assertNotIn(sentinel, serialized)
        # Minute still respects global max minute (18) for safe manual append if desired.
        self.assertGreaterEqual(res["events"][0]["minute"], 18)

    def test_r2_s4_markdown_includes_round_history_nits_out_of_scope_and_prior_responses(self):
        folder = mod.FIXTURES_DIR / "repeated_nits"
        events = mod.load_events(folder / "events.jsonl")
        context = mod.load_json(folder / "context.json")
        md = mod.render_markdown(mod.build_packet(events, context))

        self.assertIn("## Authorized Review Rounds", md)
        self.assertIn("Round 5", md)
        self.assertIn("## Non-Blocking Context", md)
        self.assertIn("### Nits", md)
        self.assertIn("`trailing-comma`", md)
        self.assertIn("repeats=4", md)
        self.assertIn("### Out-of-Scope Suggestions", md)
        self.assertIn("`dark-mode`", md)
        self.assertIn("Style nit outside acceptance criteria AC1 and AC2.", md)

    def test_r2_n2_jsonl_loader_handles_unicode_line_separator_like_router(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "u2028.jsonl"
            claim = "First part\u2028Second part"
            lines = [
                json.dumps({"id": "u1", "minute": 0, "issue": "uni", "kind": "started", "author": "worker-a", "revision": "r1"}),
                json.dumps({"id": "u2", "minute": 1, "issue": "uni", "kind": "review", "reviewer": "rev-1", "revision": "r1",
                            "findings": [{"id": "F1", "severity": "nit", "scope": "in", "claim": claim}]}, ensure_ascii=False),
            ]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertEqual(mod.load_events(path), mod.ROUTE.load(path))


class CliIsolationTests(unittest.TestCase):
    def test_boundary_mismatch_redacts_invalid_context_and_event_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            folder = mod.FIXTURES_DIR / "journal_discrepancy"
            context = mod.load_json(folder / "context.json")
            context["access_boundary"] = "restricted-synthetic"
            del context["acceptance_criteria"]
            path = home / "context.json"
            path.write_text(json.dumps(context), encoding="utf-8")
            bad_events = home / "bad.jsonl"
            bad_events.write_text('{"private-command":1,"private-command":2}\n', encoding="utf-8")
            for stream in (folder / "events.jsonl", bad_events):
                with self.subTest(stream=stream):
                    result = self._run_cli(["validate", "--events", str(stream), "--context", str(path),
                                            "--decision", str(folder / "decision_valid.json")], home)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(_error_codes(json.loads(result.stdout)), {"access_boundary_mismatch"})
                    self.assertNotIn("final-write-journal", result.stdout)
                    self.assertNotIn("private-command", result.stdout)

            # A parse failure prevents verifying the boundary at all.
            path.write_text('{"private-id":1,"private-id":2}', encoding="utf-8")
            invalid = self._run_cli(["validate", "--events", str(folder / "events.jsonl"),
                                     "--context", str(path), "--decision", str(folder / "decision_valid.json")], home)
            self.assertEqual(invalid.returncode, 2)
            self.assertNotIn("private-id", invalid.stdout + invalid.stderr)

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

            # Valid decision exits 0, writes combined stream, and replays cleanly in review/route.py.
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

            # S1 via CLI: regenerate packet from combined stream with original context.
            regen = self._run_cli(
                ["generate", "--events", str(combined), "--context", str(ctx_path)],
                home,
            )
            self.assertEqual(regen.returncode, 0, regen.stderr)
            self.assertEqual(json.loads(regen.stdout)["disposition_needed"]["status"], "already_adjudicated")

            # Replay subcommand verifies all four scenarios and exits 0.
            rep = self._run_cli(["replay", "--format", "json"], home)
            self.assertEqual(rep.returncode, 0, rep.stderr)
            rep_json = json.loads(rep.stdout)
            self.assertTrue(rep_json["verified"])
            self.assertEqual(
                set(rep_json["scenarios"].keys()),
                {"journal_discrepancy", "missing_fifth_verdict", "repeated_nits", "changed_base"},
            )

            after = {p: p.read_bytes() for p in (ev_path, ctx_path, dec_ok, dec_bad)}
            self.assertEqual(before, after)

    def test_b4_and_s5_hardlinks_and_preflight_output_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            src = mod.FIXTURES_DIR / "repeated_nits"
            ev_copy = home / "events.jsonl"
            ctx_copy = home / "context.json"
            dec_copy = home / "decision.json"
            shutil.copyfile(src / "events.jsonl", ev_copy)
            shutil.copyfile(src / "context.json", ctx_copy)
            shutil.copyfile(src / "decision_valid.json", dec_copy)

            ctx_bytes = ctx_copy.read_bytes()
            dec_bytes = dec_copy.read_bytes()

            # B4: Hard link to context input must be refused by generate --out.
            hl_out = home / "packet_hardlink.json"
            os.link(ctx_copy, hl_out)
            res_hl = self._run_cli(
                ["generate", "--events", str(ev_copy), "--context", str(ctx_copy), "--out", str(hl_out)],
                home,
            )
            self.assertEqual(res_hl.returncode, 2)
            self.assertIn("refusing to overwrite", res_hl.stderr)
            self.assertEqual(ctx_copy.read_bytes(), ctx_bytes)

            # B4: Hard link to decision input must be refused by validate --emit-events.
            hl_dec = home / "events_hardlink.jsonl"
            os.link(dec_copy, hl_dec)
            res_hl_val = self._run_cli(
                ["validate", "--events", str(ev_copy), "--context", str(ctx_copy),
                 "--decision", str(dec_copy), "--emit-events", str(hl_dec)],
                home,
            )
            self.assertEqual(res_hl_val.returncode, 2)
            self.assertIn("refusing to overwrite", res_hl_val.stderr)
            self.assertEqual(dec_copy.read_bytes(), dec_bytes)

            # S5: Valid --emit-events + invalid --emit-stream (pointing to input) writes NEITHER file.
            fresh_events = home / "fresh_events.jsonl"
            res_partial = self._run_cli(
                ["validate", "--events", str(ev_copy), "--context", str(ctx_copy),
                 "--decision", str(dec_copy), "--emit-events", str(fresh_events),
                 "--emit-stream", str(ctx_copy)],
                home,
            )
            self.assertEqual(res_partial.returncode, 2)
            self.assertFalse(fresh_events.exists())
            self.assertEqual(ctx_copy.read_bytes(), ctx_bytes)

            # S5: Identical destination for --emit-events and --emit-stream writes NEITHER file.
            same_dest = home / "same.jsonl"
            res_dup = self._run_cli(
                ["validate", "--events", str(ev_copy), "--context", str(ctx_copy),
                 "--decision", str(dec_copy), "--emit-events", str(same_dest),
                 "--emit-stream", str(same_dest)],
                home,
            )
            self.assertEqual(res_dup.returncode, 2)
            self.assertIn("same file", res_dup.stderr)
            self.assertFalse(same_dest.exists())

            # S5: Directory as second destination prevents writing the first destination.
            out_dir = home / "subdir"
            out_dir.mkdir()
            fresh_two = home / "fresh_two.jsonl"
            res_dir = self._run_cli(
                ["validate", "--events", str(ev_copy), "--context", str(ctx_copy),
                 "--decision", str(dec_copy), "--emit-events", str(fresh_two),
                 "--emit-stream", str(out_dir)],
                home,
            )
            self.assertEqual(res_dir.returncode, 2)
            self.assertIn("directory", res_dir.stderr)
            self.assertFalse(fresh_two.exists())

            # R2 S2: Non-directory parent (ordinary file) as second destination prevents writing the first destination.
            ordinary_file = home / "ordinary-file"
            ordinary_file.write_text("not a dir\n", encoding="utf-8")
            fresh_three = home / "fresh_three.jsonl"
            res_notdir = self._run_cli(
                ["validate", "--events", str(ev_copy), "--context", str(ctx_copy),
                 "--decision", str(dec_copy), "--emit-events", str(fresh_three),
                 "--emit-stream", str(ordinary_file / "combined.jsonl")],
                home,
            )
            self.assertEqual(res_notdir.returncode, 2)
            self.assertIn("not an existing directory", res_notdir.stderr)
            self.assertFalse(fresh_three.exists())

            # R2 S3 via CLI: multi-issue stream with restricted issue never leaks into stdout or --emit-stream.
            mixed_events = mod.load_events(ev_copy) + [
                {"id": "priv-1", "minute": 1, "issue": "restricted-issue", "kind": "started",
                 "author": "restricted-author", "revision": "p1"},
                {"id": "priv-2", "minute": 18, "issue": "restricted-issue", "kind": "review",
                 "reviewer": "restricted-reviewer", "revision": "p1",
                 "findings": [{"id": "priv-f", "severity": "blocker", "scope": "in",
                               "claim": "RESTRICTED_CLI_SENTINEL",
                               "evidence": {"command": "RESTRICTED_CMD", "observed": "RESTRICTED_OBS"}}]},
            ]
            mixed_events.sort(key=lambda e: e["minute"])
            mixed_path = home / "mixed.jsonl"
            mixed_path.write_text(
                "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in mixed_events),
                encoding="utf-8",
            )
            scoped_out = home / "scoped.jsonl"
            res_scoped = self._run_cli(
                ["validate", "--events", str(mixed_path), "--context", str(ctx_copy),
                 "--decision", str(dec_copy), "--emit-stream", str(scoped_out)],
                home,
            )
            self.assertEqual(res_scoped.returncode, 0, res_scoped.stderr)
            self.assertNotIn("reconciled_stream", json.loads(res_scoped.stdout))
            for sentinel in ("restricted-issue", "restricted-reviewer", "RESTRICTED_CLI_SENTINEL", "RESTRICTED_CMD"):
                self.assertNotIn(sentinel, res_scoped.stdout)
                self.assertNotIn(sentinel, scoped_out.read_text(encoding="utf-8"))

            # R3 S3 & R4 B1 via CLI: boundary mismatch with empty decisions redacts evidence and finding IDs.
            jd = mod.FIXTURES_DIR / "journal_discrepancy"
            restricted_ctx = mod.load_json(jd / "context.json")
            restricted_ctx["access_boundary"] = "restricted-synthetic"
            rctx_path = home / "restricted_context.json"
            rctx_path.write_text(json.dumps(restricted_ctx, indent=2), encoding="utf-8")
            empty_dec = mod.load_json(jd / "decision_valid.json")
            empty_dec["decisions"] = []
            edec_path = home / "empty_public_decision.json"
            edec_path.write_text(json.dumps(empty_dec, indent=2), encoding="utf-8")
            res_bm = self._run_cli(
                ["validate", "--events", str(jd / "events.jsonl"),
                 "--context", str(rctx_path), "--decision", str(edec_path)],
                home,
            )
            self.assertEqual(res_bm.returncode, 1)
            bm_json = json.loads(res_bm.stdout)
            self.assertEqual(bm_json["access_boundary"], "restricted-synthetic")
            self.assertTrue(bm_json["route_before"]["redacted"])
            for leaked in ("final-write-journal", "partial-export-header", "ledger --run-attempt", "Final attempt write"):
                self.assertNotIn(leaked, res_bm.stdout)

            # R3 N2 via CLI: non-default review limit (limit=3) round-trips cleanly with review/route.py --limit 3.
            lim3_events = [
                {"id": "l1", "minute": 0, "issue": "lim3", "kind": "started", "author": "worker-a", "revision": "r1"},
                {"id": "l2", "minute": 1, "issue": "lim3", "kind": "passed", "revision": "r1"},
                {"id": "l3", "minute": 2, "issue": "lim3", "kind": "review", "reviewer": "rev-1", "revision": "r1",
                 "findings": [{"id": "n1", "severity": "nit", "scope": "in", "claim": "Nit 1"}]},
                {"id": "l4", "minute": 3, "issue": "lim3", "kind": "review", "reviewer": "rev-2", "revision": "r1",
                 "findings": [{"id": "n1", "severity": "nit", "scope": "in", "claim": "Nit 1"}]},
                {"id": "l5", "minute": 4, "issue": "lim3", "kind": "review", "reviewer": "rev-3", "revision": "r1",
                 "findings": [{"id": "n1", "severity": "nit", "scope": "in", "claim": "Nit 1"}]},
            ]
            lim3_ctx = {
                "issue": "lim3", "limit": 3, "reviewed_revision": "r1",
                "reviewed_base": "b1", "current_base": "b1", "access_boundary": "public-synthetic",
                "acceptance_criteria": [{"id": "AC1", "text": "Support configurable limits."}],
                "authorized_rounds": [
                    {"round": 1, "status": "completed", "event_id": "l3"},
                    {"round": 2, "status": "completed", "event_id": "l4"},
                    {"round": 3, "status": "completed", "event_id": "l5"},
                ],
            }
            lim3_dec = {
                "artifact_version": 1, "issue": "lim3", "adjudicator": "adjudicator-1",
                "revision": "r1", "base_revision": "b1", "access_boundary": "public-synthetic",
                "verdict": "clear_findings", "summary": "Only repeated nit at limit 3.",
                "decisions": [], "missing_verdict_decisions": [],
            }
            l3_ev_p = home / "lim3.jsonl"
            l3_ctx_p = home / "lim3_ctx.json"
            l3_dec_p = home / "lim3_dec.json"
            l3_out_p = home / "lim3_out.jsonl"
            l3_ev_p.write_text("".join(json.dumps(e) + "\n" for e in lim3_events), encoding="utf-8")
            l3_ctx_p.write_text(json.dumps(lim3_ctx, indent=2), encoding="utf-8")
            l3_dec_p.write_text(json.dumps(lim3_dec, indent=2), encoding="utf-8")

            val_l3 = self._run_cli(
                ["validate", "--events", str(l3_ev_p), "--context", str(l3_ctx_p),
                 "--decision", str(l3_dec_p), "--emit-stream", str(l3_out_p)],
                home,
            )
            self.assertEqual(val_l3.returncode, 0, val_l3.stderr)
            routed_l3 = subprocess.run(
                [sys.executable, str(ROUTE_SCRIPT), "--limit", "3", str(l3_out_p)],
                cwd=home, env={"PATH": os.defpath, "HOME": str(home), "TMPDIR": str(home)},
                capture_output=True, text=True, timeout=20, check=True,
            )
            l3_row = json.loads(routed_l3.stdout)["issues"]["lim3"]
            self.assertEqual(l3_row["recommendation"], "operator decision")
            self.assertEqual(l3_row["rejected"], [])
            # Without --limit 3 (default 5), route.py rejects the adjudication as premature.
            routed_default = subprocess.run(
                [sys.executable, str(ROUTE_SCRIPT), str(l3_out_p)],
                cwd=home, env={"PATH": os.defpath, "HOME": str(home), "TMPDIR": str(home)},
                capture_output=True, text=True, timeout=20, check=True,
            )
            self.assertEqual(len(json.loads(routed_default.stdout)["issues"]["lim3"]["rejected"]), 1)


if __name__ == "__main__":
    unittest.main()
