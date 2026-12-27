import json
import unittest
from dataclasses import replace
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from scheduling.resume_gate.gate import Gate, Reading, Scope
from scheduling.resume_gate.replay import _segment, queue, replay
from workers.leases import Leases


class GateTests(unittest.TestCase):
    def setUp(self):
        self.claim = queue()[0]
        self.key = self.claim.scope
        self.gate = Gate()
        self.hold = Reading(self.key, 1, "quota_exhausted", True, reset=8)
        self.ready = Reading(self.key, 2, "available", True)

    def start_hold(self):
        return self.gate.scan(1, [self.claim], lambda scope: self.hold)[0]

    def test_replay_across_process_restart(self):
        result = replay()
        self.assertEqual(result["restart_minute"], 2)
        self.assertTrue(result["matching_decisions"])
        self.assertEqual((result["baseline"], result["checked"], result["saved"]),
                         (252, 56, 196))
        self.assertEqual(result["model_calls"], 0)
        rows = result["scans"]
        self.assertEqual([r["checked"] for r in rows], [2, 1, 1, 2, 2, 1, 1, 1, 1, 2, 21, 21])
        self.assertEqual([r["healthy_checks"] for r in rows], [1] * 12)
        for row in rows:
            expected = queue() if row["minute"] >= 10 else queue()[-1:]
            self.assertEqual(row["eligible"], [c.attempt_id for c in expected])

    def test_replay_detects_divergent_decisions(self):
        # Simulate a new refusal between the baseline and gated scans.
        readings = [replace(self.ready, scope=c.scope) for c in queue()]
        readings.extend([replace(self.hold, observed=2), readings[-1]])
        with patch("scheduling.resume_gate.replay.observation", side_effect=readings):
            rows, _ = _segment([2])
        self.assertFalse(rows[0]["matching_decisions"])

    def test_each_scope_dimension_is_independent(self):
        self.start_hold()
        c = self.claim
        others = [
            replace(c, account="other"),
            replace(c, work=replace(c.work, provider="gemini"),
                    offer=replace(c.offer, provider="gemini")),
            replace(c, work=replace(c.work, kind="build"), independent=None),
            replace(c, window="short-2"),
        ]
        check = Mock(side_effect=lambda scope: replace(self.ready, scope=scope))
        decisions = self.gate.scan(2, others + [c], check,
                                   recoveries=[replace(self.ready, scope=x.scope) for x in others])
        self.assertEqual([d.reason for d in decisions], ["eligible"] * 4 + ["held"])
        self.assertEqual(check.call_count, 4)
        self.assertTrue(decisions[-1].saved)

    def test_local_policy_runs_before_cache_and_after_recovery(self):
        self.start_hold()
        c = self.claim
        cases = [
            (replace(c, active=False), "inactive"),
            (replace(c, authorized=False), "denied"),
            (replace(c, authorized=None), "unknown"),
            (replace(c, active=1), "unknown"),
            (replace(c, independent=False), "not_independent"),
            (replace(c, independent=None), "unknown"),
            (replace(c, offer=None), "unknown"),
            (replace(c, offer=replace(c.offer, provider="gemini")), "provider_mismatch"),
            (replace(c, offer=replace(c.offer, billing="metered_api")), "included_only"),
            (replace(c, offer=replace(c.offer, extra_cents=1)), "included_only"),
            (replace(c, offer=replace(c.offer, extra_cents=False)), "included_only"),
            (replace(c, offer=replace(c.offer, amount=0)), "invalid_demand"),
            (replace(c, work=replace(c.work, kind="light")), "unsupported_role"),
            (replace(c, work=replace(c.work, kind="recovery")), "unsupported_role"),
        ]
        check = Mock(return_value=self.ready)
        for changes in ([], [self.ready]):
            decisions = self.gate.scan(2, [x for x, _ in cases], check, recoveries=changes)
            self.assertEqual([d.reason for d in decisions], [r for _, r in cases])
            self.assertFalse(any(d.saved or d.checked for d in decisions))
        check.assert_not_called()

    def test_lease_and_review_requirement_survive_hold(self):
        with TemporaryDirectory() as root:
            leases = Leases(root)
            attempt = leases.claim("sample#1")
            claim = replace(self.claim, attempt_id=attempt.attempt_id)
            held, = self.gate.scan(1, [claim], lambda scope: self.hold)
            self.assertIs(held.claim, claim)
            self.assertIsNone(leases.claim("sample#1"))
            self.assertTrue(leases.heartbeat(attempt.attempt_id))
            resumed, = Gate.restore(self.gate.snapshot()).scan(
                2, [claim], lambda scope: self.ready, recoveries=[self.ready])
            self.assertIs(resumed.claim, claim)
            self.assertEqual(resumed.reason, "eligible")
            self.assertEqual(resumed.claim.work.kind, "review")
            self.assertTrue(leases.heartbeat(attempt.attempt_id))

    def test_recovery_invalidates_without_granting_capacity(self):
        self.start_hold()
        check = Mock(return_value=None)
        for report in (replace(self.ready, authoritative=False), self.hold,
                       replace(self.ready, observed=1), replace(self.ready, reset=2),
                       replace(self.ready, observed=0), replace(self.ready, observed=3)):
            held, = self.gate.scan(2, [self.claim], check, recoveries=[report])
            self.assertTrue(held.saved)
        check.assert_not_called()
        self.gate.scan(2, [], check, recoveries=[self.ready])
        result, = self.gate.scan(2, [self.claim], check)
        self.assertEqual(result.reason, "unknown")
        check.assert_called_once_with(self.key)

    def test_no_positive_or_unknown_cache(self):
        readings = [None, replace(self.ready, authoritative=1),
                    replace(self.ready, scope=replace(self.key, account="other")),
                    replace(self.ready, observed=3), replace(self.ready, reset=2),
                    replace(self.ready, state="quota_unavailable"),
                    replace(self.hold, observed=2, authoritative=False), self.hold]
        check = Mock(side_effect=readings + [self.ready, None])
        decisions = self.gate.scan(2, queue()[:len(readings) + 2], check)
        self.assertEqual([d.reason for d in decisions],
                         ["unknown"] * len(readings) + ["eligible", "unknown"])
        self.assertTrue(all(d.checked and not d.saved for d in decisions))

    def test_deadlines_bound_unknown_stale_and_distant_resets(self):
        for reset, due in ((None, 6), (0, 2), (1, 2), (4, 4), (1000, 6)):
            with self.subTest(reset=reset):
                gate = Gate()
                check = Mock(return_value=replace(self.hold, reset=reset))
                first, second = gate.scan(1, queue()[:2], check)
                self.assertEqual(first.retry_at, due)
                self.assertTrue(second.saved)
                gate = Gate.restore(gate.snapshot())
                cached, = gate.scan(due - 1, [self.claim], check)
                self.assertTrue(cached.saved)
                check.assert_called_once_with(self.key)
                # Expiry permits a check only. Replaying the old refusal cannot renew it.
                expired, = gate.scan(due, [self.claim], check)
                self.assertEqual(expired.reason, "unknown")
                self.assertEqual(check.call_count, 2)

    def test_invalid_identity_clock_and_snapshot(self):
        with self.assertRaises(ValueError):
            Scope(" ", "codex", "review", "window")
        with self.assertRaises(ValueError):
            replace(self.claim, attempt_id="")
        self.start_hold()
        state = self.gate.snapshot()
        self.assertNotIn(self.claim.attempt_id, state)
        for minute in (0, True, 1.5):
            with self.assertRaises(ValueError):
                Gate.restore(state).scan(minute, [], None)
        row, = json.loads(state)["holds"]
        for bad in (None, [row, row], [[row[0], 1, 7]], [[row[0], 2, 3]],
                    [[row[0], 1, 1]], [[{}, 1, 3]]):
            with self.assertRaises(ValueError):
                Gate.restore(json.dumps(dict(minute=1, holds=bad)))
