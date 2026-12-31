from dataclasses import replace
import json
from tempfile import TemporaryDirectory
import unittest

from experiments.repeat_guard.__main__ import example
from experiments.repeat_guard.guard import Proposal, Trial, assess
from scheduling.exploration.__main__ import CANDIDATE, ROUTE, fixture, observe


PROJECT, _ = ROUTE
BASE = Proposal(PROJECT, CANDIDATE, "duplicate-after-retry", "model-1",
                "store-1", {"report-a": "r1", "report-b": "r2"})
NEGATIVE = Trial(BASE, "refuted")


def offer(key="retry-2", **fields):
    item = json.loads(CANDIDATE)
    item["request"].update(id=key, **fields)
    return replace(BASE, candidate=json.dumps(item))


class RepeatGuard(unittest.TestCase):
    def test_fixture_replay(self):
        report = example()
        self.assertEqual(report["fixture_outcomes"], ["checkpoint", "refuted"])
        self.assertEqual({case: d["status"] for case, d in report["decisions"].items()}, {
            "first_offer": "new", "after_negative": "equivalent",
            "renamed": "equivalent", "changed_model": "repeat",
            "repeated_outage": "review", "independent_replication": "review",
        })
        self.assertEqual(report["avoided_equivalents"], 2)
        self.assertEqual(report["retained_for_intake"], 2)
        self.assertEqual(report["held_for_review"], 2)

    def test_scheduler_alone_accepts_renamed_work(self):
        with TemporaryDirectory() as home:
            scheduler = fixture(home)
            observe(scheduler, 296)
            observe(scheduler, 297)
            self.assertEqual(scheduler.claim(297, *ROUTE, CANDIDATE), "started")
            observe(scheduler, 298)
            self.assertEqual(scheduler.claim(298, *ROUTE, CANDIDATE), "started")
            observe(scheduler, 299)
            past = [Trial(BASE, row["outcome"]) for row in scheduler.history]
            renamed = offer(question="Could the retry duplicate a save?")
            decision = assess(PROJECT, renamed, past)
            self.assertEqual(decision.status, "equivalent")
            self.assertIn("refuted", decision.reason)
            self.assertFalse(scheduler.active)
            self.assertEqual(scheduler.claim(299, *ROUTE, renamed.candidate), "started")

    def test_wording_and_resource_limits_cannot_create_novelty(self):
        item = json.loads(offer(question="Once or twice?", hypotheses=["A", "B"],
                                max_attempts=3, evidence_refs=["report-b", "report-a"]).candidate)
        item["novelty_reason"] = "Please run this again."
        item["stop_condition"]["seconds"] = 180
        renamed = replace(BASE, candidate=json.dumps(item))
        for result in ("supported", "refuted"):
            decision = assess(PROJECT, renamed, [Trial(BASE, result)])
            self.assertEqual(decision.status, "equivalent")
            self.assertIn(result, decision.reason)

    def test_material_changes_and_duplicate_history(self):
        for field, value in (("model_version", "model-2"), ("fixture_revision", "store-2"),
                             ("evidence_revisions", {"report-a": "r2", "report-b": "r1"})):
            changed = replace(offer(), **{field: value})
            decision = assess(PROJECT, changed, [NEGATIVE, Trial(BASE, "checkpoint"), NEGATIVE])
            self.assertEqual(decision.status, "repeat")
            self.assertIn(field, decision.reason)

    def test_repeat_limit_spans_versions_and_prior_matches_survive(self):
        changed = replace(offer(), model_version="model-2")
        third = replace(offer("retry-3"), fixture_revision="store-2")
        for history in ([NEGATIVE, Trial(changed, "supported")],
                        [Trial(changed, "supported"), NEGATIVE]):
            decision = assess(PROJECT, third, history)
            self.assertEqual(decision.status, "review")
            self.assertIn("one repeat", decision.reason)
            for proposal, outcome in ((offer("retry-4"), "refuted"), (changed, "supported")):
                match = assess(PROJECT, proposal, history)
                self.assertEqual(match.status, "equivalent")
                self.assertIn(outcome, match.reason)
        self.assertEqual(assess(PROJECT, third, [NEGATIVE, Trial(changed, "pending")]).status,
                         "review")

    def test_absence_is_never_a_result(self):
        self.assertEqual(assess(PROJECT, BASE, None).status, "review")
        for outcome in (None, "outage", "pending", "checkpoint", "request limit", "unknown"):
            history = [Trial(BASE, outcome)]
            for proposal in (offer(), replace(offer(), model_version="model-2")):
                decision = assess(PROJECT, proposal, history)
                self.assertEqual(decision.status, "review")
                self.assertNotIn("refuted", decision.reason)
        conflict = [NEGATIVE, Trial(offer(), "supported")]
        decision = assess(PROJECT, BASE, conflict)
        self.assertEqual(decision.status, "review")
        self.assertIn("conflicting", decision.reason)

    def test_independent_replication_always_requires_review(self):
        for history in ([], [NEGATIVE]):
            decision = assess(PROJECT, offer(), history, replication=True)
            self.assertEqual(decision.status, "review")
            self.assertIn("replication", decision.reason)
        self.assertEqual(assess(PROJECT, BASE, [], replication=None).status, "review")

    def test_ambiguous_history_does_not_unlock_a_repeat(self):
        changed = replace(offer(), model_version="model-2")
        for row in (None, Trial(replace(BASE, project=None), "supported"),
                    Trial(replace(BASE, fixture_revision="other"), "refuted"),
                    Trial(BASE, "supported")):
            decision = assess(PROJECT, changed, [NEGATIVE, row])
            self.assertEqual(decision.status, "review")

    def test_one_request_cannot_supply_history_for_two_hypotheses(self):
        conflict = Trial(replace(BASE, hypothesis_id="other"), "supported")
        for history in ([conflict, NEGATIVE], [NEGATIVE, conflict]):
            for proposal in (offer(), replace(offer(), model_version="model-2")):
                decision = assess(PROJECT, proposal, history)
                self.assertEqual(decision.status, "review")
                self.assertIn("reused", decision.reason)

    def test_checkpoint_and_completion_use_scheduler_json_equality(self):
        compact = replace(BASE, candidate=json.dumps(json.loads(CANDIDATE), sort_keys=True))
        history = [Trial(BASE, "checkpoint"), Trial(compact, "refuted")]
        self.assertEqual(assess(PROJECT, offer(), history).status, "equivalent")
        edited = offer("retry-1", question="Changed mid-trial?")
        self.assertEqual(assess(PROJECT, offer(), [NEGATIVE, Trial(edited, "pending")]).status,
                         "review")

    def test_project_filter_precedes_candidate_inspection(self):
        foreign = replace(BASE, project="red")
        for candidate in (CANDIDATE, "invalid"):
            trial = Trial(replace(foreign, candidate=candidate), "refuted")
            self.assertEqual(assess(PROJECT, BASE, [trial]), assess(PROJECT, BASE, []))
            self.assertEqual(assess(PROJECT, trial.proposal, [NEGATIVE]).status, "review")
        self.assertEqual(assess("red", foreign, [NEGATIVE]).status, "new")
        other = replace(offer(), hypothesis_id="different")
        self.assertEqual(assess(PROJECT, other, [NEGATIVE]).status, "new")

    def test_missing_or_ambiguous_inputs_require_review(self):
        for invalid in (replace(BASE, hypothesis_id=""), replace(BASE, model_version=None),
                        replace(BASE, fixture_revision=" "), replace(BASE, candidate="invalid"),
                        replace(BASE, evidence_revisions={"report-a": "r1"}),
                        replace(BASE, evidence_revisions={"report-a": "", "report-b": "r2"}),
                        offer(evidence_refs=["report-a", "report-a", "report-b"]),
                        offer(test_id="other"), offer(outcome_rules={})):
            self.assertEqual(assess(PROJECT, invalid, []).status, "review")
            self.assertEqual(assess(PROJECT, BASE, [Trial(invalid, "refuted")]).status, "review")
        for changed in (offer(decision_refs=[]), replace(offer(evidence_refs=[]),
                                                        evidence_revisions={}),
                        replace(BASE, model_version="model-2"),
                        replace(BASE, hypothesis_id="other")):
            self.assertEqual(assess(PROJECT, changed, [NEGATIVE]).status, "review")

    def test_revision_snapshot_cannot_be_rewritten_by_caller(self):
        revisions = dict(BASE.evidence_revisions)
        past = replace(BASE, evidence_revisions=revisions)
        revisions["report-a"] = "r3"
        changed = replace(offer(), evidence_revisions=revisions)
        self.assertEqual(assess(PROJECT, changed, [Trial(past, "refuted")]).status, "repeat")
