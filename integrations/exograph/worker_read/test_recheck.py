"""Loopback MCP and an isolated receiver. No installed server required."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from integrations.exograph.client.model import Observation
from integrations.exograph.worker_read import recheck as action
from integrations.exograph.worker_write.service import TeamService
from providers.memory.settings import MemoryConfig, Secret
from workers.assignment_evidence.demo import assignment
from workers.memory import Limits, Supervisor


class RecheckTests(unittest.TestCase):
    def setUp(self):
        self.server = TeamService()
        self.server.__enter__()
        self.addCleanup(self.server.__exit__)
        self.config = MemoryConfig(mode="retrieval_only", endpoint=self.server.url,
                                   vault=action.VAULT, identity=action.READER,
                                   secret_ref="secret://sample/reader", allow_loopback_fixture=True)
        self.reader = self.server.tokens[action.READER]
        self.memory = self.server.memory
        read = self.memory.tool_read

        def indexed(worker, given):
            body = read(worker, given)
            if "text" in body:
                # The double computes its checksum without the trailing newline
                # and does not index cross-note references. Mirror the wire shape.
                body["text"] = body["text"].removesuffix("\n")
                if given["note"] == action.NOTE and self.memory.writes == 3:
                    link = self.memory.location(action.JOURNAL, 5)
                    body["superseded"] = [dict(line=3, by=[link])]
            return body

        self.memory.tool_read = indexed
        self.read = indexed
        self.job = assignment("trial", 9, "abstain")

    def broker(self, reference):
        return Secret(self.reader, time.time() + 300)

    def seed(self, title="Pool corrections"):
        first = action.save(self.server)
        marker = action.append(self.server, action.JOURNAL, [
            Observation("observation", action.MARKER, "stated", unsourced="Synthetic calibration")
        ], title=title)
        return action.Evidence(first, marker, action.reviewed(first, 2))

    def correct(self, old):
        receipt = action.save(self.server, old.first, destination=old.marker)
        return replace(old, correction=receipt, review=action.reviewed(receipt, 3))

    def lookup(self, evidence):
        return action.lookup(self.job, evidence, self.config, self.broker, Supervisor())

    def test_live_child_and_access_boundaries(self):
        forbidden = [self.server.url, self.config.secret_ref, *self.server.tokens.values()]
        popen, send = subprocess.Popen, action.send
        messages = []

        def isolated(args, **options):
            self.assertEqual(options["env"], {"HOME": options["cwd"]})
            self.assertFalse(any(x in str((args, options)) for x in forbidden))
            return popen(args, **options)

        def record(child, message):
            messages.append((child.pid, message))
            return send(child, message)

        with patch.dict(os.environ, FACTORY_MEMORY_TOKEN=self.reader), \
                patch.object(subprocess, "Popen", side_effect=isolated), \
                patch.object(action, "send", side_effect=record):
            rows = action.exercise(self.server, lambda s: s.tokens.pop(action.READER))
        self.assertFalse(any(x in json.dumps([messages, rows], default=sorted) for x in forbidden))
        self.assertEqual(len(messages), 12)
        for start in range(0, 12, 3):
            initial, built, reply = messages[start:start + 3]
            self.assertEqual((initial[0], built[0]), (reply[0], reply[0]))
            self.assertEqual(built[1], "built")
            self.assertEqual(reply[1]["reason"], rows[initial[1]["id"]]["reason"])
            if reply[1]["state"] != "ready":
                self.assertEqual(set(reply[1]), {"recheck", "state", "reason"})
        self.assertEqual(self.memory.writes, 3)
        changed = rows["changed"]
        self.assertTrue(changed["same_checksum"])
        self.assertEqual(changed["assigned"], changed["unchecked"])
        self.assertEqual(changed["unchecked"], dict(pool="large", limit=64, citation=[
            "sample/pools", "r2", "handoff:7", action.TABLE + ":2"]))
        self.assertEqual(changed["rechecked"], dict(pool="compact", limit=80, citation=[
            "sample/pools", "r2", "handoff:8", action.TABLE + ":3"]))
        self.assertEqual(rows["quiet"]["rechecked"], changed["assigned"])
        for name in ("denied", "offline"):
            self.assertEqual(rows[name]["state"], "unavailable")
            self.assertEqual(rows[name]["units"], 72)
            self.assertEqual(rows[name]["rechecked"], action.ABSTAIN)
            self.assertIsNone(rows[name]["same_checksum"])
        reads = []
        for _, _, headers, message in self.server.seen:
            if (headers.get("Authorization") == "Bearer " + self.reader
                    and message and message["method"] == "tools/call"):
                tool = message["params"]
                self.assertIn(tool["name"], ("status", "read"))
                if tool["name"] == "read":
                    reads.append(tool["arguments"])
        self.assertEqual(reads, 6 * [dict(note=n, vault=action.VAULT)
                                    for n in (action.JOURNAL, action.NOTE)])

    def test_inconsistent_supersession_never_follows_a_link(self):
        current = self.correct(self.seed())
        link = self.memory.location(action.JOURNAL, 5)
        for by in ([], [link, link], [dict(link, vault="other")], [dict(link, note="other.md")],
                   [dict(link, checksum="wrong")], [dict(link, line_id="wrong")],
                   [dict(link, lines=[4, 4])]):
            with self.subTest(by=by):
                def mutate(worker, given):
                    body = self.read(worker, given)
                    if given["note"] == action.NOTE:
                        body["superseded"] = [dict(line=3, by=by)]
                    return body

                self.memory.tool_read = mutate
                self.assertEqual(self.lookup(current), action.Selection("review", "protocol"))
        for _, _, _, message in self.server.seen:
            if message and message["method"] == "tools/call":
                self.assertNotEqual(message["params"]["arguments"].get("note"), "other.md")

    def test_missing_link_or_receipt_and_obsolete_review(self):
        old = self.seed()
        current = self.correct(old)
        self.assertEqual(self.lookup(old), action.Selection("review", "protocol"))
        for review in (old.review, replace(current.review, revoked=True),
                       replace(current.review, expires_at=0), replace(current.review, line=2)):
            self.assertEqual(self.lookup(replace(current, review=review)),
                             action.Selection("review", "inconsistent"))
        self.memory.tool_read = lambda *args: dict(self.read(*args), superseded=[])
        self.assertEqual(self.lookup(current), action.Selection("review", "protocol"))

    def test_partial_wrong_scope_and_mismatched_content(self):
        current = self.correct(self.seed())
        for path in (action.NOTE, action.JOURNAL):
            for fields in (dict(truncated=True), dict(cut=True), dict(next=[1, 2]),
                           dict(loc=dict(self.memory.location(path), vault="other")),
                           dict(text="changed"), dict(superseded=[dict(line=1)])):
                with self.subTest(path=path, fields=fields):
                    def mutate(worker, given):
                        body = self.read(worker, given)
                        if given["note"] == path:
                            body.update(fields)
                        return body

                    self.memory.tool_read = mutate
                    self.assertEqual(self.lookup(current), action.Selection("review", "protocol"))

    def test_unicode_separator_does_not_renumber_receipt_lines(self):
        current = self.correct(self.seed("Pool\u2028corrections"))
        self.assertEqual(self.lookup(current).state, "ready")

    def test_no_matching_record_is_distinct_from_missing_note(self):
        old = self.seed()
        with patch.object(action, "QUERY", replace(action.QUERY, paths=())):
            self.assertEqual(self.lookup(old), action.Selection("no_hits", "no_hits"))
        del self.memory.notes[action.JOURNAL]
        self.assertEqual(self.lookup(old), action.Selection("unavailable", "not_found"))

    def test_receiver_abstains_when_review_lapses_after_assignment(self):
        def expire(old):
            return replace(old, review=replace(old.review, expires_at=0))

        row = action.trial("expired", self.config, self.broker, self.seed(), expire)
        self.assertEqual(row["state"], "review")
        self.assertEqual(row["unchecked"]["pool"], "large")
        self.assertEqual(row["rechecked"], action.ABSTAIN)

    def test_stalled_broker_is_bounded_and_other_work_can_continue(self):
        old = self.seed()
        release = threading.Event()
        supervisor = Supervisor(Limits(preflight_seconds=0.1, preflight_tries=1))
        try:
            result = action.lookup(self.job, old, self.config, lambda _: release.wait(5), supervisor)
            self.assertEqual(result, action.Selection("unavailable", "timeout"))
            other = action.lookup(assignment("other", 8, "abstain"), old, self.config,
                                  self.broker, supervisor)
            self.assertIsNone(other.request)
            self.assertIn(other.reason, ("busy", "cooldown"))
        finally:
            release.set()

    def test_broken_receiver_channel_never_reuses_the_assignment(self):
        sent = self.lookup(self.seed()).request
        script = Path(action.__file__).with_name("before_action.py").resolve()
        wire = json.dumps(asdict(sent), default=sorted).encode("ascii") + b'\n"built"\n'
        with tempfile.TemporaryDirectory() as home:
            for tail in (b"", b'{"state":"ready","recheck":"wrong"}\n', b"invalid\n"):
                result = subprocess.run([sys.executable, "-I", "-S", str(script)], input=wire + tail,
                                        cwd=home, env={"HOME": home}, timeout=5,
                                        capture_output=True, check=True)
                assigned, request, reply = map(json.loads, result.stdout.splitlines())
                self.assertEqual(assigned["receipt"], request["recheck"])
                self.assertEqual(request["unchecked"]["pool"], "large")
                self.assertEqual(reply, dict(state="unavailable", units=72, answer=action.ABSTAIN))
