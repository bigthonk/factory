"""Synthetic one-shot replays, all with a fixed minute and no external inputs."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scheduling.idle.planner import preview


SAMPLE = Path(__file__).with_name("sample.json")


def owner(issue, path="src"):
    return dict(issue=issue, reads=[], writes=[path])


class Replay(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(SAMPLE.read_text(encoding="utf-8"))
        self.tasks = self.data["queue"]
        self.apple, self.berry, self.docs = self.tasks
        self.slots = self.data["slots"]
        self.pool = self.data["pools"]["shared"]

    def first(self):
        return preview(self.data)["slots"]["first"]

    def test_ranking_and_repeatability(self):
        before = deepcopy(self.data)
        result = preview(self.data)
        self.assertEqual(self.data, before)
        self.tasks.reverse()
        self.data["slots"] = dict(reversed(list(self.slots.items())))
        self.assertEqual(preview(self.data), result)
        self.assertEqual(result["slots"]["first"]["next"], "demo/berry#1")
        self.assertEqual(result["slots"]["second"]["reason"], "waiting_on_prerequisite")
        self.assertIn("demo/berry#1", result["slots"]["second"]["action"])
        self.assertEqual(result["slots"]["third"]["reason"], "spend_denied")
        self.assertEqual(result["ages"]["quota.shared"], 2)
        self.assertEqual(result["forecast"]["ready_per_slot"], 1)
        self.assertEqual(result["forecast"]["starvation_minutes"], 40)

    def test_empty(self):
        self.tasks.clear()
        self.assertEqual(self.first()["reason"], "empty_queue")
        self.assertEqual(preview(self.data)["forecast"]["starvation_minutes"], 0)

    def test_apparent_backlog(self):
        self.data["claims"] = [owner("demo/apple#1")]
        self.data["prs"] = [owner("demo/berry#1")]
        self.docs["approved"] = False
        report = preview(self.data)
        self.assertTrue(all(slot["next"] is None for slot in report["slots"].values()))
        reasons = {r["code"] for row in report["ranking"] for r in row["reasons"]}
        self.assertTrue({"already_claimed", "active_pr", "approval_hold",
                         "waiting_on_prerequisite"} <= reasons)
        self.assertEqual(report["forecast"]["ready"], 0)

    def test_single_blocker_actions(self):
        self.data["queue"] = [self.apple]
        for source, code in (("claims", "already_claimed"), ("prs", "active_pr")):
            self.data[source] = [owner("demo/apple#1")]
            self.assertEqual(self.first()["reason"], code)
            self.assertIn("demo/apple#1", self.first()["action"])
            self.data[source] = []
        self.apple["approved"] = False
        self.assertEqual(self.first()["reason"], "approval_hold")
        self.apple.update(approved=True, requires=["demo/lib#3"])
        self.assertIn("demo/lib#3", self.first()["action"])

    def test_path_ownership_and_repository_boundaries(self):
        self.data["claims"] = [owner("demo/berry#9", "other")]
        self.data["prs"] = [owner("demo/berry#9", ".")]
        self.berry.update(reads=["src/lib"], writes=[])
        self.assertEqual(self.first()["next"], "demo/apple#1")
        self.assertEqual(self.first()["blocked"][0]["reasons"][0]["code"], "conflicts_with_claim")
        self.data["prs"] = []
        self.berry["reads"] = ["other/file"]
        self.assertEqual(self.first()["next"], "demo/apple#1")

    def test_no_duplicate_or_overlapping_starts(self):
        self.slots["second"]["provider"] = "pine"
        self.data["queue"] = [self.berry]
        report = preview(self.data)
        self.assertEqual(report["forecast"]["ready"], 1)
        self.assertEqual(report["slots"]["second"]["reason"], "planned_elsewhere")
        self.data["queue"].append(dict(self.apple, issue="demo/berry#3", writes=["src/lib"]))
        report = preview(self.data)
        self.assertEqual(report["slots"]["second"]["reason"], "conflicts_with_assignment")
        self.assertIn("demo/berry#1", report["slots"]["second"]["action"])

    def test_waiting_path_reservation(self):
        self.data["claims"] = [owner("demo/berry#9", "tests")]
        self.berry.update(waited=4, writes=["tests", "src"])
        self.docs.update(requires=[], writes=["src/lib"])
        second = preview(self.data)["slots"]["second"]
        self.assertEqual(second["reason"], "held_for_waiting_task")
        self.assertEqual(second["ready"], [])
        self.berry["approved"] = False
        self.assertEqual(preview(self.data)["slots"]["second"]["next"], "demo/berry#2")

    def test_tie_breaks_and_age_promotion(self):
        self.apple.update(priority=0)
        self.assertEqual(self.first()["next"], "demo/berry#1")  # unlocks docs
        self.apple.update(priority=1, waited=4)
        self.assertEqual(self.first()["next"], "demo/apple#1")

    def test_stale_missing_future(self):
        for source in self.data["observed"]:
            for minute in (56, None, 61):
                with self.subTest(source=source, minute=minute):
                    data = deepcopy(self.data)
                    data["observed"][source] = minute
                    result = preview(data)
                    self.assertIn(source, result["unknowns"])
                    self.assertIsNone(result["forecast"]["starvation_minutes"])
                    self.assertTrue(all(v["reason"] == "refresh" for v in result["slots"].values()))

    def test_quota_unknown_scoped_to_pool(self):
        self.data["pools"]["other"] = dict(self.pool)
        self.data["permitted"]["oak"] = "other"
        self.docs["requires"] = []
        for observed, remaining in ((54, 8), (60, None), (None, 8), (61, 8)):
            self.pool.update(observed=observed, remaining=remaining)
            result = preview(self.data)
            self.assertEqual(result["slots"]["first"]["reason"], "refresh")
            self.assertEqual(result["slots"]["second"]["next"], "demo/berry#2")
            self.assertIsNone(result["forecast"]["ready_per_slot"])

    def test_busy_reviewer_and_pressure(self):
        for field, value, reason in (("reviewers_free", 0, "reviewers_busy"),
                                     ("build_slots", 0, "global_cap"),
                                     ("host_percent", 85, "host_pressure"),
                                     ("pending_reviews", 4, "review_pressure"),
                                     ("ci_wait", 10, "ci_pressure")):
            data = deepcopy(self.data)
            data["pressure"][field] = value
            result = preview(data)
            self.assertEqual(result["slots"]["first"]["reason"], reason)
            self.assertEqual(result["forecast"]["eligible_slots"], 0)

    def test_incompatible_offline_and_denied(self):
        self.data["queue"] = [self.berry]
        self.slots["second"]["provider"] = "pine"
        self.slots["first"]["provider"] = "oak"
        self.slots["second"]["online"] = False
        result = preview(self.data)["slots"]
        self.assertEqual(result["first"]["reason"], "incompatible_provider")
        self.assertEqual(result["second"]["reason"], "unavailable")
        self.assertTrue(result["third"]["online"])
        self.assertFalse(result["third"]["permitted"])
        self.assertEqual(result["third"]["reason"], "spend_denied")

    def test_shared_holds(self):
        self.tasks.remove(self.docs)
        self.apple.update(providers=["oak"])
        for source, field, value, reason in (("pressure", "build_slots", 1, "global_cap"),
                                             ("pressure", "reviewers_free", 1, "reviewers_busy"),
                                             ("pool", "workers", 1, "quota"),
                                             ("pool", "remaining", 5, "quota")):
            data = deepcopy(self.data)
            (data["pressure"] if source == "pressure" else data["pools"]["shared"])[field] = value
            slots = preview(data)["slots"]
            self.assertEqual(slots["first"]["next"], "demo/berry#1")
            self.assertEqual(slots["second"]["reason"], reason)
            self.assertIsNone(slots["second"]["next"])

    def test_smallest_action_then_rank(self):
        self.apple.update(providers=["oak"])
        self.pool["remaining"] = 5
        second = preview(self.data)["slots"]["second"]
        self.assertEqual(second["reason"], "waiting_on_prerequisite")
        self.docs["approved"] = False
        second = preview(self.data)["slots"]["second"]
        self.assertEqual(second["reason"], "quota")
        self.assertIn("demo/apple#1", second["action"])

    def test_rejected_offer_does_not_consume_capacity(self):
        self.data["pressure"]["build_slots"] = 1
        self.pool["remaining"] = 3
        self.assertEqual(self.first()["next"], "demo/apple#1")
        self.pool["remaining"] = 1
        self.assertEqual(self.first()["reason"], "quota")
        self.assertIn("protected reserve", self.first()["action"])

    def test_thin_stale_or_missing_history(self):
        history = self.data["history"]
        history["events"][2] = history["events"][1]
        stats = preview(self.data)["forecast"]
        self.assertEqual(stats["basis"], "thin history")
        self.assertEqual(stats["history"]["completions"], 2)
        self.assertIsNone(stats["starvation_minutes"])
        for end in (55, None):
            history["observed"] = end
            result = preview(self.data)
            self.assertEqual(result["forecast"]["basis"], "unknown history")
            self.assertEqual(result["slots"]["first"]["next"], "demo/berry#1")

    def test_invalid_evidence(self):
        for row, field, invalid in ((self.berry, "approved", "yes"), (self.berry, "turns", True),
                                    (self.berry, "writes", ["../outside"]),
                                    (self.berry, "issue", "demo/apple#1"),
                                    (self.pool, "workers", -1), (self.data, "version", 2)):
            old = row[field]
            row[field] = invalid
            with self.assertRaises(ValueError):
                preview(self.data)
            row[field] = old

    def test_command_in_isolated_home(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "input.json"
            path.write_text(json.dumps(self.data), encoding="utf-8")

            def run(*args):
                return subprocess.run([sys.executable, "-B", "-m", "scheduling.idle", str(path), *args],
                                      env={"HOME": home}, capture_output=True, text=True)

            self.assertIn("Preview demo/berry#1", run().stdout)
            self.assertEqual(json.loads(run("--json").stdout), preview(self.data))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), self.data)
            path.write_text('{"version":1,"version":2}', encoding="utf-8")
            bad = run("--json")
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(bad.stdout, "")
            self.assertIn("repeated key", bad.stderr)
