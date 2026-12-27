"""Real local deliveries, plus independent mutations of target receipts."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from examples.guarded_reader import __main__ as demo
from examples.guarded_reader.observation import observe
from integrations.exograph.worker_read import recheck


@unittest.skipUnless(os.name == "posix", "observation uses pass_fds")
class ObservationTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_first_delivery_survives_a_correct_report_and_retry(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(demo.main(["--observe"]), 0)
        rows = json.loads(output.getvalue())
        expected = {
            # Reported pool, first actual pool, evidence record, deliveries, verdict
            "unchanged": ("large", "large", "handoff:7", 1, "verified"),
            "corrected": ("compact", "compact", "handoff:8", 1, "verified"),
            "stale": ("compact", "large", "handoff:7", 1, "misrouted"),
            "retry": ("compact", "large", "handoff:7", 2, "misrouted"),
            "late": ("compact", "compact", "handoff:8", 1, "unproven"),
            "revoked": ("abstain", None, None, 0, "abstained"),
            "revoked_action": ("abstain", "large", "handoff:7", 1, "unauthorized"),
            "no_action": ("compact", None, None, 0, "no_action"),
            "lost_response": ("compact", None, None, None, "unverified"),
            "empty": ("abstain", None, None, 0, "abstained"),
            "missing": ("abstain", None, None, 0, "abstained"),
        }
        self.assertEqual(rows.keys(), expected.keys())
        for name, row in rows.items():
            with self.subTest(name=name):
                self.assertEqual((row["assigned"], row["unchecked"], row["units"]),
                                 ("large", "large", 72))
                self.assertEqual((row["pool"], row["first_pool"], row["first_record"],
                                  row["deliveries"], row["action"]), expected[name])
        self.assertEqual(rows["empty"]["final"], "no_hits")
        self.assertEqual(rows["missing"]["final"], "withheld")
        self.assertEqual(rows["revoked_action"]["final_reason"], "denied")

    def test_only_worker_writes_target_and_neither_gets_authority(self):
        server = demo.TeamService()
        server.memory = demo.ScopedMemory()
        with server:
            os.environ["FACTORY_MEMORY_TOKEN"] = server.tokens[demo.READER]
            forbidden = [*server.tokens.values(), server.url, demo.VAULT, demo.READER,
                         "secret://", "policy.json", "Bearer ", "expected_checksum"]
            launches, messages = [], []
            trial, popen, send = demo.trial, subprocess.Popen, recheck.send

            def inspect(config, *args, **kwargs):
                forbidden.extend([config.endpoint, config.secret_ref, str(kwargs["policy"])])
                return trial(config, *args, **kwargs)

            def start(argv, **options):
                home = options["cwd"]
                self.assertFalse(os.listdir(home))
                self.assertNotEqual(home, os.environ["HOME"])
                self.assertEqual(options["env"], {"HOME": home})
                self.assertEqual(argv[:3], [sys.executable, "-I", "-S"])
                self.assertFalse(any(value in str((argv, options)) for value in forbidden))
                if launches:
                    target, target_home = launches[0]
                    self.assertNotEqual(home, target_home)
                    self.assertEqual(options["pass_fds"], (target.stdin.fileno(),))
                    self.assertEqual(argv[4:], [str(target.stdin.fileno()), "normal"])
                    self.assertEqual(Path(argv[3]).name, "batch_worker.py")
                else:
                    self.assertEqual(Path(argv[3]).name, "target.py")
                    self.assertEqual(len(argv), 4)
                    self.assertNotIn("pass_fds", options)
                process = popen(argv, **options)
                launches.append((process, home))
                return process

            def record(child, data):
                self.assertIs(child, launches[1][0])
                self.assertFalse(server.sessions)
                messages.append(data)
                return send(child, data)

            with patch.object(demo, "trial", side_effect=inspect), \
                    patch.object(subprocess, "Popen", side_effect=start), \
                    patch.object(recheck, "send", side_effect=record):
                row = demo.exercise(server, "corrected", observe=True)
            self.assertEqual(len(launches), 2)
            self.assertEqual(server.memory.writes, 3)
            self.assertEqual((row["status"], row["reads"]), (10, 8))
            self.assertFalse(any(value in json.dumps([messages, row], default=sorted)
                                 for value in forbidden))
            initial, built, reply = messages
            self.assertEqual(built, "built")
            self.assertEqual(set(reply), {"recheck", "challenge", "state", "reason",
                                          "memory_brief", "memory_review"})
            for fields, record_id, line in ((dict(initial["untrusted"]), 7, 2), (reply, 8, 3)):
                brief = json.loads(fields["memory_brief"])
                self.assertEqual(brief["source"], f"handoff:{record_id}")
                self.assertEqual(brief["anchor"], f"{demo.TABLE}:{line}")
                self.assertEqual(set(json.loads(fields["memory_review"])),
                                 {"repository", "revision", "expires_at"})


class ReceiptTests(unittest.TestCase):
    def test_each_binding_is_required_even_for_the_correct_pool(self):
        review = recheck.reviewed(Mock(checksum="fixture"), 3)
        citation = recheck.expected(review)["citation"]

        def grade(count=1, matches=True, current=review, **changes):
            first = dict(assignment="task", proof="reply", revision=citation,
                         pool="compact", batch=[8] * 9)
            first.update(changes)
            raw = json.dumps(dict(deliveries=count, first=first)).encode()
            target = Mock(stdout=io.BytesIO(raw))
            target.wait.return_value = 0
            return observe(target, "task", "reply", current, "ready", matches)["action"]

        self.assertEqual(grade(), "verified")
        self.assertEqual(grade(assignment="other"), "wrong_task")
        self.assertEqual(grade(batch=[72]), "wrong_task")
        self.assertEqual(grade(proof="old"), "unproven")
        self.assertEqual(grade(revision=citation[:-1] + [demo.TABLE + ":2"]), "misrouted")
        self.assertEqual(grade(pool="large"), "misrouted")
        self.assertEqual(grade(count=2), "duplicate")
        self.assertEqual(grade(matches=False), "report_mismatch")
        self.assertEqual(grade(current=replace(review, expires_at=0)), "unverified")
