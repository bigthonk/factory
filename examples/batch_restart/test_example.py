"""Offline CLI substitute. Exercise real process boundaries without an installation."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.batch_restart.__main__ import child, readback
from examples.batch_restart.launcher import DELIVERY
from integrations.exograph.batch_recovery.test_batch_recovery import (
    AUTHOR, BATCH, HELP, PLACE, SEED, SERVER, WRITER, matched, page,
)
from integrations.exograph.worker_write.service import CONFIG
from workers.leases import Leases


def fixture(sent):
    with patch.dict(SEED, BATCH[0]):
        return page(BATCH if sent else [])


def journal(before, after):
    for order, data in enumerate([before, after], 1):
        lines = data["text"].splitlines()[-(3 if order == 2 else 1):]
        yield dict(PLACE, order=order, id=data["lines"][-1]["write_id"], author=AUTHOR["id"],
                   before=before["loc"]["checksum"] if order == 2 else None,
                   after=data["loc"]["checksum"], lines=lines)


def fake(mode, log):
    args = sys.argv[1:]
    home = Path.home()
    assert home == Path.cwd() == Path(os.environ["TMPDIR"]) and "OUTER" not in os.environ
    with open(log, "a") as stream:
        command = args[5] if args[0] == "call" else args[1] if len(args) > 2 else args[-1]
        print(command, file=stream)
    if args == ["--version"]:
        return print("exograph 0.2.0")
    if args == ["reconcile-append", "--help"]:
        if mode == "unsupported":
            sys.exit("synthetic diagnostic")
        return print("capture only" if mode == "partial" else HELP)

    root = Path(args[args.index("--root") + 1]).resolve()
    assert args[args.index("--as") + 1] == WRITER and root.name == "store"
    vault = root / "vaults" / PLACE["vault"]
    note = vault / PLACE["note"]
    before, after = fixture(False), fixture(True)
    expected = before["loc"]["checksum"]
    request = json.dumps(dict(PLACE, expected_checksum=expected, observations=BATCH))
    if args[0] == "reconcile-append":
        assert sys.stdin.read() == request
        if args[1] == "capture":
            with os.fdopen(os.open(args[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
                f.write("fixture")
            result = dict(status="invalid" if mode == "bad_capture" else "captured")
        else:
            assert args[1] == "check" and Path(args[2]).read_text() == "fixture"
            result = matched(after) if note.read_text() == after["text"] else dict(status="unchanged")
    elif args[5] == "status":
        result = dict(author=AUTHOR, server=SERVER)
    elif args[5] == "read":
        result = after if note.read_text() == after["text"] else before
        if mode == "mutate" and result is after:
            (root / "unexpected").touch()
    else:
        assert args[5] == "note_append"
        seed = not note.exists()
        if not seed:
            assert args[6] == request and (root.parent / "checkpoint").exists()
            assert os.path.samefile(sys.stdout.fileno(), os.devnull)
        data = before if seed else after
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(data["text"])
        rows = list(journal(before, after))
        folder = vault / ".exograph/writes/month"
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / "journal.jsonl").open("a") as stream:
            print(json.dumps(rows[0 if seed else 1]), file=stream)
        if not seed:
            return print("discard this invalid receipt")
        result = dict(checksum=expected)
    print(json.dumps(result))


@unittest.skipUnless(os.name == "posix", "requires POSIX executable and file modes")
class ExampleTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()

    def exercise(self, mode, code=1):
        binary = self.home / "selected"
        log = self.home / "observed"
        binary.write_text(
            f"#!{sys.executable} -I\nimport sys\nsys.dont_write_bytecode = True\n"
            f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})\n"
            "from examples.batch_restart.test_example import fake\n"
            f"fake({mode!r}, {str(log)!r})\n")
        binary.chmod(0o500)
        parent = self.home / "temporary"
        parent.mkdir()
        result = subprocess.run(
            [sys.executable, "-B", "-m", "examples.batch_restart", "--binary", binary,
             "--temp-parent", parent], capture_output=True, timeout=60,
            env={"HOME": str(self.home), "TMPDIR": str(self.home), "OUTER": "sentinel"})
        self.assertEqual(result.returncode, code)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(list(parent.iterdir()), [])
        self.assertNotIn(str(self.home).encode(), result.stdout)
        self.commands = log.read_text().splitlines()
        return json.loads(result.stdout)

    def test_duplicate_occurrences_stale_authority_and_negative_control(self):
        report = self.exercise("supported", 0)
        self.assertEqual((report["version"], report["outcome"]), ("0.2.0", "verified"))
        sent, dropped = report["trials"]
        self.assertEqual((sent["batch_writes"], sent["occurrences"]), (1, 3))
        self.assertEqual((dropped["batch_writes"], dropped["occurrences"]), (0, 0))
        results = sent["recovery"] + dropped["recovery"]
        self.assertEqual([(r["phase"], r["outcome"], r["calls"], r["appends"]) for r in results],
                         [("expired", "hold", 0, 0), ("revoked", "hold", 0, 0),
                          ("current", "matched", 4, 0), ("missing_capture", "hold", 0, 0),
                          ("current", "unchanged", 4, 0)])
        setup = ["note_append", "read", "capture"]
        recovery = ["--help", "status", "check", "read"]
        self.assertEqual(self.commands, ["--version", "--help"] + setup + ["note_append"]
                         + recovery + setup + recovery)

    def test_same_version_unsupported_stops_before_setup(self):
        self.assertEqual(self.exercise("unsupported"), dict(version="0.2.0", outcome="hold",
                         stage="capability", seed_writes=0, batch_writes=0))
        self.assertEqual(self.commands, ["--version", "--help"])

    def test_partial_help_is_insufficient(self):
        self.assertEqual(self.exercise("partial"), dict(version="0.2.0", outcome="hold",
                         stage="capability", seed_writes=0, batch_writes=0))
        self.assertEqual(self.commands, ["--version", "--help"])

    def test_denied_sender_cannot_even_capture(self):
        home = self.home / "trial"
        home.mkdir(mode=0o700)
        (home / "store").mkdir()
        (home / "store/exograph.toml").write_text(CONFIG)
        owner = Leases(home).claim(DELIVERY).attempt_id
        binary = self.home / "exograph"
        binary.write_text("#!/bin/sh\n: > invoked\n")
        binary.chmod(0o500)
        digest = sha256(binary.read_bytes()).hexdigest()
        with self.assertRaises(subprocess.CalledProcessError):
            child(home, "send", owner, digest, fixture(False)["loc"]["checksum"], granted=False)
        self.assertFalse((home / "invoked").exists())
        self.assertFalse((home / "before").exists())

    def test_invalid_capture_stops_before_batch(self):
        self.assertEqual(self.exercise("bad_capture"), dict(outcome="hold", stage="incomplete"))
        self.assertEqual(self.commands, ["--version", "--help", "note_append", "read", "capture"])

    def test_mutation_during_read_fails_trial(self):
        self.assertEqual(self.exercise("mutate"), dict(outcome="hold", stage="incomplete"))
        self.assertEqual(self.commands[-2:], ["check", "read"])

    def test_independent_observer_rejects_extra_write_or_reordered_journal(self):
        before, after = fixture(False), fixture(True)
        vault = self.home / "vaults" / PLACE["vault"]
        note = vault / PLACE["note"]
        note.parent.mkdir(parents=True)
        note.write_text(after["text"])
        path = vault / ".exograph/writes/month/journal.jsonl"
        path.parent.mkdir(parents=True)
        seed, batch = journal(before, after)
        for rows in ([seed, batch, dict(batch, order=3)],
                     [seed, dict(batch, lines=sorted(batch["lines"]))]):
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
            with self.assertRaises(ValueError):
                readback(self.home, before["text"].encode(), True)
