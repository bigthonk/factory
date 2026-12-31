import copy
import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace

from integrations.exograph.client.model import Status
from integrations.exograph.preflight import Brief, Status as Lookup
from integrations.exograph.runtime_status import Target, capture
from operations.briefing_coverage import Scope, report
from operations.briefing_coverage.demo import example, launch, refresh, render


def run(snapshot):
    with tempfile.TemporaryDirectory() as home:
        return subprocess.run(
            [sys.executable, "-s", "-m", "operations.briefing_coverage"],
            input=snapshot, capture_output=True, text=True, timeout=5, env={"HOME": home})


class Coverage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sample = example()
        cls.scope = Scope("p2", "sample/p2", "demo")

    def setUp(self):
        self.history = copy.deepcopy(self.sample)
        self.feeds = self.history["projects"]["p2"]

    def read(self):
        return report(self.history)["p2"]

    def test_idle_renewal_absent_and_healthy(self):
        rows = report(self.history)
        self.assertEqual(set(rows), {"p1", "p2", "p3", "p4"})
        for row in rows.values():
            self.assertEqual(row["last_successful_poll"], 103)
        idle, stale, absent, healthy = (rows[key] for key in ("p1", "p2", "p3", "p4"))
        self.assertEqual(idle["eligibility"], "idle")
        self.assertEqual(idle["starts"]["eligible"], 0)
        self.assertIsNone(idle["last_delivery"])
        self.assertIsNone(idle["last_eligible_miss"])
        self.assertEqual(stale["last_delivery"], 105)
        self.assertIsNone(stale["last_fresh_delivery"])
        self.assertEqual(stale["last_eligible_miss"], 105)
        self.assertEqual(stale["starts"]["outcomes"]["stale"], 1)
        self.assertEqual(absent["eligibility"], "unknown")
        self.assertIsNone(absent["starts"])
        self.assertIsNone(absent["last_eligible_miss"])
        self.assertEqual(absent["gap_seconds"], 11)
        self.assertEqual(healthy["last_fresh_delivery"], 105)
        self.assertIsNone(healthy["last_eligible_miss"])
        self.assertEqual(healthy["starts"]["outcomes"]["confirmed"], 1)

    def test_restart_replays_overlapping_history_and_counts_retry_once(self):
        before = run(json.dumps(self.history))
        self.assertEqual(before.returncode, 0)
        self.assertEqual(json.loads(before.stdout)["p2"]["starts"]["eligible"], 1)
        start, receipt = launch(self.scope, "retry", 103, 104, 109)
        self.feeds["starts"] = [start] + self.feeds["starts"] * 2
        self.feeds["deliveries"] = self.feeds["deliveries"] * 2 + [receipt] * 2
        self.feeds["gaps"] = [[107, 108], [106, 107], [107, 108]]
        self.feeds["polls"] = [refresh(self.scope, 110), refresh(self.scope, 105)] + (
            self.feeds["polls"] * 2)
        replay = run(json.dumps(self.history))
        self.assertEqual(replay.returncode, 0)
        result = json.loads(replay.stdout)["p2"]
        self.assertEqual(result["gap_seconds"], 3)
        self.assertEqual(result["eligibility"], "partial")
        self.assertEqual(result["last_successful_poll"], 110)
        self.assertEqual(result["last_fresh_delivery"], 109)
        self.assertEqual(result["last_eligible_miss"], 105)
        self.assertEqual(result["poll_before_last_miss"], 103)
        self.assertFalse(result["last_miss_in_gap"])
        self.assertEqual(result["starts"], dict(
            eligible=2, ineligible=0, unknown=0, observed=2, misses=1,
            outcomes=dict(confirmed=1, stale=1, changed=0, omitted=0, missing=0)))
        self.assertEqual(run(json.dumps(self.history)).stdout, replay.stdout)

    def test_gap_cannot_prove_idle_or_erase_a_known_start(self):
        self.feeds["gaps"] = [[100, 110]]
        self.assertEqual(self.read()["starts"]["misses"], 1)
        self.assertTrue(self.read()["last_miss_in_gap"])
        self.feeds.update(starts=[], deliveries=[])
        for gaps in ([[100, 110]], None):
            self.feeds["gaps"] = gaps
            row = self.read()
            self.assertEqual(row["eligibility"], "partial")
            self.assertEqual(row["starts"]["misses"], 0)
            self.assertIsNone(row["last_eligible_miss"])

    def test_unknown_eligibility_and_opt_out_do_not_count(self):
        self.feeds["starts"][0]["eligible"] = None
        self.feeds["starts"].append(self.scope.start("batch", "skip", 106, eligible=False))
        self.feeds["deliveries"].append(self.scope.omitted("batch", "skip", 106))
        row = self.read()
        self.assertEqual(row["eligibility"], "partial")
        self.assertEqual(row["starts"]["unknown"], 1)
        self.assertEqual(row["starts"]["ineligible"], 1)
        self.assertEqual(row["starts"]["eligible"], 0)
        self.assertIsNone(row["last_eligible_miss"])
        self.assertEqual(row["last_delivery"], 105)

    def test_delivery_without_start_does_not_infer_eligibility(self):
        for starts, state in ((None, "unknown"), ([], "partial")):
            self.feeds["starts"] = starts
            row = self.read()
            self.assertEqual(row["eligibility"], state)
            self.assertEqual(row["unmatched_receipts"], 1)
            self.assertEqual(row["last_delivery"], 105)
            self.assertIsNone(row["last_eligible_miss"])

    def test_unobserved_differs_from_verified_omission(self):
        for rows in (None, [], [dict(self.feeds["deliveries"][0], state="missing")]):
            self.feeds["deliveries"] = rows
            row = self.read()
            self.assertEqual(row["starts"]["observed"], 0)
            self.assertEqual(row["starts"]["outcomes"]["missing"], 1)
            self.assertIsNone(row["last_eligible_miss"])
            self.assertEqual("deliveries" in row["missing_feeds"], rows is None)
        self.feeds["deliveries"] = [self.scope.omitted("batch", "first", 105)]
        self.assertEqual(self.read()["last_eligible_miss"], 105)
        self.assertIsNone(self.read()["last_delivery"])

    def test_changed_bytes_and_foreign_selection(self):
        _, _, spec = render(self.scope, "first", 95, 100)
        for issue, state in (("batch", "changed"), ("other", "missing")):
            receipt = self.scope.delivery(issue, "first", 105, selected=spec,
                                          received_digest="0" * 64, origin=spec, max_age=10)
            self.assertEqual(receipt["state"], state)
            self.feeds["deliveries"] = [receipt]
            row = self.read()
            self.assertIsNone(row["last_delivery"])
            self.assertEqual(row["starts"]["misses"], int(state == "changed"))

    def test_only_authorized_successes_advance_poll_time(self):
        doc, _, _ = render(self.scope, "first", 95, 100)
        target = Target("reader", "fixture", "poll", "sample/p2", "demo", "reader", "1.0.0")
        status = Status("1.0.0", "reader", ("reader",), "credential", ("demo",),
                        (), 0, 0, 0, 1, 1)
        empty = capture("reader", "fixture", "poll", 106, status=status,
                        document=doc, brief=Brief(Lookup.NO_HITS))
        failure = capture("reader", "fixture", "poll", 108)
        self.feeds["polls"].extend([self.scope.poll(target, empty),
                                    self.scope.poll(target, failure),
                                    self.scope.poll(replace(target, identity="other"), empty)])
        self.assertEqual(self.feeds["polls"][-1]["result"], "unknown")
        self.assertEqual(self.read()["last_successful_poll"], 106)
        self.assertEqual(self.read()["last_empty_poll"], 106)
        self.assertEqual(self.read()["last_delivery"], 105)
        with self.assertRaises(ValueError):
            self.scope.poll(replace(target, vault="other"), empty)

    def test_reject_ambiguous_or_malformed_history(self):
        start, = self.feeds["starts"]
        receipt, = self.feeds["deliveries"]
        for changes in (
                dict(starts=[start, dict(start, eligible=False)]),
                dict(deliveries=[receipt, dict(receipt, state="confirmed")]),
                dict(deliveries=[dict(receipt, at=106)]),
                dict(starts=[dict(start, eligible=1)]),
                dict(starts=[dict(start, at=True)]),
                dict(deliveries=self.sample["projects"]["p4"]["deliveries"]),
                dict(polls=self.sample["projects"]["p1"]["polls"]),
                dict(gaps=[[106, 105]]), dict(gaps=[[False, 1]]),
                dict(polls=[dict(self.feeds["polls"][0], at=111)])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                report(dict(now=110, projects={"p2": dict(self.feeds, **changes)}))

    def test_minimal_private_projection_and_redacted_cli(self):
        wire = json.dumps(self.history)
        result = run(wire)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        for marker in ("sample/", "batch", "first", "demo", "snapshot2", "capacity",
                       "assignment", "applied", "citation"):
            self.assertNotIn(marker, wire + result.stdout)
        self.assertNotIn(self.feeds["starts"][0]["key"], result.stdout)
        for bad in (wire.replace('"now":', '"now": 0, "now":'),
                    json.dumps(dict(self.history, extra="marker"))):
            result = run(bad)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "invalid coverage snapshot\n")
