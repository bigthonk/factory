import json
import os
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from scheduling.refusal_replay.example import fixture
from scheduling.refusal_replay.replay import replay
from scheduling.reviewer_reserve.audit import audit
from scheduling.reviewer_reserve.replay import audit_fixture, job
from scheduling.unlock.review_replay import handoff


FIRST, SECOND = "demo/grove#1", "demo/orchard#1"
POLICIES = ("reserve", "unlock")


def signal(minute=9, kind="quota", *, known=None, issue=None,
           provider="claude", reviewer="claude-plan"):
    return dict(minute=minute, known=minute if known is None else known,
                kind=kind, issue=issue, provider=provider, reviewer=reviewer)


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.batch = audit_fixture()
        self.snapshot = self.batch["snapshot"]
        self.evidence = self.snapshot["evidence"]

    def run_pass(self, *events):
        return replay(dict(passes=[self.batch], history=list(events)))["passes"][0]

    def test_full_example_and_unchanged_previews(self):
        data = fixture()
        original = deepcopy(data)
        report = replay(data)
        self.assertEqual(data, original)
        for batch, result in zip(data["passes"], report["passes"]):
            self.assertEqual(result["unchanged"], audit(batch))
        first, outage, returned, expired = report["passes"]
        self.assertEqual(first["unchanged"], first["adjusted"])
        self.assertEqual(outage["windows"][0]["until"], 17)
        self.assertEqual({w["issue"]: w["status"] for w in returned["windows"]},
                         {None: "recovered", "demo/grove#15": "blocked"})
        self.assertIn(("demo/grove#15", "expired"),
                      [(w["issue"], w["status"]) for w in expired["windows"]])
        for policy in POLICIES:
            self.assertFalse(outage["adjusted"][policy]["admitted"])
            self.assertEqual(list(returned["adjusted"][policy]["admitted"]), ["demo/orchard#15"])
            self.assertIn("demo/grove#20", expired["adjusted"][policy]["admitted"])
        for mode, policy, expected in (
            ("unchanged", "reserve", (8, 3, 5, 22, 4)),
            ("adjusted", "reserve", (5, 3, 2, 10, 4)),
            ("unchanged", "unlock", (4, 2, 2, 10, 4)),
            ("adjusted", "unlock", (3, 3, 0, 2, 2)),
        ):
            metrics = report[mode][policy]
            self.assertEqual(tuple(metrics[k] for k in (
                "admitted", "completed", "unreviewed", "total_wait", "oldest_wait")), expected)

    def test_future_and_late_reports_cannot_rewrite_an_earlier_pass(self):
        self.assertEqual(self.run_pass(), self.run_pass(signal(11), signal(8, known=11)))
        self.assertEqual(self.run_pass(signal()), self.run_pass(
            signal(), signal(10, "recovered", known=11), signal(12, "recovered")))
        data = fixture()
        prefix = replay(dict(history=data["history"][:2], passes=data["passes"][:2]))
        self.assertEqual(prefix["passes"], replay(data)["passes"][:2])

    def test_outcomes_never_drive_placement(self):
        original = self.run_pass()
        self.batch["observations"] = {}
        missing = self.run_pass()
        for policy in POLICIES:
            for key in ("builds", "deferred", "waiting"):
                self.assertEqual(original["adjusted"][policy][key], missing["adjusted"][policy][key])
            self.assertEqual(list(original["adjusted"][policy]["admitted"]),
                             list(missing["adjusted"][policy]["admitted"]))

    def test_service_completion_without_a_recovery_report_leaves_hold_in_place(self):
        data = fixture()
        data["history"] = [e for e in data["history"] if e["kind"] != "recovered"]
        first, _, later, _ = replay(data)["passes"]
        for policy in POLICIES:
            self.assertTrue(first["adjusted"][policy]["admitted"][FIRST]["completed"])
            self.assertFalse(later["adjusted"][policy]["admitted"])

    def test_same_attempt_is_reconsidered_at_task_window_expiry(self):
        earlier = deepcopy(self.batch)
        snapshot = earlier["snapshot"]
        snapshot["minute"] = snapshot["pressure"]["observed"] = 9
        snapshot["evidence"]["observed"] = 9
        for window in snapshot["windows"].values():
            window["observed"] = 9
        earlier["idle"] = None
        data = dict(history=[signal(5, "task", issue=FIRST)], passes=[earlier, self.batch])
        blocked, retried = replay(data)["passes"]
        for policy in POLICIES:
            self.assertNotIn(FIRST, blocked["adjusted"][policy]["admitted"])
            self.assertIn(FIRST, retried["adjusted"][policy]["admitted"])

    def test_repeated_refusal_extends_until_boundary_without_restarting_on_receipt(self):
        expired = self.run_pass(signal(5, known=10))
        self.assertEqual(expired["windows"][0]["status"], "expired")
        self.assertEqual(expired["unchanged"], expired["adjusted"])
        repeated = self.run_pass(signal(5), signal(6, "provider"))
        self.assertEqual(repeated["windows"][0]["until"], 11)
        self.assertEqual([w["issue"] for w in repeated["withheld"]], [FIRST, SECOND])
        for policy in POLICIES:
            self.assertFalse(repeated["adjusted"][policy]["admitted"])

    def test_recovery_uses_occurrence_order_and_same_minute_file_order(self):
        recovered = signal(9, "recovered")
        self.assertFalse(self.run_pass(recovered, signal(8, known=10))["withheld"])
        self.assertTrue(self.run_pass(signal(), signal(8, "recovered", known=10))["withheld"])
        self.assertTrue(self.run_pass(recovered, signal())["withheld"])
        self.assertFalse(self.run_pass(signal(), recovered)["withheld"])

    def test_task_local_rejection_and_recovery_do_not_change_other_scopes(self):
        for kind in ("independence", "task"):
            rejection = signal(kind=kind, issue=FIRST)
            result = self.run_pass(rejection, signal(10, "recovered"))
            for policy in POLICIES:
                self.assertEqual(list(result["adjusted"][policy]["admitted"]), [SECOND])
            self.assertFalse(self.run_pass(rejection, signal(10, "recovered", issue=FIRST))["withheld"])
            self.assertEqual(len(self.run_pass(signal(), signal(
                10, "recovered", issue=FIRST))["withheld"]), 2)

    def test_route_and_provider_must_both_match(self):
        self.evidence["reviews"][SECOND]["eligible"][0]["route"] = "other-plan"
        result = self.run_pass(signal(), signal(provider="gemini", reviewer="other-plan"))
        for policy in POLICIES:
            self.assertEqual(list(result["adjusted"][policy]["admitted"]), [SECOND])
        self.assertEqual(len(self.run_pass(signal(), signal(
            10, "recovered", provider="gemini"))["withheld"]), 1)

    def test_future_reviewer_uses_unlock_route_names(self):
        self.evidence["reviews"][FIRST]["eligible"][0]["route"] = "claude#plan"
        result = self.run_pass(signal(reviewer="claude#plan"))
        self.assertIn(FIRST, result["unchanged"]["unlock"]["admitted"])
        self.assertEqual(result["adjusted"]["both"], [SECOND])

    def test_expiry_and_recovery_never_grant_access_or_restore_quota(self):
        self.snapshot["windows"]["claude"]["remaining"] = 0
        for reports in ([signal(5)], [signal(), signal(10, "recovered")]):
            result = self.run_pass(*reports)["adjusted"]
            self.assertFalse(result["unlock"]["admitted"])
            self.assertEqual(result["reserve"]["admitted"][FIRST]["coverage"], "quota_exhausted")
        self.evidence["reviews"][FIRST] = handoff("review", FIRST, "codex")
        self.evidence["reviews"][SECOND]["eligible"][0]["access"] = "metered_api"
        result = self.run_pass(signal(), signal(10, "recovered"))["adjusted"]
        self.assertFalse(result["unlock"]["admitted"])
        self.assertEqual(result["reserve"]["admitted"][FIRST]["coverage"], "author_excluded")
        self.assertEqual(result["reserve"]["admitted"][SECOND]["coverage"], "review_denied")
        self.assertEqual(result["reserve"]["metrics"]["completed"], 0)

    def add_waiter(self, providers):
        self.snapshot["waiting"] = [job("demo/library", "1", 8, providers, author="codex")]
        self.snapshot["pressure"]["pending_reviews"] = 1

    def test_waiting_review_keeps_priority_and_cannot_use_refused_or_author_route(self):
        self.add_waiter(["codex", "gemini", "claude"])
        self.snapshot["windows"]["gemini"] = self.snapshot["windows"]["claude"].copy()
        adjusted = self.run_pass(signal(provider="gemini", reviewer="gemini-plan"))["adjusted"]
        for policy in POLICIES:
            row, = adjusted[policy]["waiting"]
            self.assertEqual(row["provider"], "claude")
        self.assertFalse(adjusted["unlock"]["admitted"])
        self.assertEqual(adjusted["reserve"]["metrics"]["without_coverage"], 2)
        self.add_waiter(["claude"])
        adjusted = self.run_pass(signal())["adjusted"]
        self.assertEqual(adjusted["reserve"]["waiting"][0]["action"], "wait_for_refusal_window")

    def test_unknown_waiting_capacity_still_holds_builds(self):
        self.add_waiter(["gemini"])
        result = self.run_pass(signal(provider="gemini", reviewer="gemini-plan"))
        self.assertEqual(result["adjusted"], result["unchanged"])
        for policy in POLICIES:
            self.assertFalse(result["adjusted"][policy]["admitted"])
            self.assertEqual(result["adjusted"][policy]["waiting"][0]["action"], "refresh_evidence")

    def test_exhausted_waiting_route_keeps_capacity_diagnostic(self):
        self.add_waiter(["claude"])
        self.snapshot["windows"]["claude"]["remaining"] = 0
        result = self.run_pass(signal())
        self.assertEqual(result["unchanged"]["reserve"]["admitted"][FIRST]["coverage"],
                         "quota_exhausted")
        for policy in POLICIES:
            row, = result["adjusted"][policy]["waiting"]
            self.assertEqual(row["action"], "wait_for_capacity")
            self.assertIsNone(row["provider"])
            self.assertFalse(result["adjusted"][policy]["admitted"])

    def test_build_cannot_take_last_independent_reviewer_after_refusal(self):
        self.snapshot["waiting"] = [job("demo/library", "1", 8, ["gemini", "codex"],
                                        author="claude")]
        self.snapshot["pressure"]["pending_reviews"] = 1
        self.snapshot["windows"]["codex"]["idle"] = 1
        self.snapshot["windows"]["gemini"] = self.snapshot["windows"]["claude"].copy()
        result = self.run_pass(signal(provider="gemini", reviewer="gemini-plan"))
        for policy in POLICIES:
            self.assertIn(FIRST, result["unchanged"][policy]["admitted"])
            adjusted = result["adjusted"][policy]
            self.assertFalse(adjusted["admitted"])
            self.assertEqual(adjusted["waiting"][0]["provider"], "codex")
            self.assertEqual(adjusted["builds"][0]["attempts"][0]["reason"], "protect_review")

    def test_protected_paths_and_gate_still_apply_to_other_tasks(self):
        first, second = self.snapshot["dispatcher"]["tasks"]
        first.update(waited=4, writes=["shared"])
        second.update(writes=["shared"])
        task = signal(kind="task", issue=FIRST)
        result = self.run_pass(task)["adjusted"]
        for policy in POLICIES:
            self.assertFalse(result[policy]["admitted"])
            blocked, held = result[policy]["deferred"]
            self.assertEqual(blocked["next_waited"], 5)
            self.assertEqual(held["reasons"][0]["code"], "held_for_waiting_task")
        second.update(writes=["different"])
        self.snapshot["pressure"]["host_percent"] = 95
        for policy in POLICIES:
            row, = self.run_pass(task)["adjusted"][policy]["builds"]
            self.assertEqual(row["gate_reason"], "host_pressure")

    def test_missing_history_and_missing_service_are_distinct_from_empty(self):
        data = dict(history=None, passes=[self.batch])
        self.assertIsNone(replay(data)["adjusted"])
        data["history"] = []
        self.assertEqual(replay(data)["unchanged"], replay(data)["adjusted"])
        self.batch["observations"][FIRST] = None
        report = replay(data)["adjusted"]
        self.assertEqual(report["reserve"]["unknown_completion"], 1)
        self.assertEqual(report["reserve"]["unreviewed"], 1)
        self.assertEqual(report["unlock"]["waits_observed"], 0)
        self.assertIsNone(report["unlock"]["total_wait"])
        del self.evidence["reviews"][SECOND]
        self.assertEqual(replay(data)["adjusted"]["reserve"]["unknown_completion"], 2)

    def test_invalid_scopes_times_and_misbound_selections_fail_closed(self):
        for bad in (signal(known=8), signal(True), signal(kind="task"), signal(issue=FIRST),
                    signal(kind="task", issue="bad"), signal(kind="other"), signal(provider="other")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_pass(bad)
        self.evidence["builds"][FIRST]["request"] = "build:" + SECOND
        with self.assertRaisesRegex(ValueError, "request"):
            self.run_pass(signal())

    def test_offline_cli_and_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as home:
            def run(*args):
                return subprocess.run([sys.executable, "-m", "scheduling.refusal_replay", *args],
                                      env=dict(os.environ, HOME=home), text=True, capture_output=True)

            path = Path(home) / "fixture.json"
            path.write_text(json.dumps(fixture()), encoding="utf-8")
            self.assertEqual(json.loads(run().stdout)["adjusted"], replay(fixture())["adjusted"])
            self.assertEqual(json.loads(run("--details", path).stdout), replay(fixture()))
            path.write_text('{"history": [], "history": null}', encoding="utf-8")
            self.assertEqual(run(path).returncode, 2)
