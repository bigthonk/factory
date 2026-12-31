"""Exercise the ledger boundary and the inert output, including refusal paths."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import BytesIO, StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from review.finding_history.ledger import ledger
from review.reproduction_catalog import plan, test_journal


HISTORY = Path(__file__).resolve().parents[1] / "finding_history/fixtures/pr118_journal.jsonl"
ISSUE, FINDING, REVISION = SELECTORS = ("pr118-journal", "b1-final-write", "rev-5")
COMMAND = "journal-test --deleted-attempt && echo untrusted"


class Planning(unittest.TestCase):
    def setUp(self):
        for name in ("os.system", "subprocess.Popen", "sqlite3.connect"):
            guard = patch(name, side_effect=AssertionError)
            guard.start()
            self.addCleanup(guard.stop)
        self.events = [json.loads(line) for line in HISTORY.read_text(encoding="utf-8").splitlines()]
        self.source = ledger(self.events)
        self.state = self.source["issues"][ISSUE]
        self.record = self.state["findings"][FINDING]
        self.report, = [row for row in self.record["history"] if row["event"] == "r5"]
        self.review, = [row for row in self.state["rounds"] if row["event"] == "r5"]
        self.target, = [row for row in self.state["unresolved"] if row["id"] == FINDING]

    def run_plan(self, selectors=SELECTORS, raw=None):
        if raw is None:
            raw = json.dumps(self.source).encode()
        output = StringIO()
        with redirect_stdout(output):
            code = plan.main(selectors, BytesIO(raw))
        self.assertNotIn("untrusted", output.getvalue())
        return code, json.loads(output.getvalue())

    def refused(self, **kwargs):
        code, result = self.run_plan(**kwargs)
        self.assertEqual(code, 1)
        self.assertIsNone(result["plan"])
        self.assertIsNone(result["reproduced"])
        self.assertEqual(result["reason"], "need one approved mapping and matching open report with evidence")

    def test_same_plan_after_unrelated_pass(self):
        original = deepcopy(self.source)
        expected = {
            "issue": ISSUE, "finding": FINDING, "revision": REVISION,
            "report": "r5", "status": "open", "reproduced": None,
            "plan": {
                "test_id": test_journal.Persistence("test_deleted_attempt").id(),
                "fixture": {"id": "deleted-attempt-v1", "attempt": 1,
                            "delete_before_finish": True},
            },
        }
        self.assertEqual(self.run_plan(), (0, expected))
        self.assertEqual(self.source, original)
        self.events.append(dict(id="ordinary-save", issue=ISSUE, minute=15,
                                kind="passed", revision=REVISION))
        self.source = ledger(self.events)
        self.assertEqual(self.run_plan(), (0, expected))

    def test_command_cannot_select_or_override_a_case(self):
        for args in [(ISSUE, COMMAND, REVISION), (ISSUE, FINDING, COMMAND),
                     (COMMAND, FINDING, REVISION), (*SELECTORS, COMMAND), ()]:
            with self.subTest(args=args):
                self.refused(selectors=args)
        for node in [self.source, self.state, self.record, self.report]:
            for key in ["command", "test_id", "fixture", "authorized"]:
                with self.subTest(key=key), patch.dict(node, {key: COMMAND}):
                    self.refused()

    def test_original_command_is_discarded_upstream(self):
        original = self.run_plan()
        event, = [row for row in self.events if row["id"] == "r5"]
        finding, = [row for row in event["findings"] if row["id"] == FINDING]
        finding["evidence"]["command"] = COMMAND
        self.source = ledger(self.events)
        self.assertEqual(self.run_plan(), original)

    def test_wrong_or_missing_pin(self):
        for args in [(ISSUE, FINDING, "rev-6"), (ISSUE, FINDING, "rev"),
                     ("another", FINDING, REVISION), (ISSUE, "other", REVISION)]:
            with self.subTest(args=args):
                self.refused(selectors=args)
        for node in [self.state, self.report, self.review]:
            with patch.dict(node, revision="rev-4"):
                self.refused()
        with patch.dict(self.target, report="r4"):
            self.refused()
        self.source = ledger(self.events, brief=True)
        self.refused()

    def test_open_report_and_evidence_required(self):
        for key, value in [("evidence", None), ("evidence", 1), ("evidence", False),
                           ("independent", False), ("reopened", "yes"),
                           ("reproducible", False), ("reproducible", None),
                           ("scope", "out"), ("round", 4), ("reported_as", "other")]:
            with self.subTest(key=key), patch.dict(self.report, {key: value}):
                self.refused()
        with patch.dict(self.record, status="fixed"):
            self.refused()
        with patch.dict(self.state, unresolved=[]):
            self.refused()
        del self.report["evidence"]
        self.refused()

    def test_pinned_round_controls_completeness(self):
        expected = self.run_plan()
        del self.state["last_review_complete"]
        self.assertEqual(self.run_plan(), expected)
        with patch.dict(self.review, complete=False):
            self.refused()
        self.events.append(dict(id="r6", issue=ISSUE, minute=15, kind="review",
                                revision=REVISION, reviewer="reader-6"))
        self.source = ledger(self.events)
        self.assertIs(self.source["issues"][ISSUE]["last_review_complete"], False)
        self.assertEqual(self.run_plan(), expected)

    def test_ambiguous_source_or_catalog(self):
        for rows in [self.state["unresolved"], self.state["rounds"], self.record["history"]]:
            rows.extend(rows)
            self.refused()
            del rows[len(rows) // 2:]
        with patch.object(plan, "CATALOG", plan.CATALOG * 2):
            self.refused()

    def test_unregistered_test_or_missing_fixture(self):
        with patch.object(plan, "CATALOG", (plan.CATALOG[0]._replace(test_id=COMMAND),)):
            self.refused()
        with patch.dict(plan.FIXTURES, clear=True):
            self.refused()
        fixture = plan.FIXTURES[plan.JOURNAL_TEST]
        for bad in [fixture._replace(id=""), fixture._replace(attempt=0),
                    fixture._replace(attempt=True), fixture._replace(delete_before_finish=False)]:
            with patch.dict(plan.FIXTURES, {plan.JOURNAL_TEST: bad}):
                self.refused()

    def test_invalid_input_cannot_produce_a_plan(self):
        raw = json.dumps(self.source).encode()
        for data in [b"", b"null", b"[]", b"\xff", b"[" * 1200, b"untrusted",
                     raw.replace(b'"issues":', b'"issues": {}, "issues":'),
                     raw.replace(b'"round": 1', b'"round": NaN'),
                     b" " * plan.MAX_BYTES + raw]:
            self.refused(raw=data)

    def test_text_stream_refused(self):
        output = StringIO()
        with redirect_stdout(output):
            code = plan.main(SELECTORS, StringIO(json.dumps(self.source)))
        self.assertEqual(code, 1)
        self.assertIsNone(json.loads(output.getvalue())["plan"])

    def test_no_mixed_issues_or_nested_denial(self):
        with patch.dict(self.source["issues"], other={}):
            self.refused()
        for key in ("authorized", "authenticated"):
            with patch.dict(self.state["rounds"][0], {key: False}):
                self.refused()
                with self.assertRaises(ValueError):
                    plan.select(*SELECTORS, self.source)
