"""Simulate the selected process only. Never use an installed CLI or store."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from integrations.exograph.batch_recovery import bind, check
from integrations.exograph.batch_recovery.__main__ import BATCH, PLACE, WRITER, Build


HELP = ("exograph reconcile-append capture|check FILE --root ROOT --as ID\n"
        "expected_checksum and 1 to 50 observations in order.")
SEED = dict(BATCH[0], text="Seed")
DAY = "2026-01-01"
WRITE = "abcdef123456.2"
AUTHOR = dict(actor=WRITER, id="1234abcd", chain=[WRITER], origin="record", identity_trust="local")
SERVER = dict(chain=[WRITER], vaults=[PLACE["vault"]], write_vaults=[PLACE["vault"]],
              identity_trust="local")


def page(batch):
    text = "# Trial\n\n## Observations\n\n"
    rows = []
    for index, obs in enumerate([SEED] + batch):
        line = ("- [decision] " + obs["text"] + " #" + obs["provenance"]
                + " (by:writer-a@1234abcd 2026-01-01)"
                + " (unsourced - owner fiat, Synthetic fixture) (2026-01-01)")
        text += line + "\n"
        number = text.count("\n")
        loc = dict(PLACE, lines=[number, number], line_id=sha256(line[2:].encode()).hexdigest()[:12])
        rows.append(dict(loc=loc, write_id=WRITE if index else "abcdef123456.1",
                         author=AUTHOR.copy(), written=DAY, date=DAY, sources=[],
                         category="decision", provenance=obs["provenance"], unsourced=obs["unsourced"]))
    loc = dict(PLACE, checksum="sha256:" + sha256(text.encode()).hexdigest())
    for row in rows:
        row["loc"].update(loc)
    return dict(text=text, loc=loc, lines=rows, vaults=[PLACE["vault"]], drift=[], truncated=False)


def matched(current):
    written = [dict(line=r["loc"]["lines"][0], line_id=r["loc"]["line_id"])
               for r in current["lines"][1:]]
    return dict(status="matched", written=written, write_id=WRITE)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.binary = self.home / "selected"
        self.binary.write_bytes(b"synthetic client")
        self.binary.chmod(0o500)
        host = os.uname()
        self.build = Build(sha256(self.binary.read_bytes()).hexdigest(), host.sysname, host.machine)
        self.root = self.home / "store"
        self.root.mkdir()
        self.config = self.root / "exograph.toml"
        self.config.touch()
        self.before = self.home / "before"
        self.before.touch(mode=0o600)
        self.before.write_bytes(b"opaque private baseline")
        self.draft = dict(PLACE, observations=BATCH, expected_checksum=page([])["loc"]["checksum"])
        self.request = json.dumps(self.draft).encode()
        self.attempt = self.bind()
        self.assertIsNotNone(self.attempt)
        self.help = HELP
        self.status = deepcopy(dict(author=AUTHOR, server=SERVER))
        self.current = page(BATCH)
        self.answer = matched(self.current)
        self.calls = []
        self.after_read = lambda: None
        process = patch("subprocess.run", side_effect=self.run_cli)
        process.start()
        self.addCleanup(process.stop)

    def bind(self):
        return bind(self.binary, self.build, self.root, WRITER, self.before, self.request)

    def run_cli(self, argv, **options):
        self.calls.append((argv, options))
        if argv[1:3] == ["reconcile-append", "--help"]:
            data = self.help
        elif argv[1:3] == ["reconcile-append", "check"]:
            data = self.answer
        elif argv[6] == "status":
            data = self.status
        elif argv[6] == "read":
            self.after_read()
            data = self.current
        else:
            raise AssertionError("unexpected tool")
        if isinstance(data, Exception):
            raise data
        if not isinstance(data, str):
            data = json.dumps(data)
        return subprocess.CompletedProcess(argv, 0, data.encode())

    def recover(self, expected="hold", authorized=lambda attempt: True):
        self.calls.clear()
        self.assertEqual(check(self.attempt, authorized=authorized), expected)
        flags = ["--root", self.root, "--as", WRITER]
        allowed = [["reconcile-append", "--help"],
                   ["call", *flags, "status", '{"verbosity":"detailed"}'],
                   ["reconcile-append", "check", self.before, *flags],
                   ["call", *flags, "read",
                    json.dumps(dict(PLACE, verbosity="detailed", max_lines=2000))]]
        self.assertLessEqual(len(self.calls), len(allowed))
        for i, (argv, options) in enumerate(self.calls):
            self.assertEqual(argv, [self.binary, *allowed[i]])
            self.assertEqual(options["input"], self.request if i == 2 else b"")
            self.assertEqual(options["env"], dict(HOME=options["cwd"], TMPDIR=options["cwd"]))
            self.assertFalse(Path(options["cwd"]).exists())
            self.assertEqual(options["stderr"], subprocess.DEVNULL)
            self.assertTrue(options["check"])
            self.assertTrue(0 < options["timeout"] <= 30)
        return len(self.calls)

    def test_distinct_occurrences_with_repeated_id_and_different_provenance(self):
        a, b, c = self.answer["written"]
        self.assertEqual(a["line_id"], c["line_id"])
        self.assertNotEqual(a["line_id"], b["line_id"])
        self.assertNotEqual(a["line"], c["line"])
        self.assertNotIn(str(self.home), repr(self.attempt))
        for _ in range(2):
            self.assertEqual(self.recover("matched"), 4)

    def test_only_complete_unchanged_is_a_negative_observation(self):
        self.answer = {"status": "unchanged"}
        self.recover()
        self.current = page([])
        self.recover("unchanged")
        self.current["lines"] = []
        self.recover()
        self.current = page([])
        self.answer = {"status": "unresolved"}
        self.assertEqual(self.recover(), 3)

    def test_fifty_identical_observations(self):
        batch = [BATCH[0]] * 50
        self.request = json.dumps(dict(self.draft, observations=batch)).encode()
        self.attempt = self.bind()
        self.current = page(batch)
        self.answer = matched(self.current)
        self.recover("matched")
        self.answer["written"][25] = self.answer["written"][24]
        self.recover()

    def test_split_extra_and_reused_write(self):
        for index in range(4):
            self.current = page(BATCH)
            self.current["lines"][index]["write_id"] = WRITE if index == 0 else "abcdef123456.3"
            self.recover()
        for batch in (BATCH[:-1], BATCH + BATCH, [SEED] + BATCH, BATCH + [SEED]):
            self.current = page(batch)
            self.answer = matched(self.current)
            self.answer["written"] = self.answer["written"][-3:]
            self.recover()

    def test_reordered_text_or_evidence_even_with_consistent_cli_answer(self):
        for batch in ([BATCH[1], BATCH[0], BATCH[2]],
                      [BATCH[0], dict(BATCH[1], text="Changed"), BATCH[2]]):
            self.current = page(batch)
            self.answer = matched(self.current)
            self.recover()

    def test_order_multiplicity_and_complete_cli_response(self):
        good = self.answer
        a, b, c = good["written"]
        for written in ([c, b, a], [a, b, a], [a, b], [a, b, c, c],
                        [dict(a, line=float(a["line"])), b, c], [dict(a, extra=1), b, c]):
            self.answer = dict(good, written=written)
            self.recover()
        for self.answer in (dict(good, write_id="abcdef123456.9"), dict(good, extra=1),
                            dict(a, status="matched", write_id=WRITE),
                            '{"status":"unknown","status":"unchanged"}', "{}", None,
                            subprocess.CalledProcessError(1, "check", output=json.dumps(good)),
                            subprocess.TimeoutExpired("check", 1)):
            self.recover()

    def test_partial_read_or_conflicting_details(self):
        for fields in (dict(truncated=True), dict(cut=True), dict(next=10), dict(drift=[1]),
                       dict(incomplete=True), dict(more=True),
                       dict(error={}), dict(vaults=[]), dict(lines=[]), dict(text="partial"),
                       dict(loc=dict(PLACE, checksum=self.draft["expected_checksum"]))):
            self.current = dict(page(BATCH), **fields)
            self.recover()
        for fields in (dict(author=dict(AUTHOR, id="00000000")), dict(provenance="hunch"),
                       dict(unsourced="Changed"), dict(sources=[{}]), dict(written="2026-01-02"),
                       dict(loc=page(BATCH)["lines"][1]["loc"])):
            self.current = page(BATCH)
            self.current["lines"][-1].update(fields)
            self.recover()
        self.current = page(BATCH)
        self.current["lines"].reverse()
        self.recover()

    def test_absent_baseline_or_invalid_selection_never_launches(self):
        self.build = Build(self.build.sha256, self.build.system, "different")
        self.assertIsNone(self.bind())
        self.before.chmod(0o644)
        self.assertEqual(self.recover(), 0)
        self.before.unlink()
        self.assertEqual(self.recover(), 0)
        self.assertEqual(check(None, authorized=lambda _: True), "hold")

    def test_baseline_must_be_private_external_and_original(self):
        for link in (self.root / "inside", self.home / "second"):
            os.link(self.before, link)
            self.assertIsNone(self.bind())
            link.unlink()
        self.before.write_bytes(b"replacement")
        self.assertEqual(self.recover(), 0)
        original = self.before.rename(self.root / "original")
        self.before.symlink_to(original)
        self.assertIsNone(self.bind())
        self.before = original
        self.assertIsNone(self.bind())

    def test_no_singles_oversize_or_unbound_request_fields(self):
        for fields in (dict(observations=BATCH[:1]), dict(observations=BATCH * 17),
                       dict(note="../elsewhere"), dict(model="other"), dict(expected_checksum=None)):
            self.request = json.dumps(dict(self.draft, **fields)).encode()
            self.assertIsNone(self.bind())
        self.assertEqual(self.calls, [])

    def test_root_replaced_before_or_during_check(self):
        def replace():
            old = self.root.rename(self.home / "old")
            shutil.copytree(old, self.root)
        self.after_read = replace
        self.assertEqual(self.recover(), 4)
        self.assertEqual(self.recover(), 0)

    def test_replaced_binary_or_configuration(self):
        self.config.write_text("changed")
        self.assertEqual(self.recover(), 0)
        self.attempt = self.bind()
        self.assertIsNotNone(self.attempt)
        shutil.copy(self.binary, self.home / "other").replace(self.binary)
        self.assertEqual(self.recover(), 0)

    def test_missing_or_single_only_capability(self):
        for self.help in (subprocess.CalledProcessError(2, "help"), "exograph 0.2.0",
                          "exograph reconcile-append capture|check FILE"):
            self.assertEqual(self.recover(), 1)

    def test_no_alternative_principal_after_access_loss(self):
        self.assertEqual(self.recover(authorized=lambda _: 1), 0)
        self.assertEqual(self.recover(authorized=lambda _: len(self.calls) < 2), 2)
        for fields in (dict(vaults=[]), dict(write_vaults=[]), dict(chain=["agent:other"]),
                       dict(identity_trust="remote")):
            self.status["server"] = dict(SERVER, **fields)
            self.assertEqual(self.recover(), 2)
        self.status = PermissionError()
        self.assertEqual(self.recover(), 2)
