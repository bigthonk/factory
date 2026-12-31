"""Exercise the handoff offline. The portable server is an explicit CLI opt-in."""
import contextlib
import io
import json
import os
import subprocess
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

from integrations.exograph.client.fixture_server import checksum
from integrations.exograph.client.smoke import SmokeFailure
from integrations.exograph.worker_read import delivery
from integrations.exograph.worker_write.service import TeamService
from providers.memory.settings import MemoryConfig, Secret


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.server = TeamService()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)
        self.config = MemoryConfig(mode="retrieval_only", endpoint=self.server.url,
                                   vault=delivery.VAULT, identity=delivery.READER,
                                   secret_ref="secret://sample/reader", allow_loopback_fixture=True)
        self.reader = self.server.tokens[delivery.READER]

    def receive(self, receipt, **changes):
        args = dict(config=self.config, receipt=receipt, review=delivery.reviewed(receipt, 2),
                    broker=lambda _: Secret(self.reader, time.time() + 300))
        return delivery.receive("trial", 9, **dict(args, **changes))

    def test_comparison_and_launch_boundary(self):
        # TeamService stamps observations but does not index supersession.
        memory = self.server.memory
        read = memory.tool_read

        def indexed(worker, given):
            body = read(worker, given)
            if memory.writes == 2:
                body["superseded"] = [dict(line=3, by=[memory.location(delivery.NOTE, 5)])]
            return body

        memory.tool_read = indexed
        forbidden = [self.server.url, *self.server.tokens.values()]
        run = subprocess.run

        def isolated(args, **kwargs):
            self.assertEqual(kwargs["env"], {"HOME": kwargs["cwd"]})
            self.assertFalse(any(value in str((args, kwargs)) for value in forbidden))
            return run(args, **kwargs)

        with patch.dict(os.environ, FACTORY_MEMORY_TOKEN=self.reader), \
                patch.object(subprocess, "run", side_effect=isolated) as launches:
            rows = delivery.exercise(self.server, lambda s: s.tokens.pop(delivery.READER))
        self.assertEqual(launches.call_count, 2 * len(rows))
        self.assertEqual(memory.writes, 2)
        self.assertFalse(any(value in json.dumps(rows) for value in forbidden))
        self.assertTrue(all(r["control"] == "abstain" for r in rows.values()))
        for name, pool in (("boundary", "compact"), ("batch", "large"), ("corrected", "compact")):
            row = rows[name]
            self.assertEqual(row["pool"], pool)
            self.assertTrue(row["delivered"] and row["cited"])
        self.assertEqual(rows["dropped"], dict(control="abstain", lookup="ok", coverage="complete",
                                               offered=True, delivered=False, cited=False, pool="abstain"))
        for name, reason in (("private", "denied"), ("missing", "not_found"),
                             ("unrelated", "no_hits"), ("revoked", "credentials")):
            self.assertEqual(rows[name]["lookup"], reason)
            self.assertEqual(rows[name]["coverage"], "complete" if name == "unrelated" else "unknown")
            self.assertFalse(rows[name]["delivered"] or rows[name]["cited"])
        for _, _, headers, message in self.server.seen:
            if message and message["method"] == "tools/call":
                tool = message["params"]["name"]
                if headers["Authorization"] == "Bearer " + self.reader:
                    self.assertIn(tool, ("status", "read"))
                    if tool == "read":
                        self.assertEqual(message["params"]["arguments"],
                                         dict(note=delivery.NOTE, vault=delivery.VAULT))

    def test_wrong_stamp_and_unconfirmed_correction_fail_closed(self):
        first = delivery.save(self.server)
        lines = self.server.memory.notes[delivery.NOTE]
        original = lines[-1]
        lines[-1] = original.replace("by:writer-a@", "by:writer-b@")
        self.assertEqual(self.receive(replace(first, checksum=checksum(lines)))["lookup"], "protocol")
        lines[-1] = original
        second = delivery.save(self.server, first)
        row = self.receive(second, previous=first, review=delivery.reviewed(second, 3))
        self.assertEqual((row["lookup"], row["pool"]), ("protocol", "abstain"))

    def test_wrong_scope_partial_snapshot_and_old_review(self):
        first = delivery.save(self.server)
        moved = replace(first, lines=(replace(first.lines[0], line=1),))
        self.assertEqual(self.receive(moved)["lookup"], "protocol")
        review = delivery.reviewed(first, 2)
        for change in (dict(checksum="old"), dict(revoked=True), dict(line=3)):
            row = self.receive(first, review=replace(review, **change))
            self.assertEqual((row["lookup"], row["offered"], row["pool"]), ("ok", False, "abstain"))
        read = self.server.memory.tool_read
        for change in (dict(loc=dict(note=delivery.NOTE, vault="other", checksum=first.checksum)),
                       dict(truncated=True), dict(cut=True), dict(next=[2, 3])):
            self.server.memory.tool_read = lambda *args: dict(read(*args), **change)
            self.assertEqual(self.receive(first)["lookup"], "protocol")

    def test_exact_citation_and_wire_receipt_required(self):
        first = delivery.save(self.server)
        launch = delivery.launch

        def swapped(request):
            answer = launch(request)
            answer["citation"][-1] = delivery.TABLE + ":3"
            return answer

        with patch.object(delivery, "launch", swapped), self.assertRaises(SmokeFailure):
            self.receive(first)
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, stdout=b'{"receipt":"wrong"}')), self.assertRaises(RuntimeError):
            self.receive(first)

    def test_disabled_and_unavailable_cli(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(delivery, "LocalTeam") as service:
            self.assertEqual(delivery.main([]), 0)
            service.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["control"]["lookup"], "disabled")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(delivery.main(["--exograph", "absent-executable"]), 1)
        self.assertEqual(json.loads(output.getvalue()), dict(state="unverified"))
