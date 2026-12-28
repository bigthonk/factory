"""Offline checks for read costs, residual eligibility and the common cutoff."""
from dataclasses import replace
import json
import unittest

from scheduling.exploration.portfolio_replay.__main__ import GRANTS, PORTFOLIO, envelope

from experiments.capacity_shadow.evidence import Read
from experiments.capacity_shadow.residual import compare, replay


KEYS = ["edit", "review", "audit"]
READS = tuple(Read(q, 1, 10, "refuted", 360) for q in PORTFOLIO)
MISS = replace(READS[0], outcome=None)


def trials(path):
    return [a["questions"] for a in path["attempts"] if a["kind"] == "trial"]


class ResidualTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = replay()

    def test_same_cutoff_single_slot_and_balanced_charges(self):
        for case, report in self.cases.items():
            with self.subTest(case=case):
                self.assertTrue(report["simulated"])
                self.assertIsNone(report["realized_savings"])
                paths = report["paths"]
                self.assertEqual(paths["separate"]["covered"], KEYS[:2])
                self.assertEqual(paths["shared"]["covered"], KEYS)
                for name, path in paths.items():
                    minutes = [a["minute"] for a in path["attempts"]]
                    self.assertEqual(minutes, sorted(set(minutes)))
                    self.assertTrue(set(minutes) <= set(range(6)))
                    self.assertNotIn(1 if case == "priority" else 2, minutes)
                    for unit in ("tokens", "seconds"):
                        self.assertEqual(path[unit], sum(a[unit] for a in path["attempts"]))
                    self.assertLessEqual(path["tokens"], 11)
                    self.assertLessEqual(path["seconds"], 360)
                    self.assertEqual(list(path["questions"]), KEYS)
                    self.assertEqual(path["unresolved"],
                                     [k for k in KEYS if k not in path["covered"]])
                    self.assertEqual(name in report["full_coverage"], not path["unresolved"])

    def test_expired_is_paid_once_per_recipient_then_measured_together(self):
        paths = self.cases["expired"]["paths"]
        self.assertEqual(paths["read"]["questions"], dict.fromkeys(KEYS, "expired"))
        shared = paths["read_then_shared"]
        self.assertEqual([a["minute"] for a in shared["attempts"]], [0, 1, 3, 4, 5])
        self.assertEqual([a["question"] for a in shared["attempts"][:3]], KEYS)
        self.assertEqual(trials(shared), [KEYS, KEYS])
        self.assertEqual(shared["questions"], dict.fromkeys(KEYS, "refuted"))
        self.assertEqual((shared["tokens"], shared["seconds"]), (5, 150))
        self.assertEqual(paths["read_then_separate"]["covered"], ["edit"])

    def test_nonsharing_consumer_needs_own_trial(self):
        paths = self.cases["partial"]["paths"]
        self.assertEqual(paths["read"]["covered"], KEYS[:2])
        self.assertEqual(paths["shared"]["tokens"], 6)
        for name in ("read_then_shared", "read_then_separate"):
            path = paths[name]
            self.assertEqual(trials(path), [["audit"], ["audit"]])
            self.assertEqual(path["covered"], KEYS)
            self.assertEqual((path["tokens"], path["seconds"]), (4, 140))
        grants = GRANTS[:2] + (replace(GRANTS[2], share=False),)
        path = compare(PORTFOLIO, grants, [MISS])["paths"]["read_then_shared"]
        self.assertEqual(trials(path), [KEYS[:2], KEYS[:2], ["audit"], ["audit"]])

    def test_failed_read_and_arrival_in_each_phase(self):
        for case, minutes, cost, wait in (("failed", [0, 1, 3], 130, 45),
                                          ("priority", [0, 2, 3], 170, 35)):
            paths = self.cases[case]["paths"]
            self.assertEqual(paths["read"]["questions"]["edit"], "missing")
            path = paths["read_then_shared"]
            self.assertEqual(path["questions"]["edit"], "refuted")
            self.assertEqual([a["minute"] for a in path["attempts"]], minutes)
            self.assertEqual((path["tokens"], path["seconds"]), (4, cost))
            self.assertEqual(path["priority_wait_seconds"], wait)
            self.assertEqual(paths["shared"]["priority_wait_seconds"], 45)

    def test_costly_miss_never_resets_allocation_or_allowance(self):
        unlimited = compare(PORTFOLIO, GRANTS, [replace(MISS, tokens=11)], allowance=50)
        reduced = compare(PORTFOLIO, GRANTS, [replace(MISS, tokens=5)], allowance=8)
        # Without an arrival and with ample quota both immediate plans finish.
        self.assertEqual(unlimited["full_coverage"], ["separate", "shared"])
        self.assertEqual(reduced["full_coverage"], ["shared"])
        self.assertEqual(self.cases["expensive"]["full_coverage"], ["shared"])
        for report in (self.cases["expensive"], unlimited, reduced):
            self.assertEqual(report["exploration_tokens_after_reads"], 0)
            for name in ("read_then_shared", "read_then_separate"):
                path = report["paths"][name]
                self.assertEqual(trials(path), [])
                self.assertEqual(path["unresolved"], KEYS)
                self.assertEqual(path["tokens"], report["paths"]["read"]["tokens"])

    def test_reserve_applies_to_each_step_and_missing_quota_blocks_both_phases(self):
        # 1 to read, 2 settled, 3 held on resume, 3 protected.
        for allowance, tokens, covered in ((None, 0, []), (6, 1, []), (8, 3, []), (9, 4, KEYS)):
            report = compare(PORTFOLIO, GRANTS, [MISS], allowance=allowance, arrival=75)
            path = report["paths"]["read_then_shared"]
            self.assertEqual(path["covered"], covered)
            self.assertEqual(path["tokens"], tokens)
            if allowance is None:
                self.assertIsNone(report["exploration_tokens_after_reads"])
                self.assertIsNone(path["priority_wait_seconds"])
                self.assertEqual(path["attempts"], [])

    def test_missing_read_permission_does_not_transfer_an_answer(self):
        report = compare(iter(PORTFOLIO), iter(GRANTS), iter(READS[:2]))
        path = report["paths"]["read_then_shared"]
        self.assertEqual(trials(path), [["audit"], ["audit"]])
        self.assertEqual(path["tokens"], 5)
        for grants in (GRANTS[:2], GRANTS + GRANTS[2:],
                       GRANTS[:2] + (replace(GRANTS[2], readable=GRANTS[2].readable[:-1]),)):
            report = compare(PORTFOLIO, grants, READS)
            path = report["paths"]["read_then_shared"]
            self.assertEqual(path["questions"]["audit"], "withheld")
            self.assertEqual(path["tokens"], 2)
            self.assertEqual(trials(path), [])
            self.assertEqual(report["full_coverage"], [])
            for private in ("report-a", "decision-a", "auditor", "set_add"):
                self.assertNotIn(private, json.dumps(report))

    def test_disputed_and_ambiguous_reads_do_not_close_work(self):
        reads = (READS[0], replace(READS[1], outcome="supported"), READS[2], READS[2])
        paths = compare(PORTFOLIO, GRANTS, reads)["paths"]
        self.assertEqual(paths["read"]["questions"],
                         dict(edit="disputed", review="disputed", audit="withheld"))
        path = paths["read_then_shared"]
        self.assertEqual(trials(path), [KEYS, KEYS])
        self.assertEqual(path["tokens"], 5)
        self.assertEqual(path["covered"], KEYS)

    def test_access_at_claim_resume_and_delivery_in_original_minutes(self):
        for change, members in ((dict(expires=3), [KEYS[1:], KEYS[1:]]),
                                (dict(withdrawn=2), [KEYS, KEYS[1:]]),
                                (dict(withdrawn=3), [KEYS, KEYS])):
            grants = (replace(GRANTS[0], **change),) + GRANTS[1:]
            path = compare(PORTFOLIO, grants, [MISS])["paths"]["read_then_shared"]
            self.assertEqual(trials(path), members)
            self.assertEqual(path["tokens"], 4)
            self.assertEqual(path["questions"]["edit"], "withheld")
            self.assertEqual(path["covered"], KEYS[1:])

    def test_no_reads_preserves_immediate_schedules(self):
        paths = compare(PORTFOLIO, GRANTS, (), arrival=135)["paths"]
        for name in ("shared", "separate"):
            actual = paths["read_then_" + name].copy()
            actual["attempts"] = [{k: a[k] for k in ("minute", "tokens", "seconds")}
                                  for a in actual["attempts"]]
            self.assertEqual(actual, paths[name])

    def test_last_read_leaves_no_extra_minutes(self):
        questions = tuple(replace(PORTFOLIO[0], separate=envelope(f"q{i}", "Retry?"))
                          for i in range(6))
        grants = tuple(replace(GRANTS[0], question=q) for q in questions)
        reads = tuple(replace(MISS, question=q, tokens=0) for q in questions)
        path = compare(questions, grants, reads)["paths"]["read_then_shared"]
        self.assertEqual(path["seconds"], 60)
        self.assertEqual(path["covered"], [])
        self.assertEqual(trials(path), [])
