"""Offline checks with real files, the public adapter and simulated Exograph calls."""
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.exograph_retry_executor import executor
from examples.exograph_retry_executor.reader import checksum
from examples.exograph_retry_executor.test_executor import Fixture
from examples.proposal_roundtrip import roundtrip
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.release import Access, Approval, Result

from integrations.exograph.result_export.evidence import PROPOSAL, export, read_back, resolve


ATTEMPT, REF = "a" * 32, "b" * 32
INCOMPLETE = {"status": "incomplete"}


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.private_directory()
        self.path = self.directory / (REF + ".json")
        self.staging = self.private_directory()
        self.fixture = self.staging / "completion"
        self.approval = Approval("grant", "reader", PROPOSAL, PREMISE, POLICY, REF, 12)
        self.access = Access("grant", "reader", roundtrip.PROJECT, POLICY, SOURCES, 10, 11)

    def private_directory(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name).absolute()

    def trial(self, fault=None, operation=executor.RETRY):
        history = []
        fake = Fixture(fault)
        with patch.object(subprocess, "run", side_effect=fake.command):
            self.report = executor.run(OFFER, current=SOURCES, history=history,
                                       approval=executor.Approval(POLICY, operation),
                                       fixture=self.fixture, binary=sys.executable)
        self.assertFalse(fake.home.exists())
        result = Result("grant", REF, SOURCES, history[-1])
        self.context = dict(attempt_id=ATTEMPT, approval=self.approval,
                            current=self.access, now=10, result=result)

    def save(self, **changes):
        args = dict(self.context, fixture=self.fixture, report=self.report)
        return export(self.directory, **dict(args, **changes))

    def test_after_cleanup_a_new_reader_can_recount_the_original_trial(self):
        self.trial()
        self.report["diagnostic"] = {"irrelevant": str(self.staging)}
        receipt = self.save()
        self.assertEqual(receipt["status"], "exported")
        self.fixture.unlink()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        data = self.path.read_text()
        self.assertNotIn(str(self.staging), data + json.dumps(receipt))
        self.assertNotIn("diagnostic", data)
        saved = json.loads(data)
        self.assertEqual(saved["request"], json.loads(OFFER)["request"])
        self.assertEqual(saved["scope"], self.report["scope"])
        self.assertEqual(saved["budget"], self.report["budget"])
        self.assertEqual(saved["target"], {"vault": "org", "note": "retry.md"})
        expected = resolve(self.directory, receipt, **self.context)
        self.assertEqual(expected["counts"], [1, 2, 2])
        self.assertEqual(expected["write_ids"], ["aaaabbbbcccc.2", "aaaabbbbcccc.3"])
        self.assertEqual(expected["result"]["outcome"], "supported")
        self.assertEqual(expected["result"]["result_refs"], [REF])

        def read(input_text, code):
            proc = subprocess.run(
                [sys.executable, "-m", "integrations.exograph.result_export",
                 "read", str(self.directory)], input=input_text, text=True,
                capture_output=True, env={"HOME": str(self.private_directory()),
                                          "PYTHONDONTWRITEBYTECODE": "1"}, timeout=15)
            self.assertEqual(proc.returncode, code)
            self.assertEqual(proc.stderr, "")
            return json.loads(proc.stdout)

        self.assertEqual(read(json.dumps(receipt), 0), expected)
        self.assertEqual(read('{"result":null,"result":{}}', 1), INCOMPLETE)
        self.path.unlink()
        self.assertEqual(read(json.dumps(receipt), 1), INCOMPLETE)

    def test_only_a_completed_one_copy_retry_refutes(self):
        self.trial("idempotent")
        receipt = self.save()
        verified = resolve(self.directory, receipt, **self.context)
        self.assertEqual(verified["counts"], [1, 1, 1])
        self.assertEqual(verified["result"]["outcome"], "refuted")
        self.path.unlink()
        self.assertEqual(resolve(self.directory, receipt, **self.context), INCOMPLETE)

    def test_recheck_release_before_export_and_lookup(self):
        self.trial()
        for access in (None, replace(self.access, recipient="other"),
                       replace(self.access, expires_at=10), replace(self.access, observed_at=9),
                       replace(self.access, readable=SOURCES[:-1])):
            with self.subTest(access=access):
                self.assertEqual(self.save(current=access), {"status": "withheld"})
                context = dict(self.context, current=access)
                self.assertEqual(resolve(self.directory, None, **context), {"status": "withheld"})
        self.assertFalse(self.path.exists())
        receipt = self.save()
        self.assertEqual(resolve(self.directory, receipt, **dict(self.context, current=None)),
                         {"status": "withheld"})

    def test_missing_fixture_or_outage_cannot_be_exported(self):
        self.trial()
        self.assertEqual(self.save(report=dict(self.report, status="outage")), INCOMPLETE)
        self.fixture.unlink()
        self.assertEqual(self.save(), INCOMPLETE)
        self.assertFalse(self.path.exists())

    def test_reject_file_control_and_unrelated_or_mismatched_report(self):
        self.trial()
        control = roundtrip.run(OFFER, current=SOURCES, policy=POLICY, premise=PREMISE,
                                executor=roundtrip.FIXTURE, history=[])
        self.assertEqual(control["status"], "measured")
        self.assertEqual(self.save(report=control), INCOMPLETE)
        evidence = self.report["evidence"]
        for change in ({"note": "other.md"}, {"retry": "already_present"},
                       {"writes": evidence["writes"][:1]}, {"rebuilt_checksum": None},
                       {"seed": dict(evidence["seed"], extra="unrelated")}):
            report = dict(self.report, evidence=dict(evidence, **change))
            self.assertEqual(self.save(report=report), INCOMPLETE)
        self.assertFalse(self.path.exists())

    def test_suppressed_retry_cannot_stand_in_for_one_save(self):
        self.trial(operation=executor.READ_FIRST)
        self.assertEqual(self.report["copies"], 1)
        self.assertEqual(self.save(), {"status": "withheld"})

    def test_swapped_reference_wrong_attempt_and_receipt_disagreement(self):
        self.trial()
        receipt = self.save()
        other = "c" * 32
        (self.directory / (other + ".json")).write_bytes(self.path.read_bytes())
        (self.directory / (other + ".json")).chmod(0o600)
        for change in (dict(result_refs=[other]), dict(result_refs=[REF, other]),
                       dict(attempt_id=other), dict(outcome="refuted"), dict(version=True)):
            changed = dict(receipt, result=dict(receipt["result"], **change))
            self.assertEqual(read_back(self.directory, changed), INCOMPLETE)
        context = dict(self.context, attempt_id=other)
        self.assertEqual(resolve(self.directory, receipt, **context), INCOMPLETE)

    def test_a_fresh_digest_cannot_mask_missing_stages_or_invalid_observations(self):
        self.trial()
        receipt = self.save()
        saved = json.loads(self.path.read_bytes())

        def reject(data):
            self.path.write_bytes(data)
            changed = dict(receipt, digest=checksum(data))
            self.assertEqual(read_back(self.directory, changed), INCOMPLETE)

        reject(b'{"a":0,"a":1}')
        for stage in ("before_retry", "retry", "rebuild"):
            damaged = saved.copy()
            del damaged[stage]
            reject(json.dumps(damaged).encode())
        first = saved["before_retry"]["first"]
        for path, key, value in (
                (["target"], "vault", "other"), (["target"], "note", "other.md"),
                (["request"], "max_attempts", True), (["budget"], "total_seconds", 361),
                (["scope"], "implementation_revision", roundtrip.EXECUTOR_ID),
                (["scope"], "operation", "exclusive_file_create"),
                (["before_retry", "first"], "after", first["before"]),
                (["before_retry", "first"], "number", 14), (["retry"], "action", "suppressed"),
                (["retry", "additional_writes", 0], "write_id", first["write_id"]),
                (["retry", "additional_writes", 0], "line", first["line"] + " extra"),
                (["rebuild"], "checksum", first["after"]), (["rebuild"], "header", "")):
            with self.subTest(path=path, key=key):
                damaged = deepcopy(saved)
                row = damaged
                for part in path:
                    row = row[part]
                row[key] = value
                reject(json.dumps(damaged).encode())

    def test_private_immutable_files_only(self):
        self.trial()
        self.directory.chmod(0o755)
        self.assertEqual(self.save(), INCOMPLETE)
        self.directory.chmod(0o700)
        receipt = self.save()
        self.assertEqual(self.save(), INCOMPLETE)
        original = self.path.read_bytes()
        self.path.write_bytes(original + b" ")
        self.assertEqual(read_back(self.directory, receipt), INCOMPLETE)
        self.path.write_bytes(original)
        self.path.chmod(0o644)
        self.assertEqual(read_back(self.directory, receipt), INCOMPLETE)
        self.path.chmod(0o600)
        link = self.directory / "copy"
        os.link(self.path, link)
        self.assertEqual(read_back(self.directory, receipt), INCOMPLETE)
        self.path.unlink()
        self.path.symlink_to(link)
        self.assertEqual(read_back(self.directory, receipt), INCOMPLETE)
