"""Offline synthetic tests for metrics/pre_pr."""
import copy
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from metrics.pre_pr import PrePrError, analyze, to_json, to_markdown
from metrics.pre_pr.__main__ import SAMPLE, main
from metrics.pre_pr.adapters import from_github_snapshot, from_leases_db, from_scorecard_events
from metrics.pre_pr.inputs import parse_json
from workers.leases import Leases


def _empty_export(now=60, repos=("demo/alpha",)):
    return {
        "version": 1,
        "now_minute": now,
        "repos": list(repos),
        "max_source_age": 5,
        "lease_ttl": 5,
        "observed": {
            "assignments": now,
            "leases": now,
            "progress": now,
            "checks": now,
            "prs": now,
        },
        "assignments": [],
        "leases": [],
        "progress": [],
        "checks": [],
        "prs": [],
    }


class ReplayVerificationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = parse_json(SAMPLE.read_text(encoding="utf-8"))

    def test_two_repo_replay_hand_verified_numbers(self):
        report = analyze(self.fixture)
        summary = report["summary"]

        # Exact issue count with zero double counting across reassignments and redeliveries.
        self.assertEqual(summary["issues_total"], 9)
        self.assertEqual(report["deduplicated_events"]["assignments"], 1)
        self.assertEqual(summary["queue_status"], "workers_stuck_pre_pr")
        self.assertEqual(summary["stuck_pre_pr_issues"], 4)
        self.assertEqual(summary["stalled_intake_issues"], 1)
        self.assertEqual(summary["healthy_pre_pr_issues"], 3)
        self.assertEqual(summary["counts"]["pr_opened"], 1)
        self.assertEqual(summary["counts"]["signal_unknown"], 0)
        self.assertFalse(summary["blocked_hours_is_lower_bound"])

        # Worked-by-hand blocked slot-minutes and slot-hours.
        self.assertEqual(report["repositories"]["demo/alpha"]["blocked_slot_minutes"], 67)
        self.assertEqual(report["repositories"]["demo/alpha"]["active_blocked_slot_minutes"], 67)
        self.assertEqual(report["repositories"]["demo/alpha"]["recovered_blocked_slot_minutes"], 0)
        self.assertEqual(report["repositories"]["demo/beta"]["blocked_slot_minutes"], 100)
        self.assertEqual(report["repositories"]["demo/beta"]["active_blocked_slot_minutes"], 70)
        self.assertEqual(report["repositories"]["demo/beta"]["recovered_blocked_slot_minutes"], 30)
        self.assertEqual(summary["blocked_slot_minutes"], 167)
        self.assertEqual(summary["blocked_slot_hours"], 2.78)
        self.assertEqual(summary["active_blocked_slot_minutes"], 137)
        self.assertEqual(summary["active_blocked_slot_hours"], 2.28)
        self.assertEqual(summary["recovered_blocked_slot_minutes"], 30)
        self.assertEqual(summary["recovered_blocked_slot_hours"], 0.5)

        issues = report["issues"]
        # 1. Quiet build with healthy heartbeat -> healthy_long_build, never reclaimed.
        a10 = issues["demo/alpha#10"]
        self.assertEqual(a10["classification"], "healthy_long_build")
        self.assertEqual(a10["stage"], "building")
        self.assertEqual(a10["age_since_useful_work_minutes"], 47)
        self.assertEqual(a10["baseline_status"], "long_within_baseline")
        self.assertEqual(a10["lease"]["state"], "active")
        self.assertEqual(a10["lease"]["heartbeat_age_minutes"], 1)
        self.assertEqual(a10["intervention"], "none")
        self.assertFalse(a10["safe_to_reclaim"])
        self.assertEqual(a10["blocked_slot_minutes"], 0)

        # 2. Orphaned claim -> reclaim_and_requeue.
        a11 = issues["demo/alpha#11"]
        self.assertEqual(a11["classification"], "orphaned_claim")
        self.assertEqual(a11["age_since_useful_work_minutes"], 59)
        self.assertEqual(a11["intervention"], "reclaim_and_requeue")
        self.assertTrue(a11["safe_to_reclaim"])
        self.assertEqual(a11["blocked_slot_minutes"], 50)

        # 3. Stalled intake -> dispatch_or_unblock_intake, 0 blocked slot minutes.
        a12 = issues["demo/alpha#12"]
        self.assertEqual(a12["classification"], "stalled_intake")
        self.assertEqual(a12["age_since_useful_work_minutes"], 57)
        self.assertEqual(a12["intervention"], "dispatch_or_unblock_intake")
        self.assertFalse(a12["safe_to_reclaim"])
        self.assertEqual(a12["blocked_slot_minutes"], 0)

        # 4. Live stalled worker -> inspect_live_worker, NEVER reclaim!
        a13 = issues["demo/alpha#13"]
        self.assertEqual(a13["classification"], "live_stalled")
        self.assertEqual(a13["stage"], "preparing_pr")
        self.assertEqual(a13["age_since_useful_work_minutes"], 47)
        self.assertEqual(a13["lease"]["state"], "active")
        self.assertEqual(a13["intervention"], "inspect_live_worker")
        self.assertFalse(a13["safe_to_reclaim"])
        self.assertEqual(a13["blocked_slot_minutes"], 17)

        # 5. Linked PR already open -> pr_opened.
        a14 = issues["demo/alpha#14"]
        self.assertEqual(a14["classification"], "pr_opened")
        self.assertEqual(a14["age_status"], "not_applicable")
        self.assertIsNone(a14["age_since_useful_work_minutes"])
        self.assertEqual(a14["intervention"], "none")
        self.assertEqual(a14["blocked_slot_minutes"], 0)

        # 6. Reassigned issue -> counted once, healthy_active, recovered blocked time kept.
        b20 = issues["demo/beta#20"]
        self.assertEqual(b20["classification"], "healthy_active")
        self.assertEqual(b20["attempts_seen"], 2)
        self.assertEqual(b20["reassignments"], 1)
        self.assertEqual(b20["current_attempt"], "att-b20-2")
        self.assertEqual(b20["age_since_useful_work_minutes"], 10)
        self.assertEqual(b20["intervention"], "none")
        self.assertEqual(b20["active_blocked_slot_minutes"], 0)
        self.assertEqual(b20["recovered_blocked_slot_minutes"], 30)
        self.assertEqual(b20["blocked_slot_minutes"], 30)

        # 7. Missing PR link -> link_existing_pr, never reclaim!
        b21 = issues["demo/beta#21"]
        self.assertEqual(b21["classification"], "missing_pr_link")
        self.assertEqual(b21["age_since_useful_work_minutes"], 34)
        self.assertEqual(b21["last_useful_work_kind"], "pr_opened_unlinked")
        self.assertEqual(b21["intervention"], "link_existing_pr")
        self.assertFalse(b21["safe_to_reclaim"])
        self.assertEqual(b21["candidate_prs"][0]["pr"], 88)
        self.assertEqual(b21["candidate_prs"][0]["basis"], "attempt_match")
        self.assertEqual(b21["active_blocked_slot_minutes"], 30)

        # 8. Ambiguous concurrent ownership -> reconcile_ownership, never reclaim!
        b22 = issues["demo/beta#22"]
        self.assertEqual(b22["classification"], "ambiguous_ownership")
        self.assertEqual(b22["open_attempts"], ["att-b22-1", "att-b22-2"])
        self.assertEqual(b22["intervention"], "reconcile_ownership")
        self.assertFalse(b22["safe_to_reclaim"])
        self.assertEqual(b22["active_blocked_slot_minutes"], 40)

        # 9. Fresh queued issue -> queued_fresh.
        b23 = issues["demo/beta#23"]
        self.assertEqual(b23["classification"], "queued_fresh")
        self.assertEqual(b23["intervention"], "none")
        self.assertEqual(b23["blocked_slot_minutes"], 0)

        # Exactly one issue is safe to reclaim in the entire replay.
        reclaimable = [i for i, row in issues.items() if row["safe_to_reclaim"]]
        self.assertEqual(reclaimable, ["demo/alpha#11"])

    def test_no_double_count_on_shared_slot_and_reassignment_to_same_slot(self):
        data = _empty_export(now=60, repos=("demo/alpha", "demo/beta"))
        # Two different issues concurrently assigned to the exact same slot-shared.
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 10, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-shared"},
            {"id": "a2", "issue": "demo/beta#1", "minute": 20, "kind": "assigned",
             "attempt": "att-2", "worker": "w2", "slot": "slot-shared"},
            # Also a third issue reassigned onto slot-shared after an earlier orphan on slot-x.
            {"id": "a3", "issue": "demo/alpha#2", "minute": 5, "kind": "assigned",
             "attempt": "att-3", "worker": "w3", "slot": "slot-x"},
            {"id": "a4", "issue": "demo/alpha#2", "minute": 25, "kind": "reassigned",
             "attempt": "att-4", "from_attempt": "att-3", "worker": "w4", "slot": "slot-x"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 58, "kind": "heartbeat",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/beta#1", "minute": 58, "kind": "heartbeat",
             "attempt": "att-2", "worker": "w2"},
            {"id": "l3", "issue": "demo/alpha#2", "minute": 5, "kind": "claimed",
             "attempt": "att-3", "worker": "w3"},
            {"id": "l4", "issue": "demo/alpha#2", "minute": 10, "kind": "expired",
             "attempt": "att-3", "worker": "w3"},
            {"id": "l5", "issue": "demo/alpha#2", "minute": 25, "kind": "claimed",
             "attempt": "att-4", "worker": "w4"},
            {"id": "l6", "issue": "demo/alpha#2", "minute": 30, "kind": "expired",
             "attempt": "att-4", "worker": "w4"},
        ]
        report = analyze(data)
        self.assertEqual(report["summary"]["issues_total"], 3)
        self.assertEqual(report["issues"]["demo/alpha#1"]["classification"], "ambiguous_ownership")
        self.assertEqual(report["issues"]["demo/beta#1"]["classification"], "ambiguous_ownership")
        # slot-x: recovered [10, 25] = 15m, active [30, 60] = 30m -> total 45m (no overlap, no double count).
        self.assertEqual(report["issues"]["demo/alpha#2"]["recovered_blocked_slot_minutes"], 15)
        self.assertEqual(report["issues"]["demo/alpha#2"]["active_blocked_slot_minutes"], 30)
        self.assertEqual(report["issues"]["demo/alpha#2"]["blocked_slot_minutes"], 45)
        # slot-shared: [20, 60] = 40m counted once on slot-shared.
        self.assertEqual(report["summary"]["by_slot"]["slot-shared"]["blocked_slot_minutes"], 40)
        self.assertEqual(report["summary"]["blocked_slot_minutes"], 85)


class SafetyAndSignalBoundaryTests(unittest.TestCase):
    def test_idle_queue_vs_missing_assignments_distinction(self):
        idle = _empty_export(now=60, repos=("demo/alpha",))
        report_idle = analyze(idle)
        self.assertEqual(report_idle["summary"]["queue_status"], "idle_queue")
        self.assertEqual(report_idle["summary"]["issues_total"], 0)
        self.assertEqual(report_idle["summary"]["blocked_slot_hours"], 0.0)

        missing = _empty_export(now=60, repos=("demo/alpha",))
        missing["assignments"] = None
        missing["observed"]["assignments"] = None
        report_missing = analyze(missing)
        self.assertEqual(report_missing["summary"]["queue_status"], "signal_degraded")
        self.assertEqual(
            report_missing["repositories"]["demo/alpha"]["signal_health"]["assignments"]["status"],
            "missing",
        )

    def test_stale_leases_never_reclaim(self):
        data = copy.deepcopy(parse_json(SAMPLE.read_text(encoding="utf-8")))
        # Advance now_minute to 70 while observations remain at 62 (stale by 8m > 5m).
        report = analyze(data, now_override=70)
        self.assertEqual(report["summary"]["queue_status"], "signal_degraded")
        self.assertTrue(report["summary"]["blocked_hours_is_lower_bound"])
        # Previously reclaimable demo/alpha#11 MUST NOT be reclaimable when signals are stale.
        a11 = report["issues"]["demo/alpha#11"]
        self.assertEqual(a11["classification"], "signal_unknown")
        self.assertEqual(a11["intervention"], "refresh_signals")
        self.assertFalse(a11["safe_to_reclaim"])
        self.assertIsNone(a11["blocked_slot_minutes"])
        # No issue may be reclaimable under stale signals.
        self.assertFalse(any(row["safe_to_reclaim"] for row in report["issues"].values()))

    def test_unconfirmed_lease_expiry_in_observation_lag_never_reclaims(self):
        data = _empty_export(now=20, repos=("demo/alpha",))
        # Leases observed at 18 (fresh: age 2 <= 5). Heartbeat at 14 expires at 19.
        # At observed=18 the lease was still live; expiry fell in unobserved gap (18, 20].
        data["observed"]["leases"] = 18
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 14, "kind": "heartbeat",
             "attempt": "att-1", "worker": "w1"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["lease"]["state"], "unconfirmed_expiry")
        self.assertEqual(row["classification"], "signal_unknown")
        self.assertEqual(row["intervention"], "refresh_signals")
        self.assertFalse(row["safe_to_reclaim"])

    def test_missing_prs_vs_verified_empty_prs(self):
        base = _empty_export(now=40, repos=("demo/alpha",))
        base["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        base["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        # Verified empty prs ([] with fresh observed) -> orphaned_claim, safe to reclaim.
        verified_empty = analyze(base)
        self.assertEqual(verified_empty["issues"]["demo/alpha#1"]["classification"], "orphaned_claim")
        self.assertTrue(verified_empty["issues"]["demo/alpha#1"]["safe_to_reclaim"])

        # Missing prs (null) -> signal_unknown, refresh_signals, never reclaim!
        missing_prs = copy.deepcopy(base)
        missing_prs["prs"] = None
        missing_prs["observed"]["prs"] = None
        res_missing = analyze(missing_prs)
        self.assertEqual(res_missing["issues"]["demo/alpha#1"]["classification"], "signal_unknown")
        self.assertEqual(res_missing["issues"]["demo/alpha#1"]["intervention"], "refresh_signals")
        self.assertFalse(res_missing["issues"]["demo/alpha#1"]["safe_to_reclaim"])

    def test_access_denied_boundary_isolated_per_repo(self):
        data = copy.deepcopy(parse_json(SAMPLE.read_text(encoding="utf-8")))
        # Deny PR access for demo/beta only; remove demo/beta PR rows accordingly.
        data["prs"] = [row for row in data["prs"] if row["repo"] != "demo/beta"]
        data["observed"]["prs"] = {"demo/alpha": 62, "demo/beta": "denied"}

        report = analyze(data)
        # demo/alpha stays unaffected and fully actionable.
        self.assertEqual(report["issues"]["demo/alpha#11"]["classification"], "orphaned_claim")
        self.assertTrue(report["issues"]["demo/alpha#11"]["safe_to_reclaim"])
        # Regression for S1: EVERY pre-PR issue in demo/beta (including #20, #21, #22, #23)
        # consistently surfaces signal_unknown + check_access_boundary and never reclaims.
        for beta_issue in ("demo/beta#20", "demo/beta#21", "demo/beta#22", "demo/beta#23"):
            row = report["issues"][beta_issue]
            self.assertEqual(row["classification"], "signal_unknown", beta_issue)
            self.assertEqual(row["intervention"], "check_access_boundary", beta_issue)
            self.assertFalse(row["safe_to_reclaim"], beta_issue)
            self.assertIn("prs:denied", row["signal_gaps"], beta_issue)

    def test_repo_filter_enforces_single_repo_boundary(self):
        data = parse_json(SAMPLE.read_text(encoding="utf-8"))
        report = analyze(data, repo_filter="demo/alpha")
        self.assertEqual(report["repos"], ["demo/alpha"])
        self.assertEqual(set(report["repositories"]), {"demo/alpha"})
        self.assertTrue(all(i.startswith("demo/alpha#") for i in report["issues"]))
        self.assertEqual(report["summary"]["issues_total"], 5)

    def test_unlinked_pr_never_matches_across_repos(self):
        data = _empty_export(now=40, repos=("demo/alpha", "demo/beta"))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#7", "minute": 0, "kind": "assigned",
             "attempt": "att-7", "worker": "shared-worker", "slot": "slot-1"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#7", "minute": 0, "kind": "claimed",
             "attempt": "att-7", "worker": "shared-worker"},
            {"id": "l2", "issue": "demo/alpha#7", "minute": 5, "kind": "expired",
             "attempt": "att-7", "worker": "shared-worker"},
        ]
        # Unlinked PR with same worker & attempt ID in demo/beta MUST NOT match demo/alpha#7!
        data["prs"] = [
            {"id": "p1", "repo": "demo/beta", "pr": 99, "minute": 20, "kind": "opened",
             "issue": None, "link_strength": "missing", "attempt": "att-7", "worker": "shared-worker"},
        ]
        report = analyze(data)
        self.assertEqual(report["issues"]["demo/alpha#7"]["classification"], "orphaned_claim")
        self.assertEqual(report["repositories"]["demo/beta"]["unmatched_prs"][0]["pr"], 99)

    def test_post_expiry_progress_blocks_auto_reclaim(self):
        data = _empty_export(now=40, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        # Zombie worker still emitted progress after lease expired at minute 5!
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 25, "attempt": "att-1",
             "stage": "implementing", "kind": "edit"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["intervention"], "inspect_live_worker")
        self.assertFalse(row["safe_to_reclaim"])

    def test_validation_rejects_unauthorized_repo_and_malformed_inputs(self):
        bad_repo = _empty_export(now=10, repos=("demo/alpha",))
        bad_repo["assignments"].append(
            {"id": "a1", "issue": "demo/other#1", "minute": 1, "kind": "queued"}
        )
        with self.assertRaises(PrePrError):
            analyze(bad_repo)

        # Denied repo cannot carry events.
        denied_leak = _empty_export(now=10, repos=("demo/alpha",))
        denied_leak["observed"]["prs"] = "denied"
        denied_leak["prs"].append(
            {"id": "p1", "repo": "demo/alpha", "pr": 1, "minute": 5, "kind": "opened", "issue": None}
        )
        with self.assertRaises(PrePrError):
            analyze(denied_leak)

        # Duplicate JSON keys rejected.
        with self.assertRaises(PrePrError):
            parse_json('{"version": 1, "version": 1}')

        # Conflicting event ID rejected.
        conflict = _empty_export(now=10, repos=("demo/alpha",))
        conflict["assignments"] = [
            {"id": "dup", "issue": "demo/alpha#1", "minute": 1, "kind": "queued"},
            {"id": "dup", "issue": "demo/alpha#1", "minute": 2, "kind": "queued"},
        ]
        with self.assertRaises(PrePrError):
            analyze(conflict)

        # Event minute after observed timestamp rejected.
        future_ev = _empty_export(now=20, repos=("demo/alpha",))
        future_ev["observed"]["assignments"] = 18
        future_ev["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 19, "kind": "queued"},
        ]
        with self.assertRaises(PrePrError):
            analyze(future_ev)

    def test_assigned_never_claimed_stalled_intake_counts_blocked_slot(self):
        data = _empty_export(now=50, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#5", "minute": 10, "kind": "assigned",
             "attempt": "att-5", "worker": "w1", "slot": "slot-5"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#5"]
        self.assertEqual(row["classification"], "stalled_intake")
        self.assertEqual(row["intervention"], "dispatch_or_unblock_intake")
        self.assertFalse(row["safe_to_reclaim"])
        # Assigned at 10, intake stall baseline is 20 -> slot blocked from 30 to 50 = 20m.
        self.assertEqual(row["active_blocked_slot_minutes"], 20)
        self.assertEqual(report["summary"]["queue_status"], "stalled_intake")

    def test_closed_unmerged_pr_does_not_hide_stuck_retry(self):
        data = _empty_export(now=60, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#6", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#6", "minute": 20, "kind": "reassigned",
             "attempt": "att-2", "from_attempt": "att-1", "worker": "w2", "slot": "slot-2"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#6", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#6", "minute": 15, "kind": "released",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l3", "issue": "demo/alpha#6", "minute": 20, "kind": "claimed",
             "attempt": "att-2", "worker": "w2"},
            {"id": "l4", "issue": "demo/alpha#6", "minute": 25, "kind": "expired",
             "attempt": "att-2", "worker": "w2"},
        ]
        data["prs"] = [
            {"id": "p1", "repo": "demo/alpha", "pr": 30, "minute": 10, "kind": "opened",
             "issue": "demo/alpha#6", "link_strength": "stated", "attempt": "att-1"},
            {"id": "p2", "repo": "demo/alpha", "pr": 30, "minute": 15, "kind": "closed",
             "issue": "demo/alpha#6", "link_strength": "stated", "attempt": "att-1"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#6"]
        self.assertEqual(row["classification"], "orphaned_claim")
        self.assertEqual(row["closed_prs"], [{"pr": 30, "closed_at": 15}])
        self.assertEqual(row["active_blocked_slot_minutes"], 35)

    def test_unassigned_active_lease_and_worker_mismatch_are_ambiguous(self):
        # Unassigned active lease with fresh assignments -> ambiguous_ownership.
        unassigned = _empty_export(now=30, repos=("demo/alpha",))
        unassigned["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 28, "kind": "claimed",
             "attempt": "att-rogue", "worker": "w-rogue"},
        ]
        r1 = analyze(unassigned)
        self.assertEqual(r1["issues"]["demo/alpha#1"]["classification"], "ambiguous_ownership")
        self.assertEqual(r1["issues"]["demo/alpha#1"]["intervention"], "reconcile_ownership")
        self.assertFalse(r1["issues"]["demo/alpha#1"]["safe_to_reclaim"])

        # Assignment worker disagrees with lease worker -> ambiguous_ownership.
        mismatch = _empty_export(now=30, repos=("demo/alpha",))
        mismatch["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#2", "minute": 10, "kind": "assigned",
             "attempt": "att-2", "worker": "w-assigned", "slot": "slot-2"},
        ]
        mismatch["leases"] = [
            {"id": "l2", "issue": "demo/alpha#2", "minute": 28, "kind": "heartbeat",
             "attempt": "att-2", "worker": "w-other"},
        ]
        r2 = analyze(mismatch)
        self.assertEqual(r2["issues"]["demo/alpha#2"]["classification"], "ambiguous_ownership")
        self.assertFalse(r2["issues"]["demo/alpha#2"]["safe_to_reclaim"])

    def test_ambiguous_unlinked_pr_matching_two_issues_does_not_guess(self):
        data = _empty_export(now=40, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w-shared", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#2", "minute": 0, "kind": "assigned",
             "attempt": "att-2", "worker": "w-shared", "slot": "slot-2"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 38, "kind": "heartbeat",
             "attempt": "att-1", "worker": "w-shared"},
            {"id": "l2", "issue": "demo/alpha#2", "minute": 38, "kind": "heartbeat",
             "attempt": "att-2", "worker": "w-shared"},
        ]
        data["prs"] = [
            {"id": "p1", "repo": "demo/alpha", "pr": 55, "minute": 30, "kind": "opened",
             "issue": None, "link_strength": "missing", "worker": "w-shared"},
        ]
        report = analyze(data)
        self.assertEqual(report["issues"]["demo/alpha#1"]["classification"], "ambiguous_ownership")
        self.assertEqual(report["issues"]["demo/alpha#2"]["classification"], "ambiguous_ownership")
        self.assertEqual(report["issues"]["demo/alpha#1"]["intervention"], "reconcile_ownership")

    def test_future_observation_never_produces_negative_age_or_reclaim(self):
        data = parse_json(SAMPLE.read_text(encoding="utf-8"))
        report = analyze(data, now_override=50)
        self.assertEqual(report["summary"]["queue_status"], "signal_degraded")
        self.assertFalse(any(row["safe_to_reclaim"] for row in report["issues"].values()))
        for row in report["issues"].values():
            if row["age_since_useful_work_minutes"] is not None:
                self.assertGreaterEqual(row["age_since_useful_work_minutes"], 0)

    def test_custom_stage_baselines_and_denied_pr_with_live_worker(self):
        data = _empty_export(now=50, repos=("demo/alpha",))
        data["baselines"] = {"building": {"warn_minutes": 10, "stall_minutes": 20}}
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 48, "kind": "heartbeat",
             "attempt": "att-1", "worker": "w1"},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 20, "attempt": "att-1",
             "stage": "building", "kind": "build_started"},
        ]
        # 30m > custom stall 20m with fresh PRs -> live_stalled (inspect, never reclaim).
        r1 = analyze(data)
        self.assertEqual(r1["issues"]["demo/alpha#1"]["classification"], "live_stalled")
        self.assertEqual(r1["issues"]["demo/alpha#1"]["intervention"], "inspect_live_worker")
        self.assertEqual(r1["issues"]["demo/alpha#1"]["active_blocked_slot_minutes"], 10)

        # Same state, but PR access denied -> signal_unknown (PR may already be open).
        denied = copy.deepcopy(data)
        denied["observed"]["prs"] = "denied"
        r2 = analyze(denied)
        self.assertEqual(r2["issues"]["demo/alpha#1"]["classification"], "signal_unknown")
        self.assertEqual(r2["issues"]["demo/alpha#1"]["intervention"], "check_access_boundary")
        self.assertFalse(r2["issues"]["demo/alpha#1"]["safe_to_reclaim"])

    def test_heartbeat_after_explicit_expiry_blocks_reclaim(self):
        # Regression for B1.
        data = copy.deepcopy(parse_json(SAMPLE.read_text(encoding="utf-8")))
        data["leases"].append(
            {"id": "ls-b1", "issue": "demo/alpha#11", "minute": 61, "kind": "heartbeat",
             "attempt": "att-a11-1", "worker": "worker-a2"}
        )
        report = analyze(data)
        row = report["issues"]["demo/alpha#11"]
        self.assertEqual(row["classification"], "ambiguous_ownership")
        self.assertEqual(row["intervention"], "reconcile_ownership")
        self.assertFalse(row["safe_to_reclaim"])

    def test_running_build_or_check_prevents_reclaim(self):
        # Regression for B2.
        data = _empty_export(now=6, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 4, "attempt": "att-1",
             "stage": "building", "kind": "build_started"},
        ]
        data["checks"] = [
            {"id": "c1", "issue": "demo/alpha#1", "minute": 4, "attempt": "att-1",
             "name": "build", "kind": "started"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertTrue(row["active_build_or_check"])
        self.assertEqual(row["intervention"], "inspect_live_worker")
        self.assertFalse(row["safe_to_reclaim"])

    def test_reclaim_safety_checks_all_attempts_not_only_primary(self):
        # Regression for B3a: post-expiry edit on superseded attempt A prevents reclaim of B.
        data = _empty_export(now=20, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 10, "kind": "reassigned",
             "attempt": "att-B", "from_attempt": "att-A", "worker": "w2", "slot": "slot-2"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-A", "worker": "w1"},
            {"id": "l3", "issue": "demo/alpha#1", "minute": 10, "kind": "claimed",
             "attempt": "att-B", "worker": "w2"},
            {"id": "l4", "issue": "demo/alpha#1", "minute": 15, "kind": "expired",
             "attempt": "att-B", "worker": "w2"},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 19, "attempt": "att-A",
             "stage": "implementing", "kind": "edit"},
        ]
        r1 = analyze(data)
        self.assertEqual(r1["issues"]["demo/alpha#1"]["intervention"], "inspect_live_worker")
        self.assertFalse(r1["issues"]["demo/alpha#1"]["safe_to_reclaim"])

        # Regression for B3b: unconfirmed_expiry on earlier attempt A prevents reclaim of B.
        lag = _empty_export(now=20, repos=("demo/alpha",))
        lag["observed"]["leases"] = 18
        lag["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 10, "kind": "reassigned",
             "attempt": "att-B", "from_attempt": "att-A", "worker": "w2", "slot": "slot-2"},
        ]
        lag["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 14, "kind": "heartbeat",
             "attempt": "att-A", "worker": "w1", "expires_minute": 19},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 10, "kind": "claimed",
             "attempt": "att-B", "worker": "w2"},
            {"id": "l3", "issue": "demo/alpha#1", "minute": 18, "kind": "expired",
             "attempt": "att-B", "worker": "w2"},
        ]
        r2 = analyze(lag)
        self.assertEqual(r2["issues"]["demo/alpha#1"]["classification"], "signal_unknown")
        self.assertEqual(r2["issues"]["demo/alpha#1"]["intervention"], "refresh_signals")
        self.assertFalse(r2["issues"]["demo/alpha#1"]["safe_to_reclaim"])

    def test_completed_lease_or_unassigned_expired_lease_never_reclaims(self):
        # Regression for B4a: completed lease with open assignment -> reconcile_ownership.
        comp = _empty_export(now=30, repos=("demo/alpha",))
        comp["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        comp["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 10, "kind": "completed",
             "attempt": "att-1", "worker": "w1"},
        ]
        r1 = analyze(comp)
        self.assertEqual(r1["issues"]["demo/alpha#1"]["classification"], "ambiguous_ownership")
        self.assertEqual(r1["issues"]["demo/alpha#1"]["intervention"], "reconcile_ownership")
        self.assertFalse(r1["issues"]["demo/alpha#1"]["safe_to_reclaim"])

        # Regression for B4b: expired lease with empty fresh assignments -> reconcile_ownership.
        unassigned = _empty_export(now=30, repos=("demo/alpha",))
        unassigned["leases"] = [
            {"id": "l1", "issue": "demo/alpha#2", "minute": 0, "kind": "claimed",
             "attempt": "att-2", "worker": "w2"},
            {"id": "l2", "issue": "demo/alpha#2", "minute": 5, "kind": "expired",
             "attempt": "att-2", "worker": "w2"},
        ]
        r2 = analyze(unassigned)
        self.assertEqual(r2["issues"]["demo/alpha#2"]["classification"], "ambiguous_ownership")
        self.assertEqual(r2["issues"]["demo/alpha#2"]["intervention"], "reconcile_ownership")
        self.assertFalse(r2["issues"]["demo/alpha#2"]["safe_to_reclaim"])

    def test_candidate_pr_falls_back_to_worker_when_mentions_miss(self):
        # Regression for B5.
        data = copy.deepcopy(parse_json(SAMPLE.read_text(encoding="utf-8")))
        data["prs"].append(
            {"id": "pr-b5", "repo": "demo/alpha", "pr": 99, "minute": 20, "kind": "opened",
             "issue": None, "link_strength": "missing", "worker": "worker-a2",
             "mentions": ["demo/alpha#999"]}
        )
        report = analyze(data)
        row = report["issues"]["demo/alpha#11"]
        self.assertEqual(row["classification"], "missing_pr_link")
        self.assertEqual(row["intervention"], "link_existing_pr")
        self.assertFalse(row["safe_to_reclaim"])

    def test_repo_filter_preserves_cross_repo_slot_conflict_without_leaking_metadata(self):
        # Regression for B6 and S7.
        data = _empty_export(now=40, repos=("demo/alpha", "demo/beta"))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-a", "worker": "wa", "slot": "slot-shared"},
            {"id": "a2", "issue": "demo/beta#1", "minute": 5, "kind": "assigned",
             "attempt": "att-b", "worker": "wb", "slot": "slot-shared"},
            {"id": "a2", "issue": "demo/beta#1", "minute": 5, "kind": "assigned",
             "attempt": "att-b", "worker": "wb", "slot": "slot-shared"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-a", "worker": "wa"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-a", "worker": "wa"},
            {"id": "l3", "issue": "demo/beta#1", "minute": 38, "kind": "heartbeat",
             "attempt": "att-b", "worker": "wb"},
        ]
        filtered = analyze(data, repo_filter="demo/alpha")
        row = filtered["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "ambiguous_ownership")
        self.assertEqual(row["intervention"], "reconcile_ownership")
        self.assertFalse(row["safe_to_reclaim"])
        # Zero leakage of demo/beta names or demo/beta deduplication count!
        self.assertNotIn("demo/beta", to_json(filtered))
        self.assertEqual(filtered["deduplicated_events"]["assignments"], 0)

    def test_denied_leases_or_missing_assignments_never_claim_idle_or_exact_zero(self):
        # Regression for S1 and S9.
        denied_leases = _empty_export(now=60, repos=("demo/alpha",))
        denied_leases["leases"] = None
        denied_leases["observed"]["leases"] = "denied"
        report = analyze(denied_leases)
        self.assertEqual(report["summary"]["queue_status"], "signal_degraded")
        self.assertTrue(report["summary"]["blocked_hours_is_lower_bound"])
        self.assertTrue(report["summary"]["active_blocked_hours_is_lower_bound"])
        md = to_markdown(report)
        self.assertIn("active: >=0.00h", md)

    def test_stale_signals_suppress_stale_link_existing_pr(self):
        # Regression for S2 and S9.
        data = parse_json(SAMPLE.read_text(encoding="utf-8"))
        report = analyze(data, now_override=70)
        self.assertEqual(report["issues"]["demo/beta#21"]["classification"], "signal_unknown")
        self.assertEqual(report["issues"]["demo/beta#21"]["intervention"], "refresh_signals")
        self.assertEqual(report["issues"]["demo/beta#22"]["classification"], "signal_unknown")
        self.assertEqual(report["issues"]["demo/beta#22"]["intervention"], "refresh_signals")
        self.assertIn("active: >=0.00h", to_markdown(report))

    def test_overlapping_active_and_recovered_minutes_never_double_count(self):
        # Regression for S3: recovered [5,40) + active [15,60) on same slot == 55m total (45 active, 10 recovered).
        data = _empty_export(now=60, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 10, "kind": "assigned",
             "attempt": "att-B", "worker": "w2", "slot": "slot-1"},
            {"id": "a3", "issue": "demo/alpha#1", "minute": 40, "kind": "released",
             "attempt": "att-A", "reason": "abandoned"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-A", "worker": "w1"},
            {"id": "l3", "issue": "demo/alpha#1", "minute": 10, "kind": "claimed",
             "attempt": "att-B", "worker": "w2"},
            {"id": "l4", "issue": "demo/alpha#1", "minute": 15, "kind": "expired",
             "attempt": "att-B", "worker": "w2"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["blocked_slot_minutes"], 55)
        self.assertEqual(row["active_blocked_slot_minutes"], 45)
        self.assertEqual(row["recovered_blocked_slot_minutes"], 10)
        self.assertEqual(report["summary"]["blocked_slot_minutes"], 55)
        # Raw intervals on slot-1: active [15,60)=45, orphaned A [5,40)=35, resolved overlap [10,40)=30 -> 110-55=55 deducted.
        self.assertEqual(report["summary"]["overlap_deducted_minutes"], 55)

    def test_recovered_live_stall_persists_in_historical_blocked_time(self):
        # Regression for S4: completing demo/alpha#13 at 62 turns its 17m live stall into recovered time.
        data = copy.deepcopy(parse_json(SAMPLE.read_text(encoding="utf-8")))
        data["assignments"].append(
            {"id": "as-done13", "issue": "demo/alpha#13", "minute": 62, "kind": "completed",
             "attempt": "att-a13-1"}
        )
        data["leases"].append(
            {"id": "ls-done13", "issue": "demo/alpha#13", "minute": 62, "kind": "completed",
             "attempt": "att-a13-1", "worker": "worker-a3"}
        )
        report = analyze(data)
        row = report["issues"]["demo/alpha#13"]
        self.assertEqual(row["classification"], "completed")
        self.assertEqual(row["active_blocked_slot_minutes"], 0)
        self.assertEqual(row["recovered_blocked_slot_minutes"], 17)
        self.assertEqual(row["blocked_slot_minutes"], 17)

    def test_progress_only_attempt_without_assignment_does_not_crash(self):
        # Regression for S8 (Round 1).
        data = _empty_export(now=30, repos=("demo/alpha",))
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-A", "worker": "w1"},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 10, "attempt": "att-B",
             "stage": "implementing", "kind": "edit"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "ambiguous_ownership")
        self.assertEqual(row["intervention"], "reconcile_ownership")
        self.assertFalse(row["safe_to_reclaim"])

    def test_running_build_on_superseded_attempt_prevents_reclaim(self):
        # Regression for Round 2 B1.
        data = _empty_export(now=20, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 10, "kind": "reassigned",
             "attempt": "att-B", "from_attempt": "att-A", "worker": "w2", "slot": "slot-2"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-A", "worker": "w1"},
            {"id": "l3", "issue": "demo/alpha#1", "minute": 10, "kind": "claimed",
             "attempt": "att-B", "worker": "w2"},
            {"id": "l4", "issue": "demo/alpha#1", "minute": 15, "kind": "expired",
             "attempt": "att-B", "worker": "w2"},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 4, "attempt": "att-A",
             "stage": "building", "kind": "build_started"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertTrue(row["active_build_or_check"])
        self.assertEqual(row["intervention"], "inspect_live_worker")
        self.assertFalse(row["safe_to_reclaim"])

    def test_ambiguous_attemptless_check_at_reassignment_boundary_blocks_reclaim(self):
        # Regression for Round 2 B2.
        data = _empty_export(now=20, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 10, "kind": "reassigned",
             "attempt": "att-B", "from_attempt": "att-A", "worker": "w2", "slot": "slot-2"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-A", "worker": "w1"},
            {"id": "l3", "issue": "demo/alpha#1", "minute": 10, "kind": "claimed",
             "attempt": "att-B", "worker": "w2"},
            {"id": "l4", "issue": "demo/alpha#1", "minute": 15, "kind": "expired",
             "attempt": "att-B", "worker": "w2"},
        ]
        data["checks"] = [
            {"id": "c1", "issue": "demo/alpha#1", "minute": 10, "name": "ci", "kind": "started"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertTrue(row["active_build_or_check"])
        self.assertEqual(row["intervention"], "inspect_live_worker")
        self.assertFalse(row["safe_to_reclaim"])

    def test_completed_check_on_old_revision_does_not_clear_new_revision_check(self):
        # Regression for Round 2 B3.
        data = _empty_export(now=6, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        data["checks"] = [
            {"id": "c1", "issue": "demo/alpha#1", "minute": 3, "attempt": "att-1",
             "name": "unit", "revision": "rev-new", "kind": "started"},
            {"id": "c2", "issue": "demo/alpha#1", "minute": 4, "attempt": "att-1",
             "name": "unit", "revision": "rev-old", "kind": "passed"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertTrue(row["active_build_or_check"])
        self.assertEqual(row["intervention"], "inspect_live_worker")
        self.assertFalse(row["safe_to_reclaim"])

    def test_contradictory_terminal_leases_and_lease_before_assignment_block_reclaim(self):
        # Regression for Round 2 B4: completed then expired -> conflicting, never reclaim.
        b4 = _empty_export(now=10, repos=("demo/alpha",))
        b4["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        b4["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 4, "kind": "completed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l3", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        r4 = analyze(b4)
        self.assertEqual(r4["issues"]["demo/alpha#1"]["classification"], "ambiguous_ownership")
        self.assertEqual(r4["issues"]["demo/alpha#1"]["intervention"], "reconcile_ownership")
        self.assertFalse(r4["issues"]["demo/alpha#1"]["safe_to_reclaim"])

        # Regression for Round 2 B5: lease claimed at 0 and expired at 5, assigned at 20 -> conflicting.
        b5 = _empty_export(now=21, repos=("demo/alpha",))
        b5["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 20, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        b5["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        r5 = analyze(b5)
        self.assertEqual(r5["issues"]["demo/alpha#1"]["classification"], "ambiguous_ownership")
        self.assertEqual(r5["issues"]["demo/alpha#1"]["intervention"], "reconcile_ownership")
        self.assertFalse(r5["issues"]["demo/alpha#1"]["safe_to_reclaim"])
        self.assertIsNone(r5["issues"]["demo/alpha#1"]["blocked_slot_minutes"])

    def test_cross_repo_released_assignment_with_live_lease_blocks_filtered_reclaim(self):
        # Regression for Round 2 B6.
        data = _empty_export(now=40, repos=("demo/alpha", "demo/beta"))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-a", "worker": "wa", "slot": "slot-shared"},
            {"id": "a2", "issue": "demo/beta#1", "minute": 5, "kind": "assigned",
             "attempt": "att-b", "worker": "wb", "slot": "slot-shared"},
            {"id": "a3", "issue": "demo/beta#1", "minute": 30, "kind": "released",
             "attempt": "att-b", "reason": "abandoned"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-a", "worker": "wa"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-a", "worker": "wa"},
            {"id": "l3", "issue": "demo/beta#1", "minute": 38, "kind": "heartbeat",
             "attempt": "att-b", "worker": "wb"},
        ]
        filtered = analyze(data, repo_filter="demo/alpha")
        row = filtered["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "ambiguous_ownership")
        self.assertEqual(row["intervention"], "reconcile_ownership")
        self.assertFalse(row["safe_to_reclaim"])
        self.assertNotIn("demo/beta", to_json(filtered))

    def test_completed_issue_mention_does_not_suppress_worker_pr_matching(self):
        # Regression for Round 2 B7.
        data = copy.deepcopy(parse_json(SAMPLE.read_text(encoding="utf-8")))
        data["assignments"].append(
            {"id": "as-comp12", "issue": "demo/alpha#12", "minute": 10, "kind": "completed"}
        )
        data["prs"].append(
            {"id": "pr-b7", "repo": "demo/alpha", "pr": 77, "minute": 25, "kind": "opened",
             "issue": None, "link_strength": "missing", "worker": "worker-a2",
             "mentions": ["demo/alpha#12"]}
        )
        report = analyze(data)
        self.assertEqual(report["issues"]["demo/alpha#12"]["classification"], "completed")
        self.assertEqual(report["issues"]["demo/alpha#11"]["classification"], "missing_pr_link")
        self.assertFalse(report["issues"]["demo/alpha#11"]["safe_to_reclaim"])

    def test_reclaim_requires_other_sources_observed_at_or_after_expiry(self):
        # Regression for Round 2 B9.
        data = _empty_export(now=60, repos=("demo/alpha",))
        data["observed"] = {
            "assignments": 55,
            "leases": 60,
            "progress": 55,
            "checks": 55,
            "prs": 55,
        }
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 54, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 59, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "signal_unknown")
        self.assertEqual(row["intervention"], "refresh_signals")
        self.assertFalse(row["safe_to_reclaim"])

    def test_pre_expiry_live_stall_persists_when_lease_expires(self):
        # Regression for Round 2 S2.
        base = _empty_export(now=40, repos=("demo/alpha",))
        base["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        base["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1", "expires_minute": 45},
        ]
        r40 = analyze(base)
        self.assertEqual(r40["issues"]["demo/alpha#1"]["classification"], "live_stalled")
        self.assertEqual(r40["issues"]["demo/alpha#1"]["blocked_slot_minutes"], 20)

        later = copy.deepcopy(base)
        later["now_minute"] = 50
        later["observed"] = {src: 50 for src in later["observed"]}
        r50 = analyze(later)
        self.assertEqual(r50["issues"]["demo/alpha#1"]["classification"], "orphaned_claim")
        self.assertEqual(r50["issues"]["demo/alpha#1"]["active_blocked_slot_minutes"], 30)
        self.assertEqual(r50["issues"]["demo/alpha#1"]["blocked_slot_minutes"], 30)

    def test_resolved_duplicate_ownership_persists_as_recovered_slot_minutes(self):
        # Regression for Round 2 S3.
        base = _empty_export(now=19, repos=("demo/alpha",))
        base["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 10, "kind": "assigned",
             "attempt": "att-B", "worker": "w2", "slot": "slot-2"},
        ]
        base["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1", "expires_minute": 30},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 10, "kind": "claimed",
             "attempt": "att-B", "worker": "w2", "expires_minute": 30},
        ]
        r19 = analyze(base)
        self.assertEqual(r19["issues"]["demo/alpha#1"]["active_blocked_slot_minutes"], 9)

        resolved = copy.deepcopy(base)
        resolved["now_minute"] = 20
        resolved["observed"] = {src: 20 for src in resolved["observed"]}
        resolved["assignments"].append(
            {"id": "a3", "issue": "demo/alpha#1", "minute": 20, "kind": "released",
             "attempt": "att-B", "reason": "cancelled"}
        )
        resolved["leases"].append(
            {"id": "l3", "issue": "demo/alpha#1", "minute": 20, "kind": "cancelled",
             "attempt": "att-B", "worker": "w2"}
        )
        r20 = analyze(resolved)
        self.assertEqual(r20["issues"]["demo/alpha#1"]["active_blocked_slot_minutes"], 0)
        self.assertEqual(r20["issues"]["demo/alpha#1"]["recovered_blocked_slot_minutes"], 10)
        self.assertEqual(r20["issues"]["demo/alpha#1"]["blocked_slot_minutes"], 10)

    def test_unclaimed_assignment_with_active_build_is_not_stalled_intake(self):
        # Regression for Round 2 S4.
        data = _empty_export(now=50, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 49, "attempt": "att-1",
             "stage": "building", "kind": "build_started"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "ambiguous_ownership")
        self.assertEqual(row["intervention"], "reconcile_ownership")
        self.assertFalse(row["safe_to_reclaim"])

    def test_updated_candidate_pr_refreshes_useful_work_age(self):
        # Regression for Round 2 S5.
        data = copy.deepcopy(parse_json(SAMPLE.read_text(encoding="utf-8")))
        data["prs"].append(
            {"id": "pr-upd", "repo": "demo/beta", "pr": 88, "minute": 60, "kind": "updated",
             "issue": None, "link_strength": "missing", "attempt": "att-b21-1", "worker": "worker-b3"}
        )
        report = analyze(data)
        row = report["issues"]["demo/beta#21"]
        self.assertEqual(row["classification"], "missing_pr_link")
        self.assertEqual(row["age_since_useful_work_minutes"], 2)
        self.assertEqual(row["last_useful_work_kind"], "pr_updated_unlinked")

    def test_premature_explicit_expiry_contradicting_live_deadline_blocks_reclaim(self):
        # Regression for Round 3 B1.
        data = _empty_export(now=6, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 4, "kind": "heartbeat",
             "attempt": "att-1", "worker": "w1", "expires_minute": 9},
            {"id": "l3", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "ambiguous_ownership")
        self.assertEqual(row["intervention"], "reconcile_ownership")
        self.assertFalse(row["safe_to_reclaim"])

    def test_work_at_exact_expiry_minute_suppresses_reclaim(self):
        # Regression for Round 3 B2 (progress, attributed check, and ambiguous check at expiry minute).
        base = _empty_export(now=6, repos=("demo/alpha",))
        base["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        base["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        # Progress edit at exact minute 5.
        d_prog = copy.deepcopy(base)
        d_prog["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 5, "attempt": "att-1",
             "stage": "implementing", "kind": "edit"},
        ]
        r_prog = analyze(d_prog)
        self.assertEqual(r_prog["issues"]["demo/alpha#1"]["intervention"], "inspect_live_worker")
        self.assertFalse(r_prog["issues"]["demo/alpha#1"]["safe_to_reclaim"])

        # Attributed check at exact minute 5.
        d_chk = copy.deepcopy(base)
        d_chk["checks"] = [
            {"id": "c1", "issue": "demo/alpha#1", "minute": 5, "attempt": "att-1",
             "name": "unit", "kind": "passed"},
        ]
        r_chk = analyze(d_chk)
        self.assertEqual(r_chk["issues"]["demo/alpha#1"]["intervention"], "inspect_live_worker")
        self.assertFalse(r_chk["issues"]["demo/alpha#1"]["safe_to_reclaim"])

        # Ambiguous attempt-less check at exact expiry minute 5 across two attempts.
        d_amb = copy.deepcopy(base)
        d_amb["assignments"].append(
            {"id": "a2", "issue": "demo/alpha#1", "minute": 5, "kind": "reassigned",
             "attempt": "att-2", "from_attempt": "att-1", "worker": "w2", "slot": "slot-2"}
        )
        d_amb["leases"].extend([
            {"id": "l3", "issue": "demo/alpha#1", "minute": 5, "kind": "claimed",
             "attempt": "att-2", "worker": "w2", "expires_minute": 6},
            {"id": "l4", "issue": "demo/alpha#1", "minute": 6, "kind": "expired",
             "attempt": "att-2", "worker": "w2"},
        ])
        d_amb["checks"] = [
            {"id": "c2", "issue": "demo/alpha#1", "minute": 5, "name": "unit", "kind": "passed"},
        ]
        r_amb = analyze(d_amb)
        self.assertEqual(r_amb["issues"]["demo/alpha#1"]["intervention"], "inspect_live_worker")
        self.assertFalse(r_amb["issues"]["demo/alpha#1"]["safe_to_reclaim"])

    def test_concurrent_builds_and_duplicate_checks_use_execution_counts(self):
        # Regression for Round 3 B3.
        base = _empty_export(now=6, repos=("demo/alpha",))
        base["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        base["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        # Two builds started, only one finished -> second still open!
        d_build = copy.deepcopy(base)
        d_build["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 2, "attempt": "att-1",
             "stage": "building", "kind": "build_started"},
            {"id": "p2", "issue": "demo/alpha#1", "minute": 3, "attempt": "att-1",
             "stage": "building", "kind": "build_started"},
            {"id": "p3", "issue": "demo/alpha#1", "minute": 4, "attempt": "att-1",
             "stage": "building", "kind": "build_finished", "outcome": "passed"},
        ]
        r_build = analyze(d_build)
        self.assertTrue(r_build["issues"]["demo/alpha#1"]["active_build_or_check"])
        self.assertFalse(r_build["issues"]["demo/alpha#1"]["safe_to_reclaim"])

        # Two checks started with identical name & revision, only one passed!
        d_chk = copy.deepcopy(base)
        d_chk["checks"] = [
            {"id": "c1", "issue": "demo/alpha#1", "minute": 2, "attempt": "att-1",
             "name": "unit", "revision": "rev-1", "kind": "started"},
            {"id": "c2", "issue": "demo/alpha#1", "minute": 3, "attempt": "att-1",
             "name": "unit", "revision": "rev-1", "kind": "started"},
            {"id": "c3", "issue": "demo/alpha#1", "minute": 4, "attempt": "att-1",
             "name": "unit", "revision": "rev-1", "kind": "passed"},
        ]
        r_chk = analyze(d_chk)
        self.assertTrue(r_chk["issues"]["demo/alpha#1"]["active_build_or_check"])
        self.assertFalse(r_chk["issues"]["demo/alpha#1"]["safe_to_reclaim"])

    def test_reclaim_checks_superseded_expiry_horizon_and_current_minute_snapshot(self):
        # Regression for Round 3 B4: superseded attempt A expires at 19, B expires at 15,
        # other sources observed at 16 -> lagging A's expiry horizon!
        b4 = _empty_export(now=20, repos=("demo/alpha",))
        b4["observed"] = {
            "assignments": 16, "leases": 20, "progress": 16, "checks": 16, "prs": 16,
        }
        b4["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 10, "kind": "reassigned",
             "attempt": "att-B", "from_attempt": "att-A", "worker": "w2", "slot": "slot-2"},
        ]
        b4["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1", "expires_minute": 19},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 10, "kind": "claimed",
             "attempt": "att-B", "worker": "w2"},
            {"id": "l3", "issue": "demo/alpha#1", "minute": 15, "kind": "expired",
             "attempt": "att-B", "worker": "w2"},
        ]
        r4 = analyze(b4)
        self.assertEqual(r4["issues"]["demo/alpha#1"]["classification"], "signal_unknown")
        self.assertEqual(r4["issues"]["demo/alpha#1"]["intervention"], "refresh_signals")
        self.assertFalse(r4["issues"]["demo/alpha#1"]["safe_to_reclaim"])

        # Regression for Round 3 B7: minute-6 export analyzed with now_override=7 cannot certify
        # safe_to_reclaim (a replacement could have been claimed at minute 7!).
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Leases(root)
            first = store.claim("demo/alpha#1")
            store.advance(6)  # clock=6, first expired at 5
            obs6, lease_ev6 = from_leases_db(root / "leases.sqlite", repo="demo/alpha")
            self.assertEqual(obs6, 6)
            # At minute 7, a replacement claims the issue in the live lease store.
            store.advance(1)
            replacement = store.claim("demo/alpha#1")
            self.assertIsNotNone(replacement)

            export = _empty_export(now=6, repos=("demo/alpha",))
            export["assignments"] = [
                {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
                 "attempt": first.attempt_id, "worker": f"attempt-{first.attempt_id}", "slot": "slot-1"},
            ]
            export["leases"] = lease_ev6
            # Analyzing minute-6 export at now=7 must NOT say safe_to_reclaim!
            r7 = analyze(export, now_override=7)
            self.assertEqual(r7["issues"]["demo/alpha#1"]["classification"], "signal_unknown")
            self.assertEqual(r7["issues"]["demo/alpha#1"]["intervention"], "refresh_signals")
            self.assertFalse(r7["issues"]["demo/alpha#1"]["safe_to_reclaim"])

    def test_recovered_stall_does_not_become_active_after_expiry(self):
        # Regression for Round 3 S1: stall [20,30) recovered by edit at 30, orphan [45,50) active.
        data = _empty_export(now=50, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1", "expires_minute": 45},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 30, "attempt": "att-1",
             "stage": "implementing", "kind": "edit"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "orphaned_claim")
        self.assertEqual(row["active_blocked_slot_minutes"], 5)
        self.assertEqual(row["recovered_blocked_slot_minutes"], 10)
        self.assertEqual(row["blocked_slot_minutes"], 15)

    def test_resolved_duplicate_ownership_when_earlier_assignment_closes(self):
        # Regression for Round 3 S2: release earlier attempt A at 20 while B stays open.
        data = _empty_export(now=20, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 10, "kind": "assigned",
             "attempt": "att-B", "worker": "w2", "slot": "slot-2"},
            {"id": "a3", "issue": "demo/alpha#1", "minute": 20, "kind": "released",
             "attempt": "att-A", "reason": "cancelled"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1", "expires_minute": 30},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 10, "kind": "claimed",
             "attempt": "att-B", "worker": "w2", "expires_minute": 30},
            {"id": "l3", "issue": "demo/alpha#1", "minute": 20, "kind": "cancelled",
             "attempt": "att-A", "worker": "w1"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["active_blocked_slot_minutes"], 0)
        self.assertEqual(row["recovered_blocked_slot_minutes"], 10)
        self.assertEqual(row["blocked_slot_minutes"], 10)

    def test_resolved_cross_issue_slot_conflict_persists_as_recovered(self):
        # Regression for Round 3 S3.
        base = _empty_export(now=19, repos=("demo/alpha",))
        base["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-shared"},
            {"id": "a2", "issue": "demo/alpha#2", "minute": 10, "kind": "assigned",
             "attempt": "att-2", "worker": "w2", "slot": "slot-shared"},
        ]
        base["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1", "expires_minute": 30},
            {"id": "l2", "issue": "demo/alpha#2", "minute": 10, "kind": "claimed",
             "attempt": "att-2", "worker": "w2", "expires_minute": 30},
        ]
        r19 = analyze(base)
        self.assertEqual(r19["summary"]["active_blocked_slot_minutes"], 9)

        resolved = copy.deepcopy(base)
        resolved["now_minute"] = 20
        resolved["observed"] = {src: 20 for src in resolved["observed"]}
        resolved["assignments"].append(
            {"id": "a3", "issue": "demo/alpha#2", "minute": 20, "kind": "released",
             "attempt": "att-2", "reason": "cancelled"}
        )
        resolved["leases"].append(
            {"id": "l3", "issue": "demo/alpha#2", "minute": 20, "kind": "cancelled",
             "attempt": "att-2", "worker": "w2"}
        )
        r20 = analyze(resolved)
        self.assertEqual(r20["summary"]["active_blocked_slot_minutes"], 0)
        self.assertEqual(r20["summary"]["recovered_blocked_slot_minutes"], 10)
        self.assertEqual(r20["summary"]["blocked_slot_minutes"], 10)

    def test_opening_pr_without_releasing_assignment_preserves_prior_live_stall(self):
        # Regression for Round 3 S4.
        data = copy.deepcopy(parse_json(SAMPLE.read_text(encoding="utf-8")))
        data["prs"].append(
            {"id": "pr-a13", "repo": "demo/alpha", "pr": 42, "minute": 62, "kind": "opened",
             "issue": "demo/alpha#13", "link_strength": "stated", "attempt": "att-a13-1"}
        )
        report = analyze(data)
        row = report["issues"]["demo/alpha#13"]
        self.assertEqual(row["classification"], "pr_opened")
        self.assertEqual(row["active_blocked_slot_minutes"], 0)
        self.assertEqual(row["recovered_blocked_slot_minutes"], 17)
        self.assertEqual(row["blocked_slot_minutes"], 17)

    def test_denied_checks_or_progress_surfaces_check_access_boundary_even_for_queued_issue(self):
        # Regression for Round 3 S5.
        data = _empty_export(now=60, repos=("demo/alpha",))
        data["observed"]["checks"] = "denied"
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "queued"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "signal_unknown")
        self.assertEqual(row["intervention"], "check_access_boundary")
        self.assertFalse(row["safe_to_reclaim"])

    def test_released_assignment_with_unfinished_build_is_not_stalled_intake(self):
        # Regression for Round 3 S6.
        data = _empty_export(now=30, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a0", "issue": "demo/alpha#1", "minute": 0, "kind": "queued"},
            {"id": "a1", "issue": "demo/alpha#1", "minute": 1, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 7, "kind": "released",
             "attempt": "att-1", "reason": "abandoned"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 1, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 6, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 4, "attempt": "att-1",
             "stage": "building", "kind": "build_started"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "live_stalled")
        self.assertEqual(row["intervention"], "inspect_live_worker")
        self.assertFalse(row["safe_to_reclaim"])

    def test_firm_pr_with_conflicting_attempt_owner_marks_both_ambiguous(self):
        # Regression for Round 4 B2.
        data = copy.deepcopy(parse_json(SAMPLE.read_text(encoding="utf-8")))
        data["prs"].append(
            {"id": "pr-extra", "repo": "demo/alpha", "pr": 99, "minute": 20, "kind": "opened",
             "issue": "demo/alpha#12", "link_strength": "stated", "attempt": "att-a11-1"}
        )
        report = analyze(data)
        self.assertEqual(report["issues"]["demo/alpha#11"]["classification"], "ambiguous_ownership")
        self.assertFalse(report["issues"]["demo/alpha#11"]["safe_to_reclaim"])
        self.assertEqual(report["issues"]["demo/alpha#12"]["classification"], "ambiguous_ownership")

    def test_shared_slot_with_unfinished_build_on_released_attempt_blocks_reclaim(self):
        # Regression for Round 4 B3.
        data = _empty_export(now=30, repos=("demo/alpha", "demo/beta"))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-a", "worker": "wa", "slot": "slot-s"},
            {"id": "a2", "issue": "demo/beta#1", "minute": 1, "kind": "assigned",
             "attempt": "att-b", "worker": "wb", "slot": "slot-s"},
            {"id": "a3", "issue": "demo/beta#1", "minute": 7, "kind": "released",
             "attempt": "att-b", "reason": "abandoned"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-a", "worker": "wa"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-a", "worker": "wa"},
            {"id": "l3", "issue": "demo/beta#1", "minute": 1, "kind": "claimed",
             "attempt": "att-b", "worker": "wb"},
            {"id": "l4", "issue": "demo/beta#1", "minute": 6, "kind": "expired",
             "attempt": "att-b", "worker": "wb"},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/beta#1", "minute": 4, "attempt": "att-b",
             "stage": "building", "kind": "build_started"},
        ]
        for repo_filter in (None, "demo/alpha"):
            report = analyze(data, repo_filter=repo_filter)
            row = report["issues"]["demo/alpha#1"]
            self.assertEqual(row["classification"], "ambiguous_ownership")
            self.assertEqual(row["intervention"], "reconcile_ownership")
            self.assertFalse(row["safe_to_reclaim"])
            if repo_filter == "demo/alpha":
                self.assertNotIn("demo/beta", to_json(report))

    def test_unknown_time_expiry_cannot_override_live_deadline_on_predecessor(self):
        # Regression for Round 4 B4.
        data = _empty_export(now=20, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 10, "kind": "reassigned",
             "attempt": "att-B", "from_attempt": "att-A", "worker": "w2", "slot": "slot-2"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1", "expires_minute": 30},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 20, "kind": "expired",
             "attempt": "att-A", "worker": "w1", "time_known": False},
            {"id": "l3", "issue": "demo/alpha#1", "minute": 10, "kind": "claimed",
             "attempt": "att-B", "worker": "w2"},
            {"id": "l4", "issue": "demo/alpha#1", "minute": 15, "kind": "expired",
             "attempt": "att-B", "worker": "w2"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "ambiguous_ownership")
        self.assertFalse(row["safe_to_reclaim"])

    def test_missing_progress_after_released_attempt_blocks_intake_intervention(self):
        # Regression for Round 4 S1.
        data = _empty_export(now=40, repos=("demo/alpha",))
        data["progress"] = None
        data["observed"]["progress"] = None
        data["assignments"] = [
            {"id": "a0", "issue": "demo/alpha#1", "minute": 0, "kind": "queued"},
            {"id": "a1", "issue": "demo/alpha#1", "minute": 1, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 7, "kind": "released",
             "attempt": "att-1", "reason": "abandoned"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 1, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 6, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "signal_unknown")
        self.assertEqual(row["intervention"], "refresh_signals")

    def test_unclaimed_replacement_does_not_hide_unfinished_predecessor_build(self):
        # Regression for Round 4 S2.
        data = _empty_export(now=40, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 7, "kind": "reassigned",
             "attempt": "att-B", "from_attempt": "att-A", "worker": "w2", "slot": "slot-2"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 5, "kind": "expired",
             "attempt": "att-A", "worker": "w1"},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 4, "attempt": "att-A",
             "stage": "building", "kind": "build_started"},
        ]
        report = analyze(data)
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "live_stalled")
        self.assertEqual(row["intervention"], "inspect_live_worker")
        self.assertFalse(row["safe_to_reclaim"])

    def test_prior_merge_after_reopen_does_not_hide_later_assignment(self):
        # Regression for Round 4 S3.
        data = _empty_export(now=40, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a0", "issue": "demo/alpha#1", "minute": 10, "kind": "reopened"},
            {"id": "a1", "issue": "demo/alpha#1", "minute": 20, "kind": "assigned",
             "attempt": "att-2", "worker": "w2", "slot": "slot-2"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 20, "kind": "claimed",
             "attempt": "att-2", "worker": "w2"},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 25, "kind": "expired",
             "attempt": "att-2", "worker": "w2"},
        ]
        data["prs"] = [
            {"id": "p1", "repo": "demo/alpha", "pr": 15, "minute": 15, "kind": "merged",
             "issue": "demo/alpha#1", "link_strength": "confirmed"},
        ]
        report = analyze(data)
        self.assertEqual(report["issues"]["demo/alpha#1"]["classification"], "orphaned_claim")
        self.assertNotEqual(report["summary"]["queue_status"], "idle_queue")

    def test_closed_assignment_caps_stalls_at_first_pr_and_reassignment_conflict_not_retroactive(self):
        # Regression for Round 4 S5: PR opened at 10, released at 50 -> 0 pre-PR blocked minutes.
        s5 = _empty_export(now=50, repos=("demo/alpha",))
        s5["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 50, "kind": "released",
             "attempt": "att-1", "reason": "pr_opened"},
        ]
        s5["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1", "expires_minute": 100},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 50, "kind": "completed",
             "attempt": "att-1", "worker": "w1"},
        ]
        s5["prs"] = [
            {"id": "p1", "repo": "demo/alpha", "pr": 10, "minute": 10, "kind": "opened",
             "issue": "demo/alpha#1", "link_strength": "stated", "attempt": "att-1"},
        ]
        r5 = analyze(s5)
        self.assertEqual(r5["issues"]["demo/alpha#1"]["classification"], "pr_opened")
        self.assertEqual(r5["issues"]["demo/alpha#1"]["blocked_slot_minutes"], 0)

        # Regression for Round 4 S6: A claims slot-A at 0 (expires 30), B replaces on slot-B at 10
        # (expires 30), analyze at 20 -> exactly 10 blocked slot-minutes (NOT 30!).
        s6 = _empty_export(now=20, repos=("demo/alpha",))
        s6["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-A", "worker": "w1", "slot": "slot-A"},
            {"id": "a2", "issue": "demo/alpha#1", "minute": 10, "kind": "reassigned",
             "attempt": "att-B", "from_attempt": "att-A", "worker": "w2", "slot": "slot-B"},
        ]
        s6["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-A", "worker": "w1", "expires_minute": 30},
            {"id": "l2", "issue": "demo/alpha#1", "minute": 10, "kind": "claimed",
             "attempt": "att-B", "worker": "w2", "expires_minute": 30},
        ]
        r6 = analyze(s6)
        self.assertEqual(r6["issues"]["demo/alpha#1"]["classification"], "ambiguous_ownership")
        self.assertEqual(r6["issues"]["demo/alpha#1"]["blocked_slot_minutes"], 10)
        self.assertEqual(r6["summary"]["blocked_slot_minutes"], 10)

    def test_resolved_cross_issue_conflict_retains_live_lease_duration_after_release(self):
        # Regression for Round 4 S7: issue 1 [0,21], issue 2 assigned 5, released 10, lease expires 20.
        data = _empty_export(now=21, repos=("demo/alpha",))
        data["assignments"] = [
            {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-s"},
            {"id": "a2", "issue": "demo/alpha#2", "minute": 5, "kind": "assigned",
             "attempt": "att-2", "worker": "w2", "slot": "slot-s"},
            {"id": "a3", "issue": "demo/alpha#2", "minute": 10, "kind": "released",
             "attempt": "att-2", "reason": "abandoned"},
        ]
        data["leases"] = [
            {"id": "l1", "issue": "demo/alpha#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1", "expires_minute": 30},
            {"id": "l2", "issue": "demo/alpha#2", "minute": 5, "kind": "claimed",
             "attempt": "att-2", "worker": "w2", "expires_minute": 20},
        ]
        data["progress"] = [
            {"id": "p1", "issue": "demo/alpha#1", "minute": 1, "attempt": "att-1",
             "stage": "implementing", "kind": "edit"},
        ]
        report = analyze(data)
        self.assertEqual(report["summary"]["recovered_blocked_slot_minutes"], 15)
        self.assertEqual(report["summary"]["blocked_slot_minutes"], 15)

    def test_status_ping_stage_cannot_mask_stalled_worker(self):
        # Regression for Round 4 S8.
        data = copy.deepcopy(parse_json(SAMPLE.read_text(encoding="utf-8")))
        for ev in data["progress"]:
            if ev["id"] == "pg-7":
                ev["stage"] = "building"
        report = analyze(data)
        row = report["issues"]["demo/alpha#13"]
        self.assertEqual(row["stage"], "preparing_pr")
        self.assertEqual(row["classification"], "live_stalled")
        self.assertEqual(row["intervention"], "inspect_live_worker")

    def test_markdown_shows_revalidation_guidance_and_degraded_empty_repo_intervention(self):
        # Regression for Round 4 S10.
        md_default = to_markdown(analyze(parse_json(SAMPLE.read_text(encoding="utf-8"))))
        self.assertIn("Revalidate lease state atomically", md_default)

        denied = _empty_export(now=60, repos=("demo/alpha",))
        denied["leases"] = None
        denied["observed"]["leases"] = "denied"
        md_denied = to_markdown(analyze(denied))
        self.assertIn("`check_access_boundary`", md_denied)
        self.assertNotIn("No intervention needed.", md_denied)


class AdapterIntegrationTests(unittest.TestCase):
    def test_from_leases_db_isolated_home_read_only(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Leases(root)
            live = store.claim("demo/alpha#1")
            dead = store.claim("demo/alpha#2")
            store.advance(3)
            self.assertTrue(store.heartbeat(live.attempt_id))
            store.advance(3)  # clock=6: dead expired at 5, live expires at 8.
            self.assertTrue(store.heartbeat(live.attempt_id))  # live expires at 11.

            obs_min, lease_events = from_leases_db(root / "leases.sqlite", repo="demo/alpha")
            self.assertEqual(obs_min, 6)

            export = _empty_export(now=6, repos=("demo/alpha",))
            export["assignments"] = [
                {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
                 "attempt": live.attempt_id, "worker": f"attempt-{live.attempt_id}", "slot": "slot-1"},
                {"id": "a2", "issue": "demo/alpha#2", "minute": 0, "kind": "assigned",
                 "attempt": dead.attempt_id, "worker": f"attempt-{dead.attempt_id}", "slot": "slot-2"},
            ]
            export["leases"] = lease_events
            report = analyze(export)
            self.assertEqual(report["issues"]["demo/alpha#1"]["classification"], "healthy_active")
            self.assertFalse(report["issues"]["demo/alpha#1"]["safe_to_reclaim"])
            self.assertEqual(report["issues"]["demo/alpha#2"]["classification"], "orphaned_claim")
            self.assertTrue(report["issues"]["demo/alpha#2"]["safe_to_reclaim"])

    def test_from_leases_db_renewed_lease_without_progress_does_not_reset_age(self):
        # Regression for S5: renewing a lease through minute 60 must not invent a minute-60 claim.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Leases(root)
            live = store.claim("demo/alpha#1")
            for _ in range(15):
                store.advance(4)
                self.assertTrue(store.heartbeat(live.attempt_id))
            store.advance(2)  # clock = 62, expires = 65 (still active!)
            obs_min, lease_events = from_leases_db(root / "leases.sqlite", repo="demo/alpha")
            self.assertEqual(obs_min, 62)

            export = _empty_export(now=62, repos=("demo/alpha",))
            export["assignments"] = [
                {"id": "a1", "issue": "demo/alpha#1", "minute": 0, "kind": "assigned",
                 "attempt": live.attempt_id, "worker": f"attempt-{live.attempt_id}", "slot": "slot-1"},
            ]
            export["leases"] = lease_events
            report = analyze(export)
            row = report["issues"]["demo/alpha#1"]
            self.assertEqual(row["age_since_useful_work_minutes"], 62)
            self.assertEqual(row["classification"], "live_stalled")
            self.assertEqual(row["intervention"], "inspect_live_worker")
            self.assertFalse(row["safe_to_reclaim"])

    def test_from_github_snapshot_surfaces_uncertain_link_and_preserves_age(self):
        # Synthetic snapshot in integrations.github.outcomes.reconstruct format.
        snapshot = {
            "": {"complete": True, "items": {"default_branch": "main"}},
            "issues": {
                "complete": True,
                "items": {
                    "8": {"number": 8, "state": "open", "state_reason": None},
                    "10": {"number": 10, "state": "open", "state_reason": None},
                },
            },
            "issues/events": {"complete": True, "items": {}},
            "pulls": {
                "complete": True,
                "items": {
                    "20": {
                        "number": 20, "state": "open", "base": "main", "head": "head-20",
                        "created_at": "2026-01-09T00:00:00Z", "merged_at": None,
                        "merge_commit": None, "closes": [8], "mentions": [], "replaces": [],
                    },
                    "22": {
                        "number": 22, "state": "open", "base": "main", "head": "head-22",
                        "created_at": "2026-01-09T00:00:00Z", "merged_at": None,
                        "merge_commit": None, "closes": [], "mentions": [10], "replaces": [],
                    },
                },
            },
            "pulls/20/commits": {"complete": True, "items": {"head-20": {}}},
            "pulls/22/commits": {"complete": True, "items": {"head-22": {}}},
            "commits": {"complete": True, "items": {"root": {}}},
            "commits/head-20/check-runs": {
                "complete": True,
                "items": {
                    "911": {
                        "id": 911, "suite": 711, "name": "tests", "revision": "head-20",
                        "status": "completed", "conclusion": "success",
                    },
                },
            },
            "commits/head-22/check-runs": {
                "complete": True,
                "items": {
                    "914": {
                        "id": 914, "suite": 714, "name": "tests", "revision": "head-22",
                        "status": "completed", "conclusion": "success",
                    },
                },
            },
        }

        # Regression for S6: polling unchanged snapshot at 30 and 60 must not reset age to 0.
        for poll_minute in (30, 60):
            gh = from_github_snapshot(snapshot, "example/widgets", poll_minute)
            self.assertTrue(gh["prs_complete"])
            self.assertTrue(gh["checks_complete"])
            export = _empty_export(now=poll_minute, repos=("example/widgets",))
            export["assignments"] = [
                {"id": "a10", "issue": "example/widgets#10", "minute": 0, "kind": "assigned",
                 "attempt": "att-10", "worker": "w1", "slot": "slot-1"},
                {"id": "a8", "issue": "example/widgets#8", "minute": 0, "kind": "assigned",
                 "attempt": "att-8", "worker": "w2", "slot": "slot-2"},
            ]
            export["leases"] = [
                {"id": "l10", "issue": "example/widgets#10", "minute": 0, "kind": "claimed",
                 "attempt": "att-10", "worker": "w1"},
                {"id": "l10e", "issue": "example/widgets#10", "minute": 5, "kind": "expired",
                 "attempt": "att-10", "worker": "w1"},
                {"id": "l8", "issue": "example/widgets#8", "minute": poll_minute - 2,
                 "kind": "heartbeat", "attempt": "att-8", "worker": "w2"},
            ]
            export["prs"] = gh["prs"]
            export["checks"] = gh["checks"]
            export["observed"]["prs"] = gh["observed_prs"]
            export["observed"]["checks"] = gh["observed_checks"]

            report = analyze(export)
            row10 = report["issues"]["example/widgets#10"]
            self.assertEqual(row10["classification"], "missing_pr_link")
            self.assertEqual(row10["intervention"], "link_existing_pr")
            self.assertFalse(row10["safe_to_reclaim"])
            self.assertEqual(row10["age_since_useful_work_minutes"], poll_minute)
            self.assertEqual(report["issues"]["example/widgets#8"]["classification"], "pr_opened")

    def test_from_github_snapshot_incomplete_pulls_or_checks_never_become_empty(self):
        # Regression for B7: incomplete pulls must return None (not []) and prevent reclaim.
        incomplete_pulls = {
            "": {"complete": True, "items": {"default_branch": "main"}},
            "issues": {"complete": True, "items": {"1": {"number": 1, "state": "open", "state_reason": None}}},
            "issues/events": {"complete": True, "items": {}},
            "pulls": {"complete": False, "items": {}},
            "commits": {"complete": True, "items": {"root": {}}},
        }
        gh = from_github_snapshot(incomplete_pulls, "example/widgets", 30)
        self.assertFalse(gh["prs_complete"])
        self.assertIsNone(gh["prs"])
        self.assertIsNone(gh["observed_prs"])
        self.assertIn("pulls", gh["incomplete_sources"])

        export = _empty_export(now=30, repos=("example/widgets",))
        export["assignments"] = [
            {"id": "a1", "issue": "example/widgets#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
        ]
        export["leases"] = [
            {"id": "l1", "issue": "example/widgets#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "example/widgets#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
        ]
        export["prs"] = gh["prs"]
        export["checks"] = gh["checks"]
        export["observed"]["prs"] = gh["observed_prs"]
        export["observed"]["checks"] = gh["observed_checks"]
        report = analyze(export)
        self.assertEqual(report["issues"]["example/widgets#1"]["classification"], "signal_unknown")
        self.assertFalse(report["issues"]["example/widgets#1"]["safe_to_reclaim"])

        # Also test unknown check verdict (missing check-runs entry) -> checks_complete = False.
        unknown_checks = {
            "": {"complete": True, "items": {"default_branch": "main"}},
            "issues": {"complete": True, "items": {"1": {"number": 1, "state": "open", "state_reason": None}}},
            "issues/events": {"complete": True, "items": {}},
            "pulls": {
                "complete": True,
                "items": {
                    "9": {
                        "number": 9, "state": "open", "base": "main", "head": "head-9",
                        "created_at": "2026-01-09T00:00:00Z", "merged_at": None,
                        "merge_commit": None, "closes": [1], "mentions": [], "replaces": [],
                    },
                },
            },
            "pulls/9/commits": {"complete": True, "items": {"head-9": {}}},
            "commits": {"complete": True, "items": {"root": {}}},
        }
        gh_chk = from_github_snapshot(unknown_checks, "example/widgets", 30)
        self.assertTrue(gh_chk["prs_complete"])
        self.assertFalse(gh_chk["checks_complete"])
        self.assertIsNone(gh_chk["checks"])
        self.assertIsNone(gh_chk["observed_checks"])

    def test_adapters_compose_end_to_end_without_false_mismatches(self):
        # Regression for S10: scorecard + leases DB + github snapshot compose cleanly with defaults.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Leases(root)
            a1 = store.claim("demo/alpha#1")
            a2 = store.claim("demo/alpha#2")
            store.advance(3)
            self.assertTrue(store.heartbeat(a1.attempt_id))
            store.advance(3)  # clock=6: a2 expired at 5, a1 active until 8.

            sc_events = [
                {"id": "e1", "issue": "demo/alpha#1", "minute": 0, "kind": "started", "attempt": a1.attempt_id},
                {"id": "e2", "issue": "demo/alpha#2", "minute": 0, "kind": "started", "attempt": a2.attempt_id},
            ]
            assignments, sc_checks = from_scorecard_events(sc_events, repo="demo/alpha")
            obs_leases, lease_events = from_leases_db(root / "leases.sqlite", repo="demo/alpha")
            gh_snap = {
                "": {"complete": True, "items": {"default_branch": "main"}},
                "issues": {"complete": True, "items": {}},
                "issues/events": {"complete": True, "items": {}},
                "pulls": {"complete": True, "items": {}},
                "commits": {"complete": True, "items": {"root": {}}},
            }
            gh = from_github_snapshot(gh_snap, "demo/alpha", obs_leases)

            export = _empty_export(now=obs_leases, repos=("demo/alpha",))
            export["assignments"] = assignments
            export["leases"] = lease_events
            export["checks"] = sc_checks + gh["checks"]
            export["prs"] = gh["prs"]
            report = analyze(export)
            # Zero false worker mismatches or false shared-slot collisions!
            self.assertEqual(report["issues"]["demo/alpha#1"]["classification"], "healthy_active")
            self.assertEqual(report["issues"]["demo/alpha#2"]["classification"], "orphaned_claim")
            self.assertTrue(report["issues"]["demo/alpha#2"]["safe_to_reclaim"])

    def test_from_github_snapshot_unidentified_link_and_closed_pr_time(self):
        # Regression for Round 2 B8 and S9.
        snapshot = {
            "": {"complete": True, "items": {"default_branch": "main"}},
            "issues": {
                "complete": True,
                "items": {
                    "1": {"number": 1, "state": "open", "state_reason": None},
                    "2": {"number": 2, "state": "open", "state_reason": None},
                },
            },
            "issues/events": {
                "complete": True,
                "items": {
                    "1": {"event": "connected", "issue": 1, "at": "2026-01-09T00:10:00Z", "commit": None},
                },
            },
            "pulls": {
                "complete": True,
                "items": {
                    "5": {
                        "number": 5, "state": "open", "base": "main", "head": "head-5",
                        "created_at": "2026-01-09T00:10:00Z", "merged_at": None,
                        "merge_commit": None, "closes": [], "mentions": [], "replaces": [],
                    },
                    "6": {
                        "number": 6, "state": "closed", "base": "main", "head": "head-6",
                        "created_at": "2026-01-09T00:10:00Z", "merged_at": None,
                        "merge_commit": None, "closes": [2], "mentions": [], "replaces": [],
                    },
                },
            },
            "pulls/5/commits": {"complete": True, "items": {"head-5": {}}},
            "pulls/6/commits": {"complete": True, "items": {"head-6": {}}},
            "commits": {"complete": True, "items": {"root": {}}},
            "commits/head-5/check-runs": {"complete": True, "items": {}},
            "commits/head-6/check-runs": {"complete": True, "items": {}},
        }
        gh = from_github_snapshot(snapshot, "example/widgets", 50, epoch_iso="2026-01-09T00:00:00Z")
        self.assertIn("example/widgets#1", gh["unidentified_links"])

        export = _empty_export(now=50, repos=("example/widgets",))
        export["assignments"] = [
            {"id": "a1", "issue": "example/widgets#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
            {"id": "a2", "issue": "example/widgets#2", "minute": 0, "kind": "assigned",
             "attempt": "att-2", "worker": "w2", "slot": "slot-2"},
        ]
        export["leases"] = [
            {"id": "l1", "issue": "example/widgets#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l2", "issue": "example/widgets#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l3", "issue": "example/widgets#2", "minute": 0, "kind": "claimed",
             "attempt": "att-2", "worker": "w2"},
            {"id": "l4", "issue": "example/widgets#2", "minute": 5, "kind": "expired",
             "attempt": "att-2", "worker": "w2"},
        ]
        export["prs"] = gh["prs"]
        export["checks"] = gh["checks"]
        report = analyze(export)
        # B8: unidentified GitHub link prevents reclaim on #1!
        self.assertEqual(report["issues"]["example/widgets#1"]["classification"], "missing_pr_link")
        self.assertFalse(report["issues"]["example/widgets#1"]["safe_to_reclaim"])
        # S9: closed PR #6 must NOT receive created_at (10) as closed_at!
        self.assertEqual(report["issues"]["example/widgets#2"]["closed_prs"], [{"pr": 6, "closed_at": None}])

    def test_from_leases_db_consistent_read_transaction_and_unknown_completed_time(self):
        # Regression for Round 2 S6 (consistent snapshot under concurrent advance) and S7 (no synthetic stall).
        import sqlite3
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Leases(root)
            a1 = store.claim("demo/alpha#1")
            store.advance(4)  # clock=4, a1 still active (expires at 5).

            # Enable WAL mode so a concurrent writer can advance while a read transaction is open.
            with sqlite3.connect(root / "leases.sqlite") as conn:
                conn.execute("PRAGMA journal_mode=WAL")

            def concurrent_advance():
                store.advance(1)  # clock -> 5, a1 -> expired on disk!

            obs_min, lease_events = from_leases_db(
                root / "leases.sqlite", repo="demo/alpha", _after_clock_hook=concurrent_advance
            )
            # Because clock and attempts were read inside one read transaction, we see the
            # consistent minute-4 snapshot where a1 is still active (no expired event at minute 4!).
            self.assertEqual(obs_min, 4)
            self.assertEqual([e["kind"] for e in lease_events], ["heartbeat"])

            # S7: worker completes at minute 2, clock advances to 60 -> no synthetic live stall!
            root2 = Path(tmp) / "s7"
            root2.mkdir()
            store2 = Leases(root2)
            a2 = store2.claim("demo/alpha#2")
            store2.advance(2)
            self.assertTrue(store2.complete(a2.attempt_id))
            store2.advance(58)  # clock=60
            obs2, ev2 = from_leases_db(root2 / "leases.sqlite", repo="demo/alpha")
            self.assertEqual(obs2, 60)
            comp_ev = [e for e in ev2 if e["kind"] == "completed"][0]
            self.assertFalse(comp_ev["time_known"])

            export = _empty_export(now=60, repos=("demo/alpha",))
            export["assignments"] = [
                {"id": "as1", "issue": "demo/alpha#2", "minute": 0, "kind": "assigned",
                 "attempt": a2.attempt_id, "worker": f"attempt-{a2.attempt_id}", "slot": "slot-2"},
                {"id": "as2", "issue": "demo/alpha#2", "minute": 60, "kind": "completed",
                 "attempt": a2.attempt_id},
            ]
            export["leases"] = ev2
            report = analyze(export)
            self.assertEqual(report["issues"]["demo/alpha#2"]["recovered_blocked_slot_minutes"], 0)

    def test_from_scorecard_events_preserves_reopened_issue(self):
        # Regression for Round 2 S8.
        sc_events = [
            {"id": "e1", "issue": "demo/alpha#1", "minute": 0, "kind": "started", "attempt": "att-1"},
            {"id": "e2", "issue": "demo/alpha#1", "minute": 4, "kind": "landed", "change": "pr-1"},
            {"id": "e3", "issue": "demo/alpha#1", "minute": 5, "kind": "accepted", "changes": ["pr-1"]},
            {"id": "e4", "issue": "demo/alpha#1", "minute": 10, "kind": "reopened"},
        ]
        assignments, checks = from_scorecard_events(sc_events, repo="demo/alpha")
        self.assertFalse(any(e["kind"] == "completed" for e in assignments))
        export = _empty_export(now=35, repos=("demo/alpha",))
        export["assignments"] = assignments
        export["checks"] = checks
        report = analyze(export)
        self.assertNotEqual(report["issues"]["demo/alpha#1"]["classification"], "completed")
        self.assertNotEqual(report["summary"]["queue_status"], "idle_queue")

    def test_healthy_quiet_build_executable_replay_through_leases(self):
        # Regression for Round 2 S10: execute a 47-minute quiet build through workers.leases.Leases.
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Leases(root)
            store.advance(2)
            att = store.claim("demo/alpha#10")
            # Heartbeat every 4 minutes through minute 62 (never lapsing 5m TTL).
            for target in range(6, 63, 4):
                store.advance(target - (target - 4))
                self.assertTrue(store.heartbeat(att.attempt_id))
            obs_min, lease_events = from_leases_db(root / "leases.sqlite", repo="demo/alpha")
            self.assertEqual(obs_min, 62)

            export = _empty_export(now=62, repos=("demo/alpha",))
            export["assignments"] = [
                {"id": "a1", "issue": "demo/alpha#10", "minute": 2, "kind": "assigned",
                 "attempt": att.attempt_id, "worker": f"attempt-{att.attempt_id}", "slot": "slot-a1"},
            ]
            export["leases"] = lease_events
            export["progress"] = [
                {"id": "p1", "issue": "demo/alpha#10", "minute": 15, "attempt": att.attempt_id,
                 "stage": "building", "kind": "build_started"},
            ]
            export["checks"] = [
                {"id": "c1", "issue": "demo/alpha#10", "minute": 15, "attempt": att.attempt_id,
                 "name": "local-build", "kind": "started"},
            ]
            report = analyze(export)
            row = report["issues"]["demo/alpha#10"]
            self.assertEqual(row["classification"], "healthy_long_build")
            self.assertEqual(row["age_since_useful_work_minutes"], 47)
            self.assertEqual(row["intervention"], "none")
            self.assertFalse(row["safe_to_reclaim"])
            self.assertEqual(row["blocked_slot_minutes"], 0)

    def test_github_mixed_associations_pending_check_with_failure_and_reopened_issue(self):
        # Regressions for Round 3 B5, B6, and S7.
        snapshot = {
            "": {"complete": True, "items": {"default_branch": "main"}},
            "issues": {
                "complete": True,
                "items": {
                    "1": {"number": 1, "state": "open", "state_reason": None},
                    "2": {"number": 2, "state": "open", "state_reason": None},
                    "3": {"number": 3, "state": "open", "state_reason": None},
                    "4": {"number": 4, "state": "open", "state_reason": "reopened"},
                },
            },
            "issues/events": {
                "complete": True,
                "items": {
                    "1": {"event": "closed", "issue": 4, "at": "2026-01-09T00:05:00Z", "commit": "merge-14"},
                    "2": {"event": "reopened", "issue": 4, "at": "2026-01-09T00:10:00Z", "commit": None},
                },
            },
            "pulls": {
                "complete": True,
                "items": {
                    # B5: PR #11 closes #1 AND mentions #2.
                    "11": {
                        "number": 11, "state": "open", "base": "main", "head": "head-11",
                        "created_at": "2026-01-09T00:10:00Z", "merged_at": None,
                        "merge_commit": None, "closes": [1], "mentions": [2], "replaces": [],
                    },
                    # B6: closed PR #12 for #3 has one failed check AND one still-running check.
                    "12": {
                        "number": 12, "state": "closed", "base": "main", "head": "head-12",
                        "created_at": "2026-01-09T00:05:00Z", "merged_at": None,
                        "merge_commit": None, "closes": [3], "mentions": [], "replaces": [],
                    },
                    # S7: merged PR #14 closed #4 at minute 5, before #4 reopened at minute 10.
                    "14": {
                        "number": 14, "state": "merged", "base": "main", "head": "head-14",
                        "created_at": "2026-01-09T00:01:00Z", "merged_at": "2026-01-09T00:05:00Z",
                        "merge_commit": "merge-14", "closes": [4], "mentions": [], "replaces": [],
                    },
                },
            },
            "pulls/11/commits": {"complete": True, "items": {"head-11": {}}},
            "pulls/12/commits": {"complete": True, "items": {"head-12": {}}},
            "pulls/14/commits": {"complete": True, "items": {"head-14": {}}},
            "commits": {"complete": True, "items": {"root": {}, "merge-14": {}}},
            "commits/head-11/check-runs": {"complete": True, "items": {}},
            "commits/head-12/check-runs": {
                "complete": True,
                "items": {
                    "1": {"id": 1, "suite": 1, "name": "lint", "revision": "head-12",
                          "status": "completed", "conclusion": "failure"},
                    "2": {"id": 2, "suite": 1, "name": "tests", "revision": "head-12",
                          "status": "in_progress", "conclusion": None},
                },
            },
            "commits/head-14/check-runs": {"complete": True, "items": {}},
        }
        gh = from_github_snapshot(snapshot, "example/widgets", 40, epoch_iso="2026-01-09T00:00:00Z")
        self.assertIn("example/widgets#4", gh["reopened_issues"])

        export = _empty_export(now=40, repos=("example/widgets",))
        export["assignments"] = [
            {"id": "a2", "issue": "example/widgets#2", "minute": 0, "kind": "assigned",
             "attempt": "att-2", "worker": "w2", "slot": "slot-2"},
            {"id": "a3", "issue": "example/widgets#3", "minute": 0, "kind": "assigned",
             "attempt": "att-3", "worker": "w3", "slot": "slot-3"},
            {"id": "a4r", "issue": "example/widgets#4", "minute": 10, "kind": "reopened"},
            {"id": "a4", "issue": "example/widgets#4", "minute": 12, "kind": "assigned",
             "attempt": "att-4", "worker": "w4", "slot": "slot-4"},
        ]
        export["leases"] = [
            {"id": "l2", "issue": "example/widgets#2", "minute": 0, "kind": "claimed",
             "attempt": "att-2", "worker": "w2"},
            {"id": "l2e", "issue": "example/widgets#2", "minute": 5, "kind": "expired",
             "attempt": "att-2", "worker": "w2"},
            {"id": "l3", "issue": "example/widgets#3", "minute": 0, "kind": "claimed",
             "attempt": "att-3", "worker": "w3"},
            {"id": "l3e", "issue": "example/widgets#3", "minute": 5, "kind": "expired",
             "attempt": "att-3", "worker": "w3"},
            {"id": "l4", "issue": "example/widgets#4", "minute": 12, "kind": "claimed",
             "attempt": "att-4", "worker": "w4"},
            {"id": "l4e", "issue": "example/widgets#4", "minute": 17, "kind": "expired",
             "attempt": "att-4", "worker": "w4"},
        ]
        export["prs"] = gh["prs"]
        export["checks"] = gh["checks"]
        report = analyze(export)

        # B5: #1 is pr_opened, AND #2 keeps its uncertain mention -> missing_pr_link (NOT reclaimable).
        self.assertEqual(report["issues"]["example/widgets#1"]["classification"], "pr_opened")
        self.assertEqual(report["issues"]["example/widgets#2"]["classification"], "missing_pr_link")
        self.assertFalse(report["issues"]["example/widgets#2"]["safe_to_reclaim"])

        # B6: #3 has a pending check alongside a failed check on closed PR #12 -> inspect, NOT reclaimable!
        self.assertTrue(report["issues"]["example/widgets#3"]["active_build_or_check"])
        self.assertEqual(report["issues"]["example/widgets#3"]["intervention"], "inspect_live_worker")
        self.assertFalse(report["issues"]["example/widgets#3"]["safe_to_reclaim"])

        # S7: #4 was reopened after PR #14 merged -> NOT hidden as pr_opened; surfaces orphaned_claim!
        self.assertEqual(report["issues"]["example/widgets#4"]["classification"], "orphaned_claim")

    def test_from_scorecard_events_handles_stopped_without_started_end_to_end(self):
        # Regressions for Round 3 S8, Round 4 S4 (with queued), and Round 4 S9 (one-shot iterator).
        for sc_events in (
            [{"id": "e1", "issue": "demo/alpha#1", "minute": 10, "kind": "stopped", "attempt": "att-missing"}],
            [
                {"id": "e1", "issue": "demo/alpha#1", "minute": 0, "kind": "queued"},
                {"id": "e2", "issue": "demo/alpha#1", "minute": 10, "kind": "stopped", "attempt": "a1"},
            ],
        ):
            assignments, checks = from_scorecard_events(iter(sc_events), repo="demo/alpha")
            self.assertTrue(assignments)
            export = _empty_export(now=40, repos=("demo/alpha",))
            export["assignments"] = assignments
            export["checks"] = checks
            report = analyze(export)
            row = report["issues"]["demo/alpha#1"]
            self.assertEqual(row["classification"], "signal_unknown")
            self.assertEqual(row["intervention"], "refresh_signals")
            self.assertFalse(row["safe_to_reclaim"])

    def test_github_concurrent_suites_and_unresolved_references_suppress_reclaim(self):
        # Regressions for Round 4 B1 (suite-scoped check names) and B5 (unresolved_references).
        snapshot = {
            "": {"complete": True, "items": {"default_branch": "main"}},
            "issues": {
                "complete": True,
                "items": {
                    "3": {"number": 3, "state": "open", "state_reason": None},
                },
            },
            "issues/events": {"complete": True, "items": {}},
            "pulls": {
                "complete": True,
                "items": {
                    # B1: closed PR #12 for #3 has suite 1 'tests' running AND suite 2 'tests' passed.
                    "12": {
                        "number": 12, "state": "closed", "base": "main", "head": "head-12",
                        "created_at": "2026-01-09T00:05:00Z", "merged_at": None,
                        "merge_commit": None, "closes": [3], "mentions": [], "replaces": [],
                    },
                    # B5: open PR #9 closes #1 which is absent from GitHub issues list (unresolved_references).
                    "9": {
                        "number": 9, "state": "open", "base": "main", "head": "head-9",
                        "created_at": "2026-01-09T00:05:00Z", "merged_at": None,
                        "merge_commit": None, "closes": [1], "mentions": [], "replaces": [],
                    },
                },
            },
            "pulls/12/commits": {"complete": True, "items": {"head-12": {}}},
            "pulls/9/commits": {"complete": True, "items": {"head-9": {}}},
            "commits": {"complete": True, "items": {"root": {}}},
            "commits/head-12/check-runs": {
                "complete": True,
                "items": {
                    "1": {"id": 1, "suite": 1, "name": "tests", "revision": "head-12",
                          "status": "in_progress", "conclusion": None},
                    "2": {"id": 2, "suite": 2, "name": "tests", "revision": "head-12",
                          "status": "completed", "conclusion": "success"},
                },
            },
            "commits/head-9/check-runs": {"complete": True, "items": {}},
        }
        gh = from_github_snapshot(snapshot, "example/widgets", 30)
        self.assertEqual(gh["unresolved_references"][9], ["example/widgets#1"])

        export = _empty_export(now=30, repos=("example/widgets",))
        export["assignments"] = [
            {"id": "a1", "issue": "example/widgets#1", "minute": 0, "kind": "assigned",
             "attempt": "att-1", "worker": "w1", "slot": "slot-1"},
            {"id": "a3", "issue": "example/widgets#3", "minute": 0, "kind": "assigned",
             "attempt": "att-3", "worker": "w3", "slot": "slot-3"},
        ]
        export["leases"] = [
            {"id": "l1", "issue": "example/widgets#1", "minute": 0, "kind": "claimed",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l1e", "issue": "example/widgets#1", "minute": 5, "kind": "expired",
             "attempt": "att-1", "worker": "w1"},
            {"id": "l3", "issue": "example/widgets#3", "minute": 0, "kind": "claimed",
             "attempt": "att-3", "worker": "w3"},
            {"id": "l3e", "issue": "example/widgets#3", "minute": 5, "kind": "expired",
             "attempt": "att-3", "worker": "w3"},
        ]
        export["prs"] = gh["prs"]
        export["checks"] = gh["checks"]
        report = analyze(export)

        # B1: suite 1 running check was NOT cancelled by suite 2 passed check!
        self.assertTrue(report["issues"]["example/widgets#3"]["active_build_or_check"])
        self.assertEqual(report["issues"]["example/widgets#3"]["intervention"], "inspect_live_worker")
        self.assertFalse(report["issues"]["example/widgets#3"]["safe_to_reclaim"])

        # B5: unresolved reference #1 on PR #9 protects #1 from reclaim!
        self.assertEqual(report["issues"]["example/widgets#1"]["classification"], "missing_pr_link")
        self.assertEqual(report["issues"]["example/widgets#1"]["intervention"], "link_existing_pr")
        self.assertFalse(report["issues"]["example/widgets#1"]["safe_to_reclaim"])

    def test_from_scorecard_events_alone_shows_missing_lease_signal(self):
        sc_events = [
            {"id": "e1", "issue": "demo/alpha#1", "minute": 0, "kind": "queued"},
            {"id": "e2", "issue": "demo/alpha#1", "minute": 2, "kind": "started", "attempt": "a1"},
        ]
        assignments, checks = from_scorecard_events(sc_events, repo="demo/alpha")
        export = {
            "version": 1,
            "now_minute": 40,
            "repos": ["demo/alpha"],
            "observed": {
                "assignments": 40,
                "leases": None,
                "progress": None,
                "checks": 40,
                "prs": None,
            },
            "assignments": assignments,
            "leases": None,
            "progress": None,
            "checks": checks,
            "prs": None,
        }
        report = analyze(export)
        # Scorecard events alone lack leases, progress and PRs -> explicit signal_unknown!
        row = report["issues"]["demo/alpha#1"]
        self.assertEqual(row["classification"], "signal_unknown")
        self.assertEqual(row["intervention"], "refresh_signals")
        self.assertFalse(row["safe_to_reclaim"])


class ReclaimAndHistoryTests(unittest.TestCase):
    issue = "demo/alpha#1"

    def _claim(self, data, attempt, start, expiry, *, issue=None, slot=None, replace=False):
        owner = {"issue": issue or self.issue, "attempt": attempt, "worker": "w-" + attempt}
        data["assignments"].append({
            **owner, "id": "a-" + attempt, "minute": start, "slot": slot or "slot-" + attempt,
            "kind": "reassigned" if replace else "assigned",
        })
        data["leases"].append({
            **owner, "id": "l-" + attempt, "minute": start, "kind": "claimed",
            "expires_minute": expiry,
        })

    def _snapshot(self, merged):
        pull = {
            "number": 7, "state": "merged" if merged else "closed", "head": "head-7",
            "base": "main", "created_at": "2026-01-01T00:10:00Z",
            "merged_at": "2026-01-01T00:50:00Z" if merged else None,
            "merge_commit": "merge-7" if merged else None,
            "closes": [1], "mentions": [], "replaces": [],
        }
        return {
            "": {"complete": True, "items": {"default_branch": "main"}},
            "issues": {"complete": True, "items": {
                "1": {"number": 1, "state": "closed" if merged else "open", "state_reason": None},
            }},
            "issues/events": {"complete": True, "items": {}},
            "pulls": {"complete": True, "items": {"7": pull}},
            "pulls/7/commits": {"complete": True, "items": {"head-7": {}}},
            "commits": {"complete": True, "items": {"merge-7": {}}},
            "commits/head-7/check-runs": {"complete": True, "items": {}},
        }

    def test_distinct_check_names_in_one_suite_keep_running_check(self):
        for running, passed in [("tests", "tests_"), ("a b", "a_b"), ("a b", "a!b")]:
            with self.subTest(running=running, passed=passed):
                snapshot = self._snapshot(merged=False)
                snapshot["commits/head-7/check-runs"]["items"] = {
                    "1": {"id": 1, "suite": 1, "name": running, "revision": "head-7",
                          "status": "in_progress", "conclusion": None},
                    "2": {"id": 2, "suite": 1, "name": passed, "revision": "head-7",
                          "status": "completed", "conclusion": "success"},
                }
                gh = from_github_snapshot(snapshot, "demo/alpha", 20)
                data = _empty_export(now=20)
                self._claim(data, "A", 0, 5)
                data["checks"], data["prs"] = gh["checks"], gh["prs"]
                row = analyze(data)["issues"][self.issue]
                self.assertTrue(row["active_build_or_check"])
                self.assertFalse(row["safe_to_reclaim"])

    def test_firm_attempt_conflict_preserves_third_issue_mention(self):
        data = _empty_export()
        self._claim(data, "A", 0, 5)
        self._claim(data, "B", 0, 5, issue="demo/alpha#2")
        data["prs"] = [
            {"id": "p", "repo": "demo/alpha", "pr": 7, "kind": "opened", "minute": 4,
             "issue": "demo/alpha#3", "attempt": "B", "mentions": [self.issue]},
        ]
        rows = analyze(data)["issues"]
        self.assertFalse(rows[self.issue]["safe_to_reclaim"])
        self.assertEqual(rows[self.issue]["candidate_prs"][0]["basis"], "mention_match")
        for issue in ("demo/alpha#2", "demo/alpha#3"):
            self.assertEqual(rows[issue]["classification"], "ambiguous_ownership")

    def test_released_slot_with_stale_but_unexpired_lease(self):
        data = _empty_export(now=20, repos=("demo/alpha", "demo/beta"))
        self._claim(data, "A", 11, 16, slot="shared")
        self._claim(data, "B", 0, 30, slot="shared", issue="demo/beta#1")
        data["leases"][1]["kind"] = "heartbeat"
        data["assignments"].append(
            {"id": "rel", "issue": "demo/beta#1", "minute": 4, "kind": "released", "attempt": "B"}
        )
        data["observed"]["leases"] = {"demo/alpha": 20, "demo/beta": 10}
        report = analyze(data, repo_filter="demo/alpha")
        self.assertFalse(report["issues"][self.issue]["safe_to_reclaim"])
        self.assertNotIn("demo/beta", to_json(report))

    def test_ambiguous_running_check_protects_shared_slot_after_release(self):
        data = _empty_export(now=20, repos=("demo/alpha", "demo/beta"))
        self._claim(data, "A", 11, 16, slot="shared")
        self._claim(data, "B", 0, 5, slot="shared", issue="demo/beta#1")
        self._claim(data, "C", 5, 10, issue="demo/beta#1", replace=True)
        data["assignments"].append(
            {"id": "rel", "issue": "demo/beta#1", "minute": 10, "kind": "released", "attempt": "C"}
        )
        data["checks"] = [{"id": "c", "issue": "demo/beta#1", "minute": 5, "kind": "started"}]
        report = analyze(data, repo_filter="demo/alpha")
        self.assertFalse(report["issues"][self.issue]["safe_to_reclaim"])
        self.assertNotIn("demo/beta", to_markdown(report))

    def test_undated_terminal_on_predecessor_blocks_reclaim(self):
        for kind in ("cancelled", "released", "completed"):
            with self.subTest(kind=kind):
                data = _empty_export(now=20)
                self._claim(data, "A", 0, 5)
                self._claim(data, "B", 10, 15, replace=True)
                data["leases"].append({
                    "id": "end", "issue": self.issue, "kind": kind, "minute": 20,
                    "attempt": "A", "worker": "w-A", "time_known": False,
                })
                data["progress"] = [
                    {"id": "p", "issue": self.issue, "minute": 19, "attempt": "A",
                     "stage": "implementing", "kind": "edit"},
                ]
                row = analyze(data)["issues"][self.issue]
                self.assertFalse(row["safe_to_reclaim"])
                self.assertEqual(row["intervention"], "inspect_live_worker")
                data["progress"] = []
                self.assertEqual(analyze(data)["issues"][self.issue]["intervention"], "refresh_signals")

    def test_closed_pr_activity_at_or_after_expiry_protects_attempt(self):
        for link in ({"attempt": "A"}, {"issue": self.issue}, {"worker": "w-A"},
                     {"mentions": [self.issue]}):
            for minute in (4, 5, 12):
                with self.subTest(link=link, minute=minute):
                    data = _empty_export(now=20)
                    self._claim(data, "A", 0, 5)
                    data["prs"] = [
                        {"id": "p1", "repo": "demo/alpha", "pr": 7, "minute": minute - 2,
                         "kind": "opened", **link},
                        {"id": "p2", "repo": "demo/alpha", "pr": 7, "minute": minute, "kind": "closed"},
                    ]
                    row = analyze(data)["issues"][self.issue]
                    self.assertEqual(row["safe_to_reclaim"], minute < 5)
                    if minute >= 5:
                        self.assertEqual(row["intervention"], "inspect_live_worker")

    def test_closed_snapshot_preserves_post_expiry_creation_without_dating_close(self):
        data = _empty_export(now=20)
        self._claim(data, "A", 0, 5)
        data["prs"] = from_github_snapshot(
            self._snapshot(merged=False), "demo/alpha", 20, epoch_iso="2026-01-01T00:00:00Z"
        )["prs"]
        row = analyze(data)["issues"][self.issue]
        self.assertEqual(row["closed_prs"], [{"pr": 7, "closed_at": None}])
        self.assertEqual(row["intervention"], "inspect_live_worker")

    def test_expired_reassigned_lease_keeps_conflict_minutes_on_old_slot(self):
        data = _empty_export(now=35)
        self._claim(data, "A", 0, 30)
        self._claim(data, "B", 10, 50, replace=True)
        data["progress"] = [
            {"id": "p", "issue": self.issue, "minute": 15, "attempt": "B",
             "stage": "implementing", "kind": "edit"},
        ]
        summary = analyze(data)["summary"]
        self.assertEqual(summary["recovered_blocked_slot_minutes"], 20)
        self.assertEqual(summary["by_slot"]["slot-A"]["blocked_slot_minutes"], 20)
        self.assertEqual(summary["active_blocked_slot_minutes"], 0)

    def test_merged_snapshot_caps_recovered_stall_at_creation(self):
        data = _empty_export()
        self._claim(data, "A", 0, 70)
        data["prs"] = from_github_snapshot(
            self._snapshot(merged=True), "demo/alpha", 60, epoch_iso="2026-01-01T00:00:00Z"
        )["prs"]
        row = analyze(data)["issues"][self.issue]
        self.assertEqual(row["classification"], "pr_opened")
        self.assertEqual(row["recovered_blocked_slot_minutes"], 0)

    def test_missing_pr_history_cannot_certify_recovered_minutes(self):
        data = _empty_export(now=50)
        self._claim(data, "A", 0, 45)
        data["progress"] = [
            {"id": "p", "issue": self.issue, "minute": 30, "attempt": "A",
             "stage": "implementing", "kind": "edit"},
        ]
        self.assertEqual(analyze(data)["summary"]["recovered_blocked_slot_minutes"], 10)
        data["prs"] = data["observed"]["prs"] = None
        report = analyze(data)
        for row in (report["issues"][self.issue], report["repositories"]["demo/alpha"], report["summary"]):
            self.assertIsNone(row["recovered_blocked_slot_minutes"])
            self.assertIsNone(row["recovered_blocked_slot_hours"])
        self.assertEqual(report["summary"]["blocked_slot_minutes"], 0)
        self.assertNotIn("slot-A", report["summary"]["by_slot"])
        self.assertIn("recovered: unknown", to_markdown(report))

    def test_historical_merge_cannot_rematch_its_old_attempt(self):
        data = _empty_export()
        self._claim(data, "A", 0, 5)
        data["assignments"].append({"id": "r", "issue": self.issue, "minute": 10, "kind": "reopened"})
        self._claim(data, "B", 20, 25, replace=True)
        data["prs"] = [
            {"id": "p", "repo": "demo/alpha", "pr": 7, "minute": 15, "kind": "merged",
             "issue": self.issue, "link_strength": "confirmed", "attempt": "A", "worker": "w-A"},
        ]
        row = analyze(data)["issues"][self.issue]
        self.assertEqual(row["classification"], "orphaned_claim")
        self.assertEqual(row["candidate_prs"], [])

    def test_undated_merge_cannot_certify_current_assignment(self):
        data = _empty_export(now=80)
        self._claim(data, "A", 0, 5)
        self._claim(data, "B", 60, 65, replace=True)
        data["prs"] = from_github_snapshot(self._snapshot(merged=True), "demo/alpha", 80)["prs"]
        row = analyze(data)["issues"][self.issue]
        self.assertEqual(row["current_attempt"], "B")
        self.assertEqual(row["intervention"], "refresh_signals")
        self.assertFalse(row["safe_to_reclaim"])

    def test_live_replacement_cannot_hide_predecessor_build(self):
        data = _empty_export(now=20)
        self._claim(data, "A", 0, 5)
        self._claim(data, "B", 10, 30, replace=True)
        data["progress"] = [
            {"id": "p", "issue": self.issue, "minute": 4, "attempt": "A",
             "stage": "building", "kind": "build_started"},
        ]
        row = analyze(data)["issues"][self.issue]
        self.assertEqual(row["intervention"], "inspect_live_worker")
        self.assertTrue(row["active_build_or_check"])

    def test_release_restarts_intake_wait(self):
        data = _empty_export(now=51)
        data["assignments"].append({"id": "q", "issue": self.issue, "minute": 0, "kind": "queued"})
        self._claim(data, "A", 1, 55)
        data["progress"] = [
            {"id": "p", "issue": self.issue, "minute": 49, "attempt": "A",
             "stage": "implementing", "kind": "edit"},
        ]
        release = {"id": "rel", "issue": self.issue, "minute": 50, "kind": "released", "attempt": "A"}
        data["assignments"].append(release)
        data["leases"].append(dict(release, worker="w-A"))
        row = analyze(data)["issues"][self.issue]
        self.assertEqual(row["classification"], "queued_fresh")
        self.assertEqual(row["stage"], "intake")
        self.assertEqual(row["age_since_useful_work_minutes"], 2)
        self.assertIn("queued 1m", row["reasons"][0])
        data["progress"][0]["minute"] = 50
        self.assertEqual(analyze(data)["issues"][self.issue]["classification"], "queued_fresh")
        data["progress"][0]["minute"] = 51
        self.assertEqual(analyze(data)["issues"][self.issue]["intervention"], "inspect_live_worker")

    def test_independent_scorecard_exports_namespace_events_and_default_slots(self):
        data = _empty_export(now=2, repos=("demo/alpha", "demo/beta"))
        events = [
            {"id": "e1", "issue": "1", "minute": 0, "kind": "started", "attempt": "1"},
            {"id": "e2", "issue": "1", "minute": 1, "kind": "passed", "change": "test"},
        ]
        for repo in data["repos"]:
            assignments, checks = from_scorecard_events(events, repo=repo)
            data["assignments"].extend(assignments)
            data["checks"].extend(checks)
        for stream in ("assignments", "checks"):
            self.assertEqual(len({e["id"] for e in data[stream]}), 2)
        self.assertEqual(len({a["slot"] for a in data["assignments"]}), 2)
        self.assertEqual(analyze(data)["summary"]["issues_total"], 2)
        mapped, _ = from_scorecard_events(events, repo="demo/alpha", slot_map={"1": "shared"})
        self.assertEqual(mapped[0]["slot"], "shared")

    def test_markdown_includes_repo_actions_alongside_issue_actions(self):
        data = _empty_export(now=20, repos=("demo/alpha", "demo/beta", "demo/gamma"))
        self._claim(data, "A", 0, 5)
        data["observed"]["leases"] = {"demo/alpha": 20, "demo/beta": "denied", "demo/gamma": None}
        actions = to_markdown(analyze(data)).split("## Recommended interventions")[1]
        self.assertIn("`reclaim_and_requeue`", actions)
        self.assertIn("`demo/beta` | `check_access_boundary`", actions)
        self.assertIn("`demo/gamma` | `refresh_signals`", actions)


class CliTests(unittest.TestCase):
    def test_cli_markdown_and_json_output(self):
        out_md = io.StringIO()
        with redirect_stdout(out_md):
            rc = main([])
        self.assertEqual(rc, 0)
        text = out_md.getvalue()
        self.assertIn("# Pre-PR worker health", text)
        self.assertIn("`healthy_long_build`", text)
        self.assertIn("`orphaned_claim`", text)
        self.assertIn("`missing_pr_link`", text)
        self.assertIn("`ambiguous_ownership`", text)
        self.assertIn("`stalled_intake`", text)

        out_json = io.StringIO()
        with redirect_stdout(out_json):
            rc = main(["--format", "json", "--repo", "demo/beta"])
        self.assertEqual(rc, 0)
        parsed = json.loads(out_json.getvalue())
        self.assertEqual(parsed["repos"], ["demo/beta"])
        self.assertEqual(parsed["summary"]["issues_total"], 4)

    def test_cli_malformed_input_exits_2(self):
        with TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text('{"version": 99}', encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-m", "metrics.pre_pr", str(bad)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(proc.stdout, "")
            self.assertIn("error:", proc.stderr.lower())

            # Regression for Round 2 N2: invalid UTF-8 exits 2 cleanly with no traceback.
            bad_utf8 = Path(tmp) / "bad_utf8.json"
            bad_utf8.write_bytes(b"\xff\xfe\x00invalid")
            proc_utf8 = subprocess.run(
                [sys.executable, "-m", "metrics.pre_pr", str(bad_utf8)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_utf8.returncode, 2)
            self.assertEqual(proc_utf8.stdout, "")
            self.assertNotIn("Traceback", proc_utf8.stderr)

            # Regression for Round 2 B10: --repo error must not disclose excluded repo names.
            bad_obs = _empty_export(now=60, repos=("demo/alpha", "demo/beta"))
            bad_obs["observed"]["leases"] = {"demo/alpha": 60, "demo/beta": -1}
            bad_obs_path = Path(tmp) / "bad_obs.json"
            bad_obs_path.write_text(json.dumps(bad_obs), encoding="utf-8")
            proc_b10 = subprocess.run(
                [sys.executable, "-m", "metrics.pre_pr", str(bad_obs_path), "--repo", "demo/alpha"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_b10.returncode, 2)
            self.assertEqual(proc_b10.stdout, "")
            self.assertNotIn("demo/beta", proc_b10.stderr)

            # Regression for Round 4 N1: unreadable file path must not leak directory name in stderr.
            missing_path = Path(tmp) / "private-operator-dir" / "missing.json"
            proc_n1 = subprocess.run(
                [sys.executable, "-m", "metrics.pre_pr", str(missing_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_n1.returncode, 2)
            self.assertEqual(proc_n1.stdout, "")
            self.assertNotIn("private-operator-dir", proc_n1.stderr)


if __name__ == "__main__":
    unittest.main()
