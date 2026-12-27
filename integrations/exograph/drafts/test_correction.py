"""Propose private corrections from the public retained-finding Git history."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from examples.retained_finding.demo import Example, inputs
from integrations.exograph.drafts import Basis, Draft, Status
from integrations.exograph.drafts.correction import propose


class CorrectionTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.history = Example(Path(home.name).resolve())
        self.revisions = self.history.revisions
        self.start, self.revert, self.repair, self.replace = self.revisions
        self.original = inputs([self.start])[0]["rules"][self.start]

    def review(self, plan, snapshots, **changes):
        args = dict(writer="author", original=self.original, selected=self.revert,
                    authorized=lambda: True)
        return propose(self.history.repo, plan, snapshots, **{**args, **changes})

    def test_public_sequence(self):
        for end, reason in enumerate(("retained", None, "restoration", "replacement"), 1):
            with self.subTest(tip=end):
                plan, data = inputs(self.revisions[:end])
                frozen = copy.deepcopy((plan, data))
                proposal = self.review(plan, data)
                self.assertEqual((plan, data), frozen)
                self.assertEqual((proposal.approval, proposal.permissions), ("required", ()))
                if reason:
                    self.assertEqual(proposal, Draft(Status.NO_RECORD, (reason,)))
                    continue
                self.assertIs(proposal.status, Status.CANDIDATE)
                row = proposal.sidecar
                self.assertEqual((row.version, row.repository, row.issue), (1, "sample/pools", "11"))
                self.assertIs(row.basis, Basis.REPORTED_OBSERVATION)
                self.assertIn("limit-r2", row.finding)
                for text in ("pool-choice", "equals", "slot 2"):
                    self.assertIn(text, row.rationale)
                proof, = row.evidence
                self.assertEqual(proof.locator, "reproduction:predicate-slot-2")
                self.assertEqual((proof.revision, row.revision), (self.revert, self.revert))
                self.assertEqual((proof.runs, proof.failures), (1, 1))
                encoded = proposal.to_json()
                for private in ("pool.json", "large", "small", "private-fixture",
                                "author", "checker", "reader", self.start):
                    self.assertNotIn(private, encoded)
        self.assertEqual(self.history.head(), self.replace)
        self.assertEqual(self.history.git("status", "--porcelain"), "")

    def test_requires_explicit_verified_selection(self):
        plan, data = inputs(self.revisions[:2])
        self.assertEqual(self.review(plan, data, selected=None),
                         Draft(Status.NO_RECORD, ("not_selected",)))
        for value in (self.start, self.repair, self.revert[:10], True):
            with self.subTest(value=value):
                self.assertIsNone(self.review(plan, data, selected=value).sidecar)
        # The initial mismatch alone never proves a later reversal.
        plan, data = inputs([self.revert, self.repair])
        proposal = self.review(plan, data, original=plan["rules"][self.revert])
        self.assertEqual(proposal, Draft(Status.UNSUPPORTED, ("reverted_at_landing",)))

    def test_repeat_observations_and_gaps_preserve_first_failure(self):
        first = self.review(*inputs(self.revisions[:2]))
        plan, data = inputs(self.revisions)
        del plan["replacement"]
        del plan["rules"][self.repair], data[self.repair]
        for selected in (self.revert, self.replace):
            repeated = self.review(plan, dict(reversed(list(data.items()))), selected=selected)
            self.assertEqual(first.to_json(), repeated.to_json())
        self.assertIsNone(self.review(plan, data, selected=self.repair).sidecar)
        # If slot 2 itself has no observation, the first observed failure moves.
        del plan["rules"][self.revert], data[self.revert]
        later = self.review(plan, data, selected=self.replace)
        self.assertEqual(later.sidecar.revision, self.replace)
        self.assertIn("slot 4", later.sidecar.rationale)

    def test_new_reversal_after_repair_or_replacement_needs_new_selection(self):
        first = self.review(*inputs(self.revisions[:2]))
        plan, data = inputs(self.revisions)
        plan["replacement"]["decision"]["authorized"] = False
        self.assertEqual(self.review(plan, data), Draft(Status.INVALID, ("wrong_reversal",)))
        after_repair = self.review(plan, data, selected=self.replace)
        self.assertEqual(after_repair.sidecar.revision, self.replace)
        self.assertNotEqual(after_repair.sidecar.attempt, first.sidecar.attempt)
        next_tip = self.history.commit("small")
        plan, data = inputs(self.revisions + [next_tip])
        self.assertIsNone(self.review(plan, data).sidecar)
        after_replacement = self.review(plan, data, selected=next_tip)
        self.assertEqual(after_replacement.sidecar.revision, next_tip)

    def test_missing_trial_or_unverified_tip_withholds_conclusion(self):
        unknown = Draft(Status.UNSUPPORTED, ("unknown",))
        for end in (2, 3):
            plan, data = inputs(self.revisions[:end])
            tip = self.revisions[end - 1]
            del plan["rules"][tip], data[tip]
            self.assertEqual(self.review(plan, data), unknown)
        missing = self.history.commit(None)
        self.assertEqual(self.review(*inputs(self.revisions + [missing]), selected=missing), unknown)

    def test_access_denial_before_read_and_at_release(self):
        denied = Draft(Status.INVALID, ("access_unconfirmed",))
        args = inputs(self.revisions[:2])
        with patch("integrations.exograph.drafts.correction.follow") as follow:
            for check in (None, lambda: None, lambda: 1, lambda: False, Mock(side_effect=OSError)):
                self.assertEqual(self.review(*args, authorized=check), denied)
            follow.assert_not_called()
        access = Mock(side_effect=[True, False])
        self.assertEqual(self.review(*args, authorized=access), denied)
        self.assertEqual(access.call_count, 2)

    def test_wrong_claim_scope_or_comparison_rejected(self):
        args = inputs(self.revisions[:2])
        for field in ("project", "repository", "vault", "issue", "revision", "evidence",
                      "artifact", "field", "path", "op", "value"):
            with self.subTest(field=field):
                original = dict(self.original, **{field: "other"})
                self.assertEqual(self.review(*args, original=original),
                                 Draft(Status.INVALID, ("wrong_claim",)))
        self.assertIsNone(self.review(*args, writer="other").sidecar)
        original = dict(self.original, independent=1)
        self.assertEqual(self.review(*args, original=original), Draft(Status.INVALID, ("wrong_claim",)))

    def test_unsupported_evidence_never_becomes_a_candidate(self):
        for section, key, value in (("rule", "by", "reader"), ("rule", "independent", False),
                                    ("rule", "value", "other"), ("rule", "vault", "other"),
                                    ("acceptance", "independent", False),
                                    ("trial", "check", {"observed": "different"})):
            with self.subTest(section=section, key=key):
                plan, data = inputs(self.revisions[:2])
                sample = data[self.revert]
                target = {"rule": plan["rules"][self.revert], "acceptance": sample["acceptance"],
                          "trial": sample["trials"][0]}[section]
                target[key] = value
                self.assertEqual(self.review(plan, data), Draft(Status.INVALID, ("invalid_evidence",)))

    def test_draft_text_filter_still_applies_to_opaque_names(self):
        plan, data = inputs(self.revisions[:2])
        oversized = "a" * 281
        for revision, rule in plan["rules"].items():
            rule["artifact"] = oversized
            data[revision]["trials"][0]["actions"][0]["id"] = oversized
        result = self.review(plan, data, original=plan["rules"][self.start])
        self.assertEqual(result, Draft(Status.INVALID, ("malformed:rationale",)))
        self.assertNotIn(oversized, result.to_json())
