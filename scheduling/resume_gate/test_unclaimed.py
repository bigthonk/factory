import unittest
from dataclasses import replace
from unittest.mock import Mock

from scheduling.resume_gate.gate import Reading
from scheduling.resume_gate.unclaimed import UnclaimedGate
from scheduling.resume_gate.unclaimed_replay import HEALTHY, LIMITED, compare, queue, replay


class UnclaimedTests(unittest.TestCase):
    def setUp(self):
        self.gate = UnclaimedGate()
        self.row = queue(0)[0]
        self.hold = Reading(LIMITED, 0, "quota_exhausted", True, reset=4)
        self.ready = Reading(LIMITED, 1, "available", True)

    def scan(self, minute, rows, check, revision="one", unchanged=(LIMITED,)):
        return self.gate.scan(minute, rows, check, policy_revision=revision, unchanged=unchanged)

    def prime(self):
        first, second = self.scan(0, queue(0)[:2], lambda scope: self.hold)
        self.assertTrue(first.checked and second.saved)
        self.assertEqual(first.retry_at, second.retry_at)

    def test_replay_checks_every_row_in_order(self):
        result = replay()
        self.assertTrue(result["matching_decisions"])
        self.assertEqual((result["cold"], result["checked"], result["saved"]), (142, 40, 102))
        self.assertEqual(result["provider_calls"], 0)
        scans = result["scans"]
        self.assertEqual([s["checked"] for s in scans], [2, 1, 2, 35])
        self.assertEqual([s["healthy_checks"] for s in scans], [1] * 4)
        self.assertEqual([s["reasons"] for s in scans], [
            dict(held=35, eligible=1), dict(held=35, eligible=1),
            dict(held=34, denied=1, eligible=1), dict(eligible=35, denied=1)])

    def test_audit_detects_false_unchanged_attestation(self):
        self.prime()
        result = compare(self.gate, 1, [self.row], {LIMITED: self.ready}, "one", [LIMITED])
        self.assertFalse(result["matching_decisions"])

    def test_exact_scope_and_pins_across_repositories(self):
        self.prime()
        c = self.row
        scopes = [HEALTHY, replace(LIMITED, window="short-2"),
                  replace(LIMITED, provider="gemini"), replace(LIMITED, role="review")]
        rows = [replace(c, scope=s, work=replace(c.work, key=str(i), provider=s.provider,
                                                kind=s.role),
                        offer=replace(c.offer, provider=s.provider), independent=True)
                for i, s in enumerate(scopes, 2)]
        rows.append(queue(1)[18])  # Same issue number as Apple, different repository.
        check = Mock(side_effect=lambda scope: replace(self.ready, scope=scope))
        decisions = self.scan(1, rows, check)
        self.assertEqual([d.reason for d in decisions], ["eligible"] * 4 + ["held"])
        self.assertEqual([call.args[0] for call in check.call_args_list], scopes)
        for decision, row in zip(decisions, rows):
            self.assertIs(decision.candidate, row)

    def test_current_controls_precede_hold_and_lookup(self):
        self.prime()
        c = self.row
        review = replace(c, scope=replace(LIMITED, role="review"),
                         work=replace(c.work, kind="review"))
        cases = [
            (replace(c, unclaimed=False), "claimed"),
            (replace(c, unclaimed=1), "unknown"),
            (replace(c, unclaimed=None), "unknown"),
            (replace(c, authorized=False), "denied"),
            (replace(c, authorized=None), "unknown"),
            (replace(c, authorized=1), "unknown"),
            (replace(c, scope=None), "unknown"),
            (replace(c, scope=review.scope), "scope_mismatch"),
            (replace(c, scope=replace(LIMITED, provider="gemini")), "scope_mismatch"),
            (replace(c, offer=None), "unknown"),
            (replace(c, offer=replace(c.offer, provider="gemini")), "provider_mismatch"),
            (replace(c, offer=replace(c.offer, billing="metered_api")), "included_only"),
            (replace(c, offer=replace(c.offer, extra_cents=1)), "included_only"),
            (replace(c, offer=replace(c.offer, amount=True)), "invalid_demand"),
            (replace(c, work=replace(c.work, kind="light")), "unsupported_role"),
            (review, "unknown"),
            (replace(review, independent=False), "not_independent"),
        ]
        check = Mock()
        for stable in ([LIMITED], []):
            decisions = self.scan(1, [row for row, _ in cases], check, unchanged=stable)
            self.assertEqual([d.reason for d in decisions], [why for _, why in cases])
            self.assertFalse(any(d.saved or d.checked for d in decisions))
        check.assert_not_called()

    def test_recovery_or_missing_continuity_drops_hold_even_on_empty_scan(self):
        self.prime()
        check = Mock(side_effect=[None, self.ready])
        self.gate.scan(1, [], check, policy_revision="one")
        decisions = self.scan(1, queue(1)[:2], check)
        self.assertEqual([d.reason for d in decisions], ["unknown", "eligible"])
        self.assertEqual(check.call_count, 2)

    def test_default_batch_and_other_reader_cannot_inherit_a_hold(self):
        self.prime()
        other = UnclaimedGate()
        check = Mock(return_value=self.ready)
        separate, = other.scan(1, [self.row], check, policy_revision="one",
                               unchanged=[LIMITED])
        fresh, = self.gate.scan(1, [self.row], check, policy_revision="one")
        self.assertEqual([separate.reason, fresh.reason], ["eligible", "eligible"])
        self.assertEqual(check.call_count, 2)

    def test_changed_and_missing_policy_cannot_reuse_refusal(self):
        self.prime()
        check = Mock(side_effect=[replace(self.hold, observed=1), self.ready])
        new, = self.scan(1, [self.row], check, revision="two")
        self.assertTrue(new.checked)
        missing, = self.scan(1, [self.row], check, revision=None)
        self.assertEqual(missing.reason, "unknown")
        self.assertFalse(missing.checked)
        current, = self.scan(1, [self.row], check, revision="two")
        self.assertEqual(current.reason, "eligible")
        self.assertEqual(check.call_count, 2)

    def test_no_unknown_or_available_reuse(self):
        invalid = [None, self.hold, replace(self.ready, scope=HEALTHY),
                   replace(self.ready, observed=2), replace(self.ready, state="quota_unavailable"),
                   replace(self.hold, observed=1, authoritative=False)]
        check = Mock(side_effect=invalid + [self.ready, None])
        results = self.scan(1, queue(1)[:len(invalid) + 2], check)
        self.assertEqual([d.reason for d in results], ["unknown"] * len(invalid)
                         + ["eligible", "unknown"])
        self.assertTrue(all(d.checked and not d.saved for d in results))

    def test_deadline_is_exclusive_even_with_continuity(self):
        self.prime()
        check = Mock(return_value=self.hold)
        held, = self.scan(3, [self.row], check)
        self.assertTrue(held.saved)
        self.assertEqual(held.retry_at, 4)
        expired, = self.scan(4, [self.row], check)
        self.assertEqual(expired.reason, "unknown")
        check.assert_called_once_with(LIMITED)
        with self.assertRaises(ValueError):
            self.scan(3, [], check)
