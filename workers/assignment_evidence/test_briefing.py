"""Synthetic replay of the final assignment, including the receiver's receipt."""
import json
import os
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from integrations.exograph.brief_candidates import Result, Review, propose
from integrations.exograph.brief_candidates.__main__ import example
from integrations.exograph.brief_candidates.ranking import Report, rank
from integrations.exograph.worker_write.record import sha256
from workers.assignment_evidence.briefing import FIELD, INCOMPLETE, render
from workers.assignment_evidence.demo import assignment, launch_wire


PASS = "pass café measurements.csv:4\n"
FAIL = 'fail "容量" 🧪 measurements.csv:5\n'


def replay():
    task = assignment("trial", 9, "abstain")
    task = replace(task, instructions=task.instructions + "\nCheck résumé.",
                   exclude_providers=frozenset({"gemini", "claude"}))
    rows, eligible = [], {}
    for n, line in enumerate([PASS] + [f"copy {i} {PASS}" for i in range(4)] + [FAIL]):
        digest = sha256(dict(number=n, line=line))
        rows.append(Result("approved", "exact_scope", "private preview", digest))
        eligible[digest] = (Report("run-b", "fail", line) if line == FAIL
                            else Report("run-a", "pass", line))
    return task, rows, eligible


def expected(task, text=None):
    # Build the complete child input independently of the renderer and ranker.
    data = asdict(task)
    if text is not None:
        data["untrusted"] += ((FIELD, text),)
    return json.dumps(data, default=sorted).encode("ascii")


class Briefing(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = patch.dict(os.environ, HOME=folder.name)
        home.start()
        self.addCleanup(home.stop)
        self.folder = Path(folder.name)
        self.task, self.rows, self.eligible = replay()
        self.full = expected(self.task, PASS + FAIL)
        self.limit = len(self.full)

    def render(self, limit, **changes):
        args = dict(request=self.task, results=self.rows, eligible=self.eligible)
        return render(**dict(args, **changes), byte_limit=limit)

    def test_one_byte_either_side_of_complete_child_input(self):
        framed = len(expected(self.task, ""))
        # A raw UTF-8 selection still looks successful one byte below the limit.
        naive = rank(self.rows, eligible=self.eligible, byte_budget=self.limit - framed - 1)
        self.assertEqual(naive.status, "selected")
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                result = self.render(self.limit + delta)
                self.assertLessEqual(len(result.wire), self.limit + delta)
                # The isolated child confirms this exact buffer by digest.
                self.assertEqual(launch_wire(result.wire)["pool"], "abstain")
                received = json.loads(result.wire)
                self.assertEqual(received["instructions"], self.task.instructions)
                data = dict(received["untrusted"])
                if delta < 0:
                    self.assertEqual(result.selection.reason, "insufficient_budget")
                    self.assertEqual(result.selection.selected, ())
                    self.assertEqual(data[FIELD], INCOMPLETE)
                    self.assertEqual(result.wire, expected(self.task, INCOMPLETE))
                else:
                    self.assertEqual(result.selection.bytes_used, self.limit - framed)
                    self.assertEqual(result.selection.selected,
                                     (self.rows[0].digest, self.rows[-1].digest))
                    self.assertEqual(data[FIELD].splitlines(keepends=True), [PASS, FAIL])
                    self.assertEqual(result.wire, self.full)
                self.assertNotIn(PASS.strip(), repr(result))
                self.assertNotIn(b"private preview", result.wire)
        longer = replace(self.task, instructions=self.task.instructions + "é")
        self.assertEqual(self.render(self.limit + 1, request=longer).wire,
                         expected(longer, INCOMPLETE))

    def test_rank_on_escaped_cost_and_add_optional_run_only_if_it_fits(self):
        # Smaller in UTF-8, larger in the assignment. Keep the original pass.
        copy, extra = self.rows[1].digest, self.rows[2].digest
        self.eligible[copy] = Report("run-a", "pass", "éééééé:1\n")
        line = 'pass "a\\b" measurements.csv:4\r\n'
        self.eligible[extra] = Report("run-c", "pass", line)
        full = expected(self.task, PASS + FAIL + line)
        self.assertEqual(self.render(len(full) - 1).wire, self.full)
        self.assertEqual(self.render(len(full)).wire, full)
        self.assertEqual(self.render(10000, results=reversed(self.rows)).wire, full)

    def test_unknown_empty_and_unresolved_dissent(self):
        marker = expected(self.task, INCOMPLETE)
        for changes in (dict(results=None), dict(eligible=None),
                        dict(results=[Result("unknown", "unavailable")], eligible={})):
            result = self.render(self.limit, **changes)
            self.assertEqual(result.selection.status, "unknown")
            self.assertEqual(result.wire, marker)
        empty = self.render(self.limit, eligible={})
        self.assertEqual(empty.selection.status, "no_hits")
        self.assertEqual(empty.wire, expected(self.task))
        key = self.rows[-1].digest
        self.eligible[key] = replace(self.eligible[key], execution=None)
        result = self.render(self.limit)
        self.assertEqual(result.selection.reason, "unresolved_outcome")
        self.assertEqual(result.selection.unresolved, (key,))
        self.assertEqual(result.wire, marker)

    def test_fresh_proposal_gate_and_denial(self):
        path, args = example(self.folder)
        pending, = propose(path, **args)
        name, = args["support"]
        args["decisions"][name] = Review("reviewer", "approve", pending.digest)
        approved, = propose(path, **args)
        line = json.loads(approved.preview)["handoff"] + "\n"
        eligible = {approved.digest: Report("trial", "fits", line)}
        fresh = self.render(4096, results=[approved, *self.rows], eligible=eligible)
        self.assertEqual(fresh.wire, expected(self.task, line))
        expired = propose(path, **dict(args, now=20))
        for rows, allowed in (([pending], eligible), (expired, eligible),
                              (self.rows[:-1], self.eligible)):
            result = self.render(4096, results=rows, eligible=allowed)
            self.assertEqual(result.selection.reason, "approval_mismatch")
            self.assertEqual(result.wire, expected(self.task, INCOMPLETE))
        denied = propose(path, **dict(args, access=replace(args["access"], authorized=False)))
        result = self.render(4096, results=denied, eligible={})
        self.assertEqual(result.selection.reason, "denied")
        self.assertEqual(result.wire, expected(self.task))

    def test_no_room_for_task_or_marker_and_no_stale_evidence(self):
        marker = expected(self.task, INCOMPLETE)
        self.assertEqual(self.render(len(marker)).wire, marker)
        for limit in (True, -1, 1.5, len(expected(self.task)) - 1, len(marker) - 1):
            with self.assertRaises(ValueError):
                self.render(limit)
        for key in (FIELD, "memory_brief", "memory_review"):
            task = replace(self.task, untrusted=((key, PASS),))
            with self.assertRaises(ValueError):
                self.render(4096, request=task)

    def test_final_validation_rejects_same_size_citation_substitution(self):
        from workers.assignment_evidence import serialize

        def changed(request):
            return serialize(request).replace(b"measurements.csv:5", b"measurements.csv:4")

        with patch("workers.assignment_evidence.briefing.serialize", changed):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.render(self.limit)
