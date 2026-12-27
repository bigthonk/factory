"""Offline failure injection at the CLI boundary. No installed Exograph needed."""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.proposal_intake.__main__ import OFFER, POLICY, SOURCES

from examples.exograph_retry_executor import executor
from examples.exograph_retry_executor.executor import Approval, READ_FIRST, RETRY, recover, run


IDENTITY = json.loads(OFFER)["request"]["id"]
PLACE = dict(vault="org", note="retry.md")
HEADER = ("---\ntitle: Retry\ntype: note\nderived: true\nauthor: tester\ncreated: 2026-01-01\n"
          "---\n# Retry\n\n## Observations\n\n")


class Fixture:
    """A tiny local note and matching journal with one optional injected fault."""
    def __init__(self, fault=None):
        self.fault = fault
        self.appends = []
        self.reads = 0
        self.synced = False
        self.checksum = None

    def command(self, argv, *, cwd, stdout, **options):
        self.home = cwd
        if argv[1] == "--version":
            version = "other" if self.fault == "version" else "0.2.0"
            return subprocess.CompletedProcess(argv, 0, ("exograph " + version).encode())
        if argv[1] == "init":
            self.vault = cwd / "store/vaults/org"
            self.journal = self.vault / ".exograph/writes/month/local.jsonl"
            self.journal.parent.mkdir(parents=True)
            self.note = self.vault / "retry.md"
            self.note.write_text(HEADER)
            return subprocess.CompletedProcess(argv, 0)
        if argv[1] == "sync":
            if self.fault == "timeout":
                raise subprocess.TimeoutExpired(argv, 1)
            (cwd / "store/index").mkdir()
            self.synced = True
            if self.fault == "journal":
                self.journal.unlink()
            if self.fault == "partial":
                self.note.write_bytes(self.note.read_bytes()[:-1])
            if self.fault == "order":
                self.journal.write_text(self.journal.read_text().replace('"order": 2', '"order": 1'))
            body = dict(ok=True, repos=[], vault=dict(
                lines=self.note.read_text().count("- [decision] "), notes=1,
                defects=int(self.fault == "defect"),
                drifted=0, skipped=dict(oversize=0, unreadable=0)))
        elif argv[-2] == "note_append":
            body = self.append(json.loads(argv[-1]))
        else:
            self.reads += 1
            body = dict(text=self.note.read_text(), loc=dict(PLACE, checksum=self.checksum),
                        drift=[], truncated=self.fault == "truncated" and self.synced)
            if self.fault == "stale":
                body["loc"]["checksum"] = "old"
            if self.fault == "wrong_note":
                body["loc"]["note"] = "another.md"
            if self.fault == "cut":
                body["cut"] = True
        data = None if stdout == subprocess.DEVNULL else json.dumps(body).encode()
        return subprocess.CompletedProcess(argv, 0, data)

    def append(self, args):
        self.appends.append(args)
        order = len(self.appends)
        if order == 2 and self.fault == "missing_first":
            return {}
        if order == 3 and self.fault == "idempotent":
            return self.receipt
        text = args["observations"][0]["text"]
        if order == 2 and self.fault == "substring":
            text += "-extra"
        line = (f"- [decision] {text} #stated (by:tester@12345678 2026-01-01) "
                "(unsourced - owner fiat, Synthetic fixture) (2026-01-01)")
        with self.note.open("a") as stream:
            stream.write(line + "\n")
        before = self.checksum
        self.checksum = "sha256:" + sha256(self.note.read_bytes()).hexdigest()
        key = f"aaaabbbbcccc.{order}"
        row = dict(PLACE, id=key, order=order, lines=[line], author="12345678",
                   before=before, after=self.checksum)
        with self.journal.open("a") as stream:
            stream.write(json.dumps(row) + "\n")
        if order == 3 and self.fault == "receipt":
            key = "unknown"
        self.receipt = dict(PLACE, write_id=key, checksum=self.checksum,
                            written=[dict(line=11 + order, line_id="a" * 12)])
        return self.receipt


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture()
        mock = patch.object(subprocess, "run", side_effect=self.fixture.command)
        self.command = mock.start()
        self.addCleanup(mock.stop)
        self.history = []

    def submit(self, **changes):
        args = dict(offer=OFFER, binary=sys.executable, approval=Approval(POLICY, RETRY),
                    current=SOURCES, history=self.history)
        return run(**dict(args, **changes))

    def test_frozen_request_one_attempt_and_refreshed_retry(self):
        result = self.submit()
        self.assertEqual(result["status"], "measured")
        self.assertEqual(result["request_id"], IDENTITY)
        self.assertEqual(result["max_attempts"], 1)
        self.assertEqual(result["budget"]["spend_cents"], 0)
        self.assertEqual(result["copies"], 2)
        self.assertEqual(result["observation"], "duplicate_save")
        self.assertEqual([trial.outcome for trial in self.history], ["supported"])
        self.assertEqual(self.submit(), {"status": "equivalent"})
        self.assertEqual(self.submit(approval=Approval(POLICY, READ_FIRST)), {"status": "review"})

        seed, first, retry = self.fixture.appends
        evidence = result["evidence"]
        one, two = evidence["writes"]
        self.assertEqual(first["observations"][0]["text"], IDENTITY)
        self.assertEqual(first["expected_checksum"], evidence["seed"]["after"])
        self.assertEqual(retry, dict(first, expected_checksum=one["after"]))
        self.assertEqual(one["after"], two["before"])
        self.assertEqual(two["after"], evidence["rebuilt_checksum"])
        self.assertEqual(one["line"], two["line"])
        self.assertNotEqual(one["write_id"], two["write_id"])

        calls = self.command.call_args_list
        self.assertEqual([call.args[0][1] for call in calls],
                         ["--version", "init", "call", "call", "call", "call", "sync", "call"])
        self.assertIn("--no-clients", calls[1].args[0])
        self.assertIn("--no-fetch", calls[-2].args[0])
        self.assertEqual(calls[3].kwargs["stdout"], subprocess.DEVNULL)
        home = self.fixture.home
        for call in calls:
            self.assertEqual(call.args[0][0], Path(sys.executable))
            self.assertEqual(call.kwargs["env"], {"HOME": str(home), "TMPDIR": str(home)})
            self.assertEqual(call.kwargs["cwd"], home)
            self.assertTrue(0 < call.kwargs["timeout"] <= 60)
        self.assertFalse(home.exists())

    def test_read_first_suppresses_retry_in_separate_fixture(self):
        result = self.submit(approval=Approval(POLICY, READ_FIRST))
        self.assertEqual(result["copies"], 1)
        self.assertEqual(result["evidence"]["retry"], "already_present")
        self.assertEqual(result["scope"]["retry_policy"], "read_before_retry")
        self.assertEqual(len(self.fixture.appends), 2)  # Setup plus one decision.
        self.assertEqual(self.fixture.reads, 2)
        self.assertTrue(self.fixture.synced)
        self.assertEqual([trial.outcome for trial in self.history], ["refuted"])

    def test_count_comes_from_storage_even_when_retry_returns_first_receipt(self):
        self.fixture.fault = "idempotent"
        result = self.submit()
        self.assertEqual(len(self.fixture.appends), 3)
        self.assertEqual(result["copies"], 1)
        self.assertEqual(result["observation"], "single_save")

    def test_missing_authority_or_changed_inputs_never_launch(self):
        for project in POLICY.granted_projects:
            limited = replace(POLICY, granted_projects=POLICY.granted_projects - {project})
            self.assertEqual(self.submit(approval=Approval(limited, RETRY)), {"status": "denied"})
        for invalid in (None, POLICY, Approval(POLICY, "unknown"),
                        Approval(replace(POLICY, exploration=False), READ_FIRST)):
            self.assertEqual(self.submit(approval=invalid), {"status": "denied"})
        self.assertEqual(self.submit(current=SOURCES[:-1]), {"status": "incomplete"})
        changed = (replace(SOURCES[0], revision="r2"),) + SOURCES[1:]
        self.assertEqual(self.submit(current=changed), {"status": "changed"})
        self.assertEqual(self.submit(offer=OFFER.replace(IDENTITY, "replacement")),
                         {"status": "changed"})
        self.assertEqual(self.submit(history=None), {"status": "review"})
        self.assertEqual(self.submit(history=()), {"status": "review"})
        for binary in (None, "exograph", Path.cwd()):
            self.assertEqual(self.submit(binary=binary), {"status": "invalid_binary"})
        self.command.assert_not_called()
        self.assertEqual(self.history, [])

    def test_missing_or_inconsistent_evidence_is_never_a_negative(self):
        for fault in ("version", "missing_first", "substring", "journal", "order", "partial",
                      "defect", "receipt", "stale", "wrong_note", "cut", "truncated", "timeout"):
            with self.subTest(fault=fault):
                fixture = Fixture(fault)
                self.command.side_effect = fixture.command
                self.history = []
                result = self.submit()
                self.assertEqual(result["status"], "outage")
                for key in ("copies", "observation", "outcome"):
                    self.assertNotIn(key, result)
                self.assertEqual([trial.outcome for trial in self.history], ["outage"])
                self.assertEqual(self.submit(), {"status": "review"})
                self.assertFalse(fixture.home.exists())
                if fault == "timeout":
                    self.assertEqual(result["reason"], "timeout")
                    self.assertEqual(len(result["evidence"]["writes"]), 2)
                if fault in ("missing_first", "substring", "stale", "wrong_note", "cut"):
                    self.assertEqual(len(fixture.appends), 2)

    def test_single_deadline_includes_all_commands(self):
        with patch.object(executor, "monotonic", side_effect=[0, 1, 45, 52, 61]):
            result = self.submit()
        self.assertEqual(result["reason"], "timeout")
        self.assertEqual([call.kwargs["timeout"] for call in self.command.call_args_list], [59, 8])
        self.assertFalse(self.fixture.home.exists())


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "attempt"
        self.fixture = Fixture()
        commands = patch.object(subprocess, "run", side_effect=self.fixture.command)
        self.command = commands.start()
        self.addCleanup(commands.stop)
        self.history = []
        self.args = dict(offer=OFFER, current=SOURCES, approval=Approval(POLICY, RETRY),
                         fixture=self.path)

    def submit(self):
        return run(**self.args, binary=sys.executable, history=self.history)

    def expire_at_snapshot(self, stage):
        snapshot = executor.snapshot
        with patch.object(executor, "monotonic", return_value=0) as clock:
            def observe(home, identity):
                text, writes = snapshot(home, identity)
                if stage == ("rebuilt" if self.fixture.synced else len(writes)):
                    clock.return_value = 60
                return text, writes

            with patch.object(executor, "snapshot", observe):
                return self.submit()

    def assert_timeout(self, result, stage, possible):
        self.assertEqual(result["status"], "outage")
        self.assertEqual(result["reason"], "timeout")
        self.assertEqual(result["diagnostic"], dict(last_confirmed=stage,
                                                    may_have_executed=possible))
        self.assertTrue({"copies", "observation", "outcome"}.isdisjoint(result))
        self.assertEqual([t.outcome for t in self.history], ["outage"])
        calls = self.command.call_count
        self.assertEqual(self.submit(), {"status": "review"})
        self.assertEqual(self.command.call_count, calls)
        self.assertEqual(len(self.history), 1)

    def test_before_first_process(self):
        with patch.object(executor, "monotonic", side_effect=[0, 60]):
            result = self.submit()
        self.assert_timeout(result, "attempt_charged", False)
        self.assertEqual(recover(**self.args), {"status": "incomplete"})
        self.command.assert_not_called()

    def test_cli_omits_private_diagnostics(self):
        with patch.object(sys, "argv", ["compare", "--binary", sys.executable]), \
                patch.object(sys, "stdout", new_callable=StringIO) as output, \
                patch.object(executor, "monotonic", side_effect=[0, 60, 0, 60]), \
                self.assertRaises(SystemExit) as stopped:
            runpy.run_module("examples.exograph_retry_executor", run_name="__main__")
        self.assertEqual(stopped.exception.code, 1)
        report = json.loads(output.getvalue())
        for name in ("retry", "read_first"):
            self.assertEqual(report[name]["status"], "outage")
            self.assertNotIn("diagnostic", report[name])
        self.command.assert_not_called()

    def test_last_confirmation_before_interrupted_command_or_snapshot(self):
        snapshot = executor.snapshot
        for stop, expected, possible in (
                ("init", "version_checked", False),
                ("append_1", "initialized", False),
                ("snapshot_2", "append_returned", True),
                ("append_3", "refresh_verified", True),
                ("snapshot_3", "retry_returned", True),
                ("sync", "pre_rebuild_verified", True)):
            with self.subTest(stop=stop):
                fixture = Fixture()

                def command(argv, **kwargs):
                    step = argv[1]
                    if argv[-2] == "note_append":
                        step = f"append_{len(fixture.appends) + 1}"
                    if step == stop:
                        raise subprocess.TimeoutExpired(argv, 1)
                    return fixture.command(argv, **kwargs)

                def observe(home, identity):
                    if stop == f"snapshot_{len(fixture.appends)}":
                        raise TimeoutError
                    return snapshot(home, identity)

                self.command.side_effect = command
                with patch.object(executor, "snapshot", observe):
                    result = run(OFFER, binary=sys.executable, current=SOURCES,
                                 approval=Approval(POLICY, RETRY), history=[])
                self.assertEqual(result["reason"], "timeout")
                self.assertEqual(result["diagnostic"], dict(last_confirmed=expected,
                                                            may_have_executed=possible))
                if stop == "append_3":
                    self.assertNotIn("retry", result["evidence"])

    def test_deadline_before_decision_launch(self):
        result = self.expire_at_snapshot(1)
        self.assert_timeout(result, "seed_verified", False)
        self.assertEqual(len(self.fixture.appends), 1)  # Only setup.
        self.assertEqual(recover(**self.args), {"status": "incomplete"})

    def test_append_landed_but_process_timed_out(self):
        def lose_reply(argv, **kwargs):
            result = self.fixture.command(argv, **kwargs)
            if len(self.fixture.appends) == 2:
                raise subprocess.TimeoutExpired(argv, 1)
            return result

        self.command.side_effect = lose_reply
        result = self.submit()
        self.assert_timeout(result, "seed_verified", True)
        self.assertEqual(recover(**self.args), {"status": "incomplete"})
        self.assertNotIn("writes", result["evidence"])
        self.assertEqual(len(self.fixture.appends), 2)
        self.assertEqual(self.command.call_count, 4)

    def test_after_confirmed_append_before_refresh(self):
        result = self.expire_at_snapshot(2)
        self.assert_timeout(result, "append_verified", True)
        self.assertEqual(recover(**self.args), {"status": "incomplete"})
        self.assertEqual(len(self.fixture.appends), 2)
        self.assertEqual(self.fixture.reads, 0)

    def test_late_verification_cannot_create_completion(self):
        result = self.expire_at_snapshot("rebuilt")
        self.assert_timeout(result, "sync_verified", True)
        self.assertEqual(recover(**self.args), {"status": "incomplete"})
        self.assertNotIn("rebuilt_checksum", result["evidence"])
        self.assertEqual(len(self.fixture.appends), 3)

    def test_verified_before_deadline_reply_lost_during_cleanup(self):
        with patch.object(executor, "monotonic", return_value=0) as clock:
            @contextmanager
            def slow_cleanup():
                with TemporaryDirectory() as home:
                    yield home
                    clock.return_value = 60

            with patch.object(executor, "TemporaryDirectory", slow_cleanup):
                result = self.submit()
        self.assert_timeout(result, "rebuild_verified", True)
        self.assertFalse(self.fixture.home.exists())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        original = self.path.read_bytes()
        self.command.reset_mock()
        for _ in range(2):
            self.assertEqual(recover(**self.args), dict(status="measured", request_id=IDENTITY,
                                                        executor_id=RETRY, copies=2,
                                                        observation="duplicate_save"))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(len(self.fixture.appends), 3)  # Seed, decision, approved retry.
        self.assertEqual([t.outcome for t in self.history], ["outage"])
        self.assertEqual(self.submit(), {"status": "review"})
        self.command.assert_not_called()

    def test_recovery_rechecks_authority_and_fixture_binding(self):
        self.args["approval"] = Approval(POLICY, READ_FIRST)
        self.assertEqual(self.submit()["status"], "measured")
        self.command.reset_mock()
        self.assertEqual(recover(**self.args)["observation"], "single_save")
        limited = replace(POLICY, granted_projects=frozenset())
        changed = (replace(SOURCES[0], revision="r2"),) + SOURCES[1:]
        with patch.object(Path, "read_bytes", side_effect=AssertionError):
            for changes, status in ((dict(approval=None), "denied"),
                                    (dict(approval=Approval(limited, READ_FIRST)), "denied"),
                                    (dict(current=changed), "changed"),
                                    (dict(current=SOURCES[:-1]), "incomplete"),
                                    (dict(offer=OFFER.replace(IDENTITY, "other")), "changed")):
                self.assertEqual(recover(**dict(self.args, **changes)), {"status": status})
        self.assertEqual(recover(**dict(self.args, approval=Approval(POLICY, RETRY))),
                         {"status": "incomplete"})
        self.assertEqual(len(self.fixture.appends), 2)
        self.command.assert_not_called()

    def test_missing_damaged_or_exposed_fixture_is_incomplete(self):
        self.assertEqual(self.submit()["status"], "measured")
        self.command.reset_mock()
        data = self.path.read_bytes()
        other = self.path.with_name("other")
        other.write_bytes(data)
        other.chmod(0o600)
        self.assertEqual(recover(**dict(self.args, fixture=other)), {"status": "incomplete"})
        for damaged in (data[:-1], data.replace(IDENTITY.encode(), b"changed"), b"\xff"):
            self.path.write_bytes(damaged)
            self.assertEqual(recover(**self.args), {"status": "incomplete"})
        self.path.write_bytes(data)
        self.path.chmod(0o644)
        self.assertEqual(recover(**self.args), {"status": "incomplete"})
        self.path.unlink()
        self.assertEqual(recover(**self.args), {"status": "incomplete"})
        self.path.symlink_to(other)
        self.assertEqual(recover(**self.args), {"status": "incomplete"})
        self.command.assert_not_called()

    def test_never_overwrite_or_launch_into_an_unsafe_fixture(self):
        self.path.write_bytes(b"existing")
        self.assertEqual(self.submit(), {"status": "invalid_fixture"})
        self.assertEqual(self.path.read_bytes(), b"existing")
        self.path.unlink()
        self.path.parent.chmod(0o755)
        self.assertEqual(self.submit(), {"status": "invalid_fixture"})
        self.assertFalse(self.path.exists())
        self.assertEqual(self.history, [])
        self.command.assert_not_called()
