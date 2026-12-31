"""Offline producer and fresh-reader trials for the public South fixture."""
from dataclasses import replace
from hashlib import sha256
from itertools import product
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.direct_replay.__main__ import ACCESS, APPROVAL, SAMPLES, SOUTH
from experiments.direct_replay.adapter import Survey, execute, initialize, recover, resolve
from integrations.exograph.direct_replay_export.evidence import export, verify


MODULE = "integrations.exograph.direct_replay_export"
DIRECT = "experiments.direct_replay"
INCOMPLETE = {"status": "incomplete"}
WITHHELD = {"status": "withheld"}


def setUpModule():
    unittest.addModuleCleanup(os.umask, os.umask(0o077))


def cli(home, module, *args, stdin="", code=0):
    env = dict(os.environ, HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run([sys.executable, "-m", module, *args], env=env, input=stdin,
                            text=True, capture_output=True)
    if result.returncode != code:
        raise AssertionError((result.returncode, result.stdout, result.stderr))
    return result.stdout


class FreshReader(unittest.TestCase):
    def test_verify_after_producer_cleanup(self):
        for case, east, west, tank, expected in (
                ("both-pass", "pass", "pass", "pass", "supported"),
                ("both-fail", "fail", "fail", "pass", "refuted"),
                ("split", "fail", "pass", "pass", None),
                ("control", "pass", "pass", "fail", None)):
            with self.subTest(case=case), TemporaryDirectory() as directory:
                with TemporaryDirectory() as producer:
                    ledger = Path(producer) / "survey"
                    cli(producer, DIRECT, ledger, "init")
                    original = json.loads(cli(producer, DIRECT, ledger, case))
                    self.assertEqual(original.pop("starts"), 1)
                    saved = ledger.read_bytes()
                    receipt = cli(producer, MODULE, "export", ledger, directory)
                    self.assertEqual(ledger.read_bytes(), saved)
                self.assertFalse(Path(producer).exists())
                with TemporaryDirectory() as reader:
                    checked = json.loads(cli(reader, MODULE, "verify", directory, stdin=receipt))
                    self.assertEqual(checked, original)
                    self.assertEqual(checked["observation"], dict(east=east, west=west, tank=tank))
                    if expected:
                        self.assertEqual(checked["result"]["outcome"], expected)
                    else:
                        self.assertEqual(checked["status"], "open")
                        self.assertNotIn("result", checked)
                    for bad in ("", "x" * 4097, '{"sha256":"x","sha256":"y"}'):
                        self.assertEqual(json.loads(cli(reader, MODULE, "verify", directory,
                                                        stdin=bad, code=1)), INCOMPLETE)
                    path, = Path(directory).iterdir()
                    path.write_bytes(path.read_bytes()[:-1])
                    self.assertEqual(json.loads(cli(reader, MODULE, "verify", directory,
                                                    stdin=receipt, code=1)), INCOMPLETE)

    def test_no_export_from_unresolved_debit(self):
        for case in ("missing", "lost", "damaged"):
            with self.subTest(case=case), TemporaryDirectory() as directory, \
                    TemporaryDirectory() as home:
                ledger = Path(home) / "survey"
                initialize(ledger)
                cli(home, DIRECT, ledger, "both-pass" if case == "damaged" else case)
                if case == "damaged":
                    ledger.write_bytes(ledger.read_bytes()[:-1])
                saved = ledger.read_bytes()
                response = json.loads(cli(home, MODULE, "export", ledger, directory, code=1))
                self.assertEqual(response, dict(status="unresolved", request_id=APPROVAL.request_id,
                                                attempt_id=APPROVAL.attempt_id))
                self.assertEqual(export(ledger, directory, SOUTH, "e8429c3f86956c9ee1a043fbb20bf725",
                                        approval=APPROVAL, current=ACCESS, now=10), INCOMPLETE)
                self.assertEqual(ledger.read_bytes(), saved)
                self.assertEqual(list(Path(directory).iterdir()), [])


class ExportTests(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, HOME=home.name, PYTHONDONTWRITEBYTECODE="1")
        env.start()
        self.addCleanup(env.stop)
        self.root = Path(home.name)
        self.directory = self.root / "evidence"
        self.directory.mkdir(mode=0o700)
        self.ledger = self.root / "survey"
        initialize(self.ledger)
        self.grant = dict(approval=APPROVAL, current=ACCESS, now=10)
        report = execute(self.ledger, SOUTH, instrument=Survey(SAMPLES), **self.grant)
        self.ref, = report["result"]["result_refs"]
        self.path = self.directory / (self.ref + ".json")

    def save(self):
        receipt = export(self.ledger, self.directory, SOUTH, self.ref, **self.grant)
        self.assertEqual(receipt["status"], "exported")
        return receipt

    def test_only_selected_evidence_and_separate_receipt(self):
        previous = os.umask(0o200)
        try:
            receipt = self.save()
        finally:
            os.umask(previous)
        self.assertEqual(list(self.directory.iterdir()), [self.path])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        data = self.path.read_bytes()
        self.assertEqual(sha256(data).hexdigest(), receipt["sha256"])
        self.assertEqual(receipt["result_ref"], self.ref)
        self.assertNotIn(APPROVAL.recipient, data.decode() + json.dumps(receipt))
        artifact = json.loads(data)
        self.assertEqual(set(artifact), {"version", "request_sha256", "request_id", "attempt_id",
                                         "result_ref", "scope", "inputs", "observation",
                                         "limitations"})
        self.assertEqual(artifact["inputs"]["tank"], "unchanged")
        self.assertEqual(artifact["scope"]["max_cost"], 2)
        self.assertEqual(artifact["request_sha256"], sha256(SOUTH.encode()).hexdigest())
        self.assertEqual(verify(self.directory, SOUTH, receipt, **self.grant),
                         resolve(self.ledger, self.ref, **self.grant))
        self.assertEqual(export(self.ledger, self.directory, SOUTH, self.ref, **self.grant),
                         INCOMPLETE)
        self.assertEqual(self.path.read_bytes(), data)

    def test_directory_sync_failure_returns_no_receipt(self):
        with patch("os.fsync", side_effect=[None, OSError()]) as sync:
            self.assertEqual(export(self.ledger, self.directory, SOUTH, self.ref, **self.grant),
                             INCOMPLETE)
        self.assertEqual(sync.call_count, 2)
        self.assertTrue(self.path.exists())

    def test_all_combinations_match_original_reference_and_readings(self):
        for index, values in enumerate(product(("pass", "fail"), repeat=3)):
            ledger = self.root / str(index)
            initialize(ledger)
            raw = dict(zip(("east", "west", "tank"), values))
            survey = Survey({key: raw[key[0]] for key in SAMPLES})
            execute(ledger, SOUTH, instrument=survey, **self.grant)
            report = recover(ledger, SOUTH, **self.grant)
            ref = report["result"]["result_refs"][0] if "result" in report else report["result_ref"]
            receipt = export(ledger, self.directory, SOUTH, ref, **self.grant)
            ledger.unlink()
            self.assertEqual(verify(self.directory, SOUTH, receipt, **self.grant),
                             dict(report, observation=raw))
            self.assertEqual(survey.starts, 1)

    def test_authority_checked_before_storage(self):
        receipt = self.save()
        stale = replace(ACCESS.readable[-1], revision="changed")
        for change in (dict(current=None), dict(approval=None), dict(now=11),
                       dict(current=replace(ACCESS, expires_at=10)),
                       dict(current=replace(ACCESS, granted_projects=frozenset({"Harbour"}))),
                       dict(current=replace(ACCESS, readable=ACCESS.readable[:-1] + (stale,))),
                       dict(current=replace(ACCESS, recipient="another")),
                       dict(current=replace(ACCESS, attempt_id="b" * 32)),
                       dict(approval=replace(APPROVAL, human_approved=False)),
                       dict(approval=replace(APPROVAL, expires_at=10)),
                       dict(approval=replace(APPROVAL, max_attempts=True))):
            grant = dict(self.grant, **change)
            with self.subTest(change=change), patch.object(Path, "lstat", side_effect=AssertionError):
                self.assertEqual(export(self.ledger, self.directory, SOUTH, self.ref, **grant),
                                 WITHHELD)
                self.assertEqual(verify(self.directory, SOUTH, receipt, **grant), WITHHELD)
        for text in (SOUTH.strip(), SOUTH.replace("unchanged", "changed")):
            self.assertEqual(export(self.ledger, self.directory, text, self.ref, **self.grant),
                             WITHHELD)
            self.assertEqual(verify(self.directory, text, receipt, **self.grant), WITHHELD)

    def test_matching_grants_for_different_approval_still_denied(self):
        receipt = self.save()
        for changes in (dict(recipient="other"), dict(attempt_id="b" * 32), dict(expires_at=21)):
            other = replace(APPROVAL, **changes)
            access = replace(ACCESS, recipient=other.recipient, attempt_id=other.attempt_id)
            grant = dict(approval=other, current=access, now=10)
            self.assertEqual(export(self.ledger, self.directory, SOUTH, self.ref, **grant), WITHHELD)
            with patch.object(Path, "lstat", side_effect=AssertionError):
                self.assertEqual(verify(self.directory, SOUTH, receipt, **grant), WITHHELD)

    def test_two_real_attempts_are_not_interchangeable(self):
        receipt = self.save()
        other = self.root / "second"
        initialize(other)
        grant = dict(approval=replace(APPROVAL, attempt_id="b" * 32),
                     current=replace(ACCESS, attempt_id="b" * 32), now=10)
        report = execute(other, SOUTH, instrument=Survey(SAMPLES), **grant)
        ref, = report["result"]["result_refs"]
        second = export(other, self.directory, SOUTH, ref, **grant)
        self.assertNotEqual(self.ref, ref)
        self.assertEqual(verify(self.directory, SOUTH, second, **grant)["result"], report["result"])
        self.assertEqual(verify(self.directory, SOUTH, second, **self.grant), WITHHELD)
        self.path.write_bytes((self.directory / (ref + ".json")).read_bytes())
        self.assertEqual(verify(self.directory, SOUTH, receipt, **self.grant), INCOMPLETE)
        altered = dict(second, approval_sha256=receipt["approval_sha256"])
        self.assertEqual(verify(self.directory, SOUTH, altered, **self.grant), INCOMPLETE)

    def test_reject_edits_even_with_updated_file_checksum(self):
        receipt = self.save()
        original = json.loads(self.path.read_bytes())
        raw = original["observation"]
        for change in (dict(inputs=dict(original["inputs"], tank="changed")),
                       dict(observation=dict(raw, tank="fail")),
                       dict(observation=dict(raw, east="fail", west="fail")),
                       dict(observation=dict(east="pass", west="pass")),
                       dict(observation=dict(raw, tank=None)), dict(observation=dict(raw, extra=1)),
                       dict(scope=dict(original["scope"], max_attempts=True)),
                       dict(request_sha256="0" * 64), dict(attempt_id="b" * 32),
                       dict(result_ref="b" * 32), dict(limitations=[]), dict(outcome="refuted")):
            with self.subTest(change=change):
                data = (json.dumps(dict(original, **change), sort_keys=True,
                                   separators=(",", ":")) + "\n").encode()
                self.path.write_bytes(data)
                for proof in (receipt, dict(receipt, sha256=sha256(data).hexdigest())):
                    self.assertEqual(verify(self.directory, SOUTH, proof, **self.grant), INCOMPLETE)

    def test_wrong_ref_missing_or_invalid_receipt(self):
        self.assertEqual(export(self.ledger, self.directory, SOUTH, "b" * 32, **self.grant),
                         INCOMPLETE)
        receipt = self.save()
        for invalid in (None, {}, [], dict(receipt, status="unresolved"),
                        dict(receipt, result_ref="../survey"), dict(receipt, sha256="0" * 64)):
            self.assertEqual(verify(self.directory, SOUTH, invalid, **self.grant), INCOMPLETE)
        self.path.unlink()
        self.assertEqual(verify(self.directory, SOUTH, receipt, **self.grant), INCOMPLETE)

    def test_reject_unsafe_storage(self):
        self.directory.chmod(0o755)
        self.assertEqual(export(self.ledger, self.directory, SOUTH, self.ref, **self.grant),
                         INCOMPLETE)
        self.directory.chmod(0o700)
        receipt = self.save()
        self.directory.chmod(0o755)
        self.assertEqual(verify(self.directory, SOUTH, receipt, **self.grant), INCOMPLETE)
        self.directory.chmod(0o700)
        self.path.chmod(0o644)
        self.assertEqual(verify(self.directory, SOUTH, receipt, **self.grant), INCOMPLETE)
        self.path.chmod(0o600)
        other = self.root / "other"
        os.link(self.path, other)
        self.assertEqual(verify(self.directory, SOUTH, receipt, **self.grant), INCOMPLETE)
        self.path.unlink()
        self.path.symlink_to(other)
        self.assertEqual(verify(self.directory, SOUTH, receipt, **self.grant), INCOMPLETE)
        self.assertEqual(export(self.ledger, self.directory, SOUTH, self.ref, **self.grant),
                         INCOMPLETE)
