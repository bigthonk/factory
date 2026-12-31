"""Check marginal coverage against independent single changes to the same snapshot."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from metrics.review_capacity_cost.marginal import marginal
from review.disposition_state.state import AccessDenied
from scheduling.reviewer_reserve.outstanding import preview
from scheduling.reviewer_reserve.replay import contention_fixture


GRID, WIDTH = "orchard#grid", "orchard#width"


class MarginalTests(unittest.TestCase):
    def setUp(self):
        self.data = contention_fixture()
        self.grid, self.width = self.data["cases"]
        self.window = self.data["windows"]["codex"]
        self.roster = self.data["roster"]["reviewers"]

    def compare_trials(self):
        original = deepcopy(self.data)
        report = marginal(self.data)
        self.assertEqual(self.data, original)
        before = report["current"]
        self.assertEqual(report["covered"], len(before))
        self.assertEqual(report["pending"], len(before) + len(report["waiting"]))
        for name, trials in report["scenarios"].items():
            for target, trial in trials.items():
                data = deepcopy(original)
                if name == "independent_reviewer":
                    owner, = [entry for key, entry in data["roster"]["reviewers"].items()
                              if key.casefold() == target]
                    self.assertEqual(owner["state"], "busy")
                    owner["state"] = "available"
                else:
                    field = {"included_turn": "remaining", "idle_worker": "idle"}[name]
                    data["windows"][target][field] += 1
                after = {r["issue"]: r["reviewer"] for r in preview(data)["cases"] if r["reviewer"]}
                self.assertEqual(trial["covered"], len(after))
                self.assertEqual(trial["net"], len(after) - len(before))
                self.assertEqual(trial["newly_covered"], {k: after[k] for k in after.keys() - before})
                self.assertEqual(trial["moved"], {k: after[k] for k in after.keys() & before.keys()
                                                  if before[k] != after[k]})
                self.assertEqual(trial["displaced"], sorted(before.keys() - after.keys()))
        return report

    def test_turn_releases_human_for_width_worker_does_not(self):
        self.data["cases"].extend(deepcopy(self.data["cases"]))
        result = self.compare_trials()
        self.assertEqual((result["pending"], result["current"]), (2, {GRID: "arbiter"}))
        self.assertEqual(result["review_reserve"], {"codex": 1})
        wait = result["waiting"][WIDTH]
        self.assertTrue(wait["human_only"])
        self.assertEqual(wait["outcome"], "more_coverage")
        self.assertEqual(wait["gains"], [dict(scenario="included_turn", target="codex", net=1)])
        trials = result["scenarios"]
        self.assertEqual(trials["included_turn"]["codex"], dict(
            value=2, covered=2, net=1, newly_covered={WIDTH: "arbiter"},
            moved={GRID: "cedar"}, displaced=[]))
        self.assertEqual(trials["idle_worker"]["codex"]["covered"], 1)
        self.assertEqual(trials["independent_reviewer"], {})

    def test_two_independent_options_do_not_count_one_case_twice(self):
        self.roster["Elm"] = dict(provider="human", state="busy")
        self.width["eligible"].extend(["elm", "ELM"])
        result = self.compare_trials()
        self.assertEqual(list(result["waiting"]), [WIDTH])
        self.assertEqual(len(result["waiting"][WIDTH]["gains"]), 2)
        reviewer = result["scenarios"]["independent_reviewer"]["elm"]
        self.assertEqual(reviewer["newly_covered"], {WIDTH: "elm"})
        self.assertEqual(reviewer["net"], 1)
        self.assertEqual(reviewer["moved"], {})

    def test_worker_only_helps_if_turns_survive_ordinary_reserve(self):
        self.window.update(idle=1, remaining=2)
        trials = self.compare_trials()["scenarios"]
        self.assertEqual(trials["idle_worker"]["codex"]["net"], 1)
        self.assertEqual(trials["included_turn"]["codex"]["net"], 0)
        self.window["remaining"] = 1
        result = self.compare_trials()
        self.assertEqual(result["waiting"][WIDTH]["outcome"], "no_gain")
        for name in ("idle_worker", "included_turn"):
            self.assertEqual(result["scenarios"][name]["codex"]["net"], 0)

    def test_human_policy_roles_and_reserved_or_refused_reviewers_stay_fixed(self):
        self.roster.update(writer=dict(provider="human", state="busy"),
                           elm=dict(provider="human", state="refused"),
                           oak=dict(provider="claude", state="busy"))
        self.roster["arbiter"]["state"] = "reserved"
        self.width["eligible"].extend(["writer", "elm", "oak"])
        result = self.compare_trials()
        self.assertEqual(result["covered"], 0)
        self.assertEqual(result["scenarios"]["independent_reviewer"], {})
        self.assertEqual(result["scenarios"]["included_turn"]["codex"]["newly_covered"],
                         {GRID: "cedar"})
        self.assertEqual(result["scenarios"]["idle_worker"]["codex"]["covered"], 0)
        wait = result["waiting"][WIDTH]
        self.assertEqual((wait["outcome"], wait["gains"]), ("policy_blocked", []))
        self.assertEqual(wait["excluded"], dict(arbiter="reserved", cedar="human_only",
                                                reader="owner_conflict", writer="owner_conflict",
                                                oak="owner_conflict", elm="refused"))

    def test_replacement_at_limit_is_not_an_increase(self):
        self.data["limit"] = 1
        self.grid["eligible"] = ["cedar"]
        result = self.compare_trials()
        self.assertEqual(result["current"], {WIDTH: "arbiter"})
        self.assertEqual(result["waiting"][GRID]["outcome"], "replacement")
        trial = result["scenarios"]["included_turn"]["codex"]
        self.assertEqual(trial["newly_covered"], {GRID: "cedar"})
        self.assertEqual((trial["displaced"], trial["net"]), ([WIDTH], 0))
        self.assertEqual(set(result["scenarios"]),
                         {"idle_worker", "included_turn", "independent_reviewer"})

    def test_batch_limit_alone_is_outside_the_three_scenarios(self):
        self.data["limit"] = 0
        self.data["cases"] = [self.width]
        result = self.compare_trials()
        self.assertEqual(result["limit"], 0)
        self.assertFalse(any(result["scenarios"].values()))
        self.assertEqual(result["waiting"][WIDTH]["outcome"], "untested")

    def test_eligibility_gap_empty_list_and_partial_positive(self):
        for eligible in (None, ["absent"], []):
            self.width["eligible"] = eligible
            result = marginal(self.data)
            missing = eligible != []
            self.assertEqual(result["incomplete_cases"], [WIDTH] if missing else [])
            self.assertEqual(result["waiting"][WIDTH]["outcome"],
                             "incomplete" if missing else "policy_blocked")
        self.width["eligible"] = ["arbiter", "absent"]
        wait = marginal(self.data)["waiting"][WIDTH]
        self.assertEqual((wait["outcome"], wait["evidence"]), ("more_coverage", "unknown"))

    def test_missing_incumbent_window_does_not_prove_no_gain(self):
        self.roster["birch"] = dict(provider="gemini", state="available")
        self.grid["eligible"].append("birch")
        self.data["windows"]["gemini"] = dict(self.window, remaining=4)
        self.data["review_reserve"]["gemini"] = 0
        self.data["windows"]["gemini"]["idle"] = 0
        self.window["observed"] = 4
        result = self.compare_trials()
        self.assertIn("codex", result["unknown_pools"])
        self.assertEqual(result["incomplete_cases"], [GRID])
        self.assertEqual(set(result["scenarios"]["included_turn"]), {"gemini"})
        self.assertEqual(result["waiting"][WIDTH]["outcome"], "more_coverage")
        self.data["windows"]["gemini"]["remaining"] = 0
        self.assertEqual(marginal(self.data)["waiting"][WIDTH]["outcome"], "incomplete")

    def test_unknown_queue_empty_queue_and_unadmitted_case(self):
        self.width["inventory"] = None
        result = marginal(self.data)
        self.assertEqual((result["pending"], result["deferred"]), (1, {WIDTH: "missing_inventory"}))
        self.data["minute"] = 16
        stale = marginal(self.data)
        self.assertEqual(stale["reason"], "refresh_snapshot")
        self.data.update(minute=10, cases=None)
        missing = marginal(self.data)
        self.assertEqual(missing["reason"], "missing_holds")
        for batch in (stale, missing):
            for key in ("pending", "covered", "waiting", "scenarios", "deferred"):
                self.assertIsNone(batch[key])
        self.data["cases"] = []
        result = marginal(self.data)
        self.assertEqual((result["pending"], result["covered"], result["waiting"]), (0, 0, {}))

    def test_cli_authorization_and_invalid_input_fail_without_partial_output(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "batch.json"

            def run(text=None):
                args = [sys.executable, "-m", "metrics.review_capacity_cost", "--marginal"]
                if text is not None:
                    path.write_text(text, encoding="utf-8")
                    args.append(path)
                return subprocess.run(args, text=True, capture_output=True, timeout=10,
                                      env=dict(HOME=home, PATH=os.defpath, PYTHONNOUSERSITE="1",
                                               PYTHONDONTWRITEBYTECODE="1"))

            self.assertEqual(json.loads(run().stdout), marginal(self.data))
            self.width["inventory"] = None
            self.assertEqual(json.loads(run(json.dumps(self.data)).stdout), marginal(self.data))
            self.width["receipts"][0]["authorized"] = None
            with self.assertRaises(AccessDenied):
                marginal(self.data)
            error = run(json.dumps(self.data))
            self.assertIn("access unavailable", error.stderr)
            for proc in (error, run('{"orchard":1,"orchard":2}'), run("{}")):
                self.assertEqual((proc.returncode, proc.stdout), (2, ""))
                for private in (home, "orchard", "width", "Traceback"):
                    self.assertNotIn(private, proc.stderr)
