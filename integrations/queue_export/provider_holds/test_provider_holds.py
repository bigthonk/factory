"""Offline integration tests with the existing queue, gate and refill exports."""
from copy import deepcopy
from dataclasses import replace
import json
import unittest

from integrations.queue_export.export import export
from scheduling.refill.intake import refill
from scheduling.refill.quota_replay import fixture
from scheduling.refill.report import preview
from scheduling.resume_gate.gate import Reading

from integrations.queue_export.provider_holds.example import example
from integrations.queue_export.provider_holds.report import report


APPLE, BERRY = "demo/apple", "demo/berry"


class ProviderHolds(unittest.TestCase):
    def setUp(self):
        self.snapshot, self.scan = example()
        self.apple, self.berry = (self.snapshot.bundle["projects"][r] for r in (APPLE, BERRY))

    def projects(self):
        return report(self.snapshot, self.scan, 60)["projects"]

    def test_recovery_keeps_workspace_and_disabled_route(self):
        for minute in (60, 61):
            snapshot, scan = example(minute)
            before = deepcopy((snapshot, scan))
            projects = report(snapshot, scan, minute)["projects"]
            self.assertEqual((snapshot, scan), before)
            for project in projects.values():
                totals = project["totals"]
                for group in ("ownership", "outcomes"):
                    self.assertEqual(sum(totals[group].values()), totals["open"])
            apple, berry = projects[APPLE], projects[BERRY]
            workspace = apple["issues"]["1"]
            self.assertEqual(workspace["attempts"], ["workspace"])
            self.assertEqual(workspace["outcome"], "reserved_for_resume")
            self.assertEqual(workspace["decisions"], ["held" if minute == 60 else "eligible"])
            self.assertEqual(apple["totals"]["ownership"]["unclaimed"], 0)
            self.assertEqual(berry["totals"]["ownership"]["unclaimed"], 4)
            self.assertEqual(berry["totals"]["outcomes"], dict(
                unclaimed_quota_hold=61 - minute, executable_now=minute - 59,
                blocked=1, unknown=1, reserved_for_resume=0))
            self.assertEqual(berry["issues"]["1"]["outcome"],
                             "unclaimed_quota_hold" if minute == 60 else "executable_now")
            self.assertEqual(berry["issues"]["2"]["decisions"], ["denied"])
            self.assertEqual(berry["issues"]["3"]["outcome"], "executable_now")
            self.assertEqual(berry["issues"]["4"]["outcome"], "unknown")

    def test_duplicate_and_conflicting_rows_are_order_independent(self):
        rows = self.scan["decisions"]
        before = self.projects()
        rows.extend(deepcopy(rows))
        self.assertEqual(self.projects(), before)
        rows.append(dict(rows[3], reason="held"))
        after = self.projects()
        rows.reverse()
        self.assertEqual(after, self.projects())
        row = after[BERRY]["issues"]["3"]
        self.assertEqual(row["outcome"], "unknown")
        self.assertIn("conflicting_decisions", row["conflicts"])
        self.assertEqual(row["decisions"], ["eligible", "held"])

    def test_conflict_across_projects_on_same_scope(self):
        self.scan["decisions"][0]["reason"] = "eligible"
        projects = self.projects()
        for repo in (APPLE, BERRY):
            self.assertIn("conflicting_quota", projects[repo]["issues"]["1"]["conflicts"])
        self.assertEqual(projects[APPLE]["issues"]["1"]["outcome"], "reserved_for_resume")
        self.assertEqual(projects[BERRY]["issues"]["1"]["outcome"], "unknown")
        self.assertEqual(projects[BERRY]["issues"]["3"]["outcome"], "executable_now")

    def test_mismatched_provider_role_attempt_or_controls_never_promote(self):
        for change in (dict(provider="gemini"), dict(attempt="other"), dict(role="review"), {}):
            self.snapshot, self.scan = example()
            self.scan["decisions"][2].update(reason="eligible", **change)
            row = self.projects()[BERRY]["issues"]["2"]
            self.assertEqual(row["outcome"], "unknown")
            self.assertIn("candidate_mismatch" if change else "control_mismatch", row["conflicts"])

    def test_backlog_and_replaced_attempt_do_not_erase_a_claim(self):
        self.apple["assignments"]["data"][0]["id"] = "replacement"
        self.scan["decisions"].append(dict(self.scan["decisions"][0], source="backlog",
                                            attempt="proposal", reason="eligible"))
        row = self.projects()[APPLE]["issues"]["1"]
        self.assertEqual(row["attempts"], ["replacement", "workspace"])
        self.assertEqual(row["outcome"], "reserved_for_resume")
        self.assertIn("backlog_with_owner", row["conflicts"])
        self.assertIn("resume_lease_mismatch", row["conflicts"])

    def test_expiry_alone_does_not_release_a_resume(self):
        self.apple["assignments"]["data"][0]["expires"] = 60
        self.scan = refill(self.snapshot, 60, {}.get)
        row = self.projects()[APPLE]["issues"]["1"]
        self.assertEqual(row["attempts"], ["workspace"])
        self.assertEqual(row["outcome"], "reserved_for_resume")
        self.assertEqual(row["ownership"], "unknown")
        self.assertIn("ownership_mismatch", row["conflicts"])

    def test_pr_and_dispatcher_hold_paths_and_issues(self):
        self.berry["prs"]["data"].append(dict(id="change", issue="3",
                                               reads=[], writes=["parts/0"]))
        self.berry["dispatcher"]["data"]["claims"].append(
            dict(issue="3", reads=[], writes=["parts/2"]))
        berry = self.projects()[BERRY]
        self.assertEqual(berry["totals"]["ownership"]["claimed"], 1)
        rows = berry["issues"]
        self.assertEqual(rows["3"]["sources"], ["dispatcher", "prs"])
        self.assertIn("backlog_with_owner", rows["3"]["conflicts"])
        self.assertEqual(rows["3"]["outcome"], "blocked")
        self.assertIn("conflicts_with_claim", rows["1"]["structural"])
        self.assertEqual(rows["1"]["outcome"], "blocked")

    def test_missing_scan_and_truncated_pass(self):
        for scan in (None, refill(self.snapshot, 60, {}.get, limit=0)):
            result = report(self.snapshot, scan, 60)
            self.assertIs(result["scan_has_gaps"], scan is None)
            projects = result["projects"]
            self.assertEqual(projects[APPLE]["issues"]["1"]["attempts"], ["workspace"])
            self.assertEqual(projects[BERRY]["totals"]["outcomes"]["unknown"], 4)
            self.assertEqual(projects[BERRY]["issues"]["2"]["decisions"], [])

    def test_batch_overlap_depends_on_actual_refill_selections(self):
        self.berry["dispatcher"]["data"]["tasks"][2]["writes"] = ["parts/0"]
        data, _ = export(self.snapshot.bundle, 60)
        stock = preview(data, 60)["projects"][BERRY]["inventory"]
        self.assertIn("3", stock["ready_issues"])
        self.assertEqual(stock["excluded"]["3"]["category"], "incompatible")
        for state, decision, outcome in (("available", "does_not_fit", "blocked"),
                                         ("quota_exhausted", "eligible", "executable_now")):
            def check(scope):
                status = state if scope == self.snapshot.backlog[0].scope else "available"
                return Reading(scope, 60, status, True)

            self.scan = refill(self.snapshot, 60, check)
            row = self.projects()[BERRY]["issues"]["3"]
            self.assertEqual(row["decisions"], [decision])
            self.assertEqual(row["outcome"], outcome)
            self.assertIsNone(row["structural"])
            self.scan = refill(self.snapshot, 60, check, limit=3)
            self.assertEqual(self.projects()[BERRY]["issues"]["3"]["outcome"], "unknown")

    def test_stale_future_and_missing_control_data(self):
        for changes in (dict(observed=59), dict(observed=61), dict(resumes=None),
                        dict(build_slots=None), dict(backlog=None)):
            result = report(replace(self.snapshot, **changes), self.scan, 60)
            self.assertFalse(result["current"])
            self.assertTrue(result["gaps"])
            self.assertEqual(result["projects"][BERRY]["totals"]["outcomes"]["unknown"], 4)

    def test_partial_inventory_retains_positive_claims(self):
        self.apple["assignments"]["complete"] = False
        self.berry["prs"] = None
        projects = self.projects()
        self.assertEqual(projects[APPLE]["issues"]["1"]["attempts"], ["workspace"])
        self.assertEqual(projects[BERRY]["totals"]["ownership"]["unknown"], 4)
        self.assertEqual(projects[BERRY]["problems"]["prs"], ["missing"])

    def test_conflicting_slot_telemetry_cannot_promote_work(self):
        result = report(replace(self.snapshot, build_slots=0), self.scan, 60)
        self.assertEqual(result["gaps"]["slots"], "over_selected")
        totals = result["projects"][BERRY]["totals"]
        self.assertEqual(totals["outcomes"]["executable_now"], 0)

    def test_empty_and_missing_queue_have_distinct_totals(self):
        self.apple["queue"]["data"] = {}
        self.berry["queue"] = None
        projects = self.projects()
        self.assertEqual(projects[APPLE]["totals"]["open"], 0)
        self.assertEqual(projects[APPLE]["outside_queue"]["1"]["attempts"], ["workspace"])
        self.assertIsNone(projects[BERRY]["totals"])

    def test_existing_refill_fixture_preserves_multiple_witnesses_and_privacy(self):
        snapshot = fixture(60)
        scan = refill(snapshot, 60, lambda s: Reading(s, 60, "available", True))
        projects = report(snapshot, scan, 60)["projects"]
        apple = projects[APPLE]
        self.assertEqual(apple["totals"]["outcomes"]["reserved_for_resume"], 12)
        self.assertEqual(apple["issues"]["work-00"]["sources"], ["assignments", "prs"])
        self.assertEqual(apple["issues"]["work-12"]["outcome"], "blocked")
        self.assertEqual(apple["issues"]["work-13"]["outcome"], "blocked")
        for private in ("parts/", "limited", "window-1", "codex", "change-a"):
            self.assertNotIn(private, json.dumps(projects))

    def test_rejects_decisions_outside_access_boundary(self):
        self.scan["decisions"][0]["repo"] = "demo/other"
        with self.assertRaises(ValueError):
            self.projects()
