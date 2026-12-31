"""Exercise the local export boundary against disposable Git objects."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from examples.retained_finding.demo import Example, inputs
from integrations.exograph.drafts.correction import Release, check_release, propose


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.history = Example(Path(home.name).resolve())
        self.start, self.revert, self.repair, self.replacement = self.history.revisions
        self.original = inputs([self.start])[0]["rules"][self.start]
        self.args = dict(writer="author", original=self.original, authorized=lambda: True)
        self.range = [self.start, self.revert]
        self.first = self.check(*inputs(self.range))

    def check(self, plan, data, **changes):
        args = dict(self.args, tip=plan["revisions"][-1])
        return check_release(self.history.repo, plan, data, **{**args, **changes})

    def test_export_only_exact_reviewed_bytes_after_explicit_approval(self):
        plan, data = inputs(self.range)
        draft = propose(self.history.repo, plan, data, selected=self.revert, **self.args)
        self.assertEqual(self.first.reason, "approval_required")
        self.assertEqual(self.first.preview, draft)
        self.assertIsNone(self.first.export)
        for bad in (True, 1, "", draft.to_json()):
            result = self.check(plan, data, approved=bad)
            self.assertEqual(result.reason, "approval_mismatch")
            self.assertIsNone(result.export)
        result = self.check(plan, dict(reversed(list(data.items()))),
                            approved=self.first.approval_id)
        self.assertEqual(result.reason, "exported")
        self.assertEqual(result.export, draft.to_json())
        self.assertEqual(self.history.git("status", "--porcelain"), "")

    def test_repair_then_same_failure_requires_new_review(self):
        original_bytes = self.first.preview.to_json()
        approved = self.first.approval_id
        restored = self.check(*inputs(self.range + [self.repair]), approved=approved)
        self.assertEqual(restored, Release("restoration", self.repair))

        self.history.git("switch", "-q", "--detach", self.repair)
        again = self.history.commit("small")
        plan, data = inputs(self.range + [self.repair, again])
        del plan["replacement"]
        fresh = self.check(plan, data, approved=approved)
        self.assertEqual(fresh.reason, "approval_mismatch")
        self.assertEqual(fresh.tip, again)
        self.assertEqual(fresh.preview.sidecar.revision, again)
        self.assertIsNone(fresh.export)
        self.assertNotEqual(fresh.approval_id, approved)
        self.assertEqual(self.first.preview.sidecar.revision, self.revert)
        self.assertEqual(self.first.preview.to_json(), original_bytes)
        result = self.check(plan, data, approved=fresh.approval_id)
        self.assertEqual(result.export, fresh.preview.to_json())

    def test_same_draft_at_new_tip_or_with_new_attestation(self):
        self.history.git("switch", "-q", "--detach", self.revert)
        later = self.history.commit("small")
        plan, data = inputs(self.range + [later])
        repeated = self.check(plan, data, approved=self.first.approval_id)
        self.assertEqual(repeated.tip, later)
        self.assertEqual(repeated.preview, self.first.preview)
        self.assertEqual(repeated.reason, "approval_mismatch")
        self.assertIsNone(repeated.export)
        plan["rules"][later]["by"] = "other-checker"
        changed = self.check(plan, data, approved=repeated.approval_id)
        self.assertEqual(changed.preview, self.first.preview)
        self.assertEqual(changed.reason, "approval_mismatch")
        self.assertIsNone(changed.export)

    def test_replacement_or_changed_claim(self):
        approved = self.first.approval_id
        result = self.check(*inputs(self.history.revisions), approved=approved)
        self.assertEqual(result, Release("replacement", self.replacement))
        plan, data = inputs(self.range)
        for revision in self.range:
            plan["rules"][revision]["field"] = "other"
            plan["rules"][revision]["value"] = "private-fixture"
        self.assertEqual(self.check(plan, data, approved=approved), Release("wrong_claim"))
        # A new version of the finding requires review even at the same commit.
        for revision in self.range:
            plan["rules"][revision].update(field="pool", value="large", evidence="limit-r3")
            trial = data[revision]["trials"][0]
            trial["evidence"] = trial["actions"][0]["evidence"] = "limit-r3"
        result = self.check(plan, data, original=plan["rules"][self.start], approved=approved)
        self.assertEqual(result.reason, "approval_mismatch")
        self.assertIsNone(result.export)

    def test_changed_predicate_with_identical_verdict(self):
        start, tip = self.history.commit(10), self.history.commit(2)
        plan, data = inputs([start, tip])
        for rule in plan["rules"].values():
            rule.update(op="at_least", value=8)
        first = self.check(plan, data, original=plan["rules"][start])
        self.assertEqual(first.reason, "approval_required")
        for rule in plan["rules"].values():
            rule["value"] = 9
        changed = self.check(plan, data, original=plan["rules"][start],
                             approved=first.approval_id)
        self.assertEqual(changed.reason, "approval_mismatch")
        self.assertEqual(changed.preview.sidecar.revision, first.preview.sidecar.revision)
        self.assertIsNone(changed.export)

    def test_supplied_tip_and_first_parent_chain_are_required(self):
        approved = self.first.approval_id
        for tip in (None, self.revert[:10], self.repair, "HEAD"):
            self.assertEqual(self.check(*inputs(self.range), tip=tip, approved=approved),
                             Release("wrong_tip"))
        # A real commit outside the selected first-parent range.
        unrelated = self.check(*inputs(self.range + [self.history.proposal]), approved=approved)
        self.assertEqual(unrelated, Release("invalid_evidence"))

    def test_missing_checkpoint_cannot_hide_a_repair(self):
        plan, data = inputs(self.history.revisions)
        del plan["replacement"], plan["rules"][self.repair], data[self.repair]
        result = self.check(plan, data, approved=self.first.approval_id)
        self.assertEqual(result, Release("incomplete_history", self.replacement))
        del plan["rules"][self.replacement], data[self.replacement]
        result = self.check(plan, data, approved=self.first.approval_id)
        self.assertEqual(result, Release("unknown", self.replacement))

    def test_git_evidence_disappears_after_preview(self):
        # Same inventory and approval. The observer must actually reread Git.
        blob = self.history.git("rev-parse", self.revert + ":pool.json")
        objects = self.history.repo / ".git" / "objects"
        (objects / blob[:2] / blob[2:]).unlink()
        result = self.check(*inputs(self.range), approved=self.first.approval_id)
        self.assertEqual(result, Release("unknown", self.revert))

    def test_missing_commit_breaks_the_range(self):
        missing = "0" * len(self.revert)
        result = self.check(*inputs(self.range + [missing]), approved=self.first.approval_id)
        self.assertEqual(result, Release("unknown", missing))

    def test_access_before_git_and_before_returning_any_evidence(self):
        args = inputs(self.range)
        denied = Release("access_unconfirmed")
        with patch("integrations.exograph.drafts.correction.follow") as follow:
            for access in (None, lambda: 1, Mock(side_effect=OSError)):
                self.assertEqual(self.check(*args, approved=self.first.approval_id,
                                            authorized=access), denied)
            follow.assert_not_called()
        for approved in (None, self.first.approval_id):
            access = Mock(side_effect=[True, False])
            self.assertEqual(self.check(*args, approved=approved, authorized=access), denied)
            self.assertEqual(access.call_count, 2)
