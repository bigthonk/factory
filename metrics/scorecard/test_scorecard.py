import contextlib
import io
import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scorecard import SAMPLE, build, load, to_json, to_markdown

FIXTURES = SAMPLE.parent
REPLAY = Path(__file__).resolve().parents[2] / "examples" / "replay" / "events.jsonl"


def stream(*rows):
    """Turn (minute, issue, kind, fields) rows into events with generated IDs."""
    return [
        dict(id="e%d" % n, minute=row[0], issue=row[1], kind=row[2], **(row[3] if len(row) > 3 else {}))
        for n, row in enumerate(rows)
    ]


def at(status, minutes, **extra):
    return dict(status=status, minutes=minutes, **extra)


class FixtureTests(unittest.TestCase):
    """Expected values are worked out by hand in README.md, not copied from the output."""

    def setUp(self):
        self.events = load(SAMPLE)
        self.card = build(self.events)

    def column(self, field):
        return {name: row[field] for name, row in self.card["issues"].items()}

    def test_queue_time(self):
        self.assertEqual(self.column("queue_time"), {
            "A": at("observed", 2), "B": at("observed", 3), "C": at("observed", 12),
            "D": at("missing", None), "E": at("open", 10), "F": at("observed", 5),
            "G": at("observed", 20),
        })
        self.assertEqual(self.card["summary"]["queue_time"], dict(
            applicable=7, observed=5, open=1, missing=1, total_minutes=42, median_minutes=5))

    def test_active_time(self):
        self.assertEqual(self.column("active_time"), {
            "A": at("observed", 10, worker_minutes=10),
            "B": at("observed", 18, worker_minutes=23),
            "C": at("observed", 8, worker_minutes=8),
            "D": at("open", 30, worker_minutes=30),
            "E": at("not_applicable", None, worker_minutes=None),
            "F": at("open", 10, worker_minutes=10),
            "G": at("observed", 8, worker_minutes=8),
        })
        self.assertEqual(self.card["summary"]["active_time"], dict(
            applicable=6, observed=4, open=2, missing=0, total_minutes=44, median_minutes=9,
            worker_minutes=49))

    def test_review_delay(self):
        self.assertEqual(self.column("review_delay"), {
            "A": at("observed", 3, reviews=1), "B": at("observed", 11, reviews=2),
            "C": at("observed", 2, reviews=1), "D": at("missing", None, reviews=1),
            "E": at("not_applicable", None, reviews=0),
            "F": at("not_applicable", None, reviews=0), "G": at("open", 7, reviews=0),
        })
        self.assertEqual(self.card["summary"]["review_delay"], dict(
            applicable=5, observed=3, open=1, missing=1, total_minutes=16, median_minutes=3,
            reviews=5))

    def test_rework(self):
        results = {name: row["result"] for name, row in self.column("first_check").items()}
        self.assertEqual(results, dict(
            A="passed", B="failed", C="passed", D="failed", E=None, F="passed", G="passed"))
        self.assertEqual(self.card["summary"]["first_check"], dict(
            applicable=6, observed=6, open=0, missing=0, passed=4))
        self.assertEqual(self.card["summary"]["retries"], dict(
            applicable=6, observed=6, open=0, missing=0, count=2, parallel=1))
        self.assertEqual(self.card["summary"]["interventions"], dict(count=2, issues=2))

    def test_outcomes(self):
        self.assertEqual(self.column("landed_minute"), dict(A=13, B=34, C=34, D=24, E=None, F=17, G=None))
        self.assertEqual(self.column("accepted_minute"), dict(A=14, B=35, C=34, D=None, E=None, F=None, G=None))
        self.assertEqual(self.card["summary"]["outcomes"], dict(
            landed=5, accepted=3, landed_not_accepted=2, verified_off_default=1, reopened=1))
        self.assertEqual(self.card["summary"]["changes"], dict(
            total=7, on_default=5, landed_elsewhere=1, not_landed=1))

    def test_costs_stay_separate(self):
        self.assertEqual(self.card["summary"]["cost"], dict(
            estimated=dict(usd="2.350000", attempts_covered=7, attempts=9),
            actual=dict(usd="1.430000", attempts_covered=5, attempts=9)))
        self.assertEqual(self.card["issues"]["B"]["cost"], dict(
            estimated=dict(usd="1.500000", attempts_covered=3, attempts=3),
            actual=dict(usd="0.800000", attempts_covered=2, attempts=3)))
        self.assertIsNone(self.card["issues"]["C"]["cost"]["actual"]["usd"])

    def test_published_files_match(self):
        self.assertEqual(to_json(self.card).encode(), (FIXTURES / "scorecard.json").read_bytes())
        self.assertEqual(to_markdown(self.card).encode(), (FIXTURES / "scorecard.md").read_bytes())

    def test_replayed_events_change_nothing(self):
        self.assertEqual(build(self.events + self.events), self.card)

    def test_stacked_change_before_its_parent_lands(self):
        early = build([e for e in self.events if e["minute"] <= 30])
        self.assertIsNone(early["issues"]["C"]["landed_minute"])
        self.assertIsNone(early["issues"]["C"]["accepted_minute"])
        self.assertTrue(early["issues"]["C"]["verified_off_default"])


class RuleTests(unittest.TestCase):
    def issue(self, *rows, as_of=None):
        return build(stream(*rows), as_of)["issues"]["A"]

    def test_starter_replay_shows_its_gaps(self):
        card = build(load(REPLAY))
        self.assertEqual(card["summary"]["queue_time"]["missing"], 2)
        self.assertEqual(card["summary"]["active_time"]["open"], 2)
        self.assertEqual(card["issues"]["A"]["landed_minute"], 6)
        self.assertEqual(card["issues"]["B"]["review_delay"], at("missing", None, reviews=5))
        self.assertEqual(card["summary"]["outcomes"]["accepted"], 0)

    def test_empty_stream(self):
        card = build([])
        self.assertEqual(card["summary"]["issues"], 0)
        self.assertIsNone(card["summary"]["queue_time"]["median_minutes"])
        self.assertIsNone(card["summary"]["cost"]["actual"]["usd"])
        to_markdown(card)

    def test_nested_and_disjoint_workers(self):
        row = self.issue(
            (0, "A", "started", dict(attempt="x")), (2, "A", "started", dict(attempt="y")),
            (4, "A", "stopped", dict(attempt="y")), (10, "A", "stopped", dict(attempt="x")),
            (15, "A", "started", dict(attempt="z")), (18, "A", "stopped", dict(attempt="z")))
        self.assertEqual(row["active_time"], at("observed", 13, worker_minutes=15))
        self.assertEqual((row["retries"]["count"], row["retries"]["parallel"]), (1, 1))

    def test_overlapping_review_waits_count_once(self):
        row = self.issue(
            (0, "A", "review_requested", dict(change="x")), (2, "A", "review_requested", dict(change="y")),
            (3, "A", "review_requested", dict(change="x")),
            (6, "A", "review", dict(change="x")), (9, "A", "review", dict(change="y")))
        self.assertEqual(row["review_delay"], at("observed", 9, reviews=2))

    def test_missing_attempt_start(self):
        row = self.issue(
            (0, "A", "queued"), (5, "A", "stopped", dict(attempt="x")),
            (6, "A", "started", dict(attempt="y")), (8, "A", "stopped", dict(attempt="y")))
        for field in ("queue_time", "active_time", "retries"):
            self.assertEqual(row[field]["status"], "missing")

    def test_missing_work_and_checks(self):
        row = self.issue((0, "A", "queued"), (5, "A", "landed", dict(change="x")))
        for field in ("queue_time", "active_time", "retries", "first_check"):
            self.assertEqual(row[field]["status"], "missing")

    def test_first_check_spans_changes(self):
        row = self.issue((1, "A", "failed", dict(change="x")), (2, "A", "passed", dict(change="y")))
        self.assertEqual(row["first_check"]["result"], "failed")

    def test_first_check_after_a_landing_is_missing(self):
        row = self.issue((1, "A", "landed", dict(change="x")), (2, "A", "passed", dict(change="y")))
        self.assertEqual(row["first_check"], dict(status="missing", result=None))

    def test_first_check_considers_changes_linked_later(self):
        card = build(stream(
            (1, "A", "landed", dict(change="x")), (1, "B", "passed", dict(change="y")),
            (3, "B", "accepted", dict(changes=["x"]))))
        self.assertEqual(card["issues"]["B"]["first_check"]["status"], "missing")
        card = build(stream(
            (1, "B", "passed", dict(change="y")), (1, "A", "landed", dict(change="x")),
            (3, "B", "accepted", dict(changes=["x"]))))
        self.assertEqual(card["issues"]["B"]["first_check"]["result"], "passed")

    def test_change_before_any_attempt_is_a_missing_start(self):
        row = self.issue((0, "A", "queued"), (1, "A", "failed"), (5, "A", "started"), (6, "A", "stopped"))
        for field in ("queue_time", "active_time", "retries"):
            self.assertEqual(row[field]["status"], "missing")

    def test_shared_change_does_not_hide_own_attempts(self):
        card = build(stream(
            (0, "B", "queued"), (1, "A", "landed", dict(change="x")), (2, "B", "started"),
            (3, "B", "stopped"), (4, "B", "accepted", dict(changes=["x"]))))
        self.assertEqual(card["issues"]["B"]["queue_time"], at("observed", 2))
        self.assertEqual(card["issues"]["B"]["active_time"], at("observed", 1, worker_minutes=1))

    def test_every_named_issue_is_in_the_denominator(self):
        card = build(stream(
            (0, "A", "started"), (1, "A", "landed"), (2, "A", "accepted"), (3, "C", "queued"),
            (3, "B", "cost", dict(basis="estimated", usd="0.50"))))
        self.assertEqual(card["summary"]["issues"], 3)
        self.assertIn("| Accepted | 1 | 3 |", to_markdown(card))
        self.assertEqual(card["summary"]["active_time"]["applicable"], 1)

    def test_parent_named_only_by_its_child_is_counted(self):
        card = build(stream((1, "A", "landed", dict(change="x", into="y"))))
        self.assertEqual(card["summary"]["changes"], dict(
            total=2, on_default=0, landed_elsewhere=1, not_landed=1))

    def test_unnamed_change_is_not_shared(self):
        card = build(stream((1, "A", "accepted"), (2, "B", "landed", dict(change="A"))))
        self.assertIsNone(card["issues"]["A"]["landed_minute"])
        self.assertIsNone(card["issues"]["A"]["accepted_minute"])
        self.assertEqual(card["summary"]["changes"]["total"], 2)

    def test_estimate_before_start_is_a_plan(self):
        estimate = dict(basis="estimated", usd="0.5")
        rows = [
            (0, "A", "cost", dict(estimate, attempt="x")), (0, "A", "cost", dict(estimate, attempt="y")),
            (1, "A", "queued")]
        self.assertEqual(self.issue(*rows[:2])["queue_time"], at("not_applicable", None))
        self.assertEqual(self.issue(*rows, as_of=4)["queue_time"], at("open", 3))
        self.assertEqual(self.issue(*rows)["active_time"]["status"], "not_applicable")
        row = self.issue(*rows, (3, "A", "started", dict(attempt="x")), (5, "A", "stopped", dict(attempt="x")))
        self.assertEqual(row["queue_time"], at("observed", 2))
        self.assertEqual(row["active_time"], at("observed", 2, worker_minutes=2))
        self.assertEqual((row["retries"]["count"], row["retries"]["parallel"]), (0, 0))
        self.assertEqual(row["cost"]["estimated"], dict(usd="1.000000", attempts_covered=2, attempts=2))

    def test_actual_cost_without_start_is_missing(self):
        row = self.issue((0, "A", "queued"), (1, "A", "cost", dict(attempt="x", basis="actual", usd="1")))
        for field in ("queue_time", "active_time", "retries"):
            self.assertEqual(row[field]["status"], "missing")

    def test_markdown_keeps_statuses(self):
        self.assertIn("| Actual | not applicable | 0 | 0 |", to_markdown(build(stream((0, "A", "queued")))))
        card = build(stream((0, "A", "started"), (1, "B", "stopped"), (2, "C", "queued")))
        rows = [line for line in to_markdown(card).splitlines() if line.startswith("| `")]
        self.assertIn("| 2 so far | 2 so far |", rows[0])
        self.assertIn("| missing | missing | missing |", rows[1])
        self.assertIn("| not applicable | not applicable | 0 |", rows[2])

    def test_deep_stack(self):
        row = self.issue(
            (1, "A", "landed", dict(change="x", into="y")), (2, "A", "accepted", dict(changes=["x"])),
            (3, "B", "landed", dict(change="y", into="z")), (4, "B", "landed", dict(change="z")))
        self.assertEqual((row["landed_minute"], row["accepted_minute"]), (4, 4))

    def test_child_that_misses_its_parent_never_lands(self):
        row = self.issue(
            (1, "B", "landed", dict(change="y")), (2, "A", "landed", dict(change="x", into="y")),
            (3, "A", "accepted", dict(changes=["x"])))
        self.assertIsNone(row["landed_minute"])
        self.assertTrue(row["verified_off_default"])

    def test_acceptance_waits_for_every_change(self):
        rows = [(1, "A", "landed", dict(change="x")), (2, "A", "accepted", dict(changes=["x", "y"]))]
        self.assertIsNone(self.issue(*rows)["accepted_minute"])
        self.assertEqual(self.issue(*rows, (7, "A", "landed", dict(change="y")))["accepted_minute"], 7)

    def test_one_change_can_serve_two_issues(self):
        card = build(stream(
            (1, "A", "landed", dict(change="x")), (2, "A", "accepted", dict(changes=["x"])),
            (3, "B", "accepted", dict(changes=["x"]))))
        self.assertEqual(card["summary"]["outcomes"]["accepted"], 2)
        self.assertEqual(card["summary"]["changes"]["total"], 1)

    def test_reopened_issue_can_be_accepted_again(self):
        rows = [(1, "A", "landed"), (2, "A", "accepted"), (3, "A", "reopened")]
        self.assertIsNone(self.issue(*rows)["accepted_minute"])
        card = build(stream(*rows, (9, "A", "accepted")))
        self.assertEqual(card["issues"]["A"]["accepted_minute"], 9)
        self.assertEqual(card["summary"]["outcomes"]["accepted"], 1)

    def test_costs_are_exact_and_zero_is_observed(self):
        cost = dict(attempt="x", basis="actual")
        row = self.issue(
            (0, "A", "started", dict(attempt="x")),
            (1, "A", "cost", dict(cost, usd="0.1")), (1, "A", "cost", dict(cost, usd="0.200001")),
            (1, "A", "cost", dict(cost, basis="estimated", usd="0")))
        self.assertEqual(row["cost"]["actual"]["usd"], "0.300001")
        self.assertEqual(row["cost"]["estimated"], dict(usd="0.000000", attempts_covered=1, attempts=1))

    def test_as_of_extends_open_time(self):
        rows = [(0, "A", "queued"), (1, "A", "started")]
        self.assertEqual(self.issue(*rows, as_of=9)["active_time"], at("open", 8, worker_minutes=8))
        for value in (0, True, 1.5):
            with self.assertRaises(ValueError):
                build(stream(*rows), value)

    def test_half_minute_median(self):
        card = build(stream(
            (0, "A", "queued"), (0, "B", "queued"), (2, "A", "started"), (3, "B", "started")))
        self.assertEqual(card["summary"]["queue_time"]["median_minutes"], 2.5)

    def test_contradictions_are_rejected(self):
        cases = {
            "order": [(2, "A", "queued"), (1, "B", "queued")],
            "second start": [(1, "A", "started"), (2, "A", "started")],
            "second stop": [(1, "A", "started"), (2, "A", "stopped"), (3, "A", "stopped")],
            "late queue": [(1, "A", "started"), (2, "A", "queued")],
            "second landing": [(1, "A", "landed"), (2, "A", "landed")],
            "self landing": [(1, "A", "landed", dict(change="x", into="x"))],
            "mixed attempts": [(1, "A", "started", dict(attempt="x")), (2, "A", "stopped")],
            "issue name as attempt": [(1, "A", "started", dict(attempt="A")), (2, "A", "stopped")],
            "issue name as change": [(1, "A", "passed"), (2, "A", "landed", dict(change="A"))],
            "queue after change": [(1, "A", "passed"), (2, "A", "queued")],
            "start after actual cost": [
                (1, "A", "cost", dict(basis="actual", usd="1")), (2, "A", "started")],
            "start after stop": [(1, "A", "stopped"), (2, "A", "started")],
            "mixed changes": [(1, "A", "passed"), (2, "A", "landed", dict(change="x"))],
        }
        for name, rows in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                build(stream(*rows))
        with self.assertRaises(ValueError):
            build([dict(id="a", minute=n, issue="A", kind="intervention") for n in (1, 2)])

    def test_malformed_events_are_rejected(self):
        good = dict(id="a", minute=0, issue="A", kind="intervention")
        cost = dict(good, kind="cost", basis="actual", usd="1")
        build([good])
        build([cost])
        bad = [
            [], dict(good, id=1), dict(good, id="a|b"), dict(good, issue=None), dict(good, minute=True),
            dict(good, minute=-1), dict(good, minute=1.0), dict(good, kind="merged"), dict(good, kind=[]),
            dict(good, attmept="x"), dict(good, kind="started", attempt=None),
            dict(good, kind="accepted", changes=[]), dict(good, kind="accepted", changes="x"),
            dict(cost, basis="billed"), dict(cost, usd=1.5), dict(cost, usd="-1"),
            dict(cost, usd="0.0000001"), {k: v for k, v in cost.items() if k != "usd"},
        ]
        for event in bad:
            with self.subTest(event), self.assertRaises(ValueError):
                build([event])


class CommandTests(unittest.TestCase):
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        script = str(Path(__file__).with_name("scorecard.py"))
        with mock.patch.object(sys, "argv", [script] + list(args)):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    runpy.run_path(script, run_name="__main__")
                    code = 0
                except SystemExit as stop:
                    code = stop.code
        return code, out.getvalue(), err.getvalue()

    def test_formats(self):
        for name, extension in (("json", "json"), ("markdown", "md")):
            code, out, _ = self.run_cli("--format", name)
            self.assertEqual(code, 0)
            self.assertEqual(out.encode(), (FIXTURES / ("scorecard." + extension)).read_bytes())

    def test_bad_input_names_the_line(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "events.jsonl"
            path.write_text('\n{"id":\n', encoding="utf-8")
            code, out, err = self.run_cli(str(path))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("line 2", err)


if __name__ == "__main__":
    unittest.main()
