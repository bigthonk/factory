"""Offline controls. No installed Exograph or reader checkout is consulted."""

from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.closure_delivery import __main__ as delivery
from examples.closure_delivery.stage import PROJECTS, stage


class Notes:
    """Stand in only for the public harness's dated Markdown appends."""

    def __init__(self, root):
        self.directory = root
        root.mkdir()
        self.add("history", "scope", " ".join(PROJECTS))
        for project in PROJECTS:
            self.add(project, "project", project)

    def add(self, name, category, data):
        text = json.dumps(data) if isinstance(data, dict) else data
        line = f"[{category}] {text} #stated (2026-03-20)"
        with (self.directory / f"{name}.md").open("a", encoding="utf-8") as stream:
            stream.write(f"- {line}\n")
        return f"org/exploration/{name}.md#^{sha256(line.encode()).hexdigest()[:12]}"


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.exploration = self.root / "examples/exploration"
        self.exploration.mkdir(parents=True)
        self.binary = Path(sys.executable).resolve()

    def test_transfer_only_four_notes_and_damage_only_the_copy(self):
        rows = [dict(project=name, seq=i, trigger="retry_after_ack_loss", symptom="duplicate_save")
                for i, name in enumerate(PROJECTS, 1)]
        snapshot = dict(policy=dict(projects=list(PROJECTS)), records=rows)
        for case in delivery.CASES:
            with self.subTest(case=case):
                payload, expected = delivery.prepare(case)
                writer = Notes(self.root / f"{case}_writer")
                reader = Notes(self.root / case)
                (writer.directory / "private.md").write_text("private")
                request = json.loads(delivery.OFFER)["request"]
                stage(writer, reader, snapshot, request, payload)
                delivery.damage_copy(reader.directory, case)
                notes = {p.stem: p.read_text() for p in reader.directory.iterdir()}
                self.assertEqual(set(notes), {"history", *PROJECTS})
                self.assertIn("[request]", notes["history"])
                text = "".join(notes.values())
                if case == "denied_destination":
                    self.assertEqual(payload, {})
                    self.assertNotIn("[receipt]", text)
                    self.assertNotIn("[closed]", text)
                    self.assertNotIn("a" * 32, text)
                    self.assertEqual(expected["prior"][0]["outcome"], "pending")
                    continue
                self.assertEqual(set(payload), {"request", "receipt", "closed"})
                self.assertIn("[closed]", (writer.directory / "history.md").read_text())
                self.assertEqual("[closed]" in text, case != "missing_closure")
                location = "Atlas" if case == "relocated_receipt" else "Quill"
                self.assertIn("[receipt] " + json.dumps(payload["receipt"]), notes[location])
                self.assertEqual(text.count("[receipt]"), 1)
                if case in ("supported", "refuted"):
                    prior, = expected["prior"]
                    self.assertEqual(prior["outcome"], case)
                    self.assertEqual(prior["recovery"]["counts"],
                                     [1, 2, 2] if case == "supported" else [1, 1, 1])
                else:
                    self.assertEqual(expected, dict(coverage="incomplete", prior=[], candidates=[]))

    def test_withheld_or_extra_private_fields_stop_before_staging(self):
        valid, _ = delivery.prepare("supported")
        valid["receipt"]["private"] = "excluded"
        for response in ({"status": "withheld"}, dict(valid, status="preview")):
            with patch.object(delivery, "preview", return_value=response), \
                    patch.object(delivery, "read") as read:
                self.assert_unverified()
                read.assert_not_called()

    def assert_unverified(self):
        self.assertEqual(delivery.verify(self.root, self.binary),
                         {"status": "unverified", "step": "supported"})

    def test_reject_any_mismatched_or_duplicate_result(self):
        _, expected = delivery.prepare("supported")
        prior, = expected["prior"]
        for key in prior:
            changed = dict(prior, **{key: None})
            with self.subTest(key=key), patch.object(
                    delivery, "read", return_value=(0, dict(expected, prior=[changed]))):
                self.assert_unverified()
        for counts in ([1, 1, 1], [True, 2, 2], [1.0, 2, 2], [1, None, 2]):
            wrong = deepcopy(expected)
            wrong["prior"][0]["recovery"]["counts"] = counts
            with patch.object(delivery, "read", return_value=(0, wrong)):
                self.assert_unverified()
        for code, view in [(1, expected), (0, dict(expected, candidates=[{}])),
                           (0, dict(expected, prior=[])), (0, dict(expected, prior=[prior, prior])),
                           (0, dict(expected, coverage="incomplete"))]:
            with patch.object(delivery, "read", return_value=(code, view)):
                self.assert_unverified()

    def test_unavailable_reader_never_confirms_delivery(self):
        for checkout, binary in [(None, None), (None, self.binary), (self.root, None),
                                 (self.root, self.root / "missing"), (self.root, self.binary)]:
            self.assertEqual(delivery.verify(checkout, binary)["status"], "unverified")

    def test_controls_must_also_match_reader_coverage_and_exit(self):
        for failure in ("missing_closure", "relocated_receipt", "denied_destination"):
            def wrong_control(exploration, binary, case, payload):
                _, view = delivery.prepare(case)
                if case == failure:
                    return 0, dict(coverage="complete", prior=[], candidates=[])
                return int(view["coverage"] == "incomplete"), view

            with self.subTest(case=failure), patch.object(delivery, "read", wrong_control):
                self.assertEqual(delivery.verify(self.root, self.binary),
                                 {"status": "unverified", "step": failure})

    def test_isolated_commands_and_strict_reader_reply(self):
        payload, expected = delivery.prepare("supported")
        writer = None

        def launch(command, *, env, cwd, input, **kwargs):
            nonlocal writer
            self.assertEqual(Path(env["HOME"]), cwd)
            self.assertEqual(Path(env["XDG_CONFIG_HOME"]), cwd)
            self.assertNotIn("EXOGRAPH_ROOT", env)
            if "stage.py" == Path(command[3]).name:
                writer = cwd
                self.assertEqual(json.loads(input), payload)
                (command[-1] / "reader").mkdir()
            else:
                self.assertFalse(writer.exists())
                self.assertEqual(cwd, command[command.index("--root") + 1])
                if "sync" in command:
                    self.assertEqual(command[0], self.binary)
                    self.assertIn("--no-fetch", command)
                else:
                    self.assertEqual(command[:4], [sys.executable, "-I", "-B",
                                                  self.exploration / "collect.py"])
                    self.assertEqual(command[command.index("--binary") + 1], self.binary)
                    self.assertEqual(command[command.index("--as") + 1], "person:bob")
                    return subprocess.CompletedProcess(command, 0, output, diagnostic)
            return subprocess.CompletedProcess(command, 0)

        good = json.dumps(expected).encode()
        duplicate = b'{"prior": [],' + good[1:]
        with patch.dict(os.environ, EXOGRAPH_ROOT=str(self.root)), \
                patch.object(subprocess, "run", side_effect=launch):
            for output, diagnostic in [(good, b"warning"), (duplicate, b""), (b"bad", b"")]:
                self.assert_unverified()
            output, diagnostic = good, b""
            self.assertEqual(delivery.read(self.exploration, self.binary, "supported", payload),
                             (0, expected))
