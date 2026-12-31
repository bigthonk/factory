"""Synthetic generations, comparison boundaries and private process replay."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from operations.restart_reconciliation.compare import compare
from operations.restart_reconciliation.example import PARTS, WIDGETS, replay


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        self.samples = replay()
        self.old = self.samples["first"]
        self.new = self.samples["second"]
        self.quota = self.samples["quota"]
        self.history = [self.old, self.new]
        self.project = self.new["projects"][WIDGETS]
        self.claim = self.project["claims"]["10"]
        self.lease = self.claim["leases"][0]

    def widgets(self):
        return compare(self.history, self.quota)["projects"][WIDGETS]

    def test_two_restarts_and_replayed_reports(self):
        saved = deepcopy(self.samples)
        result = compare(self.history, self.quota)
        self.assertEqual(result["generations"], [1, 2, 3])
        self.assertEqual(result, compare([self.new, self.old, deepcopy(self.new)], self.quota))
        self.assertEqual(self.samples, saved)
        widgets = result["projects"][WIDGETS]
        parts = result["projects"][PARTS]
        self.assertEqual((widgets["observations"], widgets["unique_issues"]), (6, 3))
        self.assertEqual((parts["observations"], parts["unique_issues"]), (2, 1))
        self.assertEqual(widgets["stale"], {"lower": 1, "upper": 1})
        self.assertEqual(parts["stale"], {"lower": 0, "upper": 1})
        self.assertEqual(parts["gaps"][3], ["east:missing"])
        self.assertEqual(parts["claims"]["10"]["proposal"], "hold")
        claims = widgets["claims"]
        self.assertEqual({k: row["proposal"] for k, row in claims.items()},
                         {"8": "hold", "9": "resume", "10": "release_review"})
        self.assertEqual(claims["8"]["known_pulls"], [20])
        self.assertEqual(claims["10"]["attempts"], ["c"])
        self.assertEqual(claims["10"]["generations"], [2, 3])
        self.assertEqual(self.old["projects"][WIDGETS]["claims"]["10"]["proposal"], "hold")

    def test_prior_attempt_and_prior_publication_cannot_disappear(self):
        prior = self.old["projects"][WIDGETS]["claims"]["10"]
        prior["attempts"] = ["earlier"]
        prior["leases"][0]["attempt_id"] = "earlier"
        row = self.widgets()["claims"]["10"]
        self.assertEqual(row["attempts"], ["c", "earlier"])
        self.assertIn("unaccounted_attempt", row["reasons"])
        self.assertEqual(row["proposal"], "hold")
        self.assertEqual(self.widgets()["stale"], {"lower": 0, "upper": 1})
        prior["leases"][0].update(pull=42, associated=False)
        row = self.widgets()["claims"]["10"]
        self.assertEqual(row["latest_pulls"], [])
        self.assertEqual(row["known_pulls"], [42])
        self.assertEqual(row["stale"], "excluded")
        self.assertEqual(self.widgets()["stale"], {"lower": 0, "upper": 0})

    def test_missing_data_is_not_a_negative_observation(self):
        self.claim.update(pulls=None, proposal="hold", reasons=["missing_associations"])
        row = self.widgets()["claims"]["10"]
        self.assertIsNone(row["latest_pulls"])
        self.assertEqual(row["reasons"], ["missing_associations"])
        self.assertEqual(row["stale"], "possible")
        del self.project["claims"]["10"]
        row = self.widgets()["claims"]["10"]
        self.assertIn("missing_latest_claim", row["reasons"])
        self.assertEqual(row["proposal"], "hold")
        del self.new["projects"][WIDGETS]
        del self.quota["projects"][WIDGETS]
        widgets = self.widgets()
        self.assertEqual(widgets["gaps"][3], ["missing_project"])
        self.assertEqual(widgets["stale"], {"lower": 0, "upper": 3})
        self.assertIsNone(widgets["quota_unclaimed"])

    def test_coverage_gap_blocks_even_an_exit_and_can_be_resolved(self):
        self.project["gaps"] = ["other:missing"]
        self.claim.update(proposal="hold", reasons=["coverage_gap"])
        self.assertEqual(self.widgets()["stale"], {"lower": 0, "upper": 1})
        self.assertEqual(self.widgets()["claims"]["10"]["proposal"], "hold")
        later = deepcopy(self.new)
        later.update(previous=dict(producer="stream-a", generation=3, observed=72),
                     generation=4, minute=75)
        project = later["projects"][WIDGETS]
        project.update(gaps=[], watermark=72, github_observed=75)
        project["claims"]["10"].update(proposal="release_review", reasons=[])
        project["claims"]["9"]["leases"][0]["expires"] = 77
        for shard in project["shards"].values():
            shard.update(generation=4, observed=74)
        del later["projects"][PARTS]
        result = compare([self.old, self.new, later])["projects"][WIDGETS]
        self.assertEqual(result["stale"], {"lower": 1, "upper": 1})
        self.assertEqual((result["observations"], result["unique_issues"]), (9, 3))

    def test_unknown_binding_and_contradictory_worker_remain_held(self):
        prior = self.old["projects"][WIDGETS]["claims"]
        prior["10"]["attempts"] = []
        prior["9"].update(proposal="release_review", reasons=[])
        prior["9"]["leases"][0].update(worker="exited", state="completed")
        rows = self.widgets()["claims"]
        self.assertIn("unknown_binding", rows["10"]["reasons"])
        self.assertIn("conflicting_worker", rows["9"]["reasons"])
        for issue in ("9", "10"):
            self.assertEqual(rows[issue]["proposal"], "hold")

    def test_conflicting_workers_on_two_shards_in_either_order(self):
        self.claim.update(proposal="hold", reasons=["multiple_shard_owners"])
        for running, exited in (("east", "west"), ("west", "east")):
            self.claim["leases"] = sorted(
                [dict(self.lease, shard=running, worker="running"),
                 dict(self.lease, shard=exited, worker="exited")],
                key=lambda row: row["shard"])
            row = self.widgets()["claims"]["10"]
            self.assertIn("conflicting_worker", row["reasons"])
            self.assertEqual(row["proposal"], "hold")
            self.assertEqual(row["stale"], "excluded")

    def test_quota_absent_empty_and_conflicting(self):
        self.assertEqual(self.widgets()["quota_unclaimed"], ["11"])
        self.assertEqual(compare(self.history, self.quota)["projects"][PARTS]["quota_unclaimed"], [])
        self.assertIsNone(compare(self.history)["projects"][WIDGETS]["quota_unclaimed"])
        self.quota["projects"][WIDGETS] = ["10", "11", "11"]
        widgets = self.widgets()
        self.assertEqual(widgets["quota_unclaimed"], ["11"])
        self.assertEqual(widgets["quota_conflicts"], ["10"])
        self.assertEqual(widgets["stale"], {"lower": 0, "upper": 1})
        self.assertEqual(widgets["unique_issues"], 3)
        self.assertEqual(widgets["claims"]["10"]["proposal"], "hold")
        for change in (dict(producer="other"), dict(generation=2), dict(minute=70),
                       dict(projects={"example/extra": []})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(self.history, dict(self.quota, **change))

    def test_require_consistent_chain_and_inventory_stamps(self):
        for change in (dict(producer="other"), dict(generation=1), dict(observed=65)):
            previous = dict(self.new["previous"], **change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare([self.old, dict(self.new, previous=previous)])
        with self.assertRaises(ValueError):
            compare([self.old, self.new, dict(self.new, minute=72)])
        with self.assertRaises(ValueError):
            compare([self.old, self.old])
        west = self.project["shards"]["west"]
        for change in (dict(producer="other"), dict(generation=2), dict(observed=71)):
            self.project["shards"]["west"] = dict(west, **change)
            self.assertEqual(self.widgets()["stale"]["lower"], 0)
            self.assertEqual(self.widgets()["claims"]["10"]["proposal"], "hold")

    def test_require_authoritative_exit_and_matching_lease(self):
        for change in (dict(worker=None), dict(worker="running"), dict(state="active"),
                       dict(attempt_id="other"), dict(issue="8")):
            self.claim["leases"] = [dict(self.lease, **change)]
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.widgets()
        self.claim["leases"] = []
        with self.assertRaises(ValueError):
            self.widgets()
        self.claim.update(proposal="hold", reasons=[])
        self.assertIn("missing_lease", self.widgets()["claims"]["10"]["reasons"])
        self.assertEqual(self.widgets()["stale"], {"lower": 0, "upper": 1})

    def test_private_cli_is_read_only_and_stable(self):
        with tempfile.TemporaryDirectory() as home:
            def run(*args, error=False):
                result = subprocess.run(
                    [sys.executable, "-m", "operations.restart_reconciliation", "--compare", *args],
                    env=dict(os.environ, HOME=home), capture_output=True, text=True)
                self.assertEqual(result.returncode, 2 if error else 0, result.stderr)
                if error:
                    self.assertEqual(result.stdout, "")
                    self.assertNotIn("synthetic-detail", result.stderr)
                return result.stdout

            first, second, quota = paths = [Path(home) / key for key in self.samples]
            for path in paths:
                path.write_text(json.dumps(self.samples[path.name]))
                path.chmod(0o600)
            before = {p: p.read_bytes() for p in Path(home).iterdir()}
            output = run(first, second, "--quota-unclaimed", quota)
            self.assertEqual(output, run(second, first, second, "--quota-unclaimed", quota))
            self.assertEqual(json.loads(output)["projects"][WIDGETS]["stale"],
                             {"lower": 1, "upper": 1})
            self.assertEqual(before, {p: p.read_bytes() for p in Path(home).iterdir()})
            quota.chmod(0o644)
            run(first, second, "--quota-unclaimed", quota, error=True)
            second.write_text('{"synthetic-detail":1,"synthetic-detail":2}')
            run(first, second, error=True)
            second.unlink()
            second.symlink_to(first)
            run(first, second, error=True)
