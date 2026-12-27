"""Exercise the actual compatibility, reserve and settlement paths offline."""
from dataclasses import replace
import json
from unittest import TestCase
from unittest.mock import patch

from scheduling.exploration.portfolio_replay.__main__ import (
    GRANTS, POLICY, PORTFOLIO, SHARED, SOURCES, envelope, replay,
)
from scheduling.exploration.portfolio_replay.replay import SET, compare
from scheduling.exploration.scheduler import Scheduler


class PortfolioReplay(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = replay()

    def test_matching_has_one_charge_per_step(self):
        for name, runs in (("separate", 3), ("shared", 1)):
            result = self.cases["matching"][name]
            self.assertEqual(result["questions"], dict.fromkeys(("edit", "review", "audit"),
                                                                "refuted"))
            self.assertEqual(result["unresolved"], [])
            self.assertEqual([a["tokens"] for a in result["attempts"]], [2, 1] * runs)
            self.assertEqual((result["tokens"], result["seconds"]), (3 * runs, 120 * runs))

    def test_unsupported_operation_gets_no_set_verdict(self):
        for name, tokens in (("separate", 6), ("shared", 3)):
            result = self.cases["divergent"][name]
            self.assertEqual(result["unresolved"], ["audit"])
            self.assertEqual(result["questions"]["audit"], "withheld")
            self.assertEqual(result["tokens"], tokens)

    def test_withdrawal_after_first_step_does_not_refund_or_end_other_grants(self):
        for name, tokens, seconds in (("separate", 8, 300), ("shared", 3, 120)):
            result = self.cases["withdrawn"][name]
            self.assertEqual(result["unresolved"], ["edit"])
            self.assertEqual((result["tokens"], result["seconds"]), (tokens, seconds))

    def test_priority_wait_and_unfinished_measurement(self):
        case = self.cases["priority"]
        self.assertEqual(case["shared"]["priority_wait_seconds"], 0)
        self.assertEqual(case["shared"]["unresolved"], [])
        baseline = case["separate"]
        self.assertEqual(baseline["priority_wait_seconds"], 45)
        self.assertEqual([a["minute"] for a in baseline["attempts"]], [0, 1, 2, 4, 5])
        self.assertEqual((baseline["tokens"], baseline["seconds"]), (8, 300))
        self.assertEqual(baseline["unresolved"], ["audit"])
        self.assertEqual(baseline["questions"]["audit"], "checkpoint")

    def test_only_recipient_withdrawn_at_delivery(self):
        for report in compare(PORTFOLIO[:1], (replace(GRANTS[0], withdrawn=2),)).values():
            self.assertEqual(report["questions"], {"edit": "withheld"})
            self.assertEqual(report["tokens"], 3)
            self.assertNotIn("refuted", json.dumps(report))

    def test_expiry_exclusive_and_rechecked_on_resume(self):
        grants = (replace(GRANTS[0], expires=3),)
        for report in compare(PORTFOLIO[:1], grants, arrival=15).values():
            self.assertEqual(report["questions"], {"edit": "withheld"})
            self.assertEqual(report["tokens"], 2)
        for report in compare(PORTFOLIO[:1], grants).values():
            self.assertEqual(report["questions"], {"edit": "refuted"})

    def test_nonsharing_grant_requires_its_own_run(self):
        grants = GRANTS[:2] + (replace(GRANTS[2], share=False),)
        report = compare(PORTFOLIO, grants)["shared"]
        self.assertEqual((report["tokens"], report["seconds"]), (6, 240))
        self.assertEqual(report["unresolved"], [])

    def test_permissions_do_not_transfer(self):
        first = GRANTS[0]
        for changed in (
            dict(expires=2), dict(withdrawn=0), dict(share=1),
            dict(question=replace(PORTFOLIO[0], recipient="other")),
            dict(question=replace(PORTFOLIO[0], scope=replace(SET, operation="other"))),
            dict(readable=SOURCES[:-1]),
            dict(readable=(replace(SOURCES[0], revision="r2"),) + SOURCES[1:]),
            dict(policy=replace(POLICY, granted_projects=frozenset({"blue"}))),
            dict(policy=replace(POLICY, approved_tests=frozenset())),
            dict(policy=replace(POLICY, max_minutes=1)),
        ):
            with self.subTest(fields=list(changed)):
                grants = (replace(first, **changed),) + GRANTS[1:2]
                report = compare(PORTFOLIO[:2], grants)["shared"]
                self.assertEqual(report["unresolved"], ["edit"])
                self.assertEqual(report["tokens"], 3)

    def test_missing_and_ambiguous_grants(self):
        for report in compare(PORTFOLIO, (GRANTS[0], GRANTS[0], GRANTS[1])).values():
            self.assertEqual(report["unresolved"], ["edit", "audit"])
            self.assertEqual(report["tokens"], 3)
            text = json.dumps(report)
            for private in ("report-a", "decision-a", "auditor", "reviewer", "set_add"):
                self.assertNotIn(private, text)

    def test_incompatible_attempt_limit_never_reaches_claim(self):
        def limited(original):
            item = json.loads(original)
            item["request"]["max_attempts"] = 1
            return json.dumps(item)

        q = replace(PORTFOLIO[0], separate=limited(PORTFOLIO[0].separate),
                    shared=limited(SHARED))
        with patch.object(Scheduler, "claim") as claim:
            for report in compare((q,), (replace(GRANTS[0], question=q),)).values():
                self.assertEqual(report["questions"], {"edit": "incompatible"})
                self.assertEqual(report["attempts"], [])
            claim.assert_not_called()

    def test_reserves_and_unknown_observations(self):
        for allowance, reason in ((None, "unknown allowance"), (5, "insufficient headroom")):
            for report in compare(PORTFOLIO, GRANTS, allowance=allowance).values():
                self.assertEqual(set(report["questions"].values()), {reason})
                self.assertEqual(report["tokens"], 0)
        # 3 for priority and review, 3 for a claim. First step settles 2.
        for report in compare(PORTFOLIO[:1], GRANTS[:1], allowance=6).values():
            self.assertEqual(report["tokens"], 2)
            self.assertEqual(report["unresolved"], ["edit"])

    def test_reject_conflicting_bindings_and_duplicate_evidence_ids(self):
        changed = json.loads(SHARED)
        changed["stop_condition"]["tokens"] += 1
        for other in (
            PORTFOLIO[0],
            replace(PORTFOLIO[1], shared=json.dumps(changed)),
            replace(PORTFOLIO[1], shared=envelope("alias", "Another label?")),
            replace(PORTFOLIO[1], sources=SOURCES[:-1]),
            replace(PORTFOLIO[1], sources=(replace(SOURCES[0], revision="r2"),) + SOURCES[1:]),
        ):
            with self.assertRaises(ValueError):
                compare((PORTFOLIO[0], other), GRANTS)
