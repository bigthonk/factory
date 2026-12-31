import copy
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scheduling.reviewer_reserve.held import select


class HeldTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(Path(__file__).with_name("held.json").read_text(encoding="utf-8"))
        self.holds = self.data["holds"]
        self.roster = self.data["roster"]
        self.window = self.data["windows"]["codex"]

    def first(self):
        return select(self.data)["cases"][0]

    def test_replay(self):
        original = copy.deepcopy(self.data)
        report = select(self.data)
        self.assertEqual(self.data, original)
        self.assertEqual((report["pending"], report["proposed"]), (6, 3))
        cases = report["cases"]
        self.assertEqual([(r["issue"], r["age"], r["reviewer"]) for r in cases], [
            ("orchard#1", 14, "pine"), ("grove#2", 12, "cedar"), ("grove#3", 10, "sage"),
            ("grove#4", 9, None), ("grove#5", 8, None), ("grove#6", 19, None)])
        self.assertEqual(cases[2]["excluded"], {"elm": "human_only"})
        self.assertEqual(cases[3]["excluded"], {"cedar": "owner_conflict", "pine": "owner_conflict"})
        self.assertEqual(cases[4]["excluded"], {"ash": "refused"})
        self.assertEqual(cases[5]["action"], "shared_capacity")

    def test_order_and_redeliveries(self):
        report = select(self.data)
        self.holds.reverse()
        for hold in self.holds:
            hold["eligible"].reverse()
        self.holds.append(dict(self.holds[-1], issue=" Orchard#1 ", eligible=["pine", "cedar", "CEDAR"]))
        self.data["roster"] = dict(reversed(list(self.roster.items())))
        self.assertEqual(select(self.data), report)

    def test_limit_and_ties(self):
        self.data["limit"] = 1
        self.holds[0]["ready"] = 8
        report = select(self.data)
        self.assertEqual(report["proposed"], 1)
        self.assertEqual(report["cases"][0]["issue"], "grove#2")
        self.assertEqual(report["cases"][1]["action"], "batch_limit")
        self.data["limit"] = 0
        self.assertEqual(select(self.data)["proposed"], 0)

    def test_owner_and_provider_exclusions_ignore_case_and_spaces(self):
        self.holds[0].update(owners=[" CeDAR ", "GEMINI"])
        self.assertEqual(self.first()["action"], "no_eligible_reviewer")
        self.assertEqual(self.first()["excluded"], {"cedar": "owner_conflict", "pine": "owner_conflict"})

    def test_human_only_does_not_substitute_or_borrow(self):
        self.holds[:] = [self.holds[3]]
        for state in ("reserved", "busy", "refused"):
            self.roster["sage"]["state"] = state
            row = self.first()
            self.assertIsNone(row["reviewer"])
            self.assertEqual(row["excluded"], {"sage": state, "elm": "human_only"})
        self.roster["sage"]["state"] = None
        self.assertEqual(self.first()["action"], "refresh_evidence")
        self.roster["sage"]["state"] = "available"
        self.holds.append(dict(self.holds[0], issue="grove#7"))
        self.assertEqual(select(self.data)["proposed"], 1)

    def test_limits_apply_to_turns_and_workers_across_owners(self):
        self.holds[:] = [self.holds[1], self.holds[-1]]
        for idle, remaining in [(2, 5), (5, 2), (3, 3), (1, 5), (5, 0)]:
            self.window.update(idle=idle, remaining=remaining)
            report = select(self.data)
            self.assertEqual(report["proposed"], max(0, min(idle, remaining) - 1))
            if not report["proposed"]:
                self.assertEqual(self.first()["excluded"], {"cedar": "no_unreserved_capacity"})
                self.assertFalse(self.first()["unknown"])

    def test_windows_and_reserve_must_be_known(self):
        self.holds[:] = [self.holds[1]]
        for change in (dict(observed=14), dict(observed=21), dict(observed=None),
                       dict(reset=20), dict(idle=True), dict(remaining=None)):
            self.data["windows"]["codex"] = dict(self.window, **change)
            self.assertEqual(self.first()["action"], "refresh_evidence")
        del self.data["windows"]["codex"]
        self.assertEqual(self.first()["unknown"], {"cedar": "missing window"})
        self.data["windows"]["codex"] = dict(self.window, observed=15)
        self.assertEqual(self.first()["reviewer"], "cedar")
        del self.data["review_reserve"]["codex"]
        self.assertEqual(self.first()["action"], "refresh_evidence")

    def test_unknown_is_not_an_empty_queue(self):
        self.data["holds"] = None
        self.assertIsNone(select(self.data)["pending"])
        self.data["holds"] = []
        self.assertEqual(select(self.data)["pending"], 0)
        for observed in (None, 21, 14, False):
            self.data["observed"] = observed
            self.assertIsNone(select(self.data)["proposed"])
            self.assertEqual(select(self.data)["reason"], "refresh_snapshot")

    def test_missing_inputs_and_independently_known_options(self):
        self.holds[:] = self.holds[:1]
        hold = self.holds[0]
        for key in ("eligible", "owners", "human_only"):
            self.holds[0] = dict(hold, **{key: None})
            self.assertEqual(self.first()["action"], "refresh_evidence")
        self.holds[0] = dict(hold, verified=None, eligible=["cedar", "unknown"])
        self.assertIsNone(self.first()["verified"])
        self.assertEqual(self.first()["reviewer"], "cedar")
        self.assertIn("unknown", self.first()["unknown"])
        self.data["roster"] = None
        self.assertEqual(self.first()["action"], "refresh_evidence")
        self.holds[0]["eligible"] = []
        self.assertEqual(self.first()["action"], "no_eligible_reviewer")

    def test_contention_with_an_unknown_alternative(self):
        first = self.holds[1]
        second = dict(first, issue="grove#8", ready=9, eligible=["cedar", "ghost"])
        self.holds[:] = [first, second]
        for limit, reason in [(4, "shared_capacity"), (1, "batch_limit")]:
            self.data["limit"] = limit
            assigned, waiting = select(self.data)["cases"]
            self.assertEqual(assigned["reviewer"], "cedar")
            self.assertIsNone(waiting["reviewer"])
            self.assertEqual(waiting["action"], reason)
            self.assertEqual(waiting["unknown"], {"ghost": "missing roster entry"})

    def test_empty_owners_cannot_establish_independence(self):
        self.holds[0]["owners"] = []
        self.assertEqual(self.first()["action"], "refresh_evidence")
        self.assertIsNone(self.first()["reviewer"])

    def test_stale_snapshot_still_validates_holds(self):
        self.holds[0]["human_only"] = "false"
        for observed in (14, 21, None):
            with self.assertRaises(ValueError):
                select(dict(self.data, observed=observed))

    def test_reject_conflicts_and_invalid_structure(self):
        for change in (dict(revision="new"), dict(human_only=1), dict(ready=6.0),
                       dict(authorized=False), dict(verified=1), dict(ready=21)):
            with self.assertRaises(ValueError):
                select(dict(self.data, holds=self.holds + [dict(self.holds[0], **change)]))
        for change in (dict(limit=True), dict(roster=dict(self.roster, CEDAR=self.roster["cedar"])),
                       dict(roster={"test": dict(provider="other", state="available")})):
            with self.assertRaises(ValueError):
                select(dict(self.data, **change))

    def test_all_three_case_eligibility_graphs_against_brute_force(self):
        # Two owners share one unreserved start. The third uses another pool.
        owners = ("cedar", "elm", "pine")
        subsets = [list(s) for n in range(4) for s in itertools.combinations(owners, n)]
        self.holds[:] = [dict(self.holds[0], issue="test#" + str(i)) for i in range(3)]
        for choices in itertools.product(subsets, repeat=3):
            for hold, eligible in zip(self.holds, choices):
                hold["eligible"] = eligible
            feasible = []
            for picks in itertools.product(*[group + [None] for group in choices]):
                if picks.count("cedar") + picks.count("elm") <= 1 and picks.count("pine") <= 1:
                    feasible.append(tuple(bool(p) for p in picks))
            assigned = [r["reviewer"] for r in select(self.data)["cases"]]
            self.assertEqual(tuple(map(bool, assigned)), max(feasible), choices)
            self.assertLessEqual(assigned.count("cedar") + assigned.count("elm"), 1)
            self.assertLessEqual(assigned.count("pine"), 1)
            for pick, group in zip(assigned, choices):
                self.assertIn(pick, group + [None])

    def test_cli_isolated_home(self):
        with tempfile.TemporaryDirectory() as home:
            def run(*args):
                return subprocess.run([sys.executable, "-m", "scheduling.reviewer_reserve",
                                       "--held", *args], env=dict(os.environ, HOME=home),
                                      text=True, capture_output=True)

            path = Path(home) / "cases.json"
            self.assertEqual(json.loads(run().stdout), select(self.data))
            self.data["limit"] = 1
            path.write_text(json.dumps(self.data), encoding="utf-8")
            self.assertEqual(json.loads(run(path).stdout), select(self.data))
            path.write_text('{"limit":1,"limit":2}', encoding="utf-8")
            error = run(path)
            self.assertEqual((error.returncode, error.stdout), (2, ""))
            self.assertIn("duplicate key", error.stderr)
