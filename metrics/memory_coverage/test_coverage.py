"""Offline joins with actual runtime snapshots and audit delivery receipts."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from integrations.exograph.audit_export import record_delivery
from integrations.exograph.preflight import Status
from metrics.memory_coverage import job, report
from metrics.memory_coverage.demo import fixture, runtime


class CoverageTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, HOME=home.name, PYTHONNOUSERSITE="1")
        env.start()
        self.addCleanup(env.stop)
        self.jobs = Path(home.name) / "jobs"
        self.receipts = Path(home.name) / "delivery"
        self.jobs.touch()
        self.receipts.touch()

    def add(self, name, at=0, lookup=Status.OK, *, passed=True, client="c1",
            enabled=True, cached=False, failure=None, project="p1", **options):
        worker = None if lookup is None else runtime(name, at, lookup, **options)
        row = job(project=project, issue="A", attempt=name, at=at, enabled=enabled,
                  passed=passed, runtime=worker, cached=cached, failure=failure, client=client)
        with self.jobs.open("a", encoding="ascii") as stream:
            stream.write(json.dumps(row) + "\n")

    def deliver(self, name, minute=0, delivered=True, project="p1", evidence="item", **extra):
        record_delivery(self.receipts, project=project, issue="A", attempt=name,
                        minute=minute, evidence=evidence, writer="prior", delivered=delivered, **extra)

    def read(self, **kwargs):
        return report(project="p1", jobs=self.jobs, receipts=self.receipts, **kwargs)

    def cli(self, *args, with_receipts=True):
        source = ["--receipts", self.receipts] if with_receipts else []
        return subprocess.run([sys.executable, "-m", "metrics.memory_coverage", "--project", "p1",
                               "--jobs", self.jobs, *source, *args],
                              capture_output=True, encoding="utf-8")

    def test_green_outage_mixed_releases_cached_then_fresh(self):
        fixture(self.jobs, self.receipts)
        result = report(project="p0", jobs=self.jobs, receipts=self.receipts)
        timeline = result["timeline"]
        self.assertEqual([r["event"] for r in timeline], ["warning", None, None, None, "recovery"])
        self.assertEqual([r["incident_start"] for r in timeline], [0] * 5)
        self.assertEqual([r["failures"] for r in timeline], [3, 2, 1, 3, 0])
        self.assertEqual(sum(r["passed"] for r in timeline), 17)
        self.assertEqual(timeline[0]["eligible"], 3)
        self.assertEqual(timeline[0]["outcomes"], dict(credential_failure=1, transport_failure=2,
                                                      opted_out=1))
        self.assertEqual(timeline[2]["outcomes"], dict(stale_runtime=1, fresh=1, no_relevant_match=1))
        self.assertEqual(timeline[3]["outcomes"], dict(stale_cache=3))
        self.assertEqual(timeline[4]["audit"], dict(positive=3, missing=1))
        self.assertEqual(result["open_since"], {})

    def test_empty_and_quiet(self):
        self.assertEqual(self.read()["timeline"], [])
        self.add("one", lookup=Status.TIMEOUT)
        self.add("two", lookup=None, enabled=False)
        self.add("three", lookup=Status.DISABLED)
        self.add("four", lookup=Status.TIMEOUT, passed=False)
        row, = self.read(minimum=2)["timeline"]
        self.assertEqual((row["jobs"], row["passed"], row["eligible"], row["observed"]), (4, 3, 1, 1))
        self.assertEqual(row["outcomes"]["opted_out"], 2)
        self.assertIsNone(row["event"])

    def test_known_outages_without_server_metadata_and_partial_lookup(self):
        self.add("timeout", lookup=Status.TIMEOUT)
        self.add("outage", lookup=Status.UNAVAILABLE)
        self.add("partial", lookup=Status.DEGRADED)
        self.add("absent", lookup=None)
        for line in self.jobs.read_text(encoding="ascii").splitlines()[:2]:
            worker = json.loads(line)["runtime"]
            self.assertEqual(worker["state"], "unknown")
            self.assertIsNone(worker["server_version"])
            self.assertIsNone(worker["scope_id"])
        row, = self.read()["timeline"]
        self.assertEqual(row["outcomes"], dict(transport_failure=2, partial_lookup=1,
                                              absent_telemetry=1))
        self.assertEqual((row["failures"], row["observed"], row["eligible"]), (3, 3, 4))
        self.assertEqual(row["event"], "warning")

    def test_missing_inventory_is_not_an_empty_project(self):
        with self.assertRaises(ValueError):
            report(project="p1", jobs=None)

    def test_optional_audit_file(self):
        self.add("a")
        self.add("b", lookup=Status.NO_HITS)
        self.receipts.unlink()
        result = report(project="p1", jobs=self.jobs)
        row, = result["timeline"]
        self.assertEqual(row["outcomes"], dict(absent_telemetry=1, no_relevant_match=1))
        self.assertEqual(row["audit"], dict(missing=2))
        cli = self.cli(with_receipts=False)
        self.assertEqual(cli.returncode, 0)
        self.assertEqual(json.loads(cli.stdout), result)

    def test_launcher_signals_override_apparently_current_delivery(self):
        self.add("cached", cached=True)
        self.add("off", enabled=False, cached=True, failure="timeout")
        self.add("both", cached=True, failure="credentials")
        for name in ("cached", "off", "both"):
            self.deliver(name)
        for reason in ("credentials", "denied", "timeout", "unavailable", "other_failure"):
            self.add(reason, failure=reason)
            self.deliver(reason)
        row, = self.read()["timeline"]
        self.assertEqual(row["outcomes"], dict(stale_cache=2, opted_out=1, credential_failure=1,
                                              access_denied=1, transport_failure=2, other_failure=1))
        self.assertEqual(row["audit"], dict(positive=7))
        self.assertEqual(row["failures"], 7)
        self.assertEqual(row["event"], "warning")

    def test_capture_limit_rejects_overflow_instead_of_dropping_delivery(self):
        self.add("a")
        self.deliver("a", captured=2**53 - 1)
        self.assertEqual(self.read()["timeline"][0]["outcomes"], dict(fresh=1))
        row = json.loads(self.receipts.read_text(encoding="ascii"))
        row["captured"] += 1
        self.receipts.write_text(json.dumps(row), encoding="ascii")
        with self.assertRaises(ValueError):
            self.read()

    def test_hour_boundary_client_isolation_and_second_incident(self):
        self.add("a", 3599, Status.UNAVAILABLE)
        self.add("b", 3600, client="c2")
        self.deliver("b", 60)
        self.add("c", 10800, Status.NO_HITS)
        self.add("d", 14400)
        self.deliver("d", 240, captured=320)
        self.add("e", 18000, Status.DENIED)
        result = self.read(minimum=1)
        timeline = result["timeline"]
        self.assertEqual([r["hour"] for r in timeline], [0, 1, 3, 4, 5])
        self.assertEqual([r["event"] for r in timeline], ["warning", None, None, "recovery", "warning"])
        self.assertIsNone(timeline[1]["incident_start"])
        self.assertEqual(timeline[4]["outcomes"], dict(access_denied=1))
        self.assertEqual(result["open_since"], {"c1": 5})

    def test_thresholds_do_not_turn_unknown_into_failure(self):
        self.add("a", lookup=Status.TIMEOUT)
        self.add("b", lookup=Status.NO_HITS)
        self.add("c", lookup=None)
        self.add("d")  # runtime success with no boundary audit
        row, = self.read(minimum=2)["timeline"]
        self.assertEqual(row["breaches"], ["failures", "missing"])
        self.assertEqual((row["failures"], row["observed"], row["eligible"]), (1, 2, 4))
        self.assertEqual(row["outcomes"]["absent_telemetry"], 2)
        row, = self.read(minimum=2, failure_pct=51, missing_pct=51)["timeline"]
        self.assertIsNone(row["event"])
        self.assertEqual(self.read()["timeline"][0]["breaches"], ["missing"])

    def test_delivery_negatives_partial_and_missing_are_distinct(self):
        for name in ("a", "b", "c", "d", "e"):
            self.add(name, received=False)
        self.deliver("a", delivered=False)
        self.deliver("b", delivered=False)
        self.deliver("b", evidence="second")
        self.deliver("c")
        self.add("f", lookup=None)
        self.deliver("f")
        row, = self.read()["timeline"]
        self.assertEqual(row["audit"], dict(negative=1, partial=1, positive=2, missing=2))
        self.assertEqual(row["outcomes"], dict(delivery_failure=2, absent_telemetry=4))

    def test_old_incompatible_and_unconfirmed_cannot_recover(self):
        self.add("a", lookup=None)
        self.add("b", 3600, version="2.0.0")
        self.add("c", 3600, age=61)
        self.add("d", 3600, version="invalid")
        self.add("e", 3600, Status.NO_HITS, version="invalid")
        for name in ("b", "c", "d"):
            self.deliver(name, 60)
        result = self.read(minimum=1)
        self.assertEqual(result["timeline"][1]["outcomes"],
                         dict(incompatible=1, stale_runtime=1, absent_telemetry=2))
        self.assertEqual(result["open_since"], {"c1": 0})

    def test_replay_and_multi_item_receipts_count_once(self):
        for _ in range(2):
            self.add("a")
            self.deliver("a")
        self.deliver("a", evidence="second")
        row, = self.read()["timeline"]
        self.assertEqual(row["jobs"], 1)
        self.assertEqual(row["outcomes"], dict(fresh=1))
        self.assertEqual(self.read(), self.read())
        self.deliver("a", delivered=False)
        with self.assertRaises(ValueError):
            self.read()

    def test_conflicting_inventory(self):
        self.add("a")
        self.add("a", client="c2")
        with self.assertRaises(ValueError):
            self.read()

    def test_mismatched_minute_even_on_duplicate(self):
        self.add("a")
        self.deliver("a")
        self.deliver("a", minute=60)
        with self.assertRaises(ValueError):
            self.read()

    def test_reject_foreign_project_and_unmatched_attempt(self):
        self.add("a")
        self.deliver("other")
        with self.assertRaises(ValueError):
            self.read()
        self.receipts.write_text("", encoding="ascii")
        self.deliver("a", project="p2")
        with self.assertRaises(ValueError):
            self.read()
        self.receipts.write_text("", encoding="ascii")
        self.add("a", project="p2")
        with self.assertRaises(ValueError):
            self.read()

    def test_cli_does_not_echo_inputs_or_paths(self):
        self.add("unshared")
        self.deliver("unshared")
        result = self.cli("--minimum", "1")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), self.read(minimum=1))
        self.assertNotIn("unshared", result.stdout)
        self.assertNotIn("attempt", result.stdout)
        row = json.loads(self.jobs.read_text(encoding="ascii"))
        row["runtime"]["extra"] = "unshared"
        for bad in (json.dumps(row), '{"client":"c1","client":"unshared"}', "unshared"):
            self.jobs.write_text(bad, encoding="ascii")
            error = self.cli()
            self.assertEqual(error.returncode, 2)
            self.assertEqual(error.stdout, "")
            self.assertNotIn("unshared", error.stderr)
            self.assertNotIn(str(self.jobs), error.stderr)

    def test_invalid_thresholds(self):
        for args in (dict(minimum=0), dict(minimum=True), dict(missing_pct=101),
                     dict(failure_pct=0), dict(failure_pct=0.1)):
            with self.assertRaises(ValueError):
                self.read(**args)
