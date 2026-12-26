"""Offline status tests. Only the disposable service binds a socket."""
import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace
from tempfile import TemporaryDirectory
from unittest.mock import patch

from integrations.exograph.client.fixture_server import FixtureServer, VAULT, WORKERS
from integrations.exograph.client.model import document, status
from integrations.exograph.preflight import Brief, Query, Status, retrieve
from integrations.exograph.runtime_status import Target, capture, report
from integrations.exograph.runtime_status.__main__ import (
    CATALOG, PROJECT, READER, RECORD, fixture_release, run_worker,
)
from integrations.exograph.worker_read.snapshot import Snapshot, note_path
from providers.contract import Budget, Request

VERSION = "1.10.0"


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        self.server = FixtureServer()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)
        fixture_release(self.server, VERSION)
        memory = self.server.memory
        memory.notes[note_path(PROJECT)] = [RECORD]
        self.target = Target(READER, self.server.url, "new", PROJECT, VAULT,
                             WORKERS[READER], VERSION)
        self.info = status(memory.tool_status(READER, {}))
        self.doc = document(memory.tool_read(READER, {"note": note_path(PROJECT)}))
        query = Query(PROJECT, "B", "r2", ())
        self.brief = Snapshot(self.doc, query, VAULT, CATALOG).brief(query, CATALOG)
        self.request = Request("new", "B", "default", "Check the format.", Budget(1, 1, 10, 10),
                               untrusted=(("memory_brief", self.brief.text),))

    def tearDown(self):
        self.assertEqual(self.server.memory.writes, 0)
        self.assertFalse(self.server.sessions)

    def receipt(self, **changes):
        args = dict(worker=READER, endpoint=self.server.url, attempt="new", at=90,
                    status=self.info, document=self.doc, brief=self.brief, received=self.request)
        return capture(**{**args, **changes})

    def row(self, *receipts, target=None):
        result = report([target or self.target], receipts, now=100, max_age=10)
        row, = result["workers"]
        self.assertEqual(result["all_current"], row["state"] == "current")
        return row

    def test_remote_only_and_restart(self):
        first = run_worker(self.server, "old", 92)
        self.assertEqual(self.row(first)["state"], "unknown")
        new = run_worker(self.server, "new", 98)
        row = self.row(new, first)
        self.assertEqual(row["state"], "current")
        self.assertIsNone(row["local_executable"])
        self.assertEqual(row["server_version"], VERSION)
        self.assertEqual(row["last_successful_lookup"], 98)
        self.assertEqual(row["receipt_age_seconds"], 2)
        self.assertEqual(row["expected_scope_id"], row["scope_id"])
        tools = [(headers["Mcp-Session-Id"], msg["params"]["name"])
                 for _, _, headers, msg in self.server.seen if msg and msg["method"] == "tools/call"]
        self.assertEqual([name for _, name in tools], ["status", "read"] * 2)
        self.assertEqual(tools[0][0], tools[1][0])
        self.assertEqual(tools[2][0], tools[3][0])
        self.assertNotEqual(tools[0][0], tools[2][0])

    def test_mixed_versions_workers_and_endpoints(self):
        other = replace(self.target, endpoint="other", local_executable=VERSION)
        peer = replace(self.target, worker="peer")
        targets = [self.target, other, peer, replace(peer, enabled=False, endpoint="other")]
        receipts = [self.receipt(), self.receipt(endpoint="other", status=replace(
            self.info, version="1.9.9"))]
        result = report(targets, receipts, now=100, max_age=10)
        self.assertFalse(result["all_current"])
        rows = result["workers"]
        self.assertEqual([r["state"] for r in rows], ["current", "stale", "unknown", "disabled"])
        self.assertEqual([r["worker"] for r in rows], [1, 1, 2, 2])
        self.assertEqual([r["endpoint"] for r in rows], [1, 2, 1, 2])
        self.assertEqual(rows[1]["local_executable"], VERSION)
        self.assertEqual(rows[1]["server_version"], "1.9.9")

    def test_wrong_project_vault_or_identity(self):
        self.server.memory.notes[note_path("sample/other")] = [RECORD]
        wrong = run_worker(self.server, "new", 95, "sample/other")
        row = self.row(wrong)
        self.assertNotEqual(row["expected_scope_id"], row["scope_id"])
        for item in (row, self.row(self.receipt(), target=replace(self.target, vault="other")),
                     self.row(self.receipt(), target=replace(self.target, identity="other"))):
            self.assertEqual(item["state"], "incompatible")
            self.assertIsNone(item["last_successful_lookup"])

    def test_release_policy(self):
        for value, state in [("v1.10.0", "current"), ("2.0.0", "incompatible"),
                             ("1.10.1", "incompatible"), ("0.9.9", "incompatible"),
                             ("", "unknown"), ("1.10", "unknown"), ("1.10.0-dev", "unknown")]:
            with self.subTest(version=value):
                self.assertEqual(self.row(self.receipt(status=replace(
                    self.info, version=value)))["state"], state)

    def test_clock_and_ambiguous_order(self):
        good = self.receipt()
        self.assertEqual(self.row(good)["state"], "current")
        self.assertEqual(self.row(self.receipt(at=89))["state"], "stale")
        for at in (90, 101, -1, False, 1.5, None):
            self.assertEqual(self.row(good, self.receipt(at=at))["state"], "unknown")
        with self.assertRaises(ValueError):
            report([self.target], [good], now=100, max_age=float("nan"))

    def test_status_alone_cannot_refresh_a_success(self):
        ping = self.receipt(at=99, document=None, brief=None, received=None)
        row = self.row(ping, self.receipt(at=50))
        self.assertEqual(row["state"], "reachable_unverified")
        self.assertFalse(row["delivered"])
        self.assertEqual(row["last_successful_lookup"], 50)
        self.assertEqual(row["receipt_age_seconds"], 1)
        self.assertIsNone(self.row(ping)["last_successful_lookup"])
        failure = capture(READER, self.server.url, "new", 100)
        self.assertEqual(self.row(ping, failure, self.receipt())["state"], "unknown")

    def test_no_hits_and_stale_evidence(self):
        self.server.memory.notes[note_path(PROJECT)] = []
        empty = self.row(run_worker(self.server, "new", 96))
        self.assertEqual(empty["state"], "reachable_unverified")
        self.assertEqual(empty["lookup"], "no_hits")
        self.assertEqual(empty["last_successful_lookup"], 96)
        self.server.memory.notes[note_path(PROJECT)] = [RECORD.replace("r2", "r1")]
        stale = self.row(run_worker(self.server, "new", 97))
        self.assertEqual(stale["state"], "stale")
        self.assertIsNone(stale["last_successful_lookup"])

    def test_worker_finds_citation_in_multiline_brief(self):
        self.server.memory.notes[note_path(PROJECT)].append(RECORD.replace("2 B", "1 B"))
        self.assertEqual(self.row(run_worker(self.server, "new", 98))["state"], "current")

    def test_blank_identity_is_unverified(self):
        for name in ("", "   "):
            row = self.row(self.receipt(status=replace(self.info, chain=(name,))))
            self.assertEqual(row["state"], "reachable_unverified")
            self.assertIsNone(row["last_successful_lookup"])

    def test_delivery_requires_exact_request(self):
        for request in (None, replace(self.request, id="other"),
                        replace(self.request, untrusted=()),
                        replace(self.request, untrusted=(("memory_brief", "different"),))):
            row = self.row(self.receipt(received=request))
            self.assertEqual(row["state"], "reachable_unverified")
            self.assertEqual(row["last_successful_lookup"], 90)
            self.assertFalse(row["delivered"])

    def test_empty_incomplete_and_missing_data(self):
        self.assertFalse(report([], [], now=100, max_age=10)["all_current"])
        for field in ("worker", "endpoint", "attempt", "repository", "vault",
                      "identity", "expected_release", "enabled"):
            with self.subTest(field=field):
                target = replace(self.target, **{field: None})
                self.assertEqual(self.row(self.receipt(), target=target)["state"], "unknown")
        for missing in (dict(document=None), dict(document=replace(self.doc, cut=True)),
                        dict(status=None), dict(status=replace(self.info, vaults=())),
                        dict(status=replace(self.info, identity_trust=None)),
                        dict(brief=None), dict(brief=Brief(Status.OK)),
                        dict(brief=replace(self.brief, status=Status.DEGRADED))):
            row = self.row(self.receipt(**missing))
            self.assertNotEqual(row["state"], "current")
            self.assertIsNone(row["last_successful_lookup"])

    def test_disabled_and_fallback_unchanged(self):
        query = Query(PROJECT, "B", "r2", ())
        for enabled, expected in [(False, Status.DISABLED), (True, Status.UNAVAILABLE)]:
            brief = retrieve(query, None, CATALOG, enabled=enabled)
            receipt = self.receipt(status=None, document=None, brief=brief, received=None)
            self.assertEqual(self.row(receipt)["state"], "unknown" if enabled else "disabled")
            self.assertEqual(brief, Brief(expected))
        self.assertEqual(self.row(self.receipt(), target=replace(
            self.target, enabled=False))["state"], "disabled")
        self.assertFalse(self.server.seen)

    def test_public_projection(self):
        marker = self.server.tokens[READER]
        private = "1.10.0/" + marker
        target = replace(self.target, local_executable=private, expected_release=private)
        receipt = self.receipt(status=replace(self.info, version=private),
                               document=replace(self.doc, text=marker))
        row = self.row(receipt, target=target)
        self.assertIsNone(row["server_version"])
        self.assertIsNone(row["expected_release"])
        self.assertIsNone(row["local_executable"])
        shared = json.dumps([row, self.row(self.receipt())])
        for value in (marker, self.server.url, READER, VAULT, WORKERS[READER],
                      PROJECT, RECORD, "JSON Lines", "handoff", "result.txt", "new"):
            self.assertNotIn(value, shared)

    def test_cli_opt_in(self):
        cmd = [sys.executable, "-m", "integrations.exograph.runtime_status"]
        opts = dict(text=True, capture_output=True, timeout=10, env={"HOME": os.environ["HOME"]})
        off = subprocess.run(cmd, **opts)
        self.assertEqual((off.returncode, off.stdout), (2, ""))
        child = subprocess.run(cmd + ["--fixture"], **opts)
        self.assertEqual((child.returncode, child.stderr), (0, ""))
        snapshots = json.loads(child.stdout)
        self.assertEqual([s["workers"][0]["state"] for s in snapshots.values()],
                         ["stale", "unknown", "current"])
