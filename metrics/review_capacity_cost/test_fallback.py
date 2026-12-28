"""Hand-worked timelines for the observed fallback comparison."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from metrics.review_capacity_cost.fallback import fallback
from metrics.verified.report import FIXTURES
from providers.contract import strict_json
from review.disposition_state.state import AccessDenied


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.data = strict_json(Path(__file__).with_name("fallback.json").read_text(encoding="utf-8"))
        self.traces = self.data["observations"]
        self.verified = self.data["verified"]

    def test_more_starts_with_one_shared_reviewer(self):
        before = deepcopy(self.data)
        result = fallback(self.data)
        self.assertEqual(self.data, before)
        tooling = result["by_task_class"]["tooling"]
        ordinary, switched = tooling["ordinary"], tooling["fallback"]
        self.assertEqual(ordinary["offers"], switched["offers"])
        self.assertEqual(ordinary["starts"], dict(observed=3, count=1))
        self.assertEqual(switched["starts"], dict(observed=3, count=3))
        # Shared reviewer serves d at 3, a at 5 and b at 9. All ready at 3.
        self.assertEqual(ordinary["first_review_from_start"], dict(observed=1, minutes=2))
        self.assertEqual(ordinary["first_review_from_ready"], dict(observed=1, minutes=0))
        self.assertEqual(ordinary["wait_minutes"], dict(queue=0, shortage=0, unknown=0))
        self.assertEqual(switched["first_review_from_start"], dict(observed=2, minutes=4 + 8))
        self.assertEqual(switched["first_review_from_ready"], dict(observed=2, minutes=2 + 6))
        self.assertEqual(switched["wait_minutes"], dict(queue=2 + 6 + 5, shortage=4, unknown=0))
        self.assertEqual(switched["review_status"],
                         dict(reviewed=2, waiting=1, not_ready=0, partial=0, missing=0))
        waiting = result["attempts"]["c"]["review"]
        self.assertEqual(waiting["censored_after"], 11)
        self.assertIsNone(waiting["first"])
        self.assertEqual(ordinary["unresolved_holds"], dict(observed=1, count=0))
        self.assertEqual(switched["unresolved_holds"], dict(observed=3, count=1))
        self.assertEqual(ordinary["verified_delivery"], dict(observed=1, count=1))
        self.assertEqual(switched["verified_delivery"], dict(observed=3, count=1))

    def test_balanced_and_missing_feed(self):
        docs = fallback(self.data)["by_task_class"]["docs"]
        self.assertEqual(docs["ordinary"], docs["fallback"])
        self.assertEqual(docs["ordinary"]["first_review_from_start"], dict(observed=1, minutes=4))
        self.assertEqual(docs["ordinary"]["first_review_from_ready"], dict(observed=1, minutes=2))
        self.assertEqual(docs["ordinary"]["wait_minutes"], dict(queue=2, shortage=0, unknown=0))
        self.assertEqual(docs["ordinary"]["verified_delivery"], dict(observed=1, count=0))
        del self.traces["g"]
        self.data["holds"]["g"] = None
        result = fallback(self.data)
        self.assertEqual(result["attempts"]["g"]["review"], dict(status="missing", unobserved=[2, 12]))
        group = result["by_task_class"]["docs"]["fallback"]
        self.assertEqual(group["review_status"]["missing"], 1)
        self.assertEqual(group["review_status"]["waiting"], 0)
        self.assertEqual(group["first_review_from_ready"], dict(observed=0, minutes=None))
        self.assertEqual(group["unresolved_holds"], dict(observed=0, count=None))
        self.assertEqual(group["verified_delivery"], dict(observed=1, count=0))
        self.assertEqual(group["wait_minutes"], dict(queue=None, shortage=None, unknown=None))

    def test_resumes_redelivery_and_receipt_order(self):
        original = fallback(self.data)
        self.data["offers"].append(self.data["offers"][0].copy())
        self.data["starts"].append(self.data["starts"][0].copy())
        self.data["starts"].reverse()
        self.verified["issues"].append(self.verified["issues"][0].copy())
        self.assertEqual(fallback(self.data), original)
        self.data["starts"][0]["minute"] = 2
        with self.assertRaises(ValueError):
            fallback(self.data)

    def test_unqualified_events_and_refusals_do_not_end_wait(self):
        self.traces["a"]["events"][:0] = [
            dict(provider="codex", kind="started", minute=3),
            dict(provider="gemini", kind="started", minute=4),
            dict(provider="grok", kind="refused", minute=4, reason="independence"),
        ]
        self.assertEqual(fallback(self.data)["attempts"]["a"]["review"]["first"], 5)
        self.traces["a"]["reviewer"] = "codex"
        with self.assertRaises(ValueError):
            fallback(self.data)

    def test_short_logs_roster_holes_and_unknown_starts(self):
        self.data["starts_through"] = 5
        self.traces["c"].update(observed_through=9, pools=[dict(start=4, end=6, distinct=0)])
        result = fallback(self.data)
        self.assertEqual(result["starts_unobserved"], [6, 12])
        self.assertIsNone(result["attempts"]["e"]["started"])
        tooling = result["by_task_class"]["tooling"]
        self.assertEqual(tooling["ordinary"]["starts"], dict(observed=1, count=1))
        review = result["attempts"]["c"]["review"]
        self.assertEqual(review["status"], "partial")
        self.assertEqual(review["unobserved"], [10, 12])
        self.assertEqual(review["censored_after"], 8)
        self.assertEqual(review["wait"], [
            dict(start=3, end=4, kind="unknown"), dict(start=4, end=6, kind="shortage"),
            dict(start=6, end=9, kind="unknown")])
        self.assertEqual(tooling["fallback"]["wait_minutes"], dict(queue=8, shortage=2, unknown=4))
        self.traces["g"]["pools"] = []
        group = fallback(self.data)["by_task_class"]["docs"]["fallback"]
        self.assertEqual(group["wait_minutes"], dict(queue=None, shortage=None, unknown=2))

    def test_before_ready_and_no_distinct_reviewer(self):
        trace = self.traces["g"]
        trace.update(ready=None, reviewer=None, route=None, events=[], pools=[])
        review = fallback(self.data)["attempts"]["g"]["review"]
        self.assertEqual((review["status"], review["censored_after"]), ("not_ready", 10))
        trace.update(ready=4, pools=[dict(start=4, end=12, distinct=0)])
        group = fallback(self.data)["by_task_class"]["docs"]["fallback"]
        self.assertEqual(group["wait_minutes"], dict(queue=0, shortage=8, unknown=0))
        trace.update(ready=12, pools=[])
        group = fallback(self.data)["by_task_class"]["docs"]["fallback"]
        self.assertEqual(group["wait_minutes"], dict(queue=0, shortage=0, unknown=0))
        self.assertEqual(group["review_status"]["waiting"], 1)

    def test_acceptance_at_exact_cutoff_and_gaps(self):
        def delivered():
            return fallback(self.data)["attempts"]["a"]["delivered"]

        self.verified["as_of"] = "2026-01-01T00:13:00Z"
        issue = self.verified["issues"][0]
        issue.update(accepted_at="2026-01-01T00:12:00Z", evidence_recorded_at=self.verified["as_of"])
        self.assertIs(delivered(), True)
        issue["accepted_at"] = "2026-01-01T00:12:01Z"
        self.assertIs(delivered(), False)
        self.data["acceptance_complete"] = False
        self.assertIsNone(delivered())
        self.data["acceptance_complete"] = True
        self.verified["repositories"]["demo/grove"]["observed_through"] = "2026-01-01T00:11:59Z"
        self.assertIsNone(delivered())
        self.data["verified"] = None
        self.assertIsNone(delivered())

    def test_existing_verified_projection_and_no_start_feed(self):
        report = strict_json((FIXTURES / "report.json").read_text(encoding="utf-8"))
        repo = "example/widgets"
        verified = dict(as_of=report["as_of"], repositories={repo: report["repositories"][repo]},
                        issues=[r for r in report["issues"] if r["repository"] == repo])
        self.data.update(repository=repo, epoch="2026-01-03T03:50:00Z", verified=verified)
        tooling = fallback(self.data)["by_task_class"]["tooling"]
        self.assertEqual(tooling["fallback"]["verified_delivery"]["count"], 1)
        self.data.update(starts_through=None, starts=[], observations={}, holds={})
        result = fallback(self.data)
        self.assertEqual(result["starts_unobserved"], [0, 12])
        group = result["by_task_class"]["tooling"]["fallback"]
        self.assertEqual(group["starts"], dict(observed=0, count=None))
        self.assertEqual(group["verified_delivery"], dict(observed=0, count=None))

    def test_reject_ambiguous_bindings_and_bad_clocks(self):
        for row, changes in [
            (self.data["offers"][0], dict(fallback=1)),
            (self.data["offers"][0], dict(issue=2)),
            (self.data["starts"][0], dict(provider="claude")),
            (self.data["starts"][0], dict(attempt="b")),
            (self.data["starts"][0], dict(kind="eligible")),
            (self.traces["a"], dict(ready=0)),
            (self.traces["a"]["pools"][0], dict(distinct=0)),
            (self.traces["c"]["pools"][1], dict(start=6)),
            (self.verified["issues"][0], dict(repository="demo/other")),
            (self.verified["issues"][0], dict(accepted_at="2026-01-01T00:00:59Z")),
            (self.data["holds"], dict(e=True)),
        ]:
            with self.subTest(changes=changes):
                before = row.copy()
                row.update(changes)
                with self.assertRaises(ValueError):
                    fallback(self.data)
                row.clear()
                row.update(before)

    def test_access_checked_even_on_unused_records_and_cli_fails_closed(self):
        with tempfile.TemporaryDirectory() as home:
            source = Path(home) / "export.json"

            def run():
                source.write_text(json.dumps(self.data), encoding="utf-8")
                return subprocess.run(
                    [sys.executable, "-m", "metrics.review_capacity_cost", "--fallback", str(source)],
                    capture_output=True, text=True,
                    env=dict(os.environ, HOME=home, PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1"))

            self.assertEqual(json.loads(run().stdout), fallback(self.data))
            self.verified["issues"].append(dict(authorized=None, issue=99))
            with self.assertRaises(AccessDenied):
                fallback(self.data)
            result = run()
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertIn("access unavailable", result.stderr)
            self.assertNotIn("grove", result.stderr)
            self.assertNotIn(home, result.stderr)
            self.verified["issues"].pop()
            self.data["authorized"] = False
            with self.assertRaises(AccessDenied):
                fallback(self.data)
            del self.data["authorized"]
            with self.assertRaises(ValueError):
                fallback(self.data)
