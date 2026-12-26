"""Synthetic, isolated replays of the compact incident report."""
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
from metrics.memory_coverage import job, validate
from metrics.memory_coverage.demo import incident_fixture, runtime
from metrics.memory_coverage.incidents import launch, summary


class IncidentTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, HOME=home.name, PYTHONNOUSERSITE="1")
        env.start()
        self.addCleanup(env.stop)
        self.folder = Path(home.name)
        self.files = {name: self.folder / name for name in ("jobs", "launches", "providers", "receipts")}
        for path in self.files.values():
            path.touch()

    def append(self, name, row):
        with self.files[name].open("a", encoding="ascii") as stream:
            print(json.dumps(row), file=stream)

    def read(self, **options):
        return summary(**{**self.files, "project": "p0", "minimum": 1, **options})

    def cli(self, *options):
        return subprocess.run([sys.executable, "-m", "metrics.memory_coverage", "--project", "p0",
                               "--jobs", self.files["jobs"], "--minimum", "1", *options],
                              capture_output=True, encoding="utf-8")

    def add(self, name, hour, *, client="c1", status="succeeded", passed=True, delay=1,
            lookup=Status.OK, enabled=True, delivered=True, preflight="reached"):
        at = hour * 3600 + 60
        worker = runtime(name, at, lookup) if lookup else None
        args = dict(project="p0", client=client, issue="A", attempt=name, at=at,
                    enabled=enabled, cached=False, runtime=worker)
        start = launch(**args, preflight=preflight)
        self.append("launches", start)
        if passed is not None:
            self.append("jobs", job(**args, passed=passed))
        if delivered and worker and worker["delivered"]:
            record_delivery(self.files["receipts"], project="p0", issue="A", attempt=name,
                            minute=at // 60, evidence="item", writer="prior", delivered=True)
        identity = {k: start[k] for k in ("project", "client", "issue", "attempt")}
        if status:
            self.append("providers", dict(identity, status=status, at=at + delay))

    def test_partial_recovery_on_incomplete_and_green_jobs(self):
        files = incident_fixture(self.folder)
        report = self.read()
        self.assertEqual((report["completed"], report["without_job"]), (4, 2))
        self.assertEqual(report["reader_on_provider_failure"], dict(fresh=1, credential_failure=1))
        self.assertEqual(report["provider_failures_after_fresh"], 1)
        self.assertEqual(report["reader_on_passed"], dict(credential_failure=1, stale_runtime=1,
                                                        absent_telemetry=1, no_relevant_match=1))
        stages = report["stages"]
        provider = stages["provider"]
        self.assertEqual(provider["outcomes"], dict(quota_exhausted=2, succeeded=3, unknown=1))
        self.assertEqual((provider["first_failure_hour"], provider["first_recovery_hour"],
                          provider["warnings"], provider["open_clients"]), (0, 2, 1, 0))
        self.assertEqual(stages["launch"]["open_since_hour"], 5)
        reader = stages["reader"]
        self.assertEqual((reader["failures"], reader["unknowns"], reader["open_since_hour"]),
                         (2, 1, 1))
        self.assertEqual(reader["first_unknown_hour"], 3)
        self.assertIsNone(reader["first_recovery_hour"])
        result = self.cli("--launches", files["launches"], "--providers", files["providers"],
                          "--receipts", files["receipts"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), report)
        self.add("failed-job", 6, passed=False)
        self.assertEqual(self.read()["stages"]["reader"]["open_clients"], 1)
        self.add("green", 7)
        stages = self.read()["stages"]
        self.assertEqual(stages["reader"]["first_recovery_hour"], 7)
        self.assertEqual(stages["launch"]["first_recovery_hour"], 6)

    def test_optional_sources_and_no_inferred_failure(self):
        self.add("empty", 0, lookup=Status.NO_HITS)
        self.add("unverified", 1, delivered=False)
        result = self.cli("--summary")
        self.assertEqual(result.returncode, 0)
        report = json.loads(result.stdout)
        self.assertEqual(report["sources"], dict(launches=False, providers=False, receipts=False))
        for name in ("launch", "provider"):
            self.assertEqual(report["stages"][name]["outcomes"], {"unknown": 2})
            self.assertEqual(report["stages"][name]["warnings"], 0)
        reader = report["stages"]["reader"]
        self.assertEqual(reader["outcomes"], dict(no_relevant_match=1, absent_telemetry=1))
        self.assertEqual((reader["failures"], reader["open_since_hour"]), (0, 1))
        self.assertEqual(self.read(launches=None)["stages"]["provider"]["outcomes"], {"succeeded": 2})
        self.assertEqual(self.read(providers=None)["stages"]["launch"]["outcomes"], {"reached": 2})

    def test_attempt_join_ties_opts_out_and_provider_clock(self):
        self.add("same-second", 0, status="timeout", delay=0)
        self.add("other", 0, lookup=Status.NO_HITS, status="failed")
        self.add("off", 0, enabled=False, status="auth_required")
        self.add("next-hour", 0, status="quota_exhausted", delay=3600, passed=False)
        self.add("green", 1, status="succeeded")
        report = self.read()
        self.assertEqual(report["provider_failures_after_fresh"], 1)
        self.assertEqual(report["reader_on_provider_failure"],
                         dict(fresh=2, opted_out=1, no_relevant_match=1))
        self.assertEqual(report["stages"]["reader"]["warnings"], 0)
        self.assertEqual(report["stages"]["provider"]["open_since_hour"], 0)
        self.assertEqual(report["audit"], dict(positive=3, missing=1))

    def test_unobserved_and_policy_stops_cannot_clear_alerts(self):
        self.add("stopped", 0, preflight="not_reached", lookup=None, status="failed", passed=None)
        for hour, status in enumerate((None, "cancelled", "approval_required"), 1):
            self.add(f"gap-{hour}", hour, preflight="unknown", status=status)
        stages = self.read()["stages"]
        for name in ("provider", "launch"):
            self.assertEqual(stages[name]["open_since_hour"], 0)
            self.assertEqual(stages[name]["failures"], 1)
        self.assertEqual(stages["reader"]["warnings"], 0)
        self.assertEqual(stages["provider"]["unknowns"], 1)

    def test_thresholds_recurrence_clients_and_order(self):
        self.add("late", 6, status="failed")
        self.add("one", 0, status="failed")
        self.add("two", 0, status="succeeded")
        self.add("three", 1, client="c2")
        self.add("four", 2, client="c2", status="timeout")
        self.add("five", 3)
        self.add("six", 4, client="c2")
        provider = self.read()["stages"]["provider"]
        self.assertEqual((provider["warnings"], provider["first_recovery_hour"],
                          provider["open_since_hour"]), (3, 4, 6))
        provider = self.read(minimum=2)["stages"]["provider"]
        self.assertEqual((provider["warnings"], provider["open_since_hour"]), (1, 0))
        self.assertEqual(self.read(minimum=2, failure_pct=51)["stages"]["provider"]["warnings"], 0)

    def test_good_reads_on_failed_jobs_cannot_dilute_green_outage(self):
        self.add("green", 0, lookup=Status.TIMEOUT)
        for i in range(3):
            self.add(f"failed-{i}", 0, status="quota_exhausted", passed=False)
        self.assertEqual(self.read()["stages"]["reader"]["open_since_hour"], 0)

    def test_bounded_redacted_replay(self):
        for i in range(100):
            self.add(f"unshared-{i}", i, client=f"c{i}", status="failed")
        report = self.read()
        for path in self.files.values():
            with path.open("a", encoding="ascii") as stream:
                stream.write(path.read_text(encoding="ascii"))
        self.assertEqual(self.read(), report)
        self.assertEqual(report["stages"]["provider"]["open_clients"], 100)
        output = json.dumps(report)
        self.assertLess(len(output), 2500)
        for private in ("unshared", "c99", "attempt", "issue", "runtime", "timeline"):
            self.assertNotIn(private, output)

    def test_job_validator_rejects_non_objects(self):
        for row in (None, [], False):
            with self.assertRaises(ValueError):
                validate(row)

    def test_conflicts_orphans_and_foreign_rows_rejected(self):
        self.add("one", 0)
        for source in ("launches", "providers"):
            path = self.files[source]
            original = path.read_text(encoding="ascii")
            row = json.loads(original)
            changes = [dict(project="p2"), dict(client="c2"), dict(at=False),
                       dict(extra="unshared"), dict(at=59)]
            if source == "providers":
                changes.extend([dict(status="unshared"), dict(status="failed"),
                                dict(attempt="a" * 64), dict(issue="b" * 64)])
            else:
                changes.extend([dict(preflight="unshared"), dict(preflight="not_reached"),
                                dict(preflight="unknown"), dict(cached=True)])
            for change in changes:
                with self.subTest(source=source, change=change):
                    self.append(source, dict(row, **change))
                    with self.assertRaises(ValueError):
                        self.read()
                    path.write_text(original, encoding="ascii")
            self.append(source, dict(row, extra="unshared"))
            result = self.cli("--" + source, path)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertNotIn("unshared", result.stderr)
            self.assertNotIn(str(path), result.stderr)
            path.write_text(original, encoding="ascii")

    def test_audit_cannot_prove_delivery_before_preflight(self):
        self.add("stopped", 0, preflight="not_reached", lookup=None, passed=None)
        record_delivery(self.files["receipts"], project="p0", issue="A", attempt="stopped",
                        minute=1, evidence="item", writer="prior", delivered=True)
        with self.assertRaises(ValueError):
            self.read()
