"""Offline checks using a fresh scheduler and ledger for each simulation."""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.intake import check as intake
from scheduling.exploration.__main__ import CANDIDATE, observe
from scheduling.exploration.compatibility.__main__ import (
    ROUTE, START, fixture, offer, public_offer, replay,
)
from scheduling.exploration.compatibility.preflight import check
from scheduling.exploration.scheduler import Investigation
from scheduling.runway.planner import EPOCH


def state(trial):
    return deepcopy((trial.ledger.summary(), trial.planner.forecast("shared"),
                     trial.tokens, trial.seconds, trial.active, trial.jobs, trial.history))


class Compatibility(unittest.TestCase):
    def make(self, *args):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        return fixture(home.name, *args)

    @contextmanager
    def unchanged(self, trial):
        before = state(trial)
        # A reserve followed by a cancellation would pass a balance-only check.
        with ExitStack() as stack:
            methods = [stack.enter_context(patch.object(obj, name)) for obj, name in (
                (trial, "claim"), (trial.gate, "poll"), (trial.planner, "poll"),
                (trial.ledger, "reserve"))]
            yield
            for method in methods:
                method.assert_not_called()
        self.assertEqual(state(trial), before)

    def test_public_intake_and_guard_keep_exact_limits(self):
        trial, budget = self.make()
        with self.unchanged(trial):
            plan = public_offer(trial, budget)
        self.assertEqual(plan["status"], "incompatible")
        self.assertEqual(plan["shortfalls"], ["attempts", "request_tokens"])
        self.assertEqual((plan["steps"], plan["seconds"], plan["peak_tokens"]), (2, 120, 4))
        remaining = plan["remaining"]
        self.assertEqual((remaining["attempts"], remaining["request_seconds"],
                          remaining["request_tokens"]), (1, 360, 2))
        self.assertNotIn("outcome", plan)

    def test_access_and_missing_evidence_stop_before_probe(self):
        trial, budget = self.make()
        with self.unchanged(trial), patch.object(Investigation, "step") as step:
            for options, status in (
                (dict(policy=replace(POLICY, granted_projects=frozenset({"Quill", "Atlas"}))), "denied"),
                (dict(current=SOURCES[:2]), "incomplete"),
                (dict(current=(replace(SOURCES[0], revision="r2"),) + SOURCES[1:]), "changed"),
                (dict(history=None), "review"),
            ):
                self.assertEqual(public_offer(trial, budget, **options), {"status": status})
            for policy in (replace(POLICY, approved_tests=frozenset({"other"})),
                           replace(POLICY, granted_projects=frozenset({"Atlas"})),
                           replace(POLICY, exploration=False), None):
                self.assertEqual(offer(trial, budget, CANDIDATE, policy)["status"], "denied")
            step.assert_not_called()

    def test_candidate_identity_and_validation(self):
        trial, budget = self.make()
        with self.unchanged(trial):
            for change in (dict(test_id="other"), dict(max_attempts=True), dict(outcome_rules={})):
                item = json.loads(CANDIDATE)
                item["request"].update(change)
                self.assertEqual(offer(trial, budget, json.dumps(item))["status"], "invalid")
            self.assertEqual(offer(trial, None, CANDIDATE)["status"], "incomplete")
        self.assertEqual(offer(trial, budget, CANDIDATE)["claim"], "started")
        with self.unchanged(trial):
            self.assertEqual(offer(trial, budget, CANDIDATE), {"status": "running"})
            changed = json.loads(CANDIDATE)
            changed["request"]["question"] = "Different work?"
            self.assertEqual(offer(trial, budget, json.dumps(changed))["reason"], "request_changed")

    def test_each_request_limit_independently(self):
        trial, budget = self.make()
        with self.unchanged(trial):
            for section, field, limit, reason in (
                    ("request", "max_attempts", 1, "attempts"),
                    ("stop_condition", "seconds", 119, "request_seconds"),
                    ("stop_condition", "tokens", 4, "request_tokens")):
                item = json.loads(CANDIDATE)
                item[section][field] = limit
                plan = offer(trial, budget, json.dumps(item))
                self.assertEqual(plan["shortfalls"], [reason])
            policy = replace(POLICY, max_minutes=1)
            self.assertEqual(offer(trial, budget, CANDIDATE, policy)["shortfalls"], ["policy_seconds"])

    def test_expiry_before_first_or_second_step(self):
        for end in (START, START + 1):
            trial, budget = self.make(end)
            with self.unchanged(trial):
                plan = offer(trial, budget, CANDIDATE)
            if end == START:
                self.assertEqual(plan, dict(status="denied", reason="grant_expired"))
            else:
                self.assertEqual(plan["shortfalls"], ["grant_seconds"])
                self.assertEqual(plan["remaining"]["grant_seconds"], 60)

    def test_missing_or_malformed_route(self):
        trial, budget = self.make()
        with self.unchanged(trial):
            for route in (None, "Quill", list(ROUTE), (), ("Quill", []), ("", "codex")):
                plan = check(trial, route, CANDIDATE, policy=POLICY, budget_json=budget)
                self.assertEqual(plan["status"], "incomplete" if route is None else "invalid")

    def test_route_limits(self):
        trial, budget = self.make()
        trial.allocations[ROUTE] = replace(trial.allocations[ROUTE], seconds=119, tokens=4)
        with self.unchanged(trial):
            self.assertEqual(offer(trial, budget, CANDIDATE)["shortfalls"],
                             ["allocation_seconds", "allocation_tokens"])
        trial.allocations[ROUTE] = replace(trial.allocations[ROUTE], mode="off")
        with self.unchanged(trial):
            self.assertEqual(offer(trial, budget, CANDIDATE)["reason"], "off")

    def test_budget_limits_and_subminute_expiry(self):
        trial, budget = self.make()
        settings = json.loads(budget)
        grant = settings["grants"]["plan"]
        grant["amount"] = 4
        end = EPOCH + timedelta(minutes=START, seconds=119)
        grant["expires"] = end.strftime("%Y-%m-%dT%H:%M:%SZ")
        settings["routes"]["codex"]["funding"]["plan"] = 2
        budget = json.dumps(settings)
        trial.ledger.configure(budget)
        with self.unchanged(trial):
            plan = offer(trial, budget, CANDIDATE)
            self.assertEqual(plan["remaining"]["grant_seconds"], 119)
            self.assertEqual(plan["shortfalls"],
                             ["grant_seconds", "grant_tokens", "per_attempt_tokens"])
        grant["routes"] = []
        budget = json.dumps(settings)
        trial.ledger.configure(budget)
        with self.unchanged(trial):
            self.assertEqual(offer(trial, budget, CANDIDATE)["reason"], "route")

    def test_check_is_administrative_even_on_resume(self):
        trial, budget = self.make()
        for index in range(2):
            with self.unchanged(trial):
                for _ in range(3):
                    plan = check(trial, ROUTE, CANDIDATE, policy=POLICY, budget_json=budget)
                    self.assertEqual(plan["status"], "compatible")
                    self.assertEqual(plan["steps"], 2 - index)
                    self.assertEqual(plan["peak_tokens"], (5, 3)[index])
                    self.assertEqual(len(trial.history), index)
                    self.assertNotIn("outcome", plan)
            self.assertEqual(offer(trial, budget, CANDIDATE)["claim"], "started")
            observe(trial, START + index + 1)
        self.assertEqual([a["outcome"] for a in trial.history], ["checkpoint", "refuted"])
        self.assertEqual([a["tokens"] for a in trial.history], [2, 1])

    def test_probe_follows_scheduler_instead_of_assuming_two(self):
        trial, budget = self.make()
        candidate = intake(OFFER, policy=POLICY, premise=PREMISE, current=SOURCES).candidate

        def one_step(job):
            job.attempts += 1
            job.tokens += 2
            job.outcome = "refuted"

        with self.unchanged(trial), patch.object(Investigation, "step", one_step):
            plan = check(trial, ROUTE, candidate.envelope, policy=POLICY, budget_json=budget)
            self.assertEqual((plan["status"], plan["steps"]), ("compatible", 1))
            self.assertNotIn("outcome", plan)
        with self.unchanged(trial), patch.object(Investigation, "step", return_value=None):
            self.assertEqual(offer(trial, budget, CANDIDATE)["status"], "incomplete")

    def test_interruption_can_resume_with_time_left(self):
        trial, budget = self.make(START + 4)
        self.assertEqual(offer(trial, budget, CANDIDATE)["claim"], "started")
        self.assertEqual(trial.demand(START * 60 + 15), 45)
        observe(trial, START + 1, priority=True)
        before = state(trial)
        self.assertEqual(offer(trial, budget, CANDIDATE)["claim"], "priority demand")
        self.assertEqual(state(trial), before)
        observe(trial, START + 2)
        plan = offer(trial, budget, CANDIDATE)
        self.assertEqual((plan["steps"], plan["claim"]), (1, "started"))
        observe(trial, START + 3, reset=600)
        with self.unchanged(trial):
            self.assertEqual(offer(trial, budget, CANDIDATE), {"status": "completed"})
        self.assertEqual(trial.history[-1]["outcome"], "refuted")
        self.assertEqual(trial.seconds[ROUTE], 120)

    def test_replay(self):
        results = replay()
        public, = results["public"]["plans"]
        self.assertEqual(public["status"], "incompatible")
        self.assertEqual(public["shortfalls"], ["attempts", "request_tokens"])
        self.assertEqual(results["expired"]["plans"],
                         [dict(status="denied", reason="grant_expired")])
        for name in ("public", "expired"):
            self.assertEqual(results[name]["attempts"], [])
            self.assertEqual(results[name]["committed"], 0)
            self.assertEqual(results[name]["worker_seconds"], 0)
        control = results["control"]
        self.assertEqual((control["committed"], control["worker_seconds"]), (3, 120))
        self.assertEqual(control["attempts"][-1]["outcome"], "refuted")
        interrupted = results["interrupted"]
        self.assertEqual([a["outcome"] for a in interrupted["attempts"]], ["checkpoint"])
        self.assertEqual((interrupted["committed"], interrupted["worker_seconds"]), (2, 60))
        self.assertEqual(interrupted["plans"][1]["claim"], "priority demand")
        self.assertEqual(interrupted["plans"][2]["reason"], "grant_expired")
