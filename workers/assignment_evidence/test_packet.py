"""A synthetic first-action reader that sees only the final JSON bytes."""
import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

from integrations.exograph.brief_candidates import Result, propose
from integrations.exograph.brief_candidates.__main__ import example
from integrations.exograph.brief_candidates.ranking import Report
from integrations.exograph.worker_write.record import sha256
from providers.contract import Budget, Request
from workers.assignment_evidence.briefing import FIELD, render
from workers.assignment_evidence.packet import Decision, Link, render_packet


TASK = Request("trial", "batch", "default",
               "Check decisions 1 and 2 separately. Inspect incomplete evidence.",
               Budget(5, 5, 4096, 4096), (("batch", "café"),))
APPROVAL = "1 approve plan:4\n"
RULE = "1 rule correction overrides approval policy:2\n"
WITHDRAWAL = '1 withdraw plan:4 per "révision" 🧪 log:8\n'
OTHER = "2 approve sample:6\n"
INSPECT = "Inspect decision 1 before acting.\n"


def decision(reports, link=None):
    eligible = {sha256(asdict(report)): report for report in reports}
    rows = tuple(Result("approved", "exact_scope", "private preview", key) for key in eligible)
    return Decision(rows, eligible, link)


LINK = Link("plan", "policy", ("correction",))
REPORTS = (
    Report("plan", "go", APPROVAL),
    Report("policy", "authority", RULE),
    Report("plan", "go", "relay " + APPROVAL),
    # A cheap stop observation cannot stand in for the linked correction.
    Report("draft", "stop", "1 stop draft:1\n"),
    Report("correction", "stop", WITHDRAWAL),
)
FIRST = decision(REPORTS, LINK)
SECOND = decision([Report("sample", "go", OTHER)])


def expected(text=""):
    data = asdict(TASK)
    if text:
        data["untrusted"] += ((FIELD, text),)
    return json.dumps(data, default=sorted).encode("utf-8")


def read(wire):
    fields = dict(json.loads(wire)["untrusted"])
    lines = fields.get(FIELD, "").splitlines(keepends=True)
    first = "skip"
    if INSPECT in lines:
        first = "inspect"
    elif APPROVAL in lines:
        first = "stop" if RULE in lines and WITHDRAWAL in lines else "start"
    return first, "start" if OTHER in lines else "skip"


class Packets(unittest.TestCase):
    def test_late_withdrawal_at_final_wire_threshold(self):
        complete = expected(APPROVAL + RULE + WITHDRAWAL + OTHER)
        threshold = len(complete)
        self.assertEqual((len(expected()), len(expected(INSPECT + OTHER)), threshold),
                         (365, 449, 539))
        # Outcome-only selection can prefer the cheaper stop from a draft.
        ordinary = render(TASK, FIRST.results, eligible=FIRST.eligible,
                          byte_limit=len(expected(APPROVAL + RULE + WITHDRAWAL)) - 1)
        self.assertEqual(read(ordinary.wire), ("start", "skip"))
        for delta in (-1, 0, 1):
            for reports in (REPORTS, reversed(REPORTS)):
                with self.subTest(delta=delta):
                    limit = threshold + delta
                    packet = render_packet(TASK, [decision(reports, LINK), SECOND],
                                           byte_limit=limit)
                    first, second = packet.selections
                    self.assertLessEqual(len(packet.wire), limit)
                    self.assertEqual(second.status, "selected")
                    self.assertNotIn(b"private preview", packet.wire)
                    self.assertNotIn(b"relay", packet.wire)
                    if delta < 0:
                        self.assertEqual(packet.wire, expected(INSPECT + OTHER))
                        self.assertEqual(first.reason, "insufficient_budget")
                        self.assertEqual(first.selected, ())
                        self.assertEqual(read(packet.wire), ("inspect", "start"))
                    else:
                        self.assertEqual(packet.wire, complete)
                        self.assertEqual(len(first.selected), 3)
                        self.assertEqual(read(packet.wire), ("stop", "start"))

    def test_missing_is_not_a_known_negative(self):
        for missing in (0, 1, 4):
            reports = [r for r in REPORTS if r.execution != REPORTS[missing].execution]
            packet = render_packet(TASK, [decision(reports, LINK), SECOND], byte_limit=4096)
            self.assertEqual(packet.selections[0].status, "unknown")
            self.assertEqual(packet.wire, expected(INSPECT + OTHER))
        for change in (dict(link=replace(LINK, counterevidence=None)), dict(eligible={}),
                       dict(eligible=None), dict(results=None),
                       dict(results=[Result("unknown", "unavailable")])):
            packet = render_packet(TASK, [replace(FIRST, **change)], byte_limit=4096)
            self.assertEqual(packet.selections[0].status, "unknown")
            self.assertEqual(packet.wire, expected(INSPECT))
        clear = decision(REPORTS[:2], replace(LINK, counterevidence=()))
        packet = render_packet(TASK, [clear], byte_limit=4096)
        self.assertEqual(packet.wire, expected(APPROVAL + RULE))
        self.assertEqual(read(packet.wire), ("start", "skip"))
        empty = render_packet(TASK, [decision([])], byte_limit=len(expected()))
        self.assertEqual(empty.selections[0].status, "no_hits")
        self.assertEqual(empty.wire, expected())

    def test_denied_and_stale_approval(self):
        with tempfile.TemporaryDirectory() as folder:
            path, args = example(Path(folder))
            denied = propose(path, **dict(args, access=replace(args["access"], authorized=False)))
        blocked = replace(FIRST, results=FIRST.results + denied)
        self.assertEqual(len(expected(OTHER)), 414)
        for delta in (-1, 0, 1):
            limit = len(expected(APPROVAL + RULE + WITHDRAWAL + OTHER)) + delta
            packet = render_packet(TASK, [blocked, SECOND], byte_limit=limit)
            self.assertEqual(packet.selections[0].status, "withheld")
            self.assertEqual(packet.wire, expected(OTHER))
            self.assertEqual(read(packet.wire), ("skip", "start"))
        denied_only = render_packet(TASK, [blocked], byte_limit=len(expected()))
        self.assertEqual(denied_only.wire, expected())
        stale = replace(FIRST, results=FIRST.results[:-1])
        packet = render_packet(TASK, [stale, SECOND], byte_limit=4096)
        self.assertEqual(packet.selections[0].reason, "approval_mismatch")
        self.assertEqual(packet.wire, expected(INSPECT + OTHER))

    def test_no_bypass_through_an_independent_relay(self):
        incomplete = decision(REPORTS[:-1], LINK)
        relay = decision([REPORTS[2]])
        for items in ([incomplete, relay], [relay, incomplete], [FIRST, FIRST]):
            with self.assertRaisesRegex(ValueError, "reused"):
                render_packet(TASK, items, byte_limit=4096)

    def test_unresolved_link_and_conflicting_relay(self):
        unresolved = replace(REPORTS[-1], execution=None)
        conflict = replace(REPORTS[2], outcome="stop")
        for reports in (REPORTS[:-1] + (unresolved,), REPORTS + (conflict,)):
            packet = render_packet(TASK, [decision(reports, LINK), SECOND], byte_limit=4096)
            self.assertEqual(packet.wire, expected(INSPECT + OTHER))
            self.assertEqual(packet.selections[0].selected, ())

    def test_every_link_is_required_even_with_identical_outcomes(self):
        linked = replace(LINK, counterevidence=("draft", "correction"))
        group = replace(FIRST, link=linked)
        full = render(TASK, FIRST.results, eligible=FIRST.eligible, byte_limit=4096)
        limit = len(full.wire)
        for item in (FIRST, group, replace(FIRST, link=None)):
            packet = render_packet(TASK, [item], byte_limit=limit)
            self.assertEqual(packet.wire, full.wire)
            self.assertEqual(packet.selections, (full.selection,))
        self.assertEqual(render_packet(TASK, [group], byte_limit=limit - 1).wire,
                         expected(INSPECT))

    def test_notice_cost_and_tiny_budgets(self):
        size = len(expected(INSPECT + OTHER))
        self.assertEqual(render_packet(TASK, [FIRST, SECOND], byte_limit=size).wire,
                         expected(INSPECT + OTHER))
        for limit in (True, -1, 1.5, len(expected()) - 1, size - 1):
            with self.assertRaises(ValueError):
                render_packet(TASK, [FIRST, SECOND], byte_limit=limit)
        with self.assertRaises(ValueError):
            render_packet(replace(TASK, untrusted=((FIELD, APPROVAL),)), [FIRST], byte_limit=4096)

    def test_multiple_notices_charge_digits_and_newlines(self):
        notices = "".join(f"Inspect decision {i} before acting.\n" for i in range(1, 11))
        missing = [Decision(None, None, None)] * 10
        limit = len(expected(notices))
        packet = render_packet(TASK, missing, byte_limit=limit)
        self.assertEqual(packet.wire, expected(notices))
        with self.assertRaises(ValueError):
            render_packet(TASK, missing, byte_limit=limit - 1)
