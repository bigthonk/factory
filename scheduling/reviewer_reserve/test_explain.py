"""Replay every reported trial through the complete outstanding workflow."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review.disposition_state.state import AccessDenied
from scheduling.reviewer_reserve.outstanding import preview
from scheduling.reviewer_reserve.replay import contention_fixture


FIRST, SECOND = "orchard#grid", "orchard#width"


class ExplanationTests(unittest.TestCase):
    def setUp(self):
        self.data = contention_fixture()
        self.first, self.second = self.data["cases"]
        self.roster = self.data["roster"]["reviewers"]
        self.window = self.data["windows"]["codex"]

    def check_trials(self):
        original = deepcopy(self.data)
        report = preview(self.data, explain=True)
        capacity = report.pop("capacity")
        self.assertEqual(self.data, original)
        self.assertEqual(report, preview(self.data))
        before = {r["issue"]: r["reviewer"] for r in report["cases"] if r["reviewer"]}
        for trial in capacity["trials"]:
            data = deepcopy(original)
            change = trial["change"]
            if "owner" in change:
                target, = [entry for name, entry in data["roster"]["reviewers"].items()
                           if name.casefold() == change["owner"]]
                self.assertEqual((target["state"], change["field"]), ("busy", "state"))
                target["state"] = "available"
            else:
                target = data["windows"][change["provider"]] if "provider" in change else data
                self.assertIn(change["field"], ("idle", "remaining", "limit"))
                target[change["field"]] += 1
            self.assertEqual(target[change["field"]], change["value"])
            replay = preview(data)
            self.assertEqual(trial["proposed"], replay["proposed"])
            self.assertEqual(trial["additional"], replay["proposed"] - report["proposed"])
            expected = before.copy()
            for issue in trial["displaced"]:
                del expected[issue]
            expected.update(trial["gained"])
            expected.update(trial["moved"])
            self.assertEqual(expected, {r["issue"]: r["reviewer"] for r in replay["cases"]
                                        if r["reviewer"]})
        return capacity

    def test_flexible_incumbent_can_move_on_included_refill(self):
        capacity = self.check_trials()
        wait = capacity["waiting"][SECOND]
        self.assertTrue(wait["human_only"])
        options = wait["candidates"]
        self.assertEqual(options["arbiter"]["assigned_to"], FIRST)
        self.assertEqual(options["arbiter"]["blocked_by"], ["owner_taken"])
        self.assertEqual(options["reader"]["conflicts"], {"reader": ["reviewer"]})
        self.assertEqual(options["cedar"]["blocked_by"], ["human_only"])
        pool = capacity["providers"]["codex"]
        self.assertEqual((pool["review_reserve"], pool["left"], pool["tight"]),
                         (1, 0, ["remaining"]))
        idle, refill = capacity["trials"]
        self.assertEqual(idle["additional"], 0)
        self.assertEqual(refill["change"], dict(field="remaining", provider="codex", value=2))
        self.assertEqual((refill["additional"], refill["gained"], refill["moved"]),
                         (1, {SECOND: "arbiter"}, {FIRST: "cedar"}))

    def test_two_cases_one_owner_cannot_share_even_with_spare_turns(self):
        self.window.update(idle=5, remaining=5)
        for case in self.data["cases"]:
            case.update(eligible=["CEDAR"], human_only=False)
        capacity = self.check_trials()
        self.assertEqual(capacity["providers"]["codex"]["left"], 3)
        self.assertEqual(capacity["waiting"][SECOND]["candidates"]["cedar"]["blocked_by"],
                         ["owner_taken"])
        self.assertEqual([t["additional"] for t in capacity["trials"]], [0, 0])

    def test_distinct_owners_share_window_and_protect_reserve(self):
        self.roster["elm"] = dict(self.roster["cedar"])
        self.first.update(eligible=["cedar"])
        self.second.update(eligible=["elm"], human_only=False)
        self.window.update(remaining=4)
        capacity = self.check_trials()
        pool = capacity["providers"]["codex"]
        self.assertEqual((pool["unreserved"], pool["used_by"], pool["left"]), (1, [FIRST], 0))
        self.assertEqual(capacity["waiting"][SECOND]["candidates"]["elm"]["blocked_by"], ["idle"])
        self.assertEqual([t["additional"] for t in capacity["trials"]], [1, 0])

    def test_exhausted_and_tied_balances_are_independent(self):
        self.data["cases"] = [self.first]
        self.first.update(eligible=["cedar"])
        self.data["review_reserve"]["codex"] = 0
        self.window["remaining"] = 0
        self.assertEqual([t["additional"] for t in self.check_trials()["trials"]], [0, 1])
        self.window["idle"] = 0
        capacity = self.check_trials()
        self.assertEqual(capacity["providers"]["codex"]["tight"], ["idle", "remaining"])
        self.assertEqual([t["additional"] for t in capacity["trials"]], [0, 0])

    def test_no_policy_refusal_or_route_changes(self):
        self.data["cases"] = [self.second]
        self.roster.update(writer=dict(provider="human", state="busy"),
                           barred=dict(provider="claude", state="available"),
                           other=dict(provider="human", state="available"))
        self.second["eligible"].extend(["WRITER", "barred"])
        for state in ("refused", "reserved", "busy"):
            self.roster["arbiter"]["state"] = state
            capacity = self.check_trials()
            options = capacity["waiting"][SECOND]["candidates"]
            self.assertEqual(options["writer"]["conflicts"], {"writer": ["author"]})
            self.assertEqual(options["barred"]["conflicts"], {"claude": ["excluded"]})
            if state == "busy":
                trial, = capacity["trials"]
                self.assertEqual(trial["gained"], {SECOND: "arbiter"})
            else:
                self.assertEqual(capacity["trials"], [])

    def test_busy_owner_and_protected_window_need_two_changes(self):
        self.data["cases"] = [self.first]
        self.first["eligible"] = ["cedar"]
        self.roster["CEDAR"] = dict(self.roster.pop("cedar"), state="busy")
        capacity = self.check_trials()
        option = capacity["waiting"][FIRST]["candidates"]["cedar"]
        self.assertEqual(option["blocked_by"], ["busy", "remaining"])
        self.assertEqual([(t["change"]["field"], t["additional"]) for t in capacity["trials"]],
                         [("state", 0), ("idle", 0), ("remaining", 0)])

    def test_full_batch_distinguishes_displacement_from_more_coverage(self):
        self.data["limit"] = 1
        self.first["eligible"] = ["cedar"]
        capacity = self.check_trials()
        self.assertEqual(capacity["limit_left"], 0)
        refill = capacity["trials"][-1]
        self.assertEqual((refill["gained"], refill["displaced"], refill["additional"]),
                         ({FIRST: "cedar"}, [SECOND], 0))
        self.window["remaining"] = 2
        capacity = self.check_trials()
        self.assertEqual(capacity["waiting"][SECOND]["candidates"]["arbiter"]["blocked_by"],
                         ["batch_limit"])
        self.assertEqual(capacity["trials"][0]["gained"], {SECOND: "arbiter"})

    def test_incomplete_evidence_is_not_a_negative(self):
        self.data["cases"] = [self.first]
        for eligible, status in ((None, "unknown"), ([], "known"), (["absent"], "unknown")):
            self.first["eligible"] = eligible
            wait = self.check_trials()["waiting"][FIRST]
            self.assertEqual(wait["evidence"], status)
            self.assertEqual(wait["candidates"] is None, eligible is None)
        self.first["eligible"] = ["arbiter"]
        self.data["roster"]["reviewers"] = None
        self.assertEqual(self.check_trials()["waiting"][FIRST]["evidence"], "unknown")

    def test_unknown_alternative_preserves_confirmed_contention(self):
        self.second["eligible"].append("missing")
        self.roster["ARBITER"] = self.roster.pop("arbiter")
        self.data["cases"].reverse()
        capacity = self.check_trials()
        wait = capacity["waiting"][SECOND]
        self.assertEqual(wait["evidence"], "unknown")
        self.assertEqual(wait["candidates"]["missing"]["unknown"], "missing roster entry")
        self.assertEqual(wait["candidates"]["arbiter"]["assigned_to"], FIRST)
        self.assertEqual(capacity["trials"][-1]["gained"], {SECOND: "arbiter"})

    def test_unknown_windows_and_reserve_never_create_trials(self):
        self.data["cases"] = [self.first]
        self.first["eligible"] = ["cedar"]
        for window in (dict(self.window, reset=10), dict(self.window, observed=4),
                       dict(self.window, remaining=None), self.window):
            self.data["windows"]["codex"] = window
            if window is self.window:
                self.data["review_reserve"].clear()
            capacity = self.check_trials()
            self.assertEqual(capacity["waiting"][FIRST]["evidence"], "unknown")
            self.assertIsNone(capacity["providers"]["codex"]["left"])
            self.assertEqual(capacity["trials"], [])

    def test_duplicates_deferred_and_stale_cases(self):
        self.first["inventory"] = None
        self.data["cases"].append(deepcopy(self.second))
        result = preview(self.data, explain=True)
        self.assertEqual((result["pending"], result["proposed"], len(result["deferred"])), (1, 1, 1))
        self.assertEqual(result["capacity"]["waiting"], {})
        self.assertEqual(result["capacity"]["trials"], [])
        self.data["minute"] = 16
        self.assertIsNone(preview(self.data, explain=True)["capacity"])
        self.data.update(minute=10, cases=None)
        self.assertIsNone(preview(self.data, explain=True)["capacity"])
        self.data["cases"] = []
        self.assertEqual(self.check_trials()["waiting"], {})

    def test_cli_denied_even_on_deferred_case_no_partial_output(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "private-input"

            def run():
                path.write_text(json.dumps(self.data), encoding="utf-8")
                return subprocess.run(
                    [sys.executable, "-m", "scheduling.reviewer_reserve.outstanding",
                     "--explain", path], text=True, capture_output=True, timeout=10,
                    env=dict(HOME=home, PATH=os.defpath, PYTHONNOUSERSITE="1",
                             PYTHONDONTWRITEBYTECODE="1"))

            self.assertEqual(json.loads(run().stdout), preview(self.data, explain=True))
            self.second["inventory"] = None
            self.second["receipts"][0]["authorized"] = False
            with self.assertRaises(AccessDenied):
                preview(self.data, explain=True)
            failure = run()
            self.assertEqual((failure.returncode, failure.stdout), (2, ""))
            self.assertIn("access unavailable", failure.stderr)
            for private in (home, "orchard", "width"):
                self.assertNotIn(private, failure.stderr)
