"""Synthetic launcher observations, separate from the supplied revision inventory."""
import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace
from tempfile import TemporaryDirectory
from unittest.mock import patch

from integrations.exograph.client.fixture_server import Memory, VAULT, WORKERS
from integrations.exograph.client.model import document, status
from integrations.exograph.preflight import Brief, Query, Status
from integrations.exograph.runtime_status import Target, capture, report
from integrations.exograph.runtime_status.__main__ import CATALOG, PROJECT, READER, RECORD
from integrations.exograph.runtime_status.evidence import Approval, Inventory, Revision
from integrations.exograph.worker_read.snapshot import Snapshot, note_path
from providers.contract import Budget, Request


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name})
        env.start()
        self.addCleanup(env.stop)
        memory = Memory()
        note = note_path(PROJECT)
        memory.notes[note] = [RECORD, RECORD.replace("2 B", "31 B")]
        self.info = status(memory.tool_status(READER, {}))
        self.doc = document(memory.tool_read(READER, {"note": note}))
        query = Query(PROJECT, "B", "r2", ())
        self.brief = Snapshot(self.doc, query, VAULT, CATALOG).brief(query, CATALOG)
        self.target = Target(READER, "service", "first", PROJECT, VAULT, WORKERS[READER], "1.0.0")
        self.info = replace(self.info, version=self.target.expected_release)
        self.first = Approval(31, "original", 20, 120)
        self.second = Approval(2, "stable", 10, 130)
        self.head = Revision(31, "original", "verified")
        self.stable = Revision(2, "stable", "verified")
        self.inventory = Inventory(self.target, True, 100, self.doc.location.checksum,
                                   (self.first, self.second), (self.stable, self.head))

    def receipt(self, *, at=95, info=None, text=None):
        brief = self.brief if text is None else replace(self.brief, text=text)
        request = Request("first", "B", "default", "Check the format.", Budget(1, 1, 10, 10),
                          untrusted=(("memory_brief", brief.text),))
        return capture(READER, self.target.endpoint, request.id, at, status=info or self.info,
                       document=self.doc, brief=brief, received=request)

    def check(self, *inventories, receipts=None, now=100):
        result = report([self.target], [self.receipt()] if receipts is None else receipts,
                        now=now, max_age=30, inventories=inventories)
        row, = result["evidence"]
        self.assertEqual(result["all_current"],
                         result["workers"][0]["state"] == row["state"] == "current")
        return row

    def test_opt_in_and_missing_history(self):
        inputs = ([self.target], [self.receipt()])
        legacy = report(*inputs, now=100, max_age=30)
        self.assertEqual(set(legacy), {"workers", "all_current"})
        self.assertTrue(legacy["all_current"])
        missing = report(*inputs, now=100, max_age=30, inventories=None)
        self.assertEqual(missing["workers"], legacy["workers"])
        self.assertFalse(missing["all_current"])
        for row in (self.check(), self.check(self.inventory, self.inventory),
                    self.check(replace(self.inventory, revisions=None)),
                    self.check(replace(self.inventory, revisions=(self.stable,))),
                    self.check(replace(self.inventory, revisions=(self.head, self.head, self.stable)))):
            self.assertEqual(row["transport"], "fresh")
            self.assertEqual(row["state"], "insufficient_history")

    def test_unchanged_poll_changed_support_and_expiry(self):
        fresh = self.check(self.inventory)
        self.assertEqual(fresh["state"], "current")
        self.assertEqual(fresh["references"][0]["approved_at"], 20)
        self.assertIsNone(fresh["first_stale_id"])
        changed = replace(self.inventory, revisions=(self.stable, replace(self.head, revision="new")))
        receipts = [self.receipt(at=98), self.receipt()]
        for _ in range(2):
            row = self.check(changed, receipts=receipts)
            self.assertEqual((row["transport"], row["state"]), ("fresh", "pending_reapproval"))
            self.assertEqual((row["first_stale_id"], row["owner_action"]), (1, "review_replacement"))
            self.assertEqual(row["references"][1]["state"], "current")
        self.assertEqual(self.check(self.inventory, now=119)["state"], "current")
        row = self.check(self.inventory, now=120)
        self.assertEqual((row["state"], row["owner_action"]), ("expired_approval", "review_expiry"))
        # A later approval cannot repair an earlier delivery retroactively.
        reviewed = replace(changed, approvals=(replace(self.first, revision="new", approved_at=99),
                                              self.second))
        self.assertEqual(self.check(reviewed)["state"], "insufficient_history")
        self.assertEqual(self.check(reviewed, receipts=[self.receipt(at=100)])["state"], "current")

    def test_first_stale_in_manifest_order_even_with_incomplete_history(self):
        withdrawn = replace(self.stable, revision="correction", state="withdrawn")
        row = self.check(replace(self.inventory, revisions=(withdrawn,)))
        self.assertEqual(row["references"][0]["state"], "insufficient_history")
        self.assertEqual((row["first_stale_id"], row["reason"]), (2, "withdrawn"))
        self.assertEqual(row["owner_action"], "retire_or_replace")
        both = replace(self.inventory, revisions=(withdrawn, replace(self.head, revision="changed")))
        self.assertEqual(self.check(both)["first_stale_id"], 1)
        self.assertEqual(self.check(both, now=130)["references"][1]["reason"], "withdrawn")

    def test_empty_lookup_distinct_from_missing_poll(self):
        empty = capture(READER, self.target.endpoint, "first", 98, status=self.info,
                        document=replace(self.doc, text=""), brief=Brief(Status.NO_HITS))
        row = self.check(self.inventory, receipts=[self.receipt(), empty])
        self.assertEqual((row["transport"], row["reason"]), ("fresh", "no_delivery"))
        self.assertNotIn("references", row)
        self.assertEqual(self.check(self.inventory, receipts=[])["transport"], "unverified")

    def test_no_cross_scope_disclosure_or_fallback(self):
        for field in ("worker", "endpoint", "attempt", "repository", "vault", "identity"):
            other = replace(self.target, **{field: "different"})
            row = self.check(replace(self.inventory, target=other))
            self.assertEqual(row["state"], "insufficient_history")
            self.assertNotIn("references", row)
        for authorized in (False, None, 1):
            row = self.check(replace(self.inventory, authorized=authorized))
            self.assertNotIn("references", row)
            self.assertEqual(row["reason"], "access_denied" if authorized is False else "access_unknown")
        switched = self.receipt(at=99, info=replace(self.info, chain=("different",)))
        for newer in (switched, self.receipt(at=95), self.receipt(at=101)):
            row = self.check(self.inventory, receipts=[self.receipt(), newer])
            self.assertEqual(row["transport"], "unverified")
            self.assertNotIn("references", row)

    def test_manifest_and_inventory_validation(self):
        for changes in (dict(checksum="different"), dict(approvals=(self.first,)),
                        dict(approvals=(self.first, self.first)),
                        dict(approvals=(self.first, self.second, replace(self.first, record_id=3))),
                        dict(revisions=(self.stable, replace(self.head, state="unconfirmed"))),
                        dict(revisions=(self.stable, replace(self.head, record_id=True))),
                        dict(observed_at=94), dict(observed_at=101), dict(observed_at=True)):
            with self.subTest(changes=changes):
                row = self.check(replace(self.inventory, **changes))
                self.assertEqual(row["state"], "insufficient_history")
        for changes in (dict(approved_at=False), dict(expires_at=None), dict(expires_at=20),
                        dict(approved_at=96), dict(revision=" ")):
            approvals = (replace(self.first, **changes), self.second)
            self.assertEqual(self.check(replace(self.inventory, approvals=approvals))["state"],
                             "insufficient_history")
        for text in ("bad", self.brief.text.replace("current", "drift"),
                     self.brief.text.replace("handoff:2", "handoff:31")):
            row = self.check(self.inventory, receipts=[self.receipt(text=text)])
            self.assertEqual(row["state"], "insufficient_history")

    def test_old_transport_independent_of_recent_inventory(self):
        row = self.check(self.inventory, receipts=[self.receipt(at=69)])
        self.assertEqual((row["transport"], row["state"]), ("stale", "current"))
        self.assertEqual(self.check(self.inventory, now=131)["state"], "insufficient_history")

    def test_mixed_workers_and_private_projection(self):
        peer = replace(self.target, worker="peer")
        changed = replace(self.inventory, target=peer, revisions=(
            self.stable, replace(self.head, revision="private-correction")))
        receipt = self.receipt()
        result = report([self.target, peer], [receipt, replace(receipt, worker=peer.worker)],
                        inventories=[changed, self.inventory], now=100, max_age=30)
        self.assertFalse(result["all_current"])
        self.assertEqual([item["state"] for item in result["evidence"]],
                         ["current", "pending_reapproval"])
        for value in ("private-correction", "original", "stable", "handoff:", "JSON Lines",
                      self.doc.location.checksum, READER, VAULT, PROJECT, WORKERS[READER]):
            self.assertNotIn(value, json.dumps(result))

    def test_fixture_command(self):
        child = subprocess.run([sys.executable, "-m", "integrations.exograph.runtime_status",
                                "--fixture", "--evidence"], capture_output=True, text=True,
                               env={"HOME": os.environ["HOME"]}, timeout=10, check=True)
        snapshots = json.loads(child.stdout)
        self.assertEqual([key for key, value in snapshots.items() if value["all_current"]],
                         ["unchanged"])
        self.assertEqual(snapshots["corrected"]["workers"][0]["receipt_age_seconds"], 5)
        self.assertEqual(snapshots["corrected"]["evidence"][0]["first_stale_id"], 2)
        self.assertEqual(snapshots["withdrawn"]["evidence"][0]["reason"], "withdrawn")
        self.assertEqual(snapshots["expired"]["evidence"][0]["state"], "expired_approval")
        self.assertEqual(snapshots["missing"]["evidence"][0]["state"], "insufficient_history")
        self.assertEqual(snapshots["switched"]["workers"][0]["state"], "incompatible")
