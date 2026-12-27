from dataclasses import replace
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.proposal_intake.intake import check
from metrics.investigation_followup.followup import assess
from metrics.investigation_followup.replay import fixture
from scheduling.exploration.candidate import parse


class FollowupTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, HOME=home.name)
        environment.start()
        self.addCleanup(environment.stop)
        self.data = fixture()
        self.item = self.data["investigations"][0]
        self.task = self.data["tasks"][0]
        self.plan = self.data["baselines"][0]
        self.delivery = self.data["deliveries"][0]
        self.action = self.data["observations"][0]
        self.review = self.data["acceptances"][0]

    def one(self, **changes):
        data = dict(self.data, tasks=[self.task], baselines=[self.plan],
                    deliveries=[self.delivery], observations=[self.action],
                    acceptances=[self.review])
        return assess(**dict(data, **changes))

    def test_replay_denominators_and_order(self):
        report = assess(**self.data)
        self.assertEqual(report["status"], "measured")
        for name, n, d in (
            ("results_with_eligible_tasks", 1, 1), ("results_with_change", 1, 1),
            ("delivered", 5, 5), ("observed", 4, 5), ("reviewed", 4, 4),
            ("accepted", 4, 4), ("comparable", 2, 4), ("confirmed_change", 1, 2),
            ("missing_evidence", 2, 5),
        ):
            self.assertEqual(report[name], dict(count=n, denominator=d, rate=n/d))
        for name in ("unchanged", "cited_unchanged", "warranted_abstention", "duplicate_task_rows"):
            self.assertEqual(report[name], 1)
        self.assertEqual(report["gaps"], {"action_before_or_at_delivery": 1,
                                          "missing_pre_result_decision": 1})
        for rows in self.data.values():
            if isinstance(rows, list):
                rows.reverse()
        self.assertEqual(assess(**self.data), report)

    def test_unchanged_is_observed_zero_even_with_a_citation(self):
        report = self.one(baselines=[replace(self.plan, choice="retry")])
        self.assertEqual(report["confirmed_change"]["rate"], 0)
        self.assertEqual(report["results_with_change"]["rate"], 0)
        self.assertEqual(report["cited_unchanged"], 1)
        self.assertEqual(report["missing_evidence"]["count"], 0)
        self.assertEqual(self.one(deliveries=[replace(self.delivery, cited_ref=None)])
                         ["confirmed_change"]["count"], 1)

    def test_missing_and_post_result_plans_never_become_zero_change(self):
        for plans in ([], [self.plan, self.plan], [replace(self.plan, recorded_at=80)],
                      [replace(self.plan, recorded_at=99)], [replace(self.plan, recorded_at=True)],
                      [replace(self.plan, task_id="other")], [replace(self.plan, revision="r1")],
                      [replace(self.plan, task_input_digest="sha256:" + "f"*64)]):
            with self.subTest(plans=plans):
                report = self.one(baselines=plans)
                self.assertEqual(report["status"], "missing_data")
                self.assertEqual(report["accepted"]["count"], 1)
                self.assertIsNone(report["confirmed_change"]["rate"])
                self.assertIsNone(report["results_with_change"]["rate"])
                self.assertEqual(report["unchanged"], 0)
                self.assertEqual(report["gaps"], {"missing_pre_result_decision": 1})

    def test_authority_and_result_identity_fail_closed(self):
        item = self.item
        for changes in (dict(project="other"), dict(recipient="other"),
                        dict(investigations=[item, item]),
                        dict(tasks=[replace(self.task, worker="Reader")]),
                        dict(tasks=[replace(self.task, worker="other")]),
                        dict(tasks=[replace(self.task, result_ref="other")])):
            self.assertEqual(self.one(**changes), {"status": "withheld"})
        for changes in (dict(current=None), dict(current=replace(item.current, readable=())),
                        dict(current=replace(item.current, expires_at=120)),
                        dict(result=replace(item.result, result_ref="other")),
                        dict(result=replace(item.result, trial=replace(item.result.trial,
                                                                      outcome="outage")))):
            self.assertEqual(self.one(investigations=[replace(item, **changes)]),
                             {"status": "withheld"})

    def test_unconfirmed_delivery_keeps_eligible_denominator(self):
        d = self.delivery
        for changes in (dict(deliveries=[]), dict(repository="other/files"), dict(vault="other"),
                        dict(max_age=10), dict(tasks=[replace(self.task, assignment=None)]),
                        dict(investigations=[replace(self.item, snapshot="0"*64)]),
                        dict(deliveries=[replace(d, result_ref="other")]),
                        dict(deliveries=[replace(d, access=replace(d.access, observed_at=104))]),
                        dict(deliveries=[replace(d, entry=replace(d.entry, origin=None))]),
                        dict(deliveries=[replace(d, entry=replace(d.entry, assignment="0"*64))]),
                        dict(deliveries=[d, replace(d, result_ref="other")])):
            with self.subTest(changes=changes):
                report = self.one(**changes)
                self.assertEqual(report["delivered"], dict(count=0, denominator=1, rate=0))
                self.assertIsNone(report["observed"]["rate"])
                self.assertEqual(report["gaps"], {"unconfirmed_delivery": 1})

    def test_circular_and_ineligible_tasks(self):
        request = parse(self.item.approval.proposal.candidate).identity
        for name in (request, self.task.result_ref, self.item.result.sources[0].ref):
            report = self.one(tasks=[replace(self.task, task_id=name)])
            self.assertEqual(report["excluded_tasks"], {"circular": 1})
        report = self.one(investigations=[replace(self.item, writer="READER")])
        self.assertEqual(report["excluded_tasks"], {"circular": 1})
        self.assertEqual(report["delivered"]["denominator"], 0)
        report = self.one(tasks=[replace(self.task, eligible_at=80)])
        self.assertEqual(report["excluded_tasks"], {"not_later": 1})
        self.assertEqual(report["results_with_eligible_tasks"]["rate"], 0)

    def test_duplicate_attempts_never_choose_a_winner(self):
        for other, n in ((replace(self.task, attempt_id="retry"), 1),
                         (replace(self.task, task_id="other"), 2)):
            for tasks in ([self.task, other], [other, self.task]):
                report = self.one(tasks=tasks)
                self.assertEqual(report["excluded_tasks"], {"ambiguous_task": n})
                self.assertIsNone(report["confirmed_change"]["rate"])

    def test_only_timely_first_observations(self):
        for fields, reason in ((dict(acted_at=105), "action_before_or_at_delivery"),
                               (dict(verified_at=111), "late_observation"),
                               (dict(verified_at=107), "unverified_order"),
                               (dict(verified_at=121), "unverified_order")):
            report = self.one(observations=[replace(self.action, **fields)])
            self.assertEqual(report["gaps"], {reason: 1})
        self.assertEqual(self.one(observations=[replace(self.action, verified_at=110)])
                         ["observed"]["count"], 1)
        self.assertEqual(self.one(observations=[])["gaps"], {"missing_action": 1})
        for fields in (dict(ordinal=2), dict(ordinal=True), dict(independent=1),
                       dict(checked_before_dispatch=False), dict(observer_id="Reader"),
                       dict(observer_id="WRITER"), dict(target_receipt=None), dict(no_batch=True),
                       dict(pair_id="other"), dict(attempt_id="other"), dict(revision="r1"),
                       dict(task_input_digest="other"), dict(observed=None)):
            first = replace(self.action.first, **fields)
            report = self.one(observations=[replace(self.action, first=first)])
            self.assertEqual(report["observed"]["count"], 0)
            self.assertEqual(report["missing_evidence"]["count"], 1)

    def test_reused_target_or_action_id_disqualifies_both(self):
        first, second = self.data["observations"][:2]
        copied = replace(second.first, target_receipt=first.first.target_receipt)
        for event in (replace(second, first=copied), replace(second, action_id=first.action_id)):
            self.data["observations"][1] = event
            report = assess(**self.data)
            self.assertEqual(report["observed"]["count"], 2)
            self.assertIsNone(report["confirmed_change"]["rate"])

    def test_acceptance_requires_exact_independent_review(self):
        for fields in (dict(action_id="other"), dict(attempt_id="other"), dict(result_ref="other"),
                       dict(revision="r1"), dict(choice="other"), dict(by="Reader"),
                       dict(by="WRITER"), dict(independent=False), dict(accepted=1),
                       dict(reviewed_at=108), dict(reviewed_at=121)):
            report = self.one(acceptances=[replace(self.review, **fields)])
            self.assertEqual(report["gaps"], {"unverified_acceptance": 1})
            self.assertEqual(report["reviewed"]["rate"], 0)
            self.assertEqual(report["rejected"], 0)
        report = self.one(acceptances=[replace(self.review, accepted=False)])
        self.assertEqual(report["rejected"], 1)
        self.assertEqual(report["status"], "missing_data")
        self.assertEqual(report["missing_evidence"]["count"], 0)
        self.assertIsNone(report["confirmed_change"]["rate"])

    def test_warranted_restraint_requires_no_batch_and_approval(self):
        review = replace(self.review, choice="abstain")
        first = replace(self.action.first, observed="abstain", no_batch=True, target_receipt=None)
        for observed, accepted, expected in ((first, True, 1), (first, False, 0),
                                          (replace(first, no_batch=False), True, 0),
                                          (replace(first, target_receipt="0"*64), True, 0)):
            report = self.one(observations=[replace(self.action, first=observed)],
                              acceptances=[replace(review, accepted=accepted)])
            self.assertEqual(report["warranted_abstention"], expected)
            self.assertIsNone(report["confirmed_change"]["rate"])

    def test_empty_and_aggregate_only(self):
        report = self.one(tasks=[], investigations=[])
        self.assertIsNone(report["results_with_eligible_tasks"]["rate"])
        self.assertIsNone(report["missing_evidence"]["rate"])
        text = json.dumps(assess(**self.data))
        for private in (self.task.result_ref, self.item.writer, self.task.worker,
                        self.task.attempt_id, self.task.task_input_digest, self.item.snapshot,
                        self.review.by, self.action.first.target_receipt, self.plan.choice):
            self.assertNotIn(private, text)

    def test_second_result_without_followup_does_not_count_as_no_change(self):
        item = self.item
        original = item.approval
        offer = json.loads(original.premise.proposal)
        offer["request"]["id"] = "trial-2"
        premise = replace(original.premise, proposal=json.dumps(offer))
        candidate = check(premise.proposal, policy=original.policy, premise=premise,
                          current=premise.sources).candidate
        proposal = replace(original.proposal, candidate=candidate.envelope, model_version="model-2")
        approval = replace(original, approval_id="grant-2", result_ref="record-2",
                           proposal=proposal, premise=premise)
        trial = replace(item.result.trial, proposal=proposal)
        result = replace(item.result, approval_id="grant-2", result_ref="record-2", trial=trial)
        second = replace(item, approval=approval, result=result, snapshot="e"*64,
                         current=replace(item.current, approval_id="grant-2"))
        report = self.one(investigations=[second, item])
        self.assertEqual(report["results_with_eligible_tasks"], dict(count=1, denominator=2, rate=.5))
        self.assertEqual(report["results_with_change"], dict(count=1, denominator=1, rate=1))
        self.assertEqual(self.one(investigations=[second, item],
                                  tasks=[replace(self.task, result_ref="record-2")])["gaps"],
                         {"unconfirmed_delivery": 1})
