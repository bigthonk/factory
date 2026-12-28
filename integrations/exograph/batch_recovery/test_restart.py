"""Synthetic capture, interrupted delivery and replacement launcher."""
from asyncio import CancelledError
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from integrations.exograph.batch_recovery import bind
from integrations.exograph.batch_recovery.__main__ import _files
from integrations.exograph.batch_recovery.restart import Checkpoint
from integrations.exograph.batch_recovery.test_batch_recovery import (
    AUTHOR, BATCH, Build, HELP, PLACE, SERVER, WRITER, matched, page,
)
from workers.leases import LEASE_MINUTES, Leases


DELIVERY = "sample/export#7/batch-1"
BINARY = b"synthetic selected build"
REQUEST = json.dumps(dict(PLACE, expected_checksum=page([])["loc"]["checksum"],
                          observations=BATCH), indent=2).encode() + b"\n"


def selection(home):
    host = os.uname()
    build = Build(sha256(BINARY).hexdigest(), host.sysname, host.machine)
    return Checkpoint(home / "checkpoint", DELIVERY, home / "selected", build,
                      home / "store", WRITER, home / "before")


def approved(delivery, attempt):
    return delivery == DELIVERY and attempt.actor == WRITER and attempt.request == REQUEST


def interrupted():
    home = Path.home()
    leases = Leases(home)
    owner = leases.claim(DELIVERY).attempt_id
    (home / "owner").write_text(owner)
    state = selection(home)
    attempt = bind(state.binary, state.build, state.root, WRITER, state.baseline, REQUEST)

    def owns(delivery):
        return delivery == DELIVERY and leases.heartbeat(owner)

    if state.save(attempt, owns=owns, authorized=approved):
        # One synthetic write. Exit after committing the page, before any reply.
        with (state.root / "writes").open("a") as stream:
            stream.write(json.dumps(page(json.loads(attempt.request)["observations"])) + "\n")
        os._exit(17)


class RestartTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        state = self.state = selection(self.home)
        state.binary.write_bytes(BINARY)
        state.binary.chmod(0o500)
        state.root.mkdir(mode=0o700)
        self.config = state.root / "exograph.toml"
        self.config.touch()
        state.baseline.touch(mode=0o600)
        state.baseline.write_bytes(b"synthetic capture")
        self.owns = Mock(return_value=True)
        self.authorized = approved
        self.current = page(BATCH)
        self.answer = matched(self.current)

    def save(self):
        state = self.state
        attempt = bind(state.binary, state.build, state.root, WRITER, state.baseline, REQUEST)
        return state.save(attempt, owns=self.owns, authorized=self.authorized)

    def recover(self, outcome="hold", calls=0, state=None):
        state = state or selection(self.home)
        before = _files(state.root)
        output = StringIO()
        replies = [HELP, dict(author=AUTHOR, server=SERVER), self.answer, self.current]
        payloads = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        results = [subprocess.CompletedProcess([], 0, data.encode()) for data in payloads]
        with patch("subprocess.run", side_effect=results) as run:
            with redirect_stdout(output), redirect_stderr(output):
                result = state.restore(owns=self.owns, authorized=self.authorized)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(result, outcome)
        self.assertEqual(_files(state.root), before)
        flags = ["--root", state.root, "--as", WRITER]
        commands = [
            ["reconcile-append", "--help"],
            ["call", *flags, "status", '{"verbosity":"detailed"}'],
            ["reconcile-append", "check", state.baseline, *flags],
            ["call", *flags, "read", json.dumps(dict(PLACE, verbosity="detailed", max_lines=2000))],
        ]
        # Count *all* attempted commands outside the fail-closed adapter.
        self.assertEqual(run.call_count, calls)
        for i, call in enumerate(run.call_args_list):
            self.assertEqual(call.args[0], [state.binary, *commands[i]])
            self.assertEqual(call.kwargs["input"], REQUEST if i == 2 else b"")

    def test_sender_exits_before_reply_then_new_owner_checks_whole_batch(self):
        child = subprocess.run([
            sys.executable, "-B", "-c",
            "from integrations.exograph.batch_recovery.test_restart import interrupted; interrupted()",
        ], env={"HOME": str(self.home), "TMPDIR": str(self.home)}, capture_output=True, timeout=15)
        self.assertEqual(child.returncode, 17)
        self.assertEqual(child.stdout + child.stderr, b"")
        writes = self.state.root / "writes"
        self.current, = [json.loads(row) for row in writes.read_text().splitlines()]
        self.answer = matched(self.current)
        first, middle, last = self.answer["written"]
        self.assertEqual(first["line_id"], last["line_id"])
        self.assertNotEqual(first["line_id"], middle["line_id"])
        self.assertNotEqual(first["line"], last["line"])
        leases = Leases(self.home)
        old = (self.home / "owner").read_text()
        leases.advance(LEASE_MINUTES)
        new = leases.claim(DELIVERY).attempt_id
        other = leases.claim("unrelated").attempt_id
        assignments = {old: DELIVERY, new: DELIVERY, other: "unrelated"}
        for owner in (old, other, new):
            self.owns = lambda key: assignments[owner] == key and leases.heartbeat(owner)
            if owner == new:
                self.recover("matched", 4)
            else:
                self.recover()

    def test_conflicting_author_order_or_write_id(self):
        self.assertTrue(self.save())
        # Give the final duplicate to another writer, with consistent physical
        # bytes, locations and CLI answer. Text and provenance still match.
        lines = self.current["text"].splitlines(keepends=True)
        lines[-1] = lines[-1].replace("writer-a@1234abcd", "writer-b@1234abce")
        self.current["text"] = "".join(lines)
        self.current["loc"]["checksum"] = "sha256:" + sha256(self.current["text"].encode()).hexdigest()
        for row in self.current["lines"]:
            row["loc"].update(self.current["loc"])
        last = self.current["lines"][-1]
        last["author"] = dict(AUTHOR, actor="agent:writer-b", chain=["agent:writer-b"], id="1234abce")
        last["loc"]["line_id"] = sha256(lines[-1][2:-1].encode()).hexdigest()[:12]
        self.answer = matched(self.current)
        self.recover(calls=4)
        self.current = page([BATCH[1], BATCH[0], BATCH[2]])
        self.answer = matched(self.current)
        self.recover(calls=4)
        self.current = page(BATCH)
        self.answer = matched(self.current)
        self.current["lines"][2]["write_id"] = "abcdef123456.3"
        self.recover(calls=4)

    def test_missing_proof_is_not_unchanged(self):
        self.assertTrue(self.save())
        self.answer = {"status": "unresolved"}
        self.recover(calls=3)
        self.answer = {"status": "unchanged"}
        self.current = page([])
        self.current["truncated"] = True
        self.recover(calls=4)
        self.current = page([])
        self.recover("unchanged", 4)
        self.state.baseline.unlink()
        self.recover()

    def test_current_authority_before_check_and_through_return(self):
        self.assertTrue(self.save())
        with patch("integrations.exograph.batch_recovery.restart.check") as checker:
            for self.authorized in (lambda *_: 1, Mock(side_effect=PermissionError("private")),
                                    Mock(side_effect=CancelledError)):
                self.recover()
            self.authorized = approved
            self.owns.return_value = 1
            self.recover()
            checker.assert_not_called()
        self.owns.return_value = True
        for remaining in range(1, 6):
            self.authorized = Mock(side_effect=[True] * remaining + [False])
            self.recover(calls=remaining - 1)

    def test_lease_lost_during_policy_lookup(self):
        self.assertTrue(self.save())

        def expire(delivery, attempt):
            self.owns.return_value = False
            return True

        self.authorized = expire
        self.recover()

    def test_no_rebinding_to_another_selection(self):
        self.assertTrue(self.save())
        state = self.state
        self.authorized = lambda *_: True
        self.recover(state=replace(state, delivery="other"))
        self.recover(state=replace(state, actor="agent:writer-b"))
        copied = self.home / "copy"
        copied.write_bytes(BINARY)
        copied.chmod(0o500)
        self.recover(state=replace(state, binary=copied))
        state.binary.chmod(0o700)
        state.binary.write_bytes(b"replacement")
        self.recover()
        updated = replace(state.build, sha256=sha256(b"replacement").hexdigest())
        self.recover(state=replace(state, build=updated))

    def test_configuration_and_baseline_replacement(self):
        for target in (self.config, self.state.baseline):
            self.assertTrue(self.save())
            other = target.with_suffix(".new")
            other.write_bytes(b"changed")
            other.chmod(0o600)
            other.replace(target)
            self.recover()
            self.state.path.unlink()

    def test_single_private_save_and_no_repair(self):
        state = self.state
        self.recover()
        self.owns.return_value = False
        self.assertFalse(self.save())
        self.owns.return_value = True
        self.authorized = lambda *_: False
        self.assertFalse(self.save())
        self.assertFalse(state.path.exists())
        self.authorized = approved
        self.assertTrue(self.save())
        self.assertEqual(stat.S_IMODE(state.path.stat().st_mode), 0o600)
        original = state.path.read_bytes()
        self.assertFalse(self.save())
        self.assertEqual(state.path.read_bytes(), original)
        self.authorized = lambda *_: True
        draft = json.loads(REQUEST)
        draft["observations"] = [BATCH[1], BATCH[0], BATCH[2]]
        for data in (original[:-5], original + b" ", original.replace(REQUEST, json.dumps(draft).encode()),
                     b"x" * (257 * 1024)):
            state.path.write_bytes(data)
            self.recover()
            self.assertEqual(state.path.read_bytes(), data)

    def test_unsafe_storage(self):
        original = self.state
        self.state = replace(original, path=original.root / "inside")
        self.assertFalse(self.save())
        self.state = original
        self.assertTrue(self.save())
        self.home.chmod(0o755)
        self.recover()
        self.home.chmod(0o700)
        original.path.chmod(0o644)
        self.recover()
        original.path.chmod(0o600)
        alias = self.home / "alias"
        os.link(original.path, alias)
        self.recover()
        original.path.unlink()
        original.path.symlink_to(alias)
        self.recover()
        self.assertFalse(self.save())
