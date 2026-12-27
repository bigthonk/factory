import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scheduling.reviewer_reserve.audit import audit
from scheduling.reviewer_reserve.replay import audit_fixture, job
from scheduling.unlock.review_replay import handoff


FIRST, SECOND = "demo/grove#1", "demo/orchard#1"


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.data = audit_fixture()
        self.snapshot = self.data["snapshot"]
        self.evidence = self.snapshot["evidence"]
        self.events = self.data["observations"][FIRST]["events"]

    def test_one_reviewer_across_repositories_and_late_return(self):
        original = copy.deepcopy(self.data)
        result = audit(self.data)
        self.assertEqual(self.data, original)
        self.assertEqual(result["both"], [FIRST])
        self.assertEqual(result["reserve_only"], [SECOND])
        self.assertEqual(result["unlock_only"], [])
        self.assertEqual(result["reserve"]["admitted"][SECOND]["coverage"], "review_busy")
        self.assertEqual(result["unlock"]["deferred"][0]["reasons"][0]["code"], "review_busy")
        for policy, counts in (("reserve", (2, 1, 2, 2, 4)), ("unlock", (1, 0, 1, 1, 2))):
            row = result[policy]["admitted"][FIRST]
            self.assertEqual(row["coverage"], "reserved")
            self.assertEqual((row["start"], row["complete"]), (13, 14))
            self.assertEqual([r["reason"] for r in row["invalidations"]], ["quota", "delay"])
            metrics = result[policy]["metrics"]
            self.assertEqual(metrics["completed"], 1)
            self.assertEqual(tuple(metrics[key] for key in (
                "admitted", "without_coverage", "missed_start", "stranded_minutes",
                "oldest_wait")), counts)

    def test_provider_refuses_after_assignment_no_implicit_completion(self):
        self.events[:] = [dict(kind="refused", minute=11, provider="claude", reason="provider")]
        first = audit(self.data)["unlock"]["admitted"][FIRST]
        self.assertIsNone(first["start"])
        self.assertFalse(first["completed"])
        self.assertEqual(first["invalidations"][0]["reason"], "provider")
        self.events.append(dict(kind="started", minute=12, provider="claude"))
        returned = audit(self.data)["unlock"]["admitted"][FIRST]
        self.assertTrue(returned["on_time"])
        self.assertFalse(returned["completed"])
        self.assertEqual(len(returned["invalidations"]), 1)

    def test_no_trace_is_different_from_observed_no_start_or_short_window(self):
        del self.data["observations"][FIRST]
        metrics = audit(self.data)["unlock"]["metrics"]
        self.assertEqual(metrics["missed_start"], 0)
        self.assertEqual(metrics["unknown_start"], 1)
        self.assertEqual(metrics["unknown_completion"], 1)
        self.assertIsNone(metrics["oldest_wait"])
        self.assertIsNone(metrics["stranded_minutes"])
        self.data["observations"][FIRST] = dict(ready=15, events=[])
        row = audit(self.data)["unlock"]["admitted"][FIRST]
        self.assertIsNone(row["on_time"])
        self.assertEqual(row["wait"], 0)
        self.data["max_wait"] = 0
        self.assertFalse(audit(self.data)["unlock"]["admitted"][FIRST]["on_time"])

    def test_missing_and_paused_eligibility_stay_unknown_even_with_events(self):
        reviews = self.evidence["reviews"]
        original = reviews.pop(FIRST)
        for value in (None, dict(original, eligible=[], pause_reasons=["quota_unavailable"])):
            reviews[FIRST] = value
            result = audit(self.data)
            self.assertEqual(result["both"], [SECOND])
            row = result["reserve"]["admitted"][FIRST]
            self.assertEqual(row["coverage"], "review_unknown")
            self.assertIsNone(row["completed"])
            self.assertIsNone(row["on_time"])
            self.assertEqual(result["reserve"]["metrics"]["unknown_coverage"], 1)
            self.assertEqual(result["reserve"]["metrics"]["without_coverage"], 0)
            self.assertEqual(result["unlock"]["deferred"][0]["reasons"][0]["code"],
                             "review_unknown")

    def test_stale_window_differs_from_exhaustion_and_later_service(self):
        window = self.snapshot["windows"]["claude"]
        window.update(observed=4)
        report = audit(self.data)
        self.assertEqual(report["unlock"]["admitted"], {})
        self.assertEqual(report["reserve"]["metrics"]["unknown_coverage"], 2)
        self.assertTrue(report["reserve"]["admitted"][FIRST]["completed"])
        window.update(observed=10, remaining=0)
        reserve = audit(self.data)["reserve"]
        self.assertEqual(reserve["metrics"]["without_coverage"], 2)
        self.assertEqual(reserve["admitted"][FIRST]["coverage"], "quota_exhausted")

    def test_existing_review_consumes_reviewer_before_both_previews(self):
        self.snapshot["waiting"] = [job("demo/other", "1", 8, ["claude"], author="codex")]
        self.snapshot["pressure"]["pending_reviews"] = 1
        self.data["observations"]["demo/other#1"] = dict(ready=8, events=[
            dict(kind="started", minute=10, provider="claude"),
            dict(kind="completed", minute=11, provider="claude")])
        result = audit(self.data)
        for policy in ("reserve", "unlock"):
            row, = result[policy]["waiting"]
            self.assertEqual(row["provider"], "claude")
            self.assertEqual(row["outcome"]["wait"], 2)
            self.assertTrue(row["outcome"]["completed"])
        self.assertEqual(result["reserve"]["metrics"]["without_coverage"], 2)
        self.assertEqual(result["unlock"]["recommended"], [])

    def test_same_provider_or_unapproved_substitute_cannot_confirm_review(self):
        for provider, reason in (("codex", "independence"), ("gemini", "different_reviewer")):
            self.events[:] = [dict(kind=kind, minute=11, provider=provider)
                              for kind in ("started", "completed")]
            row = audit(self.data)["unlock"]["admitted"][FIRST]
            self.assertFalse(row["completed"])
            self.assertFalse(row["on_time"])
            self.assertEqual(row["invalidations"][0]["reason"], reason)

    def test_planning_excludes_author_and_metered_routes(self):
        self.evidence["reviews"][FIRST] = handoff("review", FIRST, "codex")
        self.evidence["reviews"][SECOND]["eligible"][0]["access"] = "metered_api"
        self.events.clear()
        result = audit(self.data)
        self.assertEqual(result["unlock"]["admitted"], {})
        row = result["reserve"]["admitted"][FIRST]
        self.assertEqual(row["coverage"], "author_excluded")
        self.assertIsNone(row["reviewer"])
        self.assertEqual(row["invalidations"], [])
        self.assertEqual(result["reserve"]["admitted"][SECOND]["coverage"], "review_denied")

    def test_no_refusal_or_delay_attributed_to_excluded_author(self):
        self.evidence["reviews"][FIRST] = handoff("review", FIRST, "codex")
        for provider, reason in (("codex", "independence"), ("claude", "no_authorized_reviewer")):
            self.events[:] = [dict(kind="refused", minute=11, provider="codex", reason="quota"),
                              dict(kind="started", minute=12, provider=provider)]
            row = audit(self.data)["reserve"]["admitted"][FIRST]
            self.assertEqual(row["invalidations"], [
                dict(minute=12, provider=provider, reason=reason)])
            self.assertFalse(row["on_time"])

    def test_both_respect_ownership_approval_build_access_and_staleness(self):
        for patch in (dict(prs=[dict(issue="demo/other#1", writes=[FIRST], reads=[])]),
                      dict(queue={FIRST: "held", SECOND: "approved"}),
                      dict(observed=4), dict(builds={SECOND: self.evidence["builds"][SECOND]})):
            data = copy.deepcopy(self.data)
            data["snapshot"]["evidence"].update(patch)
            result = audit(data)
            for policy in ("reserve", "unlock"):
                self.assertNotIn(FIRST, result[policy]["admitted"])

    def test_gate_rechecks_unlock_recommendations_before_counting(self):
        self.snapshot["pressure"]["host_percent"] = 95
        result = audit(self.data)
        self.assertEqual(result["unlock"]["recommended"][0]["issue"], FIRST)
        for policy in ("reserve", "unlock"):
            self.assertEqual(result[policy]["admitted"], {})
            self.assertEqual(result[policy]["builds"][0]["gate_reason"], "host_pressure")

    def test_blocked_descendant_without_handoff_still_affects_ranking(self):
        queue = self.snapshot["dispatcher"]
        queue["capacity"] = 1
        child = "demo/orchard#2"
        queue["tasks"].append(dict(issue=child, priority=1, requires=[SECOND], reads=[],
                                   writes=[child], estimate=1))
        self.evidence["queue"][child] = "approved"
        self.assertEqual(audit(self.data)["both"], [SECOND])

    def test_failed_claim_does_not_earn_downstream_credit(self):
        queue = self.snapshot["dispatcher"]
        failed, child = "demo/orchard#2", "demo/orchard#3"
        queue["claims"].append(dict(issue=failed, reads=[], writes=[failed]))
        for issue, deps in ((failed, []), (child, [SECOND, failed])):
            queue["tasks"].append(dict(issue=issue, priority=1, requires=deps,
                                       reads=[], writes=[issue], estimate=1))
            self.evidence["builds"][issue] = handoff("build", issue, "codex")
        self.evidence["queue"].update({failed: "failed", child: "approved"})
        self.assertEqual(audit(self.data)["both"], [FIRST])

    def test_unbuildable_waiter_keeps_its_path_hold(self):
        first, second = self.snapshot["dispatcher"]["tasks"]
        first.update(waited=4, writes=["shared"])
        second.update(writes=["shared"])
        del self.evidence["builds"][FIRST]
        report = audit(self.data)
        for policy in ("reserve", "unlock"):
            self.assertEqual(report[policy]["admitted"], {})
            blocked, held = report[policy]["deferred"]
            self.assertEqual(blocked["reasons"][0]["code"], "build_unknown")
            self.assertEqual(held["reasons"][0]["code"], "held_for_waiting_task")

    def test_stale_snapshot_keeps_reserve_deferral_reasons(self):
        self.evidence["observed"] = 4
        deferred = audit(self.data)["reserve"]["deferred"]
        self.assertEqual([r["issue"] for r in deferred], [FIRST, SECOND])
        self.assertEqual([r["reasons"][0]["code"] for r in deferred], ["snapshot_unknown"] * 2)

    def test_no_reservation_cannot_attribute_refusals_or_delay(self):
        self.evidence["reviews"][FIRST]["eligible"][0].update(
            route="claude-metered", access="metered_api")
        row = audit(self.data)["reserve"]["admitted"][FIRST]
        self.assertFalse(row["completed"])
        self.assertEqual([r["reason"] for r in row["invalidations"]], ["no_authorized_reviewer"])

    def test_unknown_idle_and_no_double_counting_one_idle_seat(self):
        self.data["idle"] = {}
        self.assertIsNone(audit(self.data)["reserve"]["metrics"]["stranded_minutes"])
        self.data["idle"] = dict(claude=[1, 1, 1, 0, 0])
        self.assertEqual(audit(self.data)["reserve"]["metrics"]["stranded_minutes"], 2)

    def test_invalid_events_or_misbound_requests_fail_closed(self):
        for event in (dict(kind="started", minute=16, provider="claude"),
                      dict(kind="started", minute=10, provider="claude"),
                      dict(kind="completed", minute=11, provider="claude"),
                      dict(kind="refused", minute=11, provider="claude", reason="other")):
            self.events[:] = [event]
            with self.assertRaises(ValueError):
                audit(self.data)
        self.events.clear()
        self.evidence["builds"][FIRST]["request"] = "build:" + SECOND
        with self.assertRaisesRegex(ValueError, "request"):
            audit(self.data)

    def test_cli_example_file_and_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as home:
            def run(*args):
                return subprocess.run([sys.executable, "-m", "scheduling.reviewer_reserve",
                                       "--audit", *args], env=dict(os.environ, HOME=home),
                                      text=True, capture_output=True)

            path = Path(home) / "synthetic.json"
            path.write_text(json.dumps(self.data), encoding="utf-8")
            self.assertEqual(json.loads(run().stdout), audit(self.data))
            self.assertEqual(json.loads(run(path).stdout), audit(self.data))
            path.write_text('{"through": 1, "through": 2}', encoding="utf-8")
            error = run(path)
            self.assertEqual(error.returncode, 2)
            self.assertIn("duplicate key", error.stderr)
