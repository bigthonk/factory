"""Offline replays with explicit observation clocks."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from dispatcher.plan import SAMPLE
from examples.replay.replay import SAMPLE as EVENTS
from scheduling.refill.__main__ import render
from scheduling.refill.example import example, project
from scheduling.refill.report import preview


class Refill(unittest.TestCase):
    def setUp(self):
        self.data = example()
        self.berry = self.data["projects"]["demo/berry"]

    def berry_report(self, minute=60):
        return preview(self.data, minute)["projects"]["demo/berry"]

    def test_open_is_not_eligible(self):
        original = copy.deepcopy(self.data)
        apple = preview(self.data, 60)["projects"]["demo/apple"]
        self.assertEqual(self.data, original)
        self.assertEqual((apple["status"], apple["deficit"], apple["forecast"]["minutes"]),
                         ("refill", 18, 0))
        stock = apple["inventory"]
        self.assertEqual((stock["open"], stock["ready"], stock["independent"]), (35, 12, 12))
        self.assertEqual((stock["blocked"], stock["claimed"], stock["decision_only"],
                          stock["ambiguous"]), (7, 1, 10, 5))
        self.assertEqual(len(stock["excluded"]), 23)
        for number, reason in [(12, "umbrella"), (14, "approval_required"),
                               (32, "waiting_on_prerequisite"), (33, "already_claimed"),
                               (34, "conflicts_with_claim")]:
            self.assertEqual(stock["excluded"][f"work-{number}"]["reasons"], [reason])

    def test_at_target_and_above(self):
        row = self.berry_report()
        self.assertEqual((row["status"], row["deficit"]), ("healthy", 0))
        self.assertEqual(row["inventory"]["independent"], 30)
        forecast = row["forecast"]
        self.assertEqual((forecast["faster_minutes"], forecast["minutes"],
                          forecast["slower_minutes"]), (12, 15, 20))
        self.berry["target"] = 28
        self.berry["observed"]["dispatcher"] = 59
        forecast = self.berry_report(62)["forecast"]
        self.assertEqual((forecast["sample_age"], forecast["minutes"]), (2, 42))

    def test_existing_dispatcher_and_replay_fixtures(self):
        snapshot = json.loads(SAMPLE.read_text(encoding="utf-8"))
        queue = {t["issue"]: "approved" for t in snapshot["tasks"]}
        self.berry.update(dispatcher=snapshot, queue=queue)
        events = [dict(json.loads(line), project="demo/berry")
                  for line in EVENTS.read_text(encoding="utf-8").splitlines()]
        self.data["history"] = dict(start=0, observed=60, events=events)
        row = self.berry_report()
        self.assertEqual(row["forecast"]["starts"], 2)
        stock = row["inventory"]
        self.assertEqual((stock["ready"], stock["independent"], row["deficit"]), (5, 4, 26))
        self.assertEqual(stock["independent_issues"], ["search", "icons", "changelog", "typos"])
        for issue, reason in [("export", "cycle"), ("load-test", "over_budget"),
                              ("web-theme", "conflicts_with_assignment")]:
            self.assertIn(reason, stock["excluded"][issue]["reasons"])

    def test_compatible_depth_does_not_depend_on_slots_or_input_order(self):
        snapshot = self.berry["dispatcher"]
        snapshot["capacity"] = 0
        snapshot["tasks"][1]["reads"] = ["parts/0/a"]
        snapshot["tasks"][2]["writes"] = ["parts/00"]
        first = self.berry_report()
        self.assertEqual(first["inventory"]["ready"], 30)
        self.assertEqual(first["inventory"]["incompatible"], 1)
        self.assertEqual(first["deficit"], 1)
        snapshot["tasks"].reverse()
        self.assertEqual(first, self.berry_report())

    def test_budget_and_fairness_holds(self):
        small = project(5, target=4)
        self.data["projects"]["demo/berry"] = small
        snapshot = small["dispatcher"]
        snapshot["budget_remaining"] = 1
        snapshot["claims"] = [dict(issue="active", writes=["locked"], reads=[])]
        snapshot["tasks"][0].update(writes=["locked", "parts/1"], waited=4)
        snapshot["tasks"][4]["estimate"] = None
        stock = self.berry_report()["inventory"]
        self.assertEqual((stock["ready"], stock["independent"]), (3, 1))
        for issue, reason in [(1, "held_for_waiting_task"), (3, "over_budget"),
                              (4, "unknown_estimate")]:
            self.assertIn(reason, stock["excluded"][f"work-0{issue}"]["reasons"])

    def test_undeclared_or_unapproved_items_cannot_help(self):
        self.berry["queue"]["work-00"] = None
        self.berry["dispatcher"]["tasks"][1]["writes"] = []
        self.berry["dispatcher"]["tasks"][1]["reads"] = []
        self.berry["dispatcher"]["tasks"].pop()
        stock = self.berry_report()["inventory"]
        self.assertEqual((stock["ambiguous"], stock["ready"]), (3, 27))
        self.assertEqual(stock["excluded"]["work-29"]["reasons"], ["missing_task"])

    def test_claim_conflict_blocks_even_with_unknown_estimate(self):
        snapshot = self.berry["dispatcher"]
        snapshot.update(budget_remaining=30, claims=[dict(issue="active", reads=[],
                                                          writes=["parts/0"])])
        snapshot["tasks"][0]["estimate"] = None
        excluded = self.berry_report()["inventory"]["excluded"]["work-00"]
        self.assertEqual(excluded, dict(category="blocked",
                                        reasons=["conflicts_with_claim", "unknown_estimate"]))

    def test_completion_between_exports_only_affects_one_project(self):
        self.berry["observed"]["queue"] = 59
        snapshot = self.berry["dispatcher"]
        snapshot["completed"].append(snapshot["tasks"].pop()["issue"])
        reports = preview(self.data, 60)["projects"]
        self.assertEqual(reports["demo/apple"]["deficit"], 18)
        self.assertEqual(reports["demo/berry"]["unknown"], {"queue": "open_and_completed"})
        self.assertIsNone(reports["demo/berry"]["deficit"])

    def test_long_forecast_in_plain_minutes(self):
        now = 4_000_000
        self.data["history"]["observed"] = now
        self.berry["observed"].update(queue=now, dispatcher=now)
        lines = list(render(preview(self.data, now)))
        self.assertIn("~1000000 min (800000–1333333.33 min)", lines[1])

    def test_stale_future_or_missing_observations_never_healthy(self):
        for source in ("queue", "dispatcher"):
            for minute, reason in [(56, "stale"), (61, "future"), (None, "missing")]:
                with self.subTest(source=source, minute=minute):
                    self.berry["observed"][source] = minute
                    row = self.berry_report()
                    self.assertEqual(row["status"], "unknown")
                    self.assertEqual(row["unknown"], {source: reason})
                    self.assertIsNone(row["deficit"])
                    self.assertIsNone(row["inventory"])
                    self.assertIsNone(row["forecast"]["minutes"])
            self.berry["observed"][source] = 60

    def test_empty_and_missing_have_different_results(self):
        small = project(0)
        self.data["projects"]["demo/berry"] = small
        self.assertEqual(self.berry_report()["deficit"], 30)
        small["queue"] = None
        self.assertIsNone(self.berry_report()["deficit"])
        small["queue"] = {}
        small["dispatcher"]["claims"] = None
        self.assertIsNone(self.berry_report()["deficit"])
        small["dispatcher"]["claims"] = [dict(issue="active", reads=[], writes=[])]
        self.assertEqual(self.berry_report()["unknown"], {"claims": "missing_scope"})

    def test_shared_worker_redeliveries_and_retries(self):
        events = self.data["history"]["events"]
        events.extend([events[1].copy(), dict(events[1], id="retry", minute=59),
                       dict(events[1], id="check", minute=60, kind="passed")])
        reports = preview(self.data, 60)["projects"]
        self.assertEqual([row["forecast"]["starts"] for row in reports.values()], [4, 4])
        self.assertEqual(reports["demo/berry"]["forecast"]["minutes"], 15)
        events.append(dict(events[1], project="demo/apple"))
        with self.assertRaisesRegex(ValueError, "conflicting event ID"):
            self.berry_report()

    def test_history_unknown_vs_observed_zero(self):
        for history, basis, starts in [
            (None, "missing", None),
            (dict(start=1, observed=56, events=[]), "stale", None),
            (dict(start=1, observed=60, events=[]), "no_starts", 0),
            (dict(start=1, observed=60, events=self.data["history"]["events"][:4]),
             "thin_sample", 2),
        ]:
            self.data["history"] = history
            forecast = self.berry_report()["forecast"]
            self.assertEqual((forecast["basis"], forecast["starts"]), (basis, starts))
            self.assertIsNone(forecast["minutes"])
            self.assertEqual(preview(self.data, 60)["projects"]["demo/apple"]["deficit"], 18)

    def test_reject_invalid_target_and_duplicate_tasks(self):
        self.berry["target"] = True
        with self.assertRaises(ValueError):
            self.berry_report()
        self.berry["target"] = 30
        tasks = self.berry["dispatcher"]["tasks"]
        tasks.append(tasks[0])
        with self.assertRaises(ValueError):
            self.berry_report()

    def test_missing_history_label_even_with_recent_timestamp(self):
        for key in ("events", "start"):
            data = example()
            data["history"][key] = None
            report = preview(data, 60)
            self.assertEqual(report["projects"]["demo/apple"]["deficit"], 18)
            self.assertIn("start sample missing", next(render(report)))
            self.assertIsNone(report["projects"]["demo/berry"]["forecast"]["minutes"])

    def test_invalid_history_even_when_stale_or_incomplete(self):
        for changes in (dict(start="bad"), dict(start=57), dict(events="bad"),
                        dict(events=[{}]), dict(start=False, observed=None),
                        dict(events={}, observed=61)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.data["history"] = dict(start=1, observed=56, events=[]) | changes
                self.berry_report()

    def test_bad_dispatcher_fields_even_when_stale_or_incomplete(self):
        for field in ("claims", "tasks", "completed", "budget_remaining"):
            with self.subTest(field=field):
                snapshot = project(1)["dispatcher"]
                self.berry["dispatcher"] = snapshot
                snapshot["claims"] = None
                self.assertEqual(self.berry_report()["unknown"], {"claims": "missing"})
                snapshot.pop(field)
                with self.assertRaisesRegex(ValueError, "missing fields"):
                    self.berry_report()
                snapshot["typo"] = []
                with self.assertRaisesRegex(ValueError, "unknown fields"):
                    self.berry_report(64)

    def test_cli_isolated_home(self):
        with TemporaryDirectory() as home:
            def run(*args):
                return subprocess.run([sys.executable, "-m", "scheduling.refill", *args],
                                      env=dict(os.environ, HOME=home), text=True,
                                      capture_output=True)

            path = Path(home) / "export.json"
            path.write_text(json.dumps(self.data), encoding="utf-8")
            self.assertEqual(run(path).returncode, 2)
            self.assertIn("REFILL NOW +18", run(path, "--minute", "60").stdout)
            stale = run(path, "--minute", "64", "--json")
            self.assertEqual(json.loads(stale.stdout), preview(self.data, 64))
            snapshot = self.berry["dispatcher"]
            snapshot["claim"] = snapshot.pop("claims")
            path.write_text(json.dumps(self.data), encoding="utf-8")
            typo = run(path, "--minute", "60")
            self.assertEqual((typo.returncode, typo.stdout), (2, ""))
            self.assertIn("missing fields", typo.stderr)
            path.write_text('{"projects": {}, "projects": {}}', encoding="utf-8")
            invalid = run(path, "--minute", "60")
            self.assertEqual((invalid.returncode, invalid.stdout), (2, ""))
            self.assertIn("repeated key", invalid.stderr)
