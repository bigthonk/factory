"""Synthetic offline checks for review queue accounting."""
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from metrics.review_capacity_cost.__main__ import main
from metrics.review_capacity_cost.report import report
from providers.contract import strict_json
from scheduling.refusal_replay.example import fixture


A, B, CI, PARTIAL = "demo/grove#1", "demo/orchard#1", "demo/grove#2", "demo/orchard#2"


class ReviewCost(unittest.TestCase):
    def setUp(self):
        self.data = strict_json(Path(__file__).with_name("sample.json").read_text(encoding="utf-8"))
        self.builds = self.data["builds"]
        self.traces = self.data["observations"]
        self.a = self.builds[A]
        self.jobs = self.a["checks"]["jobs"]

    def test_exact_denominators(self):
        result = report(self.data)
        self.assertEqual(result["summary"], dict(
            completed=4, waiting_at_horizon=dict(observed=3, builds=1),
            waited=dict(observed=4, builds=3),
            first_review_from_completion=dict(observed=2, minutes=15),
            first_review_from_ready=dict(observed=2, minutes=6),
            observed_build_wait=dict(observed=4, minutes=16),
            reviewer_minutes=10, after_refusal_minutes=9,
            predicted_exposure=dict(observed=3, builds=2),
            measured=dict(complete_builds=3, builds_with_reruns=1, reruns=1,
                          partial_builds=0, partial_reruns=None),
        ))
        rows = result["builds"]
        self.assertEqual(rows[A]["reruns"], [dict(original=1, repeated=2, base="blue")])
        self.assertEqual(rows[A]["first_refusal"], 3)
        self.assertTrue(rows[B]["exposed"])
        self.assertEqual(rows[B]["reruns"], [])
        self.assertTrue(rows[B]["waiting_at_horizon"])
        self.assertIsNone(rows[B]["from_completion"])
        self.assertEqual(rows[CI]["from_completion"], 9)
        self.assertEqual(rows[CI]["wait_minutes"], 0)
        self.assertFalse(rows[CI]["exposed"])
        self.assertEqual(rows[PARTIAL]["wait_minutes"], 2)
        for name in ("waiting_at_horizon", "from_completion", "reruns", "exposed"):
            self.assertIsNone(rows[PARTIAL][name])

    def test_consume_reserve_traces_from_refusal_replay(self):
        batch = fixture()["passes"][0]
        data = dict(through=batch["through"], observations=batch["observations"],
                    builds={i: dict(self.builds[i], completed=11, changes=[], checks=None)
                            for i in batch["observations"]})
        result = report(data)
        self.assertEqual(result["builds"][A]["first_start"], 13)
        self.assertEqual(result["summary"]["reviewer_minutes"], 4)
        self.assertEqual(result["summary"]["after_refusal_minutes"], 2)

    def test_independence_and_first_start_only(self):
        events = self.traces[A]["events"]
        events[:0] = [dict(minute=2, kind="started", provider="codex"),
                      dict(minute=2, kind="refused", provider="gemini", reason="provider"),
                      dict(minute=3, kind="started", provider="gemini")]
        events.append(dict(minute=12, kind="started", provider="claude"))
        row = report(self.data)["builds"][A]
        self.assertEqual((row["first_refusal"], row["first_start"]), (3, 8))
        self.a.update(reviewer=None, route=None)
        self.assertIsNone(report(self.data)["builds"][A]["wait_minutes"])
        self.a.update(reviewer="codex", route="codex-plan")
        with self.assertRaises(ValueError):
            report(self.data)

    def test_disjoint_routes_and_gaps(self):
        self.builds[B]["route"] = "other"
        self.traces[CI]["events"] = []
        summary = report(self.data)["summary"]
        self.assertEqual(summary["reviewer_minutes"], 6 + 8 + 2)
        self.assertEqual(summary["after_refusal_minutes"], 5 + 7)

    def test_no_observations_is_unknown(self):
        self.traces.clear()
        self.traces[B] = None
        summary = report(self.data)["summary"]
        self.assertEqual(summary["waiting_at_horizon"], dict(observed=0, builds=None))
        self.assertEqual(summary["observed_build_wait"], dict(observed=0, minutes=None))
        self.assertIsNone(summary["reviewer_minutes"])
        self.assertIsNone(summary["after_refusal_minutes"])
        self.assertIsNone(summary["measured"]["reruns"])
        self.assertIsNone(summary["predicted_exposure"]["builds"])

    def test_prefix_ends_before_start_and_drift(self):
        self.traces[A].update(observed_through=4, events=self.traces[A]["events"][:1])
        row = report(self.data)["builds"][A]
        self.assertEqual(row["wait_minutes"], 2)
        self.assertIsNone(row["exposed"])
        self.assertFalse(row["reruns_complete"])
        self.traces[A]["observed_through"] = 5
        self.a["changes"].append(dict(minute=6, base="purple"))
        row = report(self.data)["builds"][A]
        self.assertTrue(row["exposed"])
        self.assertEqual(len(row["reruns"]), 1)
        self.assertFalse(row["reruns_complete"])

    def test_complete_base_history_can_rule_out_exposure_on_partial_wait(self):
        build = self.builds[PARTIAL]
        build["checks"] = dict(complete=True, jobs=[])
        for changes in ([], [dict(minute=4, base="amber")], [dict(minute=9, base="red")]):
            with self.subTest(changes=changes):
                build["changes"] = changes
                result = report(self.data)
                row = result["builds"][PARTIAL]
                self.assertIs(row["exposed"], False)
                self.assertIsNone(row["waiting_at_horizon"])
                self.assertTrue(row["reruns_complete"])
                self.assertEqual(result["summary"]["predicted_exposure"], dict(observed=4, builds=2))

    def test_log_ending_at_readiness_does_not_measure_a_wait(self):
        self.traces[PARTIAL]["observed_through"] = 5
        result = report(self.data)
        self.assertIsNone(result["builds"][PARTIAL]["wait_minutes"])
        self.assertEqual(result["summary"]["observed_build_wait"], dict(observed=3, minutes=14))
        self.assertEqual(result["summary"]["waited"], dict(observed=3, builds=2))

    def test_ready_at_horizon_is_waiting_with_zero_elapsed_minutes(self):
        self.traces[PARTIAL] = dict(ready=12, events=[])
        row = report(self.data)["builds"][PARTIAL]
        self.assertIs(row["waiting_at_horizon"], True)
        self.assertEqual(row["wait_minutes"], 0)

    def test_validate_history_even_without_review_evidence(self):
        trace = self.traces[A]
        for observation, reviewer in ((None, "claude"), (trace, None)):
            self.traces[A] = observation
            self.a.update(reviewer=reviewer, route="claude-plan" if reviewer else None)
            self.assertIsNone(report(self.data)["builds"][A]["exposed"])
            for bad in ("bad", [dict(minute=99, base="blue")], [dict(minute=2, base="")]):
                with self.subTest(bad=bad, reviewer=reviewer), self.assertRaises(ValueError):
                    self.a["changes"] = bad
                    report(self.data)
            self.a["changes"] = []

    def test_missing_receipts_do_not_establish_zero(self):
        self.builds[B]["checks"] = None
        self.a["checks"]["complete"] = False
        result = report(self.data)
        self.assertIsNone(result["builds"][B]["reruns"])
        self.assertEqual(result["summary"]["measured"], dict(
            complete_builds=1, builds_with_reruns=0, reruns=0, partial_builds=1, partial_reruns=1))
        self.jobs.pop()
        self.jobs[1]["started"] = None
        self.a["checks"]["complete"] = True
        self.assertFalse(report(self.data)["builds"][A]["reruns_complete"])

    def test_boundaries_and_irrelevant_checks(self):
        self.a["changes"] += [dict(minute=m, base=str(m)) for m in (2, 8, 11)]
        self.jobs[1:] = [dict(self.jobs[1], id=i, **change) for i, change in enumerate([
            dict(started=4), dict(head_sha="other"), dict(name="another"),
            dict(workflow="other"), dict(base="green"), dict(base="2"), dict(base="8"),
        ], 10)]
        row = report(self.data)["builds"][A]
        self.assertEqual(row["observed_changes"], {"blue": 5})
        self.assertEqual(row["reruns"], [])
        self.assertFalse(row["reruns_complete"])

    def test_cli_distinguishes_failures_without_echoing_input(self):
        self.jobs[-1]["started"] = 7
        invalid_text = UnicodeDecodeError("utf-8", bytes([255]), 0, 1, "private")
        for source, category in ((OSError("private"), "cannot read"),
                                 (invalid_text, "must be UTF-8"),
                                 ('{"private":1,"private":2}', "invalid JSON"),
                                 (json.dumps(self.data), "conflicting job receipts"),
                                 ('{"private":1}', "invalid fields or timing")):
            output = StringIO()
            with self.subTest(category=category), patch("sys.argv", ["report"]), redirect_stderr(output):
                with patch.object(Path, "read_text", return_value=source,
                                  side_effect=source if isinstance(source, Exception) else None):
                    with self.assertRaises(SystemExit) as error:
                        main()
                self.assertEqual(error.exception.code, 2)
                self.assertIn(category, output.getvalue())
                self.assertNotIn("private", output.getvalue())

    def test_multiple_tips_and_retries_count_once_per_check_and_tip(self):
        self.a["changes"] += [dict(minute=5, base="blue"), dict(minute=6, base="purple")]
        self.jobs.extend([dict(self.jobs[1], id=5), dict(self.jobs[1], id=6, base="purple"),
                          dict(self.jobs[0], id=7, name="lint"),
                          dict(self.jobs[1], id=8, name="lint", completed=None)])
        row = report(self.data)["builds"][A]
        self.assertEqual([r["repeated"] for r in row["reruns"]], [2, 6, 8])

    def test_conflicting_receipts_and_cross_attempt_reuse(self):
        self.jobs[-1]["started"] = 7
        with self.assertRaises(ValueError):
            report(self.data)
        self.jobs.pop()
        self.builds[CI] = self.a.copy()
        with self.assertRaises(ValueError):
            report(self.data)

    def test_reject_unbound_or_inconsistent_records(self):
        self.traces["demo/extra#1"] = None
        with self.assertRaises(ValueError):
            report(self.data)
        self.traces.pop("demo/extra#1")
        for invalid in (True, 1, 13):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.traces[A]["events"][0]["minute"] = invalid
                report(self.data)
