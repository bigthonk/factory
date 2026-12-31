"""Offline end-to-end schedule with only the local CLI boundary simulated."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.exograph_retry_executor import executor
from examples.exograph_retry_executor.test_executor import Fixture
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.intake import check as intake
from experiments.single_attempt import adapter
from experiments.single_attempt.__main__ import replay
from experiments.single_attempt.adapter import schedule
from scheduling.exploration.compatibility.__main__ import ROUTE, START, fixture, public_offer
from scheduling.runway.planner import EPOCH


IDENTITY = json.loads(OFFER)["request"]["id"]
APPROVAL = executor.Approval(POLICY, executor.RETRY)


class SingleAttempt(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.trial, self.budget = fixture(home.name)
        self.history = []
        self.note = Fixture()
        commands = patch.object(subprocess, "run", side_effect=self.note.command)
        self.command = commands.start()
        self.addCleanup(commands.stop)

    def submit(self, **changes):
        inputs = dict(offer=OFFER, approval=APPROVAL, current=SOURCES,
                      history=self.history, binary=sys.executable)
        return schedule(self.trial, self.budget, **dict(inputs, **changes))

    @contextmanager
    def no_claim(self):
        before = self.trial.ledger.summary()
        with patch.object(self.trial, "claim") as claim, \
                patch.object(self.trial.ledger, "reserve") as reserve:
            yield
            claim.assert_not_called()
            reserve.assert_not_called()
        self.assertEqual(self.trial.ledger.summary(), before)
        self.assertFalse(self.trial.jobs or self.trial.active or self.trial.history)
        self.assertFalse(self.trial.seconds or self.trial.tokens or self.history)
        self.command.assert_not_called()

    def test_original_simulator_rejected_then_one_measured_attempt(self):
        trial = self.trial
        with self.no_claim():
            simulator = public_offer(trial, self.budget)
        self.assertEqual(simulator["status"], "incompatible")
        self.assertEqual(simulator["shortfalls"], ["attempts", "request_tokens"])
        self.assertEqual((simulator["steps"], simulator["peak_tokens"]), (2, 4))

        def observe_launch(*args, **kwargs):
            active, = trial.active.values()
            self.assertEqual(trial.ledger.attempt(active.task.key)["state"], "started")
            self.assertEqual([t.outcome for t in self.history], ["pending"])
            return self.note.command(*args, **kwargs)

        self.command.side_effect = observe_launch
        with patch.object(trial.ledger, "reserve", wraps=trial.ledger.reserve) as reserve:
            result = self.submit()
            self.assertEqual(result["simulator"], simulator)
            self.assertEqual(result["plan"], dict(status="compatible", executor_id=executor.RETRY,
                                                  steps=1, seconds=60, peak_tokens=2, shortfalls=[]))
            self.assertEqual(result["status"], "measured")
            self.assertEqual((result["copies"], result["observation"]), (2, "duplicate_save"))
            self.assertEqual(self.submit(), {"status": "equivalent"})
            self.assertEqual(self.submit(history=[]), {"status": "review"})
            reserve.assert_called_once()
        held, = reserve.call_args.args
        self.assertEqual((held.maximum, held.lasts), (2, 60))
        self.assertEqual(trial.ledger.attempt(held.key)["state"], "settled")
        self.assertEqual(trial.ledger.attempt(held.key)["charged"], {"plan": 2})
        self.assertEqual(trial.history, [dict(minute=START, request_id=IDENTITY,
                                              attempt_id=held.key, tokens=2, seconds=60,
                                              outcome="supported")])
        self.assertEqual(result["attempt"], trial.history[0])
        self.assertFalse(trial.active)
        self.assertEqual((trial.tokens[ROUTE], trial.seconds[ROUTE]), (2, 60))
        candidate = intake(OFFER, policy=POLICY, current=SOURCES, premise=PREMISE).candidate
        self.assertEqual(trial.jobs[IDENTITY].candidate, candidate)
        record, = self.history
        self.assertEqual(record.outcome, "supported")
        self.assertEqual(record.proposal.candidate, candidate.envelope)
        self.assertEqual(record.proposal.fixture_revision, executor.RETRY)
        _, first, retry = self.note.appends
        self.assertEqual(first["observations"][0]["text"], IDENTITY)
        self.assertEqual(retry["observations"], first["observations"])
        self.assertNotEqual(first["expected_checksum"], retry["expected_checksum"])
        self.assertEqual(self.command.call_args_list[3].kwargs["stdout"], subprocess.DEVNULL)
        self.assertTrue(self.note.synced)
        self.assertFalse(self.note.home.exists())

    def test_profile_drift_cannot_redefine_the_request(self):
        with self.no_claim():
            for change in (dict(attempts=2), dict(seconds=61), dict(tokens=3),
                           dict(accepts_original_id=False), dict(test_id="other")):
                profile = replace(adapter.PROFILE, **change)
                with self.subTest(change=change), patch.object(adapter, "PROFILE", profile):
                    self.assertEqual(self.submit()["plan"],
                                     dict(status="incompatible", reason="profile_mismatch"))

    def test_request_and_policy_balances_independently_limit_the_plan(self):
        # Frozen intake cannot emit smaller totals. Exercise the comparison
        # directly with one reduced balance at a time.
        candidate = intake(OFFER, policy=POLICY, current=SOURCES, premise=PREMISE).candidate
        with self.no_claim():
            remaining = public_offer(self.trial, self.budget)["remaining"]
            for field, left in (("attempts", 0), ("request_seconds", 59),
                                ("policy_seconds", 59), ("request_tokens", 1)):
                with self.subTest(field=field):
                    plan = adapter._plan(candidate, {**remaining, field: left})
                    self.assertEqual(plan["status"], "incompatible")
                    self.assertEqual(plan["shortfalls"], [field])

    def test_expired_and_too_short_grants(self):
        for seconds in (0, 59):
            self.configure(seconds=seconds)
            with self.subTest(seconds=seconds), self.no_claim():
                result = self.submit()
                if seconds == 0:
                    self.assertEqual(result, dict(status="denied", reason="grant_expired"))
                else:
                    self.assertEqual(result["status"], "incompatible")
                    self.assertEqual(result["plan"]["shortfalls"], ["grant_seconds"])

    def configure(self, *, seconds=60, amount=2, maximum=2):
        policy = json.loads(self.budget)
        end = EPOCH + timedelta(minutes=START, seconds=seconds)
        policy["grants"]["plan"].update(amount=amount, expires=end.strftime("%Y-%m-%dT%H:%M:%SZ"))
        policy["routes"]["codex"]["funding"]["plan"] = maximum
        self.budget = json.dumps(policy)
        self.trial.ledger.configure(self.budget)

    def test_shortfalls_before_claim_and_exact_fit(self):
        allocation = self.trial.allocations[ROUTE]
        for field, value, reason in (("workers", 0, "workers"), ("seconds", 59, "allocation_seconds"),
                                     ("tokens", 1, "allocation_tokens")):
            self.trial.allocations[ROUTE] = replace(allocation, **{field: value})
            with self.subTest(field=field), self.no_claim():
                self.assertEqual(self.submit()["plan"]["shortfalls"], [reason])
        self.trial.allocations[ROUTE] = replace(allocation, tokens=2, seconds=60)
        for change, reason in ((dict(amount=1), "grant_tokens"),
                               (dict(maximum=1), "per_attempt_tokens")):
            self.configure(**change)
            with self.subTest(reason=reason), self.no_claim():
                self.assertEqual(self.submit()["plan"]["shortfalls"], [reason])
        self.configure()
        self.assertEqual(self.submit()["status"], "measured")
        self.assertTrue(self.trial.ledger.summary()["grants"]["plan"]["expired"])

    def test_refusals_do_not_disclose_or_reserve(self):
        with self.no_claim():
            for project in POLICY.granted_projects:
                policy = replace(POLICY, granted_projects=POLICY.granted_projects - {project})
                self.assertEqual(self.submit(approval=replace(APPROVAL, policy=policy)),
                                 {"status": "denied"})
            for invalid in (None, POLICY, replace(APPROVAL, executor_id=executor.READ_FIRST),
                            replace(APPROVAL, executor_id="unknown"),
                            replace(APPROVAL, policy=replace(POLICY, max_minutes=5))):
                self.assertEqual(self.submit(approval=invalid), {"status": "denied"})
            self.assertEqual(self.submit(current=SOURCES[:-1]), {"status": "incomplete"})
            self.assertEqual(self.submit(offer=OFFER.replace(IDENTITY, "other")), {"status": "changed"})
            self.assertEqual(self.submit(offer=OFFER.replace("retry the same", "skip the")),
                             {"status": "changed"})
            self.assertEqual(self.submit(history=None), {"status": "review"})

    def test_bad_binary_keeps_authorized_preflight_without_claiming(self):
        with self.no_claim():
            result = self.submit(binary="exograph")
            self.assertEqual(result["status"], "invalid_binary")
            self.assertEqual(result["simulator"]["status"], "incompatible")
            self.assertEqual(result["plan"]["status"], "compatible")
            self.assertNotIn("attempt", result)

    def test_priority_still_vetoes_compatible_plan(self):
        self.trial.demand(START * 60)
        with patch.object(self.trial.ledger, "reserve") as reserve:
            result = self.submit()
            self.assertEqual(result["status"], "deferred")
            self.assertEqual(result["reason"], "priority demand")
            reserve.assert_not_called()
        self.assertFalse(self.trial.jobs or self.history)
        self.command.assert_not_called()

    def test_incomplete_observation_charged_once_without_verdict(self):
        self.note.fault = "truncated"
        result = self.submit()
        self.assertEqual(result["status"], "outage")
        self.assertNotIn("copies", result)
        self.assertNotIn("observation", result)
        self.assertEqual(self.submit(), {"status": "review"})
        self.assertEqual([t.outcome for t in self.history], ["outage"])
        self.assertEqual([a["outcome"] for a in self.trial.history], ["outage"])
        self.assertEqual(self.trial.ledger.summary()["grants"]["plan"]["committed"], 2)

    def test_failed_handoff_consumes_the_reservation(self):
        with patch.object(executor, "run", return_value=dict(status="invalid_binary")):
            result = self.submit()
        self.assertEqual(result["status"], "outage")
        self.assertEqual(self.submit(), {"status": "review"})
        self.assertEqual([t.outcome for t in self.history], ["outage"])
        self.assertEqual([a["outcome"] for a in self.trial.history], ["outage"])

    def test_history_alone_blocks_a_new_dispatcher_after_timeout(self):
        self.note.fault = "timeout"
        self.assertEqual(self.submit()["status"], "outage")
        with TemporaryDirectory() as home:
            self.trial, self.budget = fixture(home)
            with patch.object(self.trial.ledger, "reserve") as reserve:
                self.assertEqual(self.submit(), {"status": "review"})
                reserve.assert_not_called()

    def test_only_complete_single_save_refutes(self):
        self.note.fault = "idempotent"
        result = replay(sys.executable)
        self.assertEqual(result["copies"], 1)
        self.assertEqual(result["observation"], "single_save")
        self.assertEqual(result["attempt"]["outcome"], "refuted")
        self.assertEqual(result["ledger"]["state"], "settled")
        self.assertEqual(result["resubmission"], "equivalent")
