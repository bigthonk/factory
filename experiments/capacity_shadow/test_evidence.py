from dataclasses import replace
import json
import unittest

from experiments.capacity_shadow.evidence import Read, compare, replay
from scheduling.exploration.portfolio_replay.__main__ import GRANTS, PORTFOLIO
from scheduling.exploration.portfolio_replay.replay import compare as trials


KEYS = ["edit", "review", "audit"]
READS = tuple(Read(g.question, 1, 20, "refuted", 360) for g in GRANTS)


def read_path(reads=READS, grants=GRANTS, **options):
    return compare(PORTFOLIO, grants, reads, **options)["paths"]["read"]


class EvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = replay()

    def test_same_declared_demand_and_original_trial_exports(self):
        baseline = trials(PORTFOLIO, GRANTS, arrival=75)
        for case in self.cases.values():
            self.assertTrue(case["simulated"])
            self.assertIsNone(case["realized_savings"])
            for name, expected in baseline.items():
                path = case["paths"][name]
                self.assertEqual({key: path[key] for key in expected}, expected)
                self.assertEqual(path["priority_wait_seconds"], 45)
                self.assertEqual(path["covered"], KEYS[:2] if name == "separate" else KEYS)
            self.assertIsNone(case["simulated_release_vs"]["separate"])
            for path in case["paths"].values():
                self.assertEqual(list(path["questions"]), KEYS)
                self.assertEqual(path["unresolved"], [k for k in KEYS if k not in path["covered"]])
                for unit in ("tokens", "seconds"):
                    self.assertEqual(path[unit], sum(a[unit] for a in path["attempts"]))

    def test_four_read_scenarios(self):
        for name, tokens, seconds, delay, covered, release in (
            ("all_readable", 2, 30, 0, KEYS, dict(tokens=1, seconds=90)),
            ("restricted", 1, 20, 0, KEYS[:2], None),
            ("expired", 2, 30, 0, [], None),
            ("expensive", 9, 150, 35, KEYS, dict(tokens=-6, seconds=-30)),
        ):
            with self.subTest(name=name):
                case = self.cases[name]
                path = case["paths"]["read"]
                self.assertEqual((path["tokens"], path["seconds"]), (tokens, seconds))
                self.assertEqual(path["priority_wait_seconds"], delay)
                self.assertEqual(path["covered"], covered)
                self.assertEqual(case["simulated_release_vs"]["shared"], release)
        restricted = self.cases["restricted"]["paths"]["read"]
        self.assertEqual(restricted["questions"]["audit"], "withheld")
        self.assertEqual([a["question"] for a in restricted["attempts"]], KEYS[:2])
        self.assertEqual(set(self.cases["expired"]["paths"]["read"]["questions"].values()),
                         {"expired"})

    def test_paid_misses_are_distinct_from_a_negative_result(self):
        reads = (replace(READS[0], outcome=None), replace(READS[1], expires=None), READS[2])
        path = read_path(reads)
        self.assertEqual(path["questions"], dict(edit="missing", review="missing", audit="refuted"))
        self.assertEqual([a["question"] for a in path["attempts"]], KEYS)
        self.assertEqual((path["tokens"], path["seconds"]), (3, 60))
        self.assertEqual(read_path(())["attempts"], [])

    def test_disputes_and_conflicting_views_leave_shared_measurement_open(self):
        for outcome in ("disputed", "supported"):
            reads = READS[:2] + (replace(READS[2], outcome=outcome),)
            result = compare(PORTFOLIO, GRANTS, reads)
            path = result["paths"]["read"]
            self.assertEqual(path["questions"], dict.fromkeys(KEYS, "disputed"))
            self.assertEqual(path["tokens"], 3)
            self.assertIsNone(result["simulated_release_vs"]["shared"])

    def test_unequal_answers_cannot_earn_release_even_with_full_coverage(self):
        reads = tuple(replace(r, outcome="supported") for r in READS)
        result = compare(PORTFOLIO, GRANTS, reads)
        self.assertEqual(result["paths"]["read"]["covered"], KEYS)
        self.assertEqual(result["simulated_release_vs"], dict(separate=None, shared=None))
        matching = compare(iter(PORTFOLIO), iter(GRANTS), iter(READS))
        self.assertEqual(matching["simulated_release_vs"]["separate"], dict(tokens=6, seconds=300))

    def test_no_transfer_of_access_or_result(self):
        grant = GRANTS[0]
        q = grant.question
        for change in (
            dict(share=False), dict(withdrawn=0), dict(expires=0),
            dict(readable=q.sources[:-1]),
            dict(policy=replace(grant.policy, approved_tests=frozenset())),
            dict(policy=replace(grant.policy, granted_projects=frozenset({"blue"}))),
            dict(question=replace(q, recipient="other")),
        ):
            path = read_path(grants=(replace(grant, **change),) + GRANTS[1:])
            self.assertEqual(path["questions"]["edit"], "withheld")
            self.assertEqual(path["tokens"], 2)
        for reads, grants in (
            (READS, GRANTS[1:]), (READS, GRANTS + (grant,)), (READS + (READS[0],), GRANTS),
            ((replace(READS[0], question=replace(q, recipient="other")),) + READS[1:], GRANTS),
            ((replace(READS[0], question=replace(q, sources=q.sources[:-1])),) + READS[1:], GRANTS),
        ):
            path = read_path(reads, grants)
            self.assertEqual(path["unresolved"], ["edit"])
            self.assertEqual(path["tokens"], 2)
            for private in ("report-a", "decision-a", "editor", "set_add", "other"):
                self.assertNotIn(private, json.dumps(path))

    def test_recheck_authority_and_result_at_completion_without_refund(self):
        for change in (dict(expires=1), dict(withdrawn=1)):
            path = read_path((replace(READS[0], seconds=60),) + READS[1:],
                             (replace(GRANTS[0], **change),) + GRANTS[1:])
            self.assertEqual(path["questions"]["edit"], "withheld")
            self.assertEqual(path["tokens"], 3)
        path = read_path(tuple(replace(r, expires=80) for r in READS))
        self.assertEqual(path["questions"], dict(edit="refuted", review="expired", audit="expired"))

    def test_priority_uses_actual_duration_and_owns_next_minute(self):
        for arrival, delay in ((1, 19), (20, 0), (59, 0)):
            path = read_path(arrival=arrival)
            self.assertEqual(path["priority_wait_seconds"], delay)
            self.assertEqual([a["minute"] for a in path["attempts"]], [0, 2, 3])
        self.assertIsNone(read_path()["priority_wait_seconds"])

    def test_reserves_unknown_allowance_and_allocation_ceiling(self):
        for allowance, count, delay in ((None, 0, None), (2, 0, None), (3, 0, 0), (4, 1, 5)):
            path = read_path(arrival=15, allowance=allowance)
            self.assertEqual(path["tokens"], count)
            self.assertEqual(path["covered"], KEYS[:count])
            self.assertEqual(path["priority_wait_seconds"], delay)
        path = read_path(tuple(replace(r, tokens=4) for r in READS), allowance=100)
        self.assertEqual(path["tokens"], 8)
        self.assertEqual(path["unresolved"], ["audit"])

    def test_invalid_costs_and_times_cannot_create_capacity(self):
        for change in (dict(tokens=-1), dict(tokens=False), dict(seconds=0),
                       dict(seconds=61), dict(seconds=1.5), dict(expires=True)):
            with self.assertRaises(ValueError):
                replace(READS[0], **change)
