"""Offline tests for independent review recovery across quota exhaustion and disconnects."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from clients import fake_clients
from config import parse_config
from contract import Budget, Outcome, strict_json
from review import (
    BlindReview,
    ReviewRecovery,
    classify_attempt,
    main as review_main,
    run_demo_scenarios,
)

FIXTURES = Path(__file__).with_name("fixtures")
OPERATOR = strict_json((FIXTURES / "operator.json").read_text(encoding="utf-8"))
RESPONSES = strict_json((FIXTURES / "responses.json").read_text(encoding="utf-8"))
BUDGET = Budget(attempt_seconds=60, total_seconds=180, attempt_tokens=2000, total_tokens=6000)


def make_config(review_policy=None, **top_changes):
    row = copy.deepcopy(OPERATOR)
    if review_policy is not None:
        row["policies"]["review"].update(review_policy)
    row.update(top_changes)
    return parse_config(row)


def make_change(revision="r2", author_provider="codex", author_identity=None, diff_extra=""):
    change = {
        "id": "pr-170-synth",
        "issue": "170",
        "author_provider": author_provider,
        "revision": revision,
        "criteria": "Validate tokens and reject blank strings.",
        "diff": "--- a/token.py\n+++ b/token.py\n@@ -1,2 +1,3 @@\n+def ok(val):\n+    return bool(val.strip())\n"
        + diff_extra,
    }
    if author_identity is not None:
        change["author_identity"] = author_identity
    return change


def blocker(fid="B-1", path="token.py", line=2, claim="Blank token bypasses check."):
    return {"id": fid, "severity": "blocker", "path": path, "line": line, "claim": claim}


def gemini_success(findings):
    return {
        "exit_code": 0,
        "seconds": 22,
        "stderr": "",
        "stdout": json.dumps(
            {
                "conversation_id": "synthetic",
                "status": "SUCCESS",
                "response": json.dumps({"findings": findings}),
                "structured_output": {"findings": findings},
                "usage": {"input_tokens": 500, "output_tokens": 60, "total_tokens": 560},
            }
        ),
    }


def claude_findings(findings, model="claude-example", cost_cents=None):
    payload = {
        "status": "ok",
        "model": model,
        "output": {"findings": findings},
        "usage": {"input_tokens": 450, "cached_tokens": 50, "output_tokens": 70, "total_tokens": 520},
    }
    if cost_cents is not None:
        payload["cost_cents"] = cost_cents
    return {"exit_code": 0, "seconds": 25, "stdout": json.dumps(payload)}


class QuotaStopBeforeFeedbackTests(unittest.TestCase):
    def test_quota_stop_preserves_target_and_blockers_without_restarting(self):
        config = make_config()
        recovery = ReviewRecovery(make_change(), [blocker("B-1")], completed_reviews=1)
        clients = fake_clients(config, {"gemini-plan": [RESPONSES["gemini_quota_exhausted"]]})

        initial_obs = {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100}}
        plan, result, assess = recovery.run_recovery(config, initial_obs, clients, budget=BUDGET, now=100)

        self.assertEqual(plan.action, "resume")
        self.assertEqual(result.reason, "quota_exhausted")
        self.assertEqual(assess.verdict_state, "no_verdict")
        self.assertFalse(assess.is_complete)
        self.assertFalse(assess.is_clean)
        self.assertEqual(recovery.revision, "r2")
        self.assertEqual([f["id"] for f in recovery.open_blockers], ["B-1"])
        self.assertEqual(
            recovery.counts,
            {
                "completed_reviews": 1,
                "head_completed_reviews": 0,
                "interrupted_attempts": 1,
                "head_interrupted_attempts": 1,
                "no_verdict_attempts": 1,
                "partial_findings_attempts": 0,
                "total_attempts": 2,
                "stale_attempts_rejected": 0,
                "unresolved_findings": 1,
                "unresolved_blockers": 1,
                "partial_findings_preserved": 0,
                "resolved_findings": 0,
            },
        )

        # Calling again with the stale "available" observation must NOT restart gemini-plan.
        stale_plan, stale_res, stale_assess = recovery.run_recovery(
            config, initial_obs, clients, budget=BUDGET, now=105
        )
        self.assertEqual(stale_plan.action, "pause")
        self.assertEqual(stale_plan.reason, "quota_exhausted")
        self.assertTrue(stale_plan.missing_data)  # reset_at unknown
        self.assertIsNone(stale_res)
        self.assertIsNone(stale_assess)
        self.assertEqual(len(clients["gemini-plan"].invocations), 1)

        # Updated observation with known reset_at produces earliest permitted resume.
        wait_obs = {
            "gemini-plan": {
                "state": "quota_exhausted",
                "overages_off": True,
                "observed_at": 106,
                "reset_at": 420,
            }
        }
        wait_plan = recovery.plan_recovery(config, wait_obs, now=106)
        self.assertEqual(wait_plan.action, "wait_for_resume")
        self.assertEqual(wait_plan.route, "gemini-plan")
        self.assertEqual(wait_plan.earliest_resume_at, 420)
        self.assertTrue(wait_plan.requires_fresh_observation)
        self.assertFalse(wait_plan.reassignment)
        self.assertEqual(wait_plan.unresolved_blockers, 1)


class PartialOutputDisconnectTests(unittest.TestCase):
    def test_partial_output_disconnect_preserves_all_blockers_and_reassigns(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-api", "codex-plan", "grok-plan", "claude-plan"],
                "fallback_on": ["quota_exhausted", "failed", "timeout"],
            }
        )
        recovery = ReviewRecovery(make_change(), [blocker("B-1")], completed_reviews=1)
        disconnected = Outcome(
            request=recovery.request_id(),
            attempt=1,
            route="gemini-plan",
            provider="gemini",
            access="subscription",
            model="gemini-example",
            status="failed",
            seconds=17,
        )
        partial_b2 = blocker("B-2", path="token.py", line=3, claim="Null byte slips past strip().")
        assess = recovery.record_attempt(
            disconnected,
            config=config,
            observed_at=200,
            partial_findings=[partial_b2],
            resolved_ids=("B-1",),  # MUST be ignored because review did not complete!
        )
        self.assertEqual(assess.verdict_state, "partial_findings")
        self.assertFalse(assess.is_complete)
        self.assertFalse(assess.is_clean)
        self.assertEqual([f["id"] for f in recovery.open_blockers], ["B-1", "B-2"])
        self.assertEqual(recovery.counts["completed_reviews"], 1)
        self.assertEqual(recovery.counts["interrupted_attempts"], 1)
        self.assertEqual(recovery.counts["partial_findings_attempts"], 1)
        self.assertEqual(recovery.counts["partial_findings_preserved"], 1)
        self.assertEqual(recovery.counts["resolved_findings"], 0)

        # Reassignment skips paid API, author provider (codex) and capability-missing grok.
        obs = {
            "gemini-plan": {"state": "available", "overages_off": True, "observed_at": 195},
            "claude-api": {"state": "available", "overages_off": True, "observed_at": 205},
            "codex-plan": {"state": "available", "overages_off": True, "observed_at": 205},
            "grok-plan": {"state": "available", "overages_off": True, "observed_at": 205},
            "claude-plan": {"state": "available", "overages_off": True, "observed_at": 205, "remaining": 5},
        }
        plan = recovery.plan_recovery(config, obs, now=205, quota_reserves={"claude-plan": 2})
        self.assertEqual(plan.action, "reassign")
        self.assertEqual(plan.route, "claude-plan")
        self.assertEqual(plan.provider, "claude")
        self.assertTrue(plan.reassignment)
        self.assertEqual(plan.handoff["eligible"][0]["route"], "claude-plan")
        passed = {row["route"]: row["reason"] for row in plan.route_decisions if row["status"] == "passed_over"}
        self.assertEqual(
            passed,
            {
                "claude-api": "metered_not_authorized",
                "codex-plan": "provider_excluded",
                "grok-plan": "capability_missing",
            },
        )

        # Reassigned reviewer completes and confirms B-2 (same location/claim) without mentioning B-1.
        # B-1 must remain open (omission does not close blockers), and B-2 becomes confirmed without duplication.
        clients = fake_clients(
            config,
            {
                "claude-plan": [
                    claude_findings(
                        [{"severity": "blocker", "path": "token.py", "line": 3, "claim": "Null byte slips past strip()."}]
                    )
                ]
            },
        )
        _, _, done_assess = recovery.run_recovery(
            config, obs, clients, budget=BUDGET, now=205, quota_reserves={"claude-plan": 2}
        )
        self.assertEqual(done_assess.verdict_state, "completed_review")
        self.assertFalse(done_assess.is_clean)
        self.assertEqual(len(clients["gemini-plan"].invocations), 0)
        self.assertEqual(len(clients["claude-plan"].invocations), 1)
        self.assertEqual([f["id"] for f in recovery.open_blockers], ["B-1", "B-2"])
        self.assertEqual(recovery.counts["completed_reviews"], 2)
        self.assertEqual(recovery.counts["head_completed_reviews"], 1)
        self.assertEqual(recovery.counts["partial_findings_preserved"], 0)  # B-2 is now confirmed

    def test_disconnected_flag_prevents_completed_review_even_on_succeeded_status(self):
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])
        outcome = Outcome(
            request=recovery.request_id(),
            attempt=1,
            route="gemini-plan",
            provider="gemini",
            access="subscription",
            model="gemini-example",
            status="succeeded",
            seconds=12,
            output={"findings": [{"severity": "blocker", "path": "token.py", "line": 2, "claim": "Partial blocker."}]},
        )
        assess = recovery.record_attempt(outcome, make_config(), disconnected=True, observed_at=50)
        self.assertEqual(assess.verdict_state, "partial_findings")
        self.assertEqual(assess.reason, "disconnected")
        self.assertFalse(assess.is_complete)
        self.assertFalse(assess.is_clean)
        self.assertEqual(recovery.counts["completed_reviews"], 0)
        self.assertEqual(recovery.counts["unresolved_blockers"], 2)


class ExhaustedAuthorizedAlternativesTests(unittest.TestCase):
    def test_exhausted_alternatives_picks_earliest_eligible_reset(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-api", "codex-plan", "claude-plan"],
                "fallback_on": ["quota_exhausted"],
            }
        )
        recovery = ReviewRecovery(make_change(author_provider="codex"), [blocker("B-1")])
        obs = {
            "gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100, "reset_at": 600},
            "claude-api": {"state": "available", "overages_off": True, "observed_at": 100},
            "codex-plan": {"state": "available", "overages_off": True, "observed_at": 100},
            "claude-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100, "reset_at": 350},
        }
        plan = recovery.plan_recovery(config, obs, now=100)
        self.assertEqual(plan.action, "wait_for_resume")
        self.assertEqual(plan.route, "claude-plan")
        self.assertEqual(plan.earliest_resume_at, 350)
        self.assertTrue(plan.reassignment)
        self.assertTrue(plan.requires_fresh_observation)
        self.assertEqual([c["route"] for c in plan.resume_candidates], ["claude-plan", "gemini-plan"])

    def test_overages_enabled_alternative_excluded_from_resume_candidates(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-plan"],
                "fallback_on": ["quota_exhausted"],
            }
        )
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])
        obs = {
            "gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100, "reset_at": 600},
            "claude-plan": {"state": "quota_exhausted", "overages_off": False, "observed_at": 100, "reset_at": 150},
        }
        plan = recovery.plan_recovery(config, obs, now=100)
        self.assertEqual(plan.action, "wait_for_resume")
        self.assertEqual(plan.route, "gemini-plan")
        self.assertEqual(plan.earliest_resume_at, 600)
        self.assertEqual([c["route"] for c in plan.resume_candidates], ["gemini-plan"])

    def test_unlisted_fallback_cause_blocks_alternative_reassignment_and_resume(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-plan"],
                "fallback_on": ["timeout"],
            }
        )
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])
        obs = {
            "gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100, "reset_at": 500},
            "claude-plan": {"state": "available", "overages_off": True, "observed_at": 100},
        }
        plan = recovery.plan_recovery(config, obs, now=100)
        self.assertEqual(plan.action, "wait_for_resume")
        self.assertEqual(plan.route, "gemini-plan")
        self.assertEqual(plan.earliest_resume_at, 500)
        self.assertFalse(plan.reassignment)

    def test_unlisted_cause_on_alternative_stops_before_later_alternatives(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-plan", "codex-plan"],
                "fallback_on": ["quota_exhausted"],
            }
        )
        # Author is grok so both claude-plan and codex-plan are independent.
        recovery = ReviewRecovery(make_change(author_provider="grok"), [blocker("B-1")])
        obs = {
            "gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100, "reset_at": 500},
            "claude-plan": {"state": "auth_required", "overages_off": True, "observed_at": 100},
            "codex-plan": {"state": "available", "overages_off": True, "observed_at": 100},
        }
        plan = recovery.plan_recovery(config, obs, now=100)
        self.assertEqual(plan.action, "wait_for_resume")
        self.assertEqual(plan.route, "gemini-plan")
        self.assertEqual(plan.earliest_resume_at, 500)
        self.assertNotIn("codex-plan", [row["route"] for row in plan.route_decisions])

    def test_reserve_protected_alternative_contributes_earliest_reset(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-plan"],
                "fallback_on": ["quota_exhausted"],
            }
        )
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])
        obs = {
            "gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100, "reset_at": 600},
            "claude-plan": {"state": "available", "overages_off": True, "observed_at": 100, "remaining": 2, "reset_at": 260},
        }
        plan = recovery.plan_recovery(config, obs, now=100, quota_reserves={"claude-plan": 2})
        self.assertEqual(plan.action, "wait_for_resume")
        self.assertEqual(plan.route, "claude-plan")
        self.assertEqual(plan.earliest_resume_at, 260)
        self.assertTrue(plan.reassignment)

    def test_unknown_resolved_id_fails_without_mutating_counts(self):
        config = make_config()
        recovery = ReviewRecovery(make_change(), [blocker("B-1")], completed_reviews=1)
        done = Outcome(
            request=recovery.request_id(),
            attempt=1,
            route="gemini-plan",
            provider="gemini",
            access="subscription",
            model="gemini-example",
            status="succeeded",
            seconds=15,
            output={"findings": []},
        )
        with self.assertRaises(ValueError):
            recovery.record_attempt(done, config=config, observed_at=100, resolved_ids=("B-999",))
        self.assertEqual(recovery.counts["completed_reviews"], 1)
        self.assertEqual(recovery.counts["unresolved_blockers"], 1)

    def test_exhausted_alternatives_with_unknown_resets_pauses_with_missing_data(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-plan"],
                "fallback_on": ["quota_exhausted"],
            }
        )
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])
        obs = {
            "gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100},
            "claude-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100},
        }
        plan = recovery.plan_recovery(config, obs, now=100)
        self.assertEqual(plan.action, "pause")
        self.assertIsNone(plan.route)
        self.assertIsNone(plan.earliest_resume_at)
        self.assertTrue(plan.missing_data)


class ChangedHeadTests(unittest.TestCase):
    def test_changed_head_preserves_blockers_prior_authors_and_rejects_stale_verdict(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-plan", "codex-plan"],
                "fallback_on": ["quota_exhausted"],
            }
        )
        recovery = ReviewRecovery(
            make_change("r2", author_provider="codex", author_identity="Worker-A"),
            [blocker("B-1")],
            completed_reviews=1,
        )
        old_request_id = recovery.request_id()
        # Interrupted attempt on r2 emits a partial blocker before disconnect.
        partial_r2 = Outcome(
            request=old_request_id,
            attempt=1,
            route="gemini-plan",
            provider="gemini",
            access="subscription",
            model="gemini-example",
            status="failed",
            seconds=10,
        )
        recovery.record_attempt(
            partial_r2,
            config=config,
            observed_at=100,
            reviewer_identity="worker-c",
            partial_findings=[blocker("B-2", line=5, claim="Partial blocker on r2.")],
        )

        # Head changes to r3 authored by claude (Worker-B).
        recovery.update_head(make_change("r3", author_provider="claude", author_identity="Worker-B"))
        self.assertEqual(recovery.revision, "r3")
        self.assertEqual(recovery.author_providers, frozenset({"codex", "claude"}))
        self.assertEqual(recovery.author_identities, frozenset({"worker-a", "worker-b"}))
        self.assertEqual([f["id"] for f in recovery.open_blockers], ["B-1", "B-2"])
        self.assertEqual(recovery.counts["completed_reviews"], 1)
        self.assertEqual(recovery.counts["head_completed_reviews"], 0)
        self.assertEqual(recovery.counts["interrupted_attempts"], 1)
        self.assertEqual(recovery.counts["head_interrupted_attempts"], 0)
        self.assertEqual(len(recovery.superseded_revisions), 1)
        self.assertEqual(recovery.superseded_revisions[0]["revision"], "r2")

        # Late completed verdict for r2 MUST be rejected as stale_revision.
        late_r2 = Outcome(
            request=old_request_id,
            attempt=2,
            route="gemini-plan",
            provider="gemini",
            access="subscription",
            model="gemini-example",
            status="succeeded",
            seconds=20,
            output={"findings": []},
        )
        stale_assess = recovery.record_attempt(late_r2, config=config, observed_at=110, resolved_ids=("B-1",))
        self.assertEqual(stale_assess.verdict_state, "no_verdict")
        self.assertEqual(stale_assess.reason, "stale_revision")
        self.assertEqual(recovery.counts["stale_attempts_rejected"], 1)
        self.assertEqual(recovery.counts["completed_reviews"], 1)
        self.assertEqual(recovery.counts["unresolved_blockers"], 2)

        # Because BOTH codex and claude authored revisions, neither can be reassigned on r3!
        obs = {
            "gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 115, "reset_at": 400},
            "claude-plan": {"state": "available", "overages_off": True, "observed_at": 115},
            "codex-plan": {"state": "available", "overages_off": True, "observed_at": 115},
        }
        plan = recovery.plan_recovery(config, obs, now=115)
        self.assertEqual(plan.action, "wait_for_resume")
        self.assertEqual(plan.route, "gemini-plan")
        self.assertEqual(plan.earliest_resume_at, 400)
        passed = {row["route"]: row["reason"] for row in plan.route_decisions if row["status"] == "passed_over"}
        self.assertEqual(passed, {"claude-plan": "provider_excluded", "codex-plan": "provider_excluded"})

        # Reviewer identity matching a prior author identity is rejected even on an independent provider.
        bad_reviewer = Outcome(
            request=recovery.request_id(),
            attempt=1,
            route="gemini-plan",
            provider="gemini",
            access="subscription",
            model="gemini-example",
            status="succeeded",
            seconds=15,
            output={"findings": []},
        )
        id_assess = recovery.record_attempt(bad_reviewer, config=config, observed_at=120, reviewer_identity=" worker-a ")
        self.assertEqual(id_assess.verdict_state, "no_verdict")
        self.assertEqual(id_assess.reason, "author_identity_excluded")
        self.assertTrue(id_assess.operator_stop)
        self.assertEqual(recovery.counts["completed_reviews"], 1)

    def test_update_head_rejects_reused_revision_or_wrong_change(self):
        prior = [{"severity": "should-fix", "path": "token.py", "line": 2, "claim": "Secret prior wording."}]
        recovery = ReviewRecovery(make_change("r2"), [blocker("B-1")], prior_conclusions=prior)
        with self.assertRaises(ValueError):
            recovery.update_head(make_change("r2"))
        other = make_change("r3")
        other["issue"] = "999"
        with self.assertRaises(ValueError):
            recovery.update_head(other)
        # Quoting a prior conclusion in a new head is rejected without mutating state.
        quoted = make_change("r3", diff_extra="+# Secret prior wording.\n")
        with self.assertRaises(ValueError):
            recovery.update_head(quoted)
        self.assertEqual(recovery.revision, "r2")
        self.assertEqual(recovery.superseded_revisions, [])

    def test_head_change_does_not_clear_operator_stop(self):
        config = make_config()
        recovery = ReviewRecovery(make_change("r2"), [blocker("B-1")])
        bad_model = Outcome(
            request=recovery.request_id(),
            attempt=1,
            route="gemini-plan",
            provider="gemini",
            access="subscription",
            model="gemini-example",
            reported_model="rogue-model",
            status="succeeded",
            seconds=5,
            output={"findings": []},
        )
        recovery.record_attempt(bad_model, config=config, observed_at=100)
        recovery.update_head(make_change("r3", author_provider="codex"))
        plan = recovery.plan_recovery(
            config,
            {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 110}},
            now=110,
        )
        self.assertEqual(plan.action, "pause_for_operator")
        self.assertEqual(plan.reason, "model_mismatch")


class SameHeadResumeTests(unittest.TestCase):
    def test_same_head_resume_requires_fresh_observation_and_counts_exactly(self):
        config = make_config()
        recovery = ReviewRecovery(make_change("r2"), [blocker("B-1")], completed_reviews=1)
        clients = fake_clients(
            config,
            {"gemini-plan": [RESPONSES["gemini_quota_exhausted"], gemini_success([])]},
        )

        # Attempt 1 hits quota exhaustion.
        _, _, a1 = recovery.run_recovery(
            config,
            {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100}},
            clients,
            budget=BUDGET,
            now=100,
        )
        self.assertEqual(a1.verdict_state, "no_verdict")
        self.assertEqual(recovery.counts["completed_reviews"], 1)
        self.assertEqual(recovery.counts["interrupted_attempts"], 1)

        # Before reset -> wait_for_resume.
        exhausted_obs = {
            "gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 105, "reset_at": 300}
        }
        p_wait = recovery.plan_recovery(config, exhausted_obs, now=200)
        self.assertEqual((p_wait.action, p_wait.earliest_resume_at), ("wait_for_resume", 300))

        # At reset boundary without fresh observation -> refresh_observation (timer alone never starts a call).
        p_reset, r_reset, _ = recovery.run_recovery(config, exhausted_obs, clients, budget=BUDGET, now=300)
        self.assertEqual(p_reset.action, "refresh_observation")
        self.assertTrue(p_reset.requires_fresh_observation)
        self.assertIsNone(r_reset)
        self.assertEqual(len(clients["gemini-plan"].invocations), 1)

        # Fresh observation after reset -> resumes same head and confirms B-1 fixed.
        fresh_obs = {
            "gemini-plan": {
                "state": "available",
                "overages_off": True,
                "observed_at": 305,
                "remaining": 3,
            }
        }
        p_resume, _, a2 = recovery.run_recovery(
            config,
            fresh_obs,
            clients,
            budget=BUDGET,
            now=305,
            quota_reserves={"gemini-plan": 2},
            resolved_ids=("B-1",),
        )
        self.assertEqual((p_resume.action, p_resume.route, p_resume.reassignment), ("resume", "gemini-plan", False))
        self.assertEqual(a2.verdict_state, "completed_review")
        self.assertTrue(a2.is_complete)
        self.assertTrue(a2.is_clean)
        self.assertTrue(recovery.is_target_clear)
        self.assertEqual(len(clients["gemini-plan"].invocations), 2)
        self.assertEqual(
            recovery.counts,
            {
                "completed_reviews": 2,
                "head_completed_reviews": 1,
                "interrupted_attempts": 1,
                "head_interrupted_attempts": 1,
                "no_verdict_attempts": 1,
                "partial_findings_attempts": 0,
                "total_attempts": 3,
                "stale_attempts_rejected": 0,
                "unresolved_findings": 0,
                "unresolved_blockers": 0,
                "partial_findings_preserved": 0,
                "resolved_findings": 1,
            },
        )

        # Once completed on this head, planning returns completed and makes no further calls.
        p_done, r_done, _ = recovery.run_recovery(config, fresh_obs, clients, budget=BUDGET, now=310)
        self.assertEqual(p_done.action, "completed")
        self.assertIsNone(r_done)
        self.assertEqual(len(clients["gemini-plan"].invocations), 2)

    def test_completed_review_without_resolved_ids_keeps_prior_blocker_open(self):
        config = make_config()
        recovery = ReviewRecovery(make_change("r2"), [blocker("B-1")], completed_reviews=1)
        clients = fake_clients(config, {"gemini-plan": [gemini_success([])]})
        _, _, assess = recovery.run_recovery(
            config,
            {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100}},
            clients,
            budget=BUDGET,
            now=100,
        )
        self.assertEqual(assess.verdict_state, "completed_review")
        self.assertFalse(assess.is_clean)
        self.assertFalse(recovery.is_target_clear)
        self.assertEqual([f["id"] for f in recovery.open_blockers], ["B-1"])
        self.assertEqual(recovery.counts["completed_reviews"], 2)


class PolicyGuardAndMissingDataTests(unittest.TestCase):
    def test_quota_reserve_and_missing_balance_are_distinguished(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-plan"],
                "fallback_on": ["quota_exhausted"],
            }
        )
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])

        # Confirmed insufficient balance above reserve (remaining=2, reserve=2, required=1 -> protected)
        # triggers fallback to claude-plan when quota_exhausted is in fallback_on.
        obs_protected = {
            "gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100, "remaining": 2, "reset_at": 500},
            "claude-plan": {"state": "available", "overages_off": True, "observed_at": 100, "remaining": 4},
        }
        plan = recovery.plan_recovery(config, obs_protected, now=100, quota_reserves={"gemini-plan": 2, "claude-plan": 2})
        self.assertEqual(plan.action, "reassign")
        self.assertEqual(plan.route, "claude-plan")
        self.assertEqual(plan.route_decisions[0]["reason"], "quota_reserve_protected")
        self.assertFalse(plan.route_decisions[0]["missing_data"])

        # Missing remaining balance while reserve > 0 -> quota_balance_unknown (missing_data=True).
        # Because quota_unavailable is NOT in fallback_on, it pauses instead of switching!
        obs_missing = {
            "gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100},
            "claude-plan": {"state": "available", "overages_off": True, "observed_at": 100, "remaining": 4},
        }
        plan_missing = recovery.plan_recovery(config, obs_missing, now=100, quota_reserves={"gemini-plan": 2})
        self.assertEqual(plan_missing.action, "pause")
        self.assertEqual(plan_missing.reason, "quota_balance_unknown")
        self.assertTrue(plan_missing.missing_data)

    def test_paid_calls_and_spend_are_never_started(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-api"],
                "fallback_on": ["quota_exhausted"],
            },
            allow_metered_api=True,
        )
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])
        paid_budget = Budget(attempt_seconds=60, total_seconds=180, attempt_tokens=2000, total_tokens=6000, spend_cents=50)
        with self.assertRaises(ValueError):
            recovery.request(paid_budget)

        obs = {
            "gemini-plan": {"state": "quota_exhausted", "overages_off": True, "observed_at": 100, "reset_at": 500},
            "claude-api": {"state": "available", "overages_off": True, "observed_at": 100},
        }
        clients = fake_clients(config, {"claude-api": [claude_findings([], cost_cents=12)]})
        plan, res, _ = recovery.run_recovery(config, obs, clients, budget=BUDGET, now=100)
        self.assertEqual(plan.action, "wait_for_resume")
        self.assertEqual(plan.route, "gemini-plan")
        self.assertIsNone(res)
        self.assertEqual(clients["claude-api"].invocations, [])
        self.assertEqual(plan.route_decisions[1]["reason"], "paid_calls_not_permitted")

        # Even if a paid Outcome is handed directly to record_attempt, it is rejected and pauses for operator.
        paid_outcome = Outcome(
            request=recovery.request_id(),
            attempt=1,
            route="claude-api",
            provider="claude",
            access="metered_api",
            model="claude-example",
            status="succeeded",
            seconds=10,
            output={"findings": []},
            cost_cents=12,
        )
        assess = recovery.record_attempt(paid_outcome, config=config, observed_at=110)
        self.assertEqual(assess.verdict_state, "no_verdict")
        self.assertEqual(assess.reason, "paid_calls_not_permitted")
        self.assertTrue(assess.operator_stop)
        self.assertEqual(recovery.counts["completed_reviews"], 0)

    def test_never_substitutes_unapproved_model_or_route(self):
        config = make_config({"primary": "gemini-plan", "alternatives": [], "fallback_on": []})
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])

        # Unapproved model reported on authorized route -> model_mismatch + operator stop.
        wrong_model = Outcome(
            request=recovery.request_id(),
            attempt=1,
            route="gemini-plan",
            provider="gemini",
            access="subscription",
            model="gemini-example",
            reported_model="unapproved-model",
            status="succeeded",
            seconds=12,
            output={"findings": []},
        )
        assess = recovery.record_attempt(wrong_model, config=config, observed_at=100)
        self.assertEqual((assess.verdict_state, assess.reason, assess.operator_stop), ("no_verdict", "model_mismatch", True))
        self.assertEqual(recovery.counts["completed_reviews"], 0)
        self.assertEqual(recovery.plan_recovery(config, {}, now=105).action, "pause_for_operator")

        # Operator stop blocks new attempts until explicitly cleared.
        with self.assertRaises(PermissionError):
            recovery.record_attempt(None, config, observed_at=106)
        recovery.clear_operator_stop()

        # Route in config.routes but NOT in review policy -> unapproved_route.
        unapproved_route = Outcome(
            request=recovery.request_id(),
            attempt=2,
            route="claude-plan",
            provider="claude",
            access="subscription",
            model="claude-example",
            status="succeeded",
            seconds=12,
            output={"findings": []},
        )
        assess2 = recovery.record_attempt(unapproved_route, config=config, observed_at=110)
        self.assertEqual((assess2.verdict_state, assess2.reason, assess2.operator_stop), ("no_verdict", "unapproved_route", True))
        self.assertEqual(recovery.counts["completed_reviews"], 0)

    def test_timeout_is_never_marked_clean(self):
        config = make_config()
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])
        late = dict(gemini_success([]), seconds=61)
        clients = fake_clients(config, {"gemini-plan": [late]})
        _, result, assess = recovery.run_recovery(
            config,
            {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100}},
            clients,
            budget=BUDGET,
            now=100,
        )
        self.assertEqual(result.reason, "timeout")
        self.assertEqual(assess.verdict_state, "no_verdict")
        self.assertFalse(assess.is_complete)
        self.assertFalse(assess.is_clean)
        self.assertEqual(recovery.counts["completed_reviews"], 0)
        self.assertEqual(recovery.counts["unresolved_blockers"], 1)

    def test_missing_stale_and_future_observations_vs_negative_results(self):
        config = make_config()
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])

        # Missing route observation
        p_missing = recovery.plan_recovery(config, {}, now=500, max_observation_age=60)
        self.assertEqual((p_missing.action, p_missing.reason, p_missing.missing_data), ("pause", "quota_unavailable", True))
        self.assertEqual(p_missing.route_decisions[0]["detail"], "observation_missing")

        # Stale observation
        p_stale = recovery.plan_recovery(
            config,
            {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 400}},
            now=500,
            max_observation_age=60,
        )
        self.assertEqual((p_stale.action, p_stale.missing_data), ("pause", True))
        self.assertEqual(p_stale.route_decisions[0]["detail"], "observation_stale")

        # Future observation
        p_future = recovery.plan_recovery(
            config,
            {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 505}},
            now=500,
            max_observation_age=60,
        )
        self.assertEqual((p_future.action, p_future.missing_data), ("pause", True))
        self.assertEqual(p_future.route_decisions[0]["detail"], "observation_in_future")

        # Overages missing vs explicitly enabled (False)
        p_ov_missing = recovery.plan_recovery(
            config,
            {"gemini-plan": {"state": "available", "observed_at": 500}},
            now=500,
        )
        self.assertEqual(p_ov_missing.route_decisions[0]["detail"], "overages_status_unknown")
        self.assertTrue(p_ov_missing.missing_data)

        p_ov_false = recovery.plan_recovery(
            config,
            {"gemini-plan": {"state": "available", "overages_off": False, "observed_at": 500}},
            now=500,
        )
        self.assertEqual(p_ov_false.route_decisions[0]["detail"], "overages_enabled")
        self.assertFalse(p_ov_false.missing_data)

        # Missing outcome (None)
        assess_none = classify_attempt(None)
        self.assertEqual((assess_none.verdict_state, assess_none.reason, assess_none.missing_data), ("no_verdict", "missing_outcome", True))

    def test_multi_attempt_selection_fallback_records_exact_counts(self):
        config = make_config(
            {
                "primary": "gemini-plan",
                "alternatives": ["claude-plan"],
                "fallback_on": ["quota_exhausted"],
            }
        )
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])
        clients = fake_clients(
            config,
            {
                "gemini-plan": [RESPONSES["gemini_quota_exhausted"]],
                "claude-plan": [claude_findings([])],
            },
        )
        obs = {
            "gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100},
            "claude-plan": {"state": "available", "overages_off": True, "observed_at": 100},
        }
        _, result, assess = recovery.run_recovery(
            config, obs, clients, budget=BUDGET, now=100, resolved_ids=("B-1",)
        )
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(assess.verdict_state, "completed_review")
        self.assertTrue(assess.is_clean)
        self.assertEqual(recovery.counts["interrupted_attempts"], 1)
        self.assertEqual(recovery.counts["completed_reviews"], 1)
        self.assertEqual(recovery.counts["total_attempts"], 2)
        self.assertEqual(recovery.counts["unresolved_blockers"], 0)


class RecoveryRegressionTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config({"alternatives": ["claude-plan"], "fallback_on": ["quota_exhausted"]})
        self.review = ReviewRecovery(make_change(), [blocker()])
        self.available = {"state": "available", "overages_off": True, "observed_at": 100}
        self.obs = {"gemini-plan": self.available, "claude-plan": self.available}

    def outcome(self, status="succeeded", provider="gemini", **kw):
        return Outcome(
            request=self.review.request_id(), attempt=1, route=provider + "-plan",
            provider=provider, access="subscription", model=provider + "-example",
            status=status, seconds=10, output=kw.pop("output", {"findings": []}), **kw,
        )

    def test_late_interruption_preserves_new_blocker_without_a_head_attempt(self):
        failed = self.outcome("failed")
        partial = blocker("B-2", line=5, claim="Partial blocker on r2.")
        self.review.update_head(make_change("r3"))
        assessment = self.review.record_attempt(
            failed, self.config, partial_findings=[partial], resolved_ids=["B-1", "B-2"],
        )
        self.assertEqual((assessment.reason, assessment.verdict_state), ("stale_revision", "partial_findings"))
        self.assertFalse(assessment.is_complete)
        self.assertFalse(assessment.is_clean)
        restored = ReviewRecovery.from_dict(self.review.to_dict())
        self.assertEqual([row["id"] for row in restored.open_blockers], ["B-1", "B-2"])
        self.assertEqual(restored.open_blockers[1], dict(
            partial, revision="r2", source="partial", route="gemini-plan", confirmed=False,
        ))
        self.assertIsNone(restored.head_verdict_state)
        self.assertEqual(restored.counts["head_completed_reviews"], 0)
        self.assertEqual(restored.counts["total_attempts"], 0)
        self.assertEqual(restored.counts["stale_attempts_rejected"], 1)
        self.assertEqual(restored.counts["resolved_findings"], 0)

    def test_stale_classification_keeps_interrupted_output_only(self):
        row = blocker(line=7)
        del row["id"]
        done = self.outcome(output={"findings": [row]})
        self.review.update_head(make_change("r3"))
        late = classify_attempt(done, expected_request_id=self.review.request_id(), disconnected=True)
        self.assertEqual(late.reason, "stale_revision")
        self.assertEqual(late.findings, (dict(row, id=None),))
        self.assertFalse(late.is_complete)
        self.assertFalse(self.review.record_attempt(done, self.config).findings)
        unrelated = ReviewRecovery(make_change("other"))
        unrelated.record_attempt(done, self.config, disconnected=True)
        self.assertFalse(unrelated.unresolved_findings)

    def test_late_selection_keeps_intermediate_rows_without_reopening_resolutions(self):
        from selection import run
        clients = fake_clients(self.config, {
            "gemini-plan": [RESPONSES["gemini_quota_exhausted"]],
            "claude-plan": [claude_findings([])],
        })
        result = run(self.config, self.review.request(BUDGET), self.obs, clients)
        self.review.update_head(make_change("r3"))
        self.review.record_attempt(self.outcome(), self.config, resolved_ids=["B-1"])
        self.review.record_attempt(
            result, self.config, intermediate_findings={1: [blocker(), blocker("B-2", line=7)]},
        )
        self.assertEqual([row["id"] for row in self.review.open_blockers], ["B-2"])
        self.assertEqual(self.review.open_blockers[0]["route"], "gemini-plan")
        self.assertEqual([row["id"] for row in self.review.resolved_findings], ["B-1"])
        self.assertEqual(self.review.counts["total_attempts"], 1)
        self.assertFalse(self.review.is_target_clear)

    def test_external_alternative_needs_authorized_fallback_evidence(self):
        plan = self.review.plan_recovery(self.config, {
            **self.obs, "gemini-plan": {"state": "quota_exhausted"},
        })
        self.assertEqual(plan.action, "reassign")
        for causes, supplied in [([], None), (["quota_exhausted"], None), (["timeout"], plan)]:
            with self.subTest(causes=causes):
                review = ReviewRecovery(make_change(), [blocker()])
                config = make_config({"alternatives": ["claude-plan"], "fallback_on": causes})
                result = review.record_attempt(
                    self.outcome(provider="claude"), config, plan=supplied, resolved_ids=["B-1"],
                )
                self.assertEqual(result.reason, "reassignment_not_authorized")
                self.assertEqual(review.counts["unresolved_blockers"], 1)
        done = self.review.record_attempt(self.outcome(provider="claude"), self.config, plan=plan)
        self.assertTrue(done.is_complete)
        gap = ReviewRecovery(make_change()).record_attempt(
            self.outcome(provider="grok"), make_config({"primary": "grok-plan"})
        )
        self.assertEqual(gap.reason, "capability_missing")

    def test_reviewer_checked_before_dispatch(self):
        review = ReviewRecovery(make_change(author_identity="worker-a"))
        clients = fake_clients(self.config, {})
        for identity in (" Worker-A ", None):
            plan, result, _ = review.run_recovery(
                self.config, self.obs, clients, budget=BUDGET, reviewer_identity=identity,
            )
            self.assertEqual(plan.action, "pause_for_operator")
            self.assertEqual(plan.missing_data, identity is None)
            self.assertIsNone(result)
        self.assertFalse(any(c.invocations for c in clients.values()))

    def test_fallback_keeps_intermediate_blockers_and_usage(self):
        clients = fake_clients(self.config, {"claude-plan": [claude_findings([])]})
        row = blocker("B-2", line=8, claim="Whitespace only.")
        del row["id"]
        clients["gemini-plan"].invoke = mock.Mock(return_value=self.outcome(
            "quota_exhausted", output={"findings": [row]}, usage={"total_tokens": 7},
        ))
        _, selection, done = self.review.run_recovery(
            self.config, self.obs, clients, budget=BUDGET, resolved_ids=["B-1"],
        )
        self.assertTrue(done.is_complete)
        self.assertFalse(done.is_clean)
        self.assertEqual(self.review.counts["partial_findings_attempts"], 1)
        self.assertEqual(self.review.counts["completed_reviews"], 1)
        self.assertEqual([f["line"] for f in self.review.open_blockers], [8])
        usage = self.review.to_dict()["budget_usage"]
        self.assertEqual((usage["head_seconds_used"], usage["head_tokens_used"]), (35, 527))
        external = ReviewRecovery(make_change())
        assessment = external.record_attempt(selection, self.config, partial_findings=[row])
        self.assertFalse(assessment.is_clean)
        self.assertEqual(external.counts["partial_findings_attempts"], 1)
        self.assertEqual(external.counts["unresolved_blockers"], 1)

    def test_failed_route_needs_new_evidence_even_without_now(self):
        clients = fake_clients(self.config, {"gemini-plan": [RESPONSES["gemini_quota_exhausted"]]})
        for _ in range(2):
            self.review.run_recovery(make_config(), self.obs, clients, budget=BUDGET)
        self.assertEqual(len(clients["gemini-plan"].invocations), 1)
        with self.assertRaises(ValueError):
            self.review.plan_recovery(self.config, self.obs, max_observation_age=30)

    def test_invalid_updates_leave_state_unchanged(self):
        before = self.review.to_dict()
        with self.assertRaises(ValueError):
            self.review.record_attempt(self.outcome(), self.config, resolved_ids=["B-1", "B-1"])
        self.assertEqual(before, self.review.to_dict())
        self.review.record_attempt(self.outcome(), self.config, resolved_ids=["B-1"])
        before = self.review.to_dict()
        with self.assertRaises(ValueError):
            self.review.update_head(make_change("r3"), author_identity=" ")
        self.assertEqual(before, self.review.to_dict())

    def test_stale_timeout_cannot_authorize_another_switch(self):
        review = ReviewRecovery(make_change(author_provider="grok"))
        config = make_config({
            "alternatives": ["claude-plan", "codex-plan"],
            "fallback_on": ["quota_exhausted", "quota_unavailable"],
        })
        unavailable = dict(self.obs, **{"gemini-plan": {"state": "quota_exhausted"},
                                      "codex-plan": self.available})
        plan = review.plan_recovery(config, unavailable)
        review.record_attempt(self.outcome("timeout", "claude"), config, plan=plan, observed_at=101)
        for row in (self.available, None):
            paused = review.plan_recovery(config, {**unavailable, "claude-plan": row})
            self.assertEqual(paused.action, "pause")
            self.assertEqual(paused.handoff["eligible"], [])
        clients = fake_clients(config, {"gemini-plan": [RESPONSES["gemini_quota_exhausted"]]})
        _, result, assessment = review.run_recovery(
            config, {**unavailable, **self.obs}, clients, budget=BUDGET, now=102,
        )
        self.assertEqual(result.state, "paused")
        self.assertEqual(assessment.reason, "quota_exhausted")
        self.assertEqual(clients["codex-plan"].invocations, [])

    def test_cancellation_after_quota_stop_and_before_invocation(self):
        for cancel_at in (0, 1):
            review = ReviewRecovery(make_change())
            clients = fake_clients(self.config, {"gemini-plan": [RESPONSES["gemini_quota_exhausted"]]})
            _, result, assessment = review.run_recovery(
                self.config, self.obs, clients, budget=BUDGET, cancel_at=cancel_at,
            )
            self.assertEqual((result.state, assessment.reason), ("cancelled", "cancelled"))
            self.assertEqual(review.counts["interrupted_attempts"], cancel_at)
            self.assertEqual(review.plan_recovery(self.config, self.obs).action, "pause_for_operator")
            self.assertFalse(clients["claude-plan"].invocations)

    def test_finding_id_conflicts_reopen_and_round_trip(self):
        other = blocker("B-1", path="other.py", line=17)
        self.review.record_attempt(self.outcome("failed"), self.config, partial_findings=[other])
        ids = {f["id"] for f in self.review.open_blockers}
        self.assertEqual(len(ids), 2)
        self.review.record_attempt(self.outcome(), self.config, resolved_ids=ids)
        self.review.update_head(make_change("r3"))
        del other["id"]
        self.review.record_attempt(self.outcome(output={"findings": [other]}), self.config)
        restored = ReviewRecovery.from_dict(self.review.to_dict())
        self.assertEqual(restored.counts["resolved_findings"], 1)
        self.assertEqual(restored.counts["unresolved_blockers"], 1)
        self.assertEqual(restored.open_blockers[0]["path"], "other.py")

    def test_prior_count_cannot_manufacture_head_completion(self):
        data = ReviewRecovery(make_change(), completed_reviews=1).to_dict()
        data["counts"]["head_completed_reviews"] = 1
        with self.assertRaises(ValueError):
            ReviewRecovery.from_dict(data)

    def test_reset_and_replay_survive_restore(self):
        failed = self.outcome("quota_exhausted")
        self.review.record_attempt(failed, self.config, observed_at=100, reset_at=400)
        review = ReviewRecovery.from_dict(self.review.to_dict())
        self.assertTrue(review.record_attempt(failed, self.config, observed_at=105).replayed)
        for obs in ({}, {"gemini-plan": {"state": "quota_exhausted"}}):
            self.assertEqual(review.plan_recovery(make_config(), obs, now=110).earliest_resume_at, 400)
        done = self.outcome()
        review.record_attempt(done, self.config, attempt_id="second")
        review = ReviewRecovery.from_dict(review.to_dict())
        self.assertTrue(review.record_attempt(done, self.config, attempt_id="second").replayed)
        with self.assertRaises(ValueError):
            review.record_attempt(failed, self.config, attempt_id="second")
        self.assertEqual(review.counts["total_attempts"], 2)

    def test_time_and_token_budgets_do_not_restart(self):
        for budget in (Budget(60, 60, 2000, 6000), Budget(60, 180, 2000, 2000)):
            config = make_config()
            clients = fake_clients(config, {"gemini-plan": [dict(gemini_success([]), seconds=61)]})
            review = ReviewRecovery(make_change())
            review.run_recovery(config, self.obs, clients, budget=budget, now=100)
            review = ReviewRecovery.from_dict(review.to_dict())
            fresh = {"gemini-plan": dict(self.available, observed_at=300)}
            plan, _, _ = review.run_recovery(config, fresh, clients, budget=budget, now=300)
            self.assertEqual(plan.reason, "budget_exhausted")
            self.assertEqual(len(clients["gemini-plan"].invocations), 1)

    def test_missing_model_and_strict_change_fields(self):
        with self.assertRaises(ValueError):
            ReviewRecovery(dict(make_change(), extra="unexpected"))
        with self.assertRaises(ValueError):
            self.outcome(None)
        assessment = self.review.record_attempt(self.outcome(), self.config)
        self.assertTrue(assessment.is_complete)
        self.assertTrue(assessment.missing_data)
        self.assertFalse(assessment.model_verified)

    def test_every_severity_survives_reassignment_and_head_change(self):
        rows = [dict(blocker("S", line=8), severity="should-fix"), dict(blocker("N", line=9), severity="nit")]
        self.review.record_attempt(
            self.outcome("quota_exhausted"), self.config, partial_findings=rows, observed_at=101,
        )
        review = ReviewRecovery.from_dict(self.review.to_dict())
        plan = review.plan_recovery(self.config, self.obs, now=102)
        self.assertEqual(plan.action, "reassign")
        review.record_attempt(self.outcome(provider="claude"), self.config, plan=plan, resolved_ids=["S"])
        review.update_head(make_change("r3"))
        self.assertEqual([f["id"] for f in review.unresolved_findings], ["B-1", "N"])
        self.assertEqual([f["id"] for f in review.resolved_findings], ["S"])
        self.assertEqual(review.counts["completed_reviews"], 1)
        self.assertEqual(review.counts["head_completed_reviews"], 0)


    def test_rejected_fallback_keeps_earlier_independent_evidence(self):
        from selection import run
        clients = fake_clients(self.config, {
            "gemini-plan": [RESPONSES["gemini_quota_exhausted"]],
            "claude-plan": [claude_findings([])],
        })
        result = run(self.config, self.review.request(BUDGET), self.obs, clients)
        for policy, reason in [
            ({}, "unapproved_route"),
            ({"alternatives": ["claude-plan"], "fallback_on": ["timeout"]}, "reassignment_not_authorized"),
        ]:
            review = ReviewRecovery(make_change(), [blocker()])
            config = make_config(policy)
            rejected = review.record_attempt(
                result, config, observed_at=101, resolved_ids=["B-1"],
                intermediate_findings={1: [blocker("B-2", line=9)]},
            )
            self.assertEqual(rejected.reason, reason)
            self.assertEqual(review.counts["interrupted_attempts"], 2)
            self.assertEqual(review.counts["partial_findings_attempts"], 1)
            self.assertEqual([f["id"] for f in review.open_blockers], ["B-1", "B-2"])
            review = ReviewRecovery.from_dict(review.to_dict())
            review.clear_operator_stop()
            done = review.record_attempt(self.outcome(), config, resolved_ids=["B-1"])
            self.assertFalse(done.is_clean)
            self.assertEqual([f["id"] for f in review.open_blockers], ["B-2"])

    def test_fresh_negative_after_reset_retires_expired_timer(self):
        self.review.record_attempt(
            self.outcome("quota_exhausted"), self.config, observed_at=100, reset_at=300,
        )
        for reset in (300, None, 600):
            row = dict(self.available, state="quota_exhausted", observed_at=305)
            if reset is not None:
                row["reset_at"] = reset
            plan = self.review.plan_recovery(make_config(), {"gemini-plan": row}, now=310)
            self.assertEqual(plan.reason, "quota_exhausted")
            self.assertFalse(plan.route_decisions[0]["missing_data"])
            self.assertEqual(plan.action, "wait_for_resume" if reset == 600 else "pause")
            self.assertEqual(plan.earliest_resume_at, 600 if reset == 600 else None)
        plan = self.review.plan_recovery(self.config, {
            "gemini-plan": dict(row, reset_at=300),
            "claude-plan": dict(row, reset_at=500),
        }, now=310)
        self.assertEqual((plan.route, plan.earliest_resume_at), ("claude-plan", 500))

    def test_static_primary_exclusion_never_grants_fallback(self):
        review = ReviewRecovery(make_change(author_provider="gemini"))
        clients = fake_clients(self.config, {})
        plan, result, _ = review.run_recovery(self.config, self.obs, clients, budget=BUDGET)
        self.assertEqual((plan.action, plan.reason), ("pause", "provider_excluded"))
        self.assertIsNone(result)
        self.assertFalse(any(c.invocations for c in clients.values()))

    def test_adapter_guard_preserves_actual_stop_reason(self):
        from dataclasses import replace
        for fields, reason in [
            ({"access": "metered_api"}, "paid_calls_not_permitted"),
            ({"cost_cents": 12}, "unexpected_billing"),
            ({"provider": "codex"}, "route_mismatch"),
            ({"reported_model": "other"}, "model_mismatch"),
        ]:
            review = ReviewRecovery(make_change())
            clients = fake_clients(self.config, {})
            bad = replace(self.outcome("quota_exhausted"), **fields)
            clients["gemini-plan"].invoke = mock.Mock(return_value=bad)
            _, result, assessment = review.run_recovery(self.config, self.obs, clients, budget=BUDGET)
            self.assertEqual(result.reason, reason)
            self.assertEqual(assessment.reason, reason)
            self.assertEqual(review.operator_stop["reason"], reason)
            self.assertEqual(review.plan_recovery(self.config, self.obs).reason, reason)
            self.assertFalse(clients["claude-plan"].invocations)

    def test_identical_external_retries_use_distinct_dispatch_ids(self):
        failed = self.outcome("quota_exhausted")
        for label in ("one", "two", "two"):
            self.review.record_attempt(failed, self.config, attempt_id=label)
        self.assertEqual(self.review.counts["interrupted_attempts"], 2)
        self.assertEqual(self.review.to_dict()["budget_usage"]["head_seconds_used"], 20)


    def test_only_permitted_quota_resets_contribute_to_resume(self):
        for primary_reset in (None, 400):
            for state in ("auth_required", "quota_unavailable"):
                obs = {
                    "gemini-plan": dict(self.available, state="quota_exhausted", reset_at=primary_reset),
                    "claude-plan": dict(self.available, state=state, reset_at=200),
                }
                plan = self.review.plan_recovery(self.config, obs, now=100)
                self.assertEqual(plan.action, "pause" if primary_reset is None else "wait_for_resume")
                self.assertEqual(plan.earliest_resume_at, primary_reset)
                self.assertNotIn("claude-plan", [c["route"] for c in plan.resume_candidates])

    def test_replay_can_supply_missing_reset_without_overwriting_a_later_attempt(self):
        outcome = self.outcome("quota_exhausted")
        self.review.record_attempt(outcome, self.config, attempt_id="one", observed_at=100)
        review = ReviewRecovery.from_dict(self.review.to_dict())
        replay = review.record_attempt(outcome, self.config, attempt_id="one", reset_at=400)
        self.assertTrue(replay.replayed)
        self.assertEqual(review.plan_recovery(make_config(), {}, now=110).earliest_resume_at, 400)
        self.assertEqual(review.counts["interrupted_attempts"], 1)
        with self.assertRaises(ValueError):
            review.record_attempt(outcome, self.config, attempt_id="one", reset_at=900)
        review.record_attempt(outcome, self.config, attempt_id="two", observed_at=405, reset_at=600)
        review.record_attempt(outcome, self.config, attempt_id="one", reset_at=400)
        self.assertEqual(review.plan_recovery(make_config(), {}, now=410).earliest_resume_at, 600)

    def test_replay_cannot_silently_change_resolutions_or_plan(self):
        outcome = self.outcome()
        plan = self.review.plan_recovery(self.config, self.obs)
        self.review.record_attempt(outcome, self.config, attempt_id="one", plan=plan)
        before = self.review.to_dict()
        for changed in (dict(plan=plan, resolved_ids=["B-1"]), dict(plan=None)):
            with self.assertRaisesRegex(ValueError, "conflicts with recorded evidence"):
                self.review.record_attempt(outcome, self.config, attempt_id="one", **changed)
        self.assertEqual(before, self.review.to_dict())

    def test_rejected_final_route_can_raise_but_never_resolve_blockers(self):
        from selection import run
        row = blocker("B-2", line=9)
        del row["id"]
        clients = fake_clients(self.config, {
            "gemini-plan": [RESPONSES["gemini_quota_exhausted"]],
            "claude-plan": [claude_findings([row])],
        })
        result = run(self.config, self.review.request(BUDGET), self.obs, clients)
        for policy in ({}, {"alternatives": ["claude-plan"]}):
            review = ReviewRecovery(make_change(), [blocker()])
            assessment = review.record_attempt(result, make_config(policy), resolved_ids=["B-1"])
            self.assertTrue(assessment.operator_stop)
            self.assertEqual(assessment.verdict_state, "partial_findings")
            self.assertEqual(review.counts["completed_reviews"], 0)
            self.assertEqual(review.counts["unresolved_blockers"], 2)
            self.assertEqual(review.counts["partial_findings_preserved"], 1)
            self.assertFalse(review.is_target_clear)

    def test_run_can_record_disconnect_and_malformed_output_keeps_valid_rows(self):
        clients = fake_clients(self.config, {"gemini-plan": [gemini_success([])]})
        _, _, assessment = self.review.run_recovery(
            self.config, self.obs, clients, budget=BUDGET, disconnected=True, resolved_ids=["B-1"],
        )
        self.assertEqual(assessment.reason, "disconnected")
        self.assertFalse(assessment.is_complete)
        bad = self.outcome(output={"findings": [blocker("B-2", line=10), {}]})
        partial = self.review.record_attempt(bad, self.config)
        self.assertEqual((partial.reason, partial.verdict_state), ("malformed", "partial_findings"))
        self.assertEqual(self.review.counts["unresolved_blockers"], 2)


    def test_unknown_resolution_records_completed_call_before_raising(self):
        review = ReviewRecovery(make_change(), [blocker()], completed_reviews=1)
        clients = fake_clients(self.config, {"gemini-plan": [gemini_success([]), gemini_success([])]})
        with self.assertRaisesRegex(ValueError, "unknown unresolved"):
            review.run_recovery(
                self.config, self.obs, clients, budget=BUDGET, resolved_ids=["B-999"],
            )
        restored = ReviewRecovery.from_dict(review.to_dict())
        plan, result, _ = restored.run_recovery(
            self.config, self.obs, clients, budget=BUDGET, resolved_ids=["B-1"],
        )
        self.assertEqual(len(clients["gemini-plan"].invocations), 1)
        self.assertEqual(plan.action, "completed")
        self.assertIsNone(result)
        self.assertEqual(restored.counts["completed_reviews"], 2)
        self.assertEqual(restored.counts["interrupted_attempts"], 0)
        self.assertEqual([row["id"] for row in restored.open_blockers], ["B-1"])
        usage = restored.to_dict()["budget_usage"]
        self.assertEqual((usage["head_seconds_used"], usage["head_tokens_used"]), (22, 560))

    def test_unknown_resolution_on_fallback_preserves_all_findings_and_usage(self):
        clients = fake_clients(self.config, {"claude-plan": [claude_findings([])]})
        clients["gemini-plan"].invoke = mock.Mock(return_value=self.outcome(
            "quota_exhausted", output={"findings": [blocker("B-2", line=8)]}, usage={"total_tokens": 7},
        ))
        with self.assertRaisesRegex(ValueError, "unknown unresolved"):
            self.review.run_recovery(
                self.config, self.obs, clients, budget=BUDGET, resolved_ids=["B-1", "B-2", "unknown"],
            )
        self.assertEqual([row["id"] for row in self.review.open_blockers], ["B-1", "B-2"])
        self.assertEqual(self.review.counts["partial_findings_attempts"], 1)
        self.assertEqual(self.review.counts["completed_reviews"], 1)
        usage = self.review.to_dict()["budget_usage"]
        self.assertEqual((usage["head_seconds_used"], usage["head_tokens_used"]), (35, 527))

    def test_resolve_new_partial_on_completing_fallback(self):
        clients = fake_clients(self.config, {"claude-plan": [claude_findings([])]})
        clients["gemini-plan"].invoke = mock.Mock(return_value=self.outcome(
            "quota_exhausted", output={"findings": [blocker("B-2", line=8)]},
        ))
        _, result, done = self.review.run_recovery(
            self.config, self.obs, clients, budget=BUDGET, now=100, resolved_ids=["B-1", "B-2"],
        )
        self.assertEqual(result.state, "succeeded")
        self.assertTrue(done.is_clean)
        restored = ReviewRecovery.from_dict(self.review.to_dict())
        self.assertTrue(restored.is_target_clear)
        self.assertEqual(restored.counts["completed_reviews"], 1)
        self.assertEqual(restored.counts["partial_findings_attempts"], 1)
        self.assertEqual(restored.counts["unresolved_blockers"], 0)
        self.assertEqual([f["id"] for f in restored.resolved_findings], ["B-1", "B-2"])

    def test_external_same_dispatch_resolutions_are_atomic(self):
        partial = blocker("B-2", line=8)
        before = self.review.to_dict()
        with self.assertRaisesRegex(ValueError, "unknown unresolved"):
            self.review.record_attempt(
                self.outcome(), self.config, partial_findings=[partial], resolved_ids=["B-2", "unknown"],
            )
        self.assertEqual(self.review.to_dict(), before)
        done = self.review.record_attempt(
            self.outcome(), self.config, partial_findings=[partial], resolved_ids=["B-1", "B-2"],
        )
        self.assertTrue(done.is_clean)
        self.assertTrue(self.review.is_target_clear)
        self.assertEqual(self.review.counts["resolved_findings"], 2)

    def test_completed_finding_overrides_same_dispatch_resolution(self):
        row = blocker("B-2", line=8)
        final = {key: value for key, value in row.items() if key != "id"}
        done = self.review.record_attempt(
            self.outcome(output={"findings": [final]}), self.config,
            partial_findings=[row], resolved_ids=["B-1", "B-2"],
        )
        self.assertFalse(done.is_clean)
        self.assertEqual([f["id"] for f in self.review.open_blockers], ["B-2"])
        self.assertTrue(self.review.open_blockers[0]["confirmed"])

    def test_checkpoint_interruption_kinds_match_history(self):
        self.review.record_attempt(self.outcome("quota_exhausted"), self.config)
        self.review.update_head(make_change("r3"))
        data = self.review.to_dict()
        data["counts"].update(no_verdict_attempts=0, partial_findings_attempts=1)
        with self.assertRaisesRegex(ValueError, "interruption type"):
            ReviewRecovery.from_dict(data)

    def test_reset_refresh_uses_only_injected_clock(self):
        obs = {"gemini-plan": dict(self.available, state="quota_exhausted", reset_at=300)}
        scheduled = self.review.plan_recovery(make_config(), obs)
        self.assertEqual((scheduled.action, scheduled.earliest_resume_at), ("wait_for_resume", 300))
        refresh = self.review.plan_recovery(make_config(), obs, now=400)
        self.assertEqual(refresh.action, "refresh_observation")


class AccessBoundaryAndCheckpointTests(unittest.TestCase):
    def test_checkpoint_round_trip_in_isolated_home_and_blind_withholding(self):
        config = make_config()
        prior = [{"severity": "should-fix", "path": "token.py", "line": 2, "claim": "Earlier private finding."}]
        recovery = ReviewRecovery(
            make_change(),
            [blocker("B-1")],
            prior_conclusions=prior,
            prior_author_providers=("grok",),
            author_identities=("worker-z",),
            completed_reviews=1,
        )
        # Untrusted request never leaks prior conclusions.
        req = recovery.request(BUDGET)
        self.assertNotIn("Earlier private finding", req.prompt())
        self.assertEqual(req.permission, "read-only")
        self.assertEqual(req.exclude_providers, frozenset({"codex", "grok"}))
        with self.assertRaises(PermissionError):
            recovery.prior_conclusions()

        # Quota stop leaves prior conclusions withheld.
        clients = fake_clients(config, {"gemini-plan": [RESPONSES["gemini_quota_exhausted"], gemini_success([])]})
        recovery.run_recovery(
            config,
            {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100}},
            clients,
            reviewer_identity="reader", budget=BUDGET,
            now=100,
        )
        with self.assertRaises(PermissionError):
            recovery.prior_conclusions()

        with tempfile.TemporaryDirectory() as isolated_home:
            ckpt = Path(isolated_home) / "state" / "review-170.json"
            recovery.save(ckpt)
            if os.name == "posix":
                mode = stat.S_IMODE(ckpt.stat().st_mode)
                self.assertEqual(mode, 0o600)

            restored = ReviewRecovery.load(ckpt)
            self.assertEqual(restored.counts, recovery.counts)
            self.assertEqual(restored.open_blockers, recovery.open_blockers)
            self.assertEqual(restored.author_providers, frozenset({"codex", "grok"}))
            self.assertEqual(restored.author_identities, frozenset({"worker-z"}))
            with self.assertRaises(PermissionError):
                restored.prior_conclusions()

            # Restored checkpoint still refuses to restart gemini-plan on stale observation.
            stale_plan = restored.plan_recovery(
                config,
                {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 100}},
                now=110,
            )
            self.assertEqual(stale_plan.action, "pause")

            # Completing review on restored checkpoint unlocks prior conclusions.
            _, _, done = restored.run_recovery(
                config,
                {"gemini-plan": {"state": "available", "overages_off": True, "observed_at": 300}},
                clients,
                reviewer_identity="reader", budget=BUDGET,
                now=300,
                resolved_ids=("B-1",),
            )
            self.assertEqual(done.verdict_state, "completed_review")
            self.assertEqual(restored.prior_conclusions(), prior)

    def test_corrupted_checkpoint_is_rejected(self):
        recovery = ReviewRecovery(make_change(), [blocker("B-1")])
        base = recovery.to_dict()

        bad_version = copy.deepcopy(base)
        bad_version["version"] = 2
        with self.assertRaises(ValueError):
            ReviewRecovery.from_dict(bad_version)

        bad_counts = copy.deepcopy(base)
        bad_counts["counts"]["head_completed_reviews"] = 5
        with self.assertRaises(ValueError):
            ReviewRecovery.from_dict(bad_counts)

        bad_breakdown = copy.deepcopy(base)
        bad_breakdown["counts"]["interrupted_attempts"] = 2
        bad_breakdown["counts"]["no_verdict_attempts"] = 1
        with self.assertRaises(ValueError):
            ReviewRecovery.from_dict(bad_breakdown)

        with tempfile.TemporaryDirectory() as isolated_home:
            dup_file = Path(isolated_home) / "dup.json"
            dup_file.write_text('{"version": 1, "version": 1}', encoding="utf-8")
            with self.assertRaises(ValueError):
                ReviewRecovery.load(dup_file)

    def test_blind_review_backwards_compatibility_with_prior_authors(self):
        change = make_change("r1", author_provider="codex")
        prior = [{"severity": "nit", "path": "token.py", "line": 1, "claim": "Add docstring."}]
        blind = BlindReview(change, prior, prior_author_providers=("claude",))
        req = blind.request(BUDGET)
        self.assertEqual(req.exclude_providers, frozenset({"codex", "claude"}))

    def test_demo_and_cli_run_strictly_offline(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("review recovery must never touch network or subprocesses")

        stream = io.StringIO()
        with mock.patch.object(socket, "socket", forbidden), mock.patch.object(subprocess, "Popen", forbidden):
            summary = run_demo_scenarios()
            with contextlib.redirect_stdout(stream):
                review_main(["--json"])

        self.assertEqual(summary["quota_stop_before_feedback"]["verdict_state"], "no_verdict")
        self.assertEqual(summary["partial_output_disconnect"]["verdict_state"], "partial_findings")
        self.assertEqual(summary["partial_output_disconnect"]["counts"]["unresolved_blockers"], 2)
        self.assertEqual(summary["exhausted_authorized_alternatives"]["route"], "claude-plan")
        self.assertEqual(summary["changed_head"]["stale_reason"], "stale_revision")
        self.assertEqual(summary["same_head_resume"]["verdict_state"], "completed_review")
        self.assertEqual(summary["same_head_resume"]["counts"]["completed_reviews"], 2)
        parsed = json.loads(stream.getvalue())
        self.assertEqual(parsed, summary)


if __name__ == "__main__":
    unittest.main()
