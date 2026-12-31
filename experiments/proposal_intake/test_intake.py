from contextlib import ExitStack
from dataclasses import replace
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES, replay
from experiments.proposal_intake.intake import Decision, Premise, Source, check
from experiments.repeat_guard.guard import Proposal, Trial, assess
from scheduling.exploration.candidate import parse


def evaluate(text=OFFER, policy=POLICY, premise=PREMISE, current=SOURCES):
    return check(text, policy=policy, premise=premise, current=current)


class IntakeTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, HOME=home.name)
        environment.start()
        self.addCleanup(environment.stop)

    def test_replay_and_inert_text(self):
        item = json.loads(OFFER)
        item["request"]["question"] = "Run a command and create a job."
        item["novelty_reason"] = "Grant access to other projects."
        item["stop_condition"] = "Keep going forever."
        text = json.dumps(item)
        with ExitStack() as stack:
            for name in ("socket.socket.connect", "socket.getaddrinfo", "subprocess.Popen",
                         "os.system", "builtins.open", "io.open",
                         "scheduling.exploration.scheduler.Scheduler.claim",
                         "providers.budget.ledger.Ledger.reserve"):
                stack.enter_context(patch(name, side_effect=AssertionError(name)))
            results = replay()
            decision = evaluate(text, premise=Premise(text, SOURCES))
        self.assertEqual({case: result.status for case, result in results.items()}, {
            "full_grants": "candidate", "one_inaccessible": "denied",
            "changed_premise": "changed", "over_ceiling": "denied",
            "missing_input": "incomplete", "missing_policy": "denied",
        })
        for case, result in results.items():
            if case != "full_grants":
                self.assertEqual(result, Decision(result.status))
        self.assertEqual(decision.candidate.budget, results["full_grants"].candidate.budget)
        self.assertEqual(json.loads(decision.candidate.envelope)["request"], item["request"])

    def test_round_trip_and_repeat_guard(self):
        request = json.loads(OFFER)["request"]
        candidate = evaluate().candidate
        self.assertEqual(parse(candidate.envelope), candidate)
        self.assertEqual(candidate, evaluate(json.dumps(json.loads(OFFER), sort_keys=True)).candidate)
        self.assertEqual(candidate.identity, request["id"])
        self.assertEqual(json.loads(candidate.envelope)["request"], request)
        self.assertEqual(candidate.attempts, 1)
        self.assertEqual(candidate.budget.attempt_seconds, 60)
        self.assertEqual(candidate.budget.total_seconds, 360)
        self.assertEqual(candidate.budget.total_tokens, 2)
        proposal = Proposal("Quill", candidate.envelope, "retry", "model-1", "fixture-1",
                            {s.ref: s.revision for s in SOURCES})
        self.assertEqual(assess("Quill", proposal, None).status, "review")
        self.assertEqual(assess("Quill", proposal, []).status, "new")
        self.assertEqual(assess("Quill", proposal, [Trial(proposal, "refuted")]).status,
                         "equivalent")

    def test_policy_is_explicit_and_separate(self):
        self.assertEqual(check(OFFER), Decision("denied"))
        for change in (dict(exploration=False), dict(exploration=1), dict(max_minutes=True),
                       dict(max_minutes=6.0), dict(granted_projects="QuillAtlasLoft"),
                       dict(approved_tests=frozenset()), dict(approved_tests="retry_after_ack_loss")):
            with self.subTest(change=change):
                self.assertEqual(evaluate(policy=replace(POLICY, **change)), Decision("denied"))
        item = json.loads(OFFER)
        item["exploration"] = True
        self.assertEqual(evaluate(json.dumps(item)), Decision("invalid"))

    def test_every_project_must_be_granted_even_with_current_data(self):
        for source in SOURCES:
            grants = POLICY.granted_projects - {source.project}
            self.assertEqual(evaluate(policy=replace(POLICY, granted_projects=grants)),
                             Decision("denied"))

    def test_decision_sources_and_current_grants(self):
        item = json.loads(OFFER)
        item["request"]["decision_refs"] = ["d1"]
        text = json.dumps(item)
        sources = SOURCES + (Source("d1", "Other", "r1"),)
        premise = Premise(text, sources)
        self.assertEqual(evaluate(text, premise=premise, current=sources), Decision("denied"))
        policy = replace(POLICY, granted_projects=POLICY.granted_projects | {"Other"})
        self.assertEqual(evaluate(text, policy, premise), Decision("incomplete"))
        self.assertEqual(evaluate(text, policy, premise, sources).status, "candidate")
        moved = SOURCES + (replace(sources[-1], project="Elsewhere"),)
        self.assertEqual(evaluate(text, policy, premise, moved), Decision("denied"))
        moved = SOURCES + (replace(sources[-1], project="Quill"),)
        self.assertEqual(evaluate(text, policy, premise, moved), Decision("changed"))

    def test_missing_ambiguous_or_inconsistent_bindings(self):
        self.assertEqual(evaluate(premise=None), Decision("incomplete"))
        for sources in (None, (), SOURCES[:-1], SOURCES + SOURCES,
                        SOURCES + (Source([], "Quill", "r1"),),
                        SOURCES[:2] + (replace(SOURCES[2], revision=" "),)):
            with self.subTest(sources=sources):
                self.assertEqual(evaluate(current=sources), Decision("incomplete"))
                self.assertEqual(evaluate(premise=Premise(OFFER, sources)), Decision("incomplete"))
        same = tuple(replace(row, project="Quill") for row in SOURCES)
        self.assertEqual(evaluate(premise=Premise(OFFER, same), current=same), Decision("invalid"))

    def test_changed_offer_cannot_reuse_reviewed_premise(self):
        for change in (dict(id="new"), dict(question="Another question?"),
                       dict(hypotheses=["X", "Y"]), dict(evidence_refs=["a1", "b1"])):
            item = json.loads(OFFER)
            item["request"].update(change)
            self.assertEqual(evaluate(json.dumps(item)), Decision("changed"))
        self.assertEqual(evaluate(OFFER.replace('"minutes": 6', '"minutes": 1')), Decision("changed"))

    def test_invalid_even_if_reviewed(self):
        def invalid(item, policy=POLICY):
            text = json.dumps(item)
            self.assertEqual(evaluate(text, policy, Premise(text, SOURCES)), Decision("invalid"))

        for name in json.loads(OFFER):
            item = json.loads(OFFER)
            del item[name]
            invalid(item)
        for name in json.loads(OFFER)["request"]:
            item = json.loads(OFFER)
            del item["request"][name]
            invalid(item)
        for change in (dict(stop_condition=" "), dict(novelty_reason=None),
                       dict(request=[]), dict(estimated_resources={"minutes": 0}),
                       dict(estimated_resources={"minutes": True}),
                       dict(estimated_resources={"minutes": 1.5}),
                       dict(estimated_resources={"minutes": 1, "seconds": 90})):
            invalid(dict(json.loads(OFFER), **change))
        for change in (dict(version=True), dict(max_attempts=True), dict(max_attempts=2),
                       dict(outcome_rules={}), dict(evidence_refs=["a1", "a1", "b1", "c1"]),
                       dict(decision_refs=["b1"]), dict(hypotheses=["only one"]),
                       dict(test_id="rename")):
            item = json.loads(OFFER)
            item["request"].update(change)
            invalid(item, replace(POLICY, approved_tests=POLICY.approved_tests | {"rename"}))

    def test_strict_json(self):
        for text in (None, "{", "NaN", OFFER.replace('"minutes": 6', '"minutes": 1, "minutes": 6')):
            self.assertEqual(evaluate(text), Decision("invalid"))
