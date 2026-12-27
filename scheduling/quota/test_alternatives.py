from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scheduling.quota.alternatives import example, report
from scheduling.reviewer_reserve.replay import job


class AlternativeTests(unittest.TestCase):
    def setUp(self):
        self.data = example()
        self.pressure = self.data["pressure"]
        self.shared = self.data["pools"]["shared"]

    def preview(self):
        return report(self.data, 60)

    def review(self, author="gemini", *, target=True):
        self.pressure["pending_reviews"] = 1
        self.data["reviews"] = [job("grove", "check", 59, ["claude"], author=author)]
        if target:
            self.data["pins"]["grove#check"] = False

    def test_shared_slot_and_stale_route(self):
        before = deepcopy(self.data)
        result = self.preview()
        self.assertEqual(result, self.preview())
        self.assertEqual(self.data, before)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["counts"], dict(unclaimed=4, pinned=1, permitted=3,
                                                individually_feasible=2, simultaneous=1,
                                                unknown_quota=1))
        self.assertEqual(result["capacity"]["build"]["shared"]["seats"], 1)
        rows = result["jobs"]
        self.assertEqual(rows["grove#fixed"]["reason"], "pinned")
        self.assertEqual(rows["grove#one"]["placement"], "claude-plan")
        self.assertEqual(rows["orchard#two"]["reason"], "shared_capacity")
        self.assertEqual(rows["grove#stale"]["unknown"], ["grok: stale signal"])
        self.assertEqual(rows["grove#owned"]["reason"], "claimed")

    def test_matching_can_move_a_flexible_job_and_counts_it_once(self):
        self.data["builds"][1] = job("grove", "one", 60, ["claude", "grok", "claude"])
        self.data["pools"]["old"].update(observed=55, remaining=1)
        result = self.preview()
        self.assertEqual(result["counts"]["permitted"], 3)
        self.assertEqual(result["counts"]["simultaneous"], 2)
        self.assertEqual(result["jobs"]["grove#one"]["placement"], "grok-plan")
        self.assertEqual(result["jobs"]["orchard#two"]["placement"], "gemini-plan")

    def test_pins_exclude_even_valid_offers_and_metered_access_never_counts(self):
        self.data["builds"][0] = job("grove", "fixed", 60, ["claude"])
        route = self.data["builds"][1]["offers"][0]["eligible"][0]
        route.update(route="claude-api", access="metered_api")
        self.data["builds"][2] = job("orchard", "two", 60, ["codex"])
        self.data["builds"][3]["offers"] = []
        result = self.preview()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["counts"]["permitted"], 0)
        self.assertEqual(result["counts"]["simultaneous"], 0)
        self.assertEqual(result["jobs"]["grove#one"]["reason"], "no_alternative")

    def test_claims_and_overlapping_reservation_cost_one_slot(self):
        active = dict(repo="grove", key="one", provider="claude", kind="build")
        self.pressure.update(running=[active], reserved=[active], claims=[["grove", "two"]])
        result = self.preview()
        self.assertEqual(result["jobs"]["grove#one"]["reason"], "occupied")
        self.assertEqual(result["jobs"]["orchard#two"]["placement"], "gemini-plan")
        self.pressure["running"] = [dict(active, provider="gemini")]
        self.assertEqual(self.preview()["reason"], "conflicting_work")

    def test_global_review_and_recovery_slots(self):
        self.data["policy"]["cap"] = 3
        self.assertEqual(self.preview()["jobs"]["grove#one"]["reason"], "reserved_slots")
        self.review()
        self.assertEqual(self.preview()["jobs"]["grove#check"]["placement"], "claude-plan")

    def test_review_can_use_protected_turn_only_when_independent(self):
        self.shared["remaining"] = 2
        self.review(author="claude")
        result = self.preview()
        self.assertEqual(result["jobs"]["grove#check"]["reason"], "no_alternative")
        self.assertEqual(result["capacity"]["build"]["shared"]["reason"], "review_reserve")
        self.assertEqual(result["counts"]["simultaneous"], 0)
        self.review()
        self.assertEqual(self.preview()["counts"]["simultaneous"], 1)

    def test_other_reviews_use_capacity_without_inflating_relief(self):
        self.review(target=False)
        result = self.preview()
        self.assertEqual(result["jobs"]["grove#check"]["placement"], "claude-plan")
        self.assertEqual(result["counts"]["simultaneous"], 0)
        self.review(author=None, target=False)
        result = self.preview()
        self.assertEqual(result["jobs"]["grove#one"]["reason"], "unknown_review_coverage")
        self.assertIn("missing author", result["jobs"]["grove#check"]["unknown"])

    def test_unknown_held_quota_is_not_exhaustion(self):
        weekly = self.data["pools"]["weekly"]
        for change in (dict(observed=54), dict(observed=61), dict(reset=60),
                       dict(remaining=None), dict(remaining=False)):
            weekly.update(observed=60, reset=90, remaining=0)
            weekly.update(change)
            self.assertEqual(self.preview()["reason"], "unknown_held_quota")
        weekly.update(remaining=1)
        self.assertEqual(self.preview()["status"], "not_exhausted")

    def test_missing_evidence_is_not_a_denial(self):
        self.data["builds"][1]["offers"] = None
        self.data["pins"]["orchard#two"] = None
        del self.data["pools"]["old"]
        result = self.preview()
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["jobs"]["grove#one"]["unknown"], ["missing eligibility"])
        self.assertEqual(result["jobs"]["orchard#two"]["reason"], "unknown_policy")
        self.assertEqual(result["jobs"]["grove#stale"]["unknown"], ["grok: missing window"])
        self.assertIsNone(report(self.data, 61)["counts"])
        for change in (dict(claims=None), dict(reserved=None), dict(observed=56),
                       dict(pending_reviews=1)):
            data = dict(self.data, pressure=dict(self.pressure, **change))
            self.assertIsNone(report(data, 60)["counts"])

    def test_pool_workers_reserves_and_fleet_pressure_are_separate_limits(self):
        self.shared.update(workers=1)
        self.assertEqual(self.preview()["capacity"]["build"]["shared"]["reason"], "worker_limit")
        self.shared.update(workers=3, review_reserve=None)
        self.assertEqual(self.preview()["jobs"]["grove#one"]["reason"], "unknown")
        self.shared.update(review_reserve=0)
        self.pressure.update(host_percent=90)
        self.assertEqual(self.preview()["jobs"]["grove#one"]["reason"], "host_pressure")

    def test_duplicate_or_mismatched_offer_identity_is_invalid(self):
        self.data["builds"].append(self.data["builds"][0])
        with self.assertRaises(ValueError):
            self.preview()
        self.data["builds"].pop()
        self.data["builds"][1]["offers"][0]["request"] = "other#one"
        with self.assertRaises(ValueError):
            self.preview()

    def test_saved_input_command_is_read_only_and_requires_current_time(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "sample.json"
            command = [sys.executable, "-m", "scheduling.quota.alternatives"]
            env = dict(os.environ, HOME=home, PYTHONNOUSERSITE="1")
            sample = subprocess.check_output(command + ["--example"], env=env)
            path.write_bytes(sample)
            command += ["--snapshot", str(path)]
            output = subprocess.check_output(command + ["--minute", "60"], env=env)
            self.assertEqual(json.loads(output), self.preview())
            self.assertEqual(path.read_bytes(), sample)
            self.assertEqual(list(Path(home).iterdir()), [path])
            self.assertEqual(subprocess.run(command, env=env, capture_output=True).returncode, 2)
            path.write_text('{"key":1,"key":2}', encoding="utf-8")
            error = subprocess.run(command + ["--minute", "60"], env=env, capture_output=True)
            self.assertEqual(error.returncode, 2)
            self.assertNotIn(str(path).encode(), error.stderr)
