import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scheduling.reviewer_reserve.planner import plan
from scheduling.reviewer_reserve.replay import compare, fixture, job, simulate


class ReserveTests(unittest.TestCase):
    def setUp(self):
        self.data = fixture("scarce")
        self.data["reviews"] = self.data["reviews"][:1]
        self.data["pressure"]["pending_reviews"] = 1
        self.review = self.data["reviews"][0]
        self.window = self.data["windows"]["codex"]

    def result(self):
        return plan(self.data)["reviews"][0]

    def test_last_reviewer_and_safe_build_alternative(self):
        self.data["builds"] = [job("grove", "start", 10, ["codex", "claude"])]
        report = plan(self.data)
        build, = report["builds"]
        held, safe = build["attempts"]
        self.assertEqual((held["before"], held["after"], held["last_for"]),
                         (1, 0, ["grove#r0"]))
        self.assertEqual(held["reason"], "protect_review")
        self.assertEqual(safe["reason"], "admitted")
        self.assertEqual(build["provider"], "claude")
        self.assertEqual(report["coverage"], {"grove#r0": "codex"})

    def test_idle_and_turns_each_bound_capacity_across_builds(self):
        for idle, remaining in [(2, 9), (9, 2)]:
            self.window.update(idle=idle, remaining=remaining)
            report = plan(self.data)
            self.assertEqual([b["route"] for b in report["builds"]],
                             ["codex-plan", None, None, None])
            self.assertEqual(report["coverage"], {"grove#r0": "codex"})

    def test_older_flexible_review_can_move_to_cover_two_repositories(self):
        data = fixture("mixed-repository")
        data["reviews"].reverse()
        report = plan(data)
        self.assertEqual(report["coverage"], {"orchard#r0": "gemini", "orchard#r1": "codex"})
        self.assertEqual(report["reviews"][2]["action"], "wait_for_reviewer")
        self.assertEqual(report["builds"][0]["attempts"][0]["last_for"],
                         ["orchard#r1", "orchard#r2"])

    def test_shared_capacity_can_drop_without_losing_individual_options(self):
        data = fixture("plentiful")
        attempt = plan(data)["builds"][0]["attempts"][0]
        self.assertEqual(attempt["last_for"], [])
        self.assertEqual(attempt["displaced"], ["grove#r2"])
        self.assertEqual(attempt["reason"], "protect_review")

    def test_gate_applies_to_both_builds_and_reviews(self):
        self.data["pressure"]["host_percent"] = 90
        report = plan(self.data)
        self.assertEqual(report["builds"][0]["attempts"][0]["reason"], "host_pressure")
        self.assertEqual(report["reviews"][0]["action"], "review")
        self.data["pressure"]["observed"] = 6
        self.assertEqual(self.result()["action"], "stale_sample")
        self.data["pressure"].update(observed=10, claims=[["grove", "r0"]])
        self.assertEqual(self.result()["action"], "already_claimed")

    def test_existing_holds_and_recovery_reserve_reduce_fleet_coverage(self):
        data = fixture("plentiful")
        work = dict(repo="other", key="busy", kind="build", provider="claude")
        data["pressure"].update(running=[work], reserved=[work])
        data["policy"]["cap"] = 4
        report = plan(data)
        self.assertEqual(len(report["coverage"]), 2)
        self.assertEqual(report["reviews"][2]["action"], "reserved_slots")
        self.assertEqual(report["builds"][0]["attempts"][0]["after"], 1)

    def test_gate_rejection_remains_visible_when_window_is_empty(self):
        self.window["idle"] = 0
        self.data["pressure"]["running"] = [
            dict(repo="grove", key="r0", provider="codex", kind="review")]
        self.assertEqual(self.result()["action"], "already_occupied")
        self.data["pressure"]["observed"] = 6
        self.assertEqual(self.result()["action"], "stale_sample")

    def test_pressure_precedes_missing_routes_and_capacity(self):
        self.data["pressure"]["observed"] = 6
        self.window["idle"] = 0
        for offers in ([], None):
            self.review["offers"] = offers
            report = plan(self.data)
            self.assertEqual(report["reviews"][0]["action"], "stale_sample")
            self.assertEqual(report["builds"][0]["attempts"][0]["reason"], "stale_sample")
        self.data["reviews"] = []
        self.data["pressure"]["pending_reviews"] = 0
        self.assertEqual(plan(self.data)["builds"][0]["gate_reason"], "stale_sample")

    def test_active_or_claimed_unknown_review_does_not_hold_unrelated_builds(self):
        del self.data["windows"]["codex"]
        self.data["builds"] = [job("grove", "start", 10, ["claude"])]
        self.data["pressure"]["claims"] = [["grove", "r0"]]
        self.assertEqual(self.result()["action"], "already_claimed")
        self.assertEqual(plan(self.data)["builds"][0]["provider"], "claude")
        self.review["offers"] = None
        self.data["pressure"]["running"] = [
            dict(repo="grove", key="r0", provider="codex", kind="review")]
        self.assertEqual(self.result()["action"], "already_occupied")
        self.assertEqual(plan(self.data)["builds"][0]["provider"], "claude")

    def test_refresh_when_known_option_is_taken_by_older_review(self):
        self.data["reviews"].append(job("grove", "next", 8, ["codex", "gemini"], author="claude"))
        self.data["pressure"]["pending_reviews"] = 2
        report = plan(self.data)
        self.assertEqual(report["reviews"][1]["action"], "refresh_evidence")
        self.assertEqual(report["builds"][0]["attempts"][0]["refresh"], ["grove#next"])

    def test_conflicting_work_explains_whole_batch(self):
        data = fixture("scarce")
        work = dict(repo="grove", key="other", provider="codex", kind="build")
        data["pressure"].update(running=[work], reserved=[dict(work, provider="claude")])
        report = plan(data)
        for row in report["reviews"]:
            self.assertEqual(row["action"], "conflicting_work")
        for row in report["builds"]:
            self.assertIsNone(row["provider"])
            self.assertEqual(row["attempts"][0]["reason"], "conflicting_work")

    def test_mismatch_stops_builds(self):
        self.data["pressure"]["pending_reviews"] = 2
        report = plan(self.data)
        self.assertFalse(report["review_count_matches"])
        self.assertTrue(all(b["route"] is None for b in report["builds"]))

    def test_author_and_paid_routes_never_qualify(self):
        self.review["offers"][1]["eligible"][0].update(
            route="metered", access="metered_api")
        row = self.result()
        self.assertEqual(row["action"], "manual_independent_review")
        self.assertEqual(len(row["excluded"]), 2)
        self.assertIsNone(row["route"])
        self.data["builds"] = [self.data["builds"][0]]
        self.data["builds"][0]["offers"][0]["eligible"][0].update(
            route="metered", access="metered_api")
        self.assertIsNone(plan(self.data)["builds"][0]["route"])

    def test_pause_does_not_grant_an_alternative(self):
        offer = self.review["offers"][1]
        offer.update(eligible=[], pause_reasons=["provider_excluded"])
        self.assertEqual(self.result()["action"], "manual_independent_review")
        offer.update(pause_reasons=["quota_exhausted"])
        self.assertEqual(self.result()["action"], "wait_for_capacity")
        for reason in ("quota_unavailable", "overages_not_ruled_out"):
            offer.update(pause_reasons=[reason])
            self.assertEqual(self.result()["action"], "refresh_evidence")
            self.assertTrue(all(b["provider"] is None for b in plan(self.data)["builds"]))

    def test_missing_author_or_eligibility_is_not_a_denial(self):
        for field in ("author", "offers"):
            original = self.review[field]
            self.review[field] = None
            self.assertEqual(self.result()["action"], "refresh_evidence")
            for build in plan(self.data)["builds"]:
                self.assertIsNone(build["route"])
                self.assertEqual(build["attempts"][0]["reason"], "unknown_review_coverage")
            self.review[field] = original
        self.review["offers"] = []
        self.assertEqual(self.result()["action"], "manual_independent_review")
        self.assertEqual(plan(self.data)["builds"][0]["provider"], "codex")

    def test_known_coverage_still_allows_safe_work(self):
        data = fixture("plentiful")
        del data["windows"]["gemini"]
        data["reviews"] = data["reviews"][:1]
        data["pressure"]["pending_reviews"] = 1
        report = plan(data)
        self.assertTrue(report["reviews"][0]["unknown"])
        self.assertEqual(report["coverage"], {"grove#r0": "codex"})
        self.assertEqual(report["builds"][0]["provider"], "codex")

    def test_missing_stale_and_expired_windows_are_not_exhaustion(self):
        for key, value in (("observed", None), ("observed", 4), ("observed", 11),
                           ("idle", False), ("remaining", None), ("reset", 10)):
            self.data["windows"]["codex"] = dict(self.window, **{key: value})
            self.assertEqual(self.result()["action"], "refresh_evidence")
        del self.data["windows"]["codex"]
        self.assertEqual(self.result()["action"], "refresh_evidence")
        self.data["windows"]["codex"] = dict(self.window, remaining=0)
        self.assertEqual(self.result()["action"], "wait_for_capacity")

    def test_reset_requires_observation_and_then_works(self):
        data = fixture("quota-reset")
        for minute, action in [(10, "wait_for_capacity"), (11, "refresh_evidence")]:
            data["minute"] = minute
            self.assertEqual(plan(data)["reviews"][0]["action"], action)
        data["windows"]["codex"].update(remaining=1, observed=11, reset=20)
        self.assertEqual(plan(data)["reviews"][0]["action"], "review")

    def test_wrong_request_or_ambiguous_offer_is_rejected(self):
        offer = self.review["offers"][1]
        for key, value in (("schema", "unknown"), ("request", "other#r0"),
                           ("pause_reasons", ["failed"]), ("eligible", offer["eligible"] * 2)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.review["offers"][1] = dict(offer, **{key: value})
                plan(self.data)

    def test_cli_in_empty_home(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "input.json"
            command = [sys.executable, "-m", "scheduling.reviewer_reserve", "--snapshot", str(path)]
            path.write_text(json.dumps(self.data), encoding="utf-8")
            result = subprocess.run(command, env={"HOME": home}, capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout), plan(self.data))
            path.write_text('{"minute":1,"minute":2}', encoding="utf-8")
            result = subprocess.run(command, env={"HOME": home}, capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"duplicate key", result.stderr)

    def test_paired_replays_and_verification_boundary(self):
        expected = {
            "scarce": [(0, 8, 4, 4), (3, 4, 4, 1)],
            "plentiful": [(3, 4, 9, 4), (3, 4, 9, 4)],
            "quota-reset": [(0, 8, 6, 2), (2, 6, 6, 0)],
            "mixed-repository": [(1, 6, 7, 4), (3, 4, 7, 2)],
        }
        reports = compare()
        for scenario, pair in expected.items():
            for policy, values in zip(("builder_first", "reserve"), pair):
                metrics = reports[scenario][policy]
                self.assertEqual(tuple(metrics[k] for k in
                                       ("accepted", "oldest_wait", "idle_minutes", "builds")),
                                 values)
        self.assertEqual(simulate("scarce", True, verified=set())["accepted"], 0)
