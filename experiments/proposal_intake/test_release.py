from dataclasses import replace
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.proposal_roundtrip import roundtrip
from experiments.proposal_intake.__main__ import OFFER, POLICY, SOURCES
from experiments.proposal_intake.intake import Premise, Source, check
from experiments.proposal_intake.release import Access, Approval, Result, release
from experiments.repeat_guard.guard import Proposal, Trial


WITHHELD = {"status": "withheld"}
RELEASED = {"status": "released", "result_ref": "record-1"}


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, HOME=home.name)
        environment.start()
        self.addCleanup(environment.stop)

        # Keep the destination separate from every source, including a decision.
        item = json.loads(OFFER)
        item["request"]["decision_refs"] = ["d1"]
        item["request"]["id"] = "trial-1"
        item["novelty_reason"] = "Check retry behavior across the three evidence projects."
        self.offer = json.dumps(item)
        self.sources = (Source("a1", "Lake", "r1"), *SOURCES[1:], Source("d1", "Reed", "r2"))
        self.premise = Premise(self.offer, self.sources)
        self.policy = replace(POLICY, granted_projects=POLICY.granted_projects | {"Lake", "Reed"})
        candidate = check(self.offer, premise=self.premise, current=self.sources,
                          policy=self.policy).candidate
        self.proposal = Proposal("Quill", candidate.envelope, "duplicate-after-retry",
                                 "model-1", roundtrip.EXECUTOR_ID,
                                 {"a1": "r1", "b1": "r1", "c1": "r1"})
        self.approval = Approval("approval-1", "reader", self.proposal, self.premise,
                                 self.policy, "record-1", 12)
        self.current = Access("approval-1", "reader", "Quill", replace(self.policy),
                              tuple(replace(s) for s in self.sources), 10, 11)
        self.result = Result("approval-1", "record-1", self.sources,
                             Trial(self.proposal, "refuted"))

    def admit(self, **changes):
        args = dict(result=self.result, approval=self.approval, current=self.current, now=10)
        return release(**dict(args, **changes))

    def test_withholding_after_execution_preserves_the_charge(self):
        history = []
        inputs = dict(offer=self.offer, premise=self.premise, current=self.sources,
                      policy=self.policy, executor=roundtrip.FIXTURE, history=history)
        with patch.object(roundtrip, "_execute", wraps=roundtrip._execute) as execute:
            report = roundtrip.run(**inputs)
            self.assertEqual(report["status"], "measured")
            sources = tuple(Source(**s) for s in report["artifact"]["sources"])
            result = Result("approval-1", "record-1", sources, history[0])
            self.assertEqual(self.admit(result=result), RELEASED)
            expired = replace(self.current, observed_at=11)
            self.assertEqual(self.admit(result=result, current=expired, now=11), WITHHELD)
            self.assertEqual(history, [Trial(self.proposal, "refuted")])
            self.assertEqual(roundtrip.run(**inputs), {"status": "equivalent"})
            execute.assert_called_once()

    def test_withdrawn_destination_or_project_grant_even_with_readable_sources(self):
        for project in self.policy.granted_projects:
            with self.subTest(project=project):
                remaining = self.policy.granted_projects - {project}
                policy = replace(self.policy, granted_projects=remaining)
                self.assertEqual(self.admit(current=replace(self.current, policy=policy)), WITHHELD)
                self.assertEqual(self.admit(approval=replace(self.approval, policy=policy)), WITHHELD)

    def test_newly_restricted_or_changed_input_despite_project_grant(self):
        for i, source in enumerate(self.sources):
            others = self.sources[:i] + self.sources[i + 1:]
            for readable in (others, others + (replace(source, revision="r3"),),
                             others + (replace(source, project="Quill"),), self.sources + (source,)):
                with self.subTest(readable=readable):
                    self.assertEqual(self.admit(current=replace(self.current, readable=readable)),
                                     WITHHELD)

    def test_expiry_is_exclusive_and_renewal_cannot_extend_original_approval(self):
        self.assertEqual(self.admit(), RELEASED)
        for tick in (12, 13):
            renewed = replace(self.current, observed_at=tick, expires_at=20)
            self.assertEqual(self.admit(current=renewed, now=tick), WITHHELD)
        for change in (dict(observed_at=9), dict(observed_at=11), dict(observed_at=10.0),
                       dict(expires_at=10), dict(expires_at=9), dict(expires_at=None)):
            self.assertEqual(self.admit(current=replace(self.current, **change)), WITHHELD)
        for tick in (None, True, 10.0):
            self.assertEqual(self.admit(now=tick), WITHHELD)

    def test_no_detail_for_other_recipient_or_missing_authority(self):
        self.assertEqual(release(self.result), WITHHELD)
        self.assertEqual(self.admit(approval=None), WITHHELD)
        self.assertEqual(self.admit(current=None), WITHHELD)
        for change in (dict(approval_id="other"), dict(destination="Lake"), dict(recipient="other"),
                       dict(destination=None), dict(policy=None), dict(readable=None),
                       dict(policy=replace(self.policy, exploration=False)),
                       dict(policy=replace(self.policy, approved_tests=frozenset())),
                       dict(policy=replace(self.policy, max_minutes=5))):
            current = replace(self.current, **change)
            for result in (self.result, None, replace(self.result, result_ref="other")):
                self.assertEqual(self.admit(current=current, result=result), WITHHELD)

    def test_result_binding_and_missing_measurements(self):
        self.assertEqual(self.admit(result=None), WITHHELD)
        for change in (dict(approval_id="other"), dict(result_ref="other"), dict(trial=None),
                       dict(sources=self.sources[:-1]), dict(sources=self.sources + self.sources)):
            self.assertEqual(self.admit(result=replace(self.result, **change)), WITHHELD)
        for outcome in (None, "pending", "checkpoint", "outage", "unknown", "refuted", "supported"):
            result = replace(self.result, trial=Trial(self.proposal, outcome))
            expected = RELEASED if outcome in ("refuted", "supported") else WITHHELD
            self.assertEqual(self.admit(result=result), expected)

    def test_swapped_trial_or_inconsistent_approval(self):
        changed = self.proposal.candidate.replace("Are there two", "Are there three")
        for change in (dict(project="Lake"), dict(candidate=changed), dict(fixture_revision="other"),
                       dict(evidence_revisions={"a1": "r1"}), dict(hypothesis_id="different"),
                       dict(model_version="other")):
            trial = Trial(replace(self.proposal, **change), "refuted")
            self.assertEqual(self.admit(result=replace(self.result, trial=trial)), WITHHELD)
        for change in (dict(candidate=changed), dict(evidence_revisions={"a1": "r1"})):
            proposal = replace(self.proposal, **change)
            approval = replace(self.approval, proposal=proposal)
            result = replace(self.result, trial=Trial(proposal, "refuted"))
            self.assertEqual(self.admit(result=result, approval=approval), WITHHELD)
