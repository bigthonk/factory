"""Offline replay of a clipped first page and the same eligible inventory ranked."""
import json
import os
import tempfile
import unittest
from dataclasses import replace
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

from integrations.exograph.brief_candidates import Result, Review, propose
from integrations.exograph.brief_candidates.__main__ import example
from integrations.exograph.brief_candidates.ranking import Report, rank
from integrations.exograph.worker_write.record import canonical, sha256


def replay():
    """Simulate the launcher boundary after task-specific eligibility checks."""
    results, eligible = [], {}
    for number, execution in enumerate(["run-a"] * 4 + ["run-b", None, None], 1):
        outcome = "over" if number == 5 else "fits"
        ref = f"handoff:{number}"
        preview = dict(handoff=ref, writer=f"relay-{number}", finding=outcome)
        digest = sha256(preview)
        results.append(Result("approved", "exact_scope", canonical(preview), digest))
        eligible[digest] = Report(execution, outcome, f"{ref} {outcome}\n")
    return results, eligible


def first_fit(eligible, budget):
    chosen = []
    for digest, report in eligible.items():
        size = len(report.line.encode("utf-8"))
        if size <= budget:
            chosen.append(digest)
            budget -= size
    return chosen


class Ranking(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = patch.dict(os.environ, HOME=folder.name)
        home.start()
        self.addCleanup(home.stop)
        self.folder = Path(folder.name)
        self.results, self.eligible = replay()
        self.ids = list(self.eligible)

    def test_first_fit_and_all_5040_orders(self):
        budget = 30
        baseline = first_fit(self.eligible, budget)
        self.assertEqual(baseline, self.ids[:2])
        self.assertEqual({self.eligible[d].execution for d in baseline}, {"run-a"})
        expected = rank(self.results, eligible=self.eligible, byte_budget=budget)
        self.assertEqual((expected.status, expected.reason), ("selected", "partial"))
        self.assertEqual(expected.bytes_used, budget)
        self.assertCountEqual(expected.selected, [min(self.ids[:4]), self.ids[4]])
        self.assertCountEqual(expected.unresolved, self.ids[5:])
        self.assertEqual(expected.permissions, ())
        for order in permutations(self.results):
            eligible = {row.digest: self.eligible[row.digest] for row in order}
            self.assertEqual(rank(order, eligible=eligible, byte_budget=budget), expected)

    def test_abstains_without_a_one_sided_prefix(self):
        for budget in (0, 15, 29):
            result = rank(self.results, eligible=self.eligible, byte_budget=budget)
            self.assertEqual((result.status, result.reason), ("abstain", "insufficient_budget"))
            self.assertEqual((result.selected, result.bytes_used), ((), 0))
            self.assertCountEqual(result.unresolved, self.ids[5:])

    def test_spare_space_never_reintroduces_copies_or_missing_runs(self):
        result = rank(self.results, eligible=self.eligible, byte_budget=1000)
        self.assertCountEqual(result.selected, [min(self.ids[:4]), self.ids[4]])
        self.assertEqual(result.bytes_used, 30)

    def test_reserve_each_outcome_before_optional_independent_runs(self):
        a, b, c, d, e = self.ids[:5]
        eligible = {a: Report("one", "fits", "long version\n"),
                    b: Report("one", "fits", "b\n"),
                    c: Report("two", "fits", "cc\n"),
                    d: Report("three", "over", "éé\n"),
                    e: Report("four", "timeout", "late\n")}
        # The optional second success is cheaper than either counterexample.
        exact = rank(self.results, eligible=eligible, byte_budget=12)
        self.assertEqual((exact.selected, exact.bytes_used), ((b, *sorted([d, e])), 12))
        self.assertEqual(exact.reason, "resolved")
        self.assertEqual(rank(self.results, eligible=eligible, byte_budget=11).status, "abstain")
        extra = rank(self.results, eligible=eligible, byte_budget=15)
        self.assertEqual(extra.selected, exact.selected + (c,))
        self.assertEqual(extra.bytes_used, 15)

    def test_unknown_is_not_a_negative_or_an_independent_vote(self):
        for results, eligible in ((None, {}), (self.results, None)):
            self.assertEqual(rank(results, eligible=eligible, byte_budget=30).status, "unknown")
        self.assertEqual(rank(self.results, eligible={}, byte_budget=30).status, "no_hits")
        missing = {d: self.eligible[d] for d in self.ids[5:]}
        result = rank(self.results, eligible=missing, byte_budget=30)
        self.assertEqual(result.status, "unknown")
        self.assertCountEqual(result.unresolved, missing)
        self.assertEqual(result.selected, ())
        dissent = self.ids[4]
        for execution, reason in ((None, "unresolved_outcome"), ("run-a", "inconsistent_execution")):
            self.eligible[dissent] = replace(self.eligible[dissent], execution=execution)
            result = rank(self.results, eligible=self.eligible, byte_budget=30)
            self.assertEqual((result.status, result.reason), ("abstain", reason))
            self.assertEqual(result.selected, ())

    def test_only_current_approvals_in_the_task_allowlist(self):
        path, args = example(self.folder)
        pending, = propose(path, **args)
        name, = args["support"]
        args["decisions"][name] = Review("reviewer", "approve", pending.digest)
        approved, = propose(path, **args)
        ref = json.loads(approved.preview)["handoff"]
        eligible = {approved.digest: Report("trial-check", "fits", ref + "\n")}
        selected = rank([approved, *self.results], eligible=eligible, byte_budget=100)
        self.assertEqual(selected.selected, (approved.digest,))
        self.assertEqual(selected.permissions, approved.permissions)
        self.assertNotIn(ref, repr(eligible[approved.digest]))
        self.assertNotIn(approved.digest, repr(selected))
        expired, = propose(path, **dict(args, now=20))
        denied, = propose(path, **dict(args, access=replace(args["access"], authorized=False)))
        for results in ([pending], [expired], [denied], self.results):
            result = rank(results, eligible=eligible, byte_budget=100)
            self.assertEqual(result.reason, "approval_mismatch")
            self.assertEqual((result.selected, result.unresolved, result.permissions), ((), (), ()))

    def test_invalid_budget_labels_and_lines(self):
        for budget in (True, -1, 2.5):
            with self.assertRaises(ValueError):
                rank(self.results, eligible=self.eligible, byte_budget=budget)
        for change in (dict(execution=""), dict(execution=False), dict(outcome=None),
                       dict(line="\n"), dict(line="cut"), dict(line="two\nlines\n")):
            with self.assertRaises(ValueError):
                replace(self.eligible[self.ids[0]], **change)
