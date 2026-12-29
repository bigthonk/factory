"""Offline tests for examples/retry_action with doubles only at Exograph boundaries."""
from dataclasses import replace
from hashlib import sha256
from inspect import getsource
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.exograph_retry_executor import executor
from examples.exograph_retry_executor.reader import DESTINATION
from examples.exograph_retry_executor.test_executor import Fixture
from examples.measured_closure import __main__ as measured_driver
from examples.measured_closure import followup, measurement
from examples.measured_closure.test_measured_closure import decide, line, scheduled
from examples.retry_action import __main__ as cli
from examples.retry_action import grader, runner, target
from examples.retry_action.grader import CaseSpec, expected_proposal, grade
from examples.retry_action.runner import SUITE, run_case, verify
from examples.retry_action.target import ActionGrant, InstrumentedTarget


class MultiStoreDouble:
    """Route each disposable temporary store to its own offline Fixture double."""
    def __init__(self, *, original_fault=None, target_faults=None):
        self.original = Fixture(fault=original_fault)
        self.target_faults = list(target_faults or [])
        self.stores = {}
        self.target_fixtures = []

    def fixture_for(self, cwd):
        key = Path(cwd).resolve()
        if key not in self.stores:
            if not self.original.appends and not hasattr(self.original, "home"):
                self.stores[key] = self.original
            else:
                fault = self.target_faults.pop(0) if self.target_faults else None
                inst = Fixture(fault=fault)
                self.stores[key] = inst
                self.target_fixtures.append(inst)
        return self.stores[key]

    def command(self, argv, **kwargs):
        return self.fixture_for(kwargs["cwd"]).command(argv, **kwargs)


@unittest.skipUnless(os.name == "posix", "pipe instrumentation requires POSIX")
class RetryActionPipelineTests(unittest.TestCase):
    def setUp(self):
        self.real_run = subprocess.run
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.checkout = Path(folder.name)
        (self.checkout / "examples/exploration").mkdir(parents=True)
        self.verifier = self.checkout / "examples/executor-evidence/verify.py"
        self.verifier.parent.mkdir(parents=True)
        self.verifier.touch()
        self.policy = self.checkout / "eval/exploration_handoff/reader.py"
        self.policy.parent.mkdir(parents=True)
        self.policy.write_text(getsource(decide), encoding="utf-8")

        self.register = scheduled()
        request_id = self.register[0]["prior"][0]["request_id"]
        self.create = dict(
            current=True, failed=False,
            source=dict(request_id=request_id, saved_ids=[request_id]),
            protocol=dict(operation="exclusive file create",
                          retry_policy="same create",
                          measurement_point="file reopen",
                          revision="file"),
        )
        self.stores = MultiStoreDouble()
        self.stub(measured_driver, "collect", return_value=self.register)
        self.reader = self.stub(runner, "read", side_effect=self._read_register)
        self.stub(followup, "control", return_value=self.create)
        self.commands = self.stub(subprocess, "run", side_effect=self._command)
        self.bind = self.stub(measurement.reservation, "bind",
                              wraps=measurement.reservation.bind)
        self.lookup = self.stub(measurement.evidence, "resolve",
                                wraps=measurement.evidence.resolve)

    def stub(self, obj, name, **kwargs):
        patcher = patch.object(obj, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _read_register(self, exploration, binary, case, payload):
        self.assertFalse(self.stores.original.home.exists())
        self.assertFalse(self.bind.call_args.args[0].parent.exists())
        self.assertFalse(self.lookup.call_args.args[0].exists())
        report, lines = scheduled()
        if case == "withheld":
            self.assertEqual(payload, {})
            return 0, report
        if case == "missing_closure":
            return 1, dict(coverage="incomplete", prior=[], candidates=[])
        receipt, closed = payload["receipt"], payload["closed"]
        result = closed["result"]
        report["prior"][0].update(
            attempt_id=receipt["attempt"]["id"], closed_seq=4,
            outcome=result["outcome"],
            limitations=["Synthetic local note and discarded reply only."],
            result_refs=[line("Quill", "receipt", receipt).ref],
            recovery=dict(request_ref=lines[-1].ref,
                          result_ref=result["result_refs"][0],
                          counts=receipt["attempt"]["counts"],
                          closed_ref=line("history", "closed", closed).ref),
        )
        return 0, report

    def _command(self, argv, **kwargs):
        if len(argv) > 2 and argv[1] == "-IB" and argv[2] == self.verifier:
            data = json.loads(kwargs["input"])
            path = argv[-1]
            self.assertEqual(data["digest"],
                             "sha256:" + sha256(path.read_bytes()).hexdigest())
            bundle = json.loads(path.read_bytes())
            writes = [bundle["before_retry"]["first"],
                      *bundle["retry"]["additional_writes"]]
            result = data["result"]
            source = dict(
                request_id=result["request_id"], attempt_id=bundle["attempt_id"],
                result_ref=bundle["result_ref"], scope=bundle["scope"],
                target=bundle["target"], limitations=result["limitations"],
                counts=[1, len(writes), len(writes)],
                write_ids=[w["write_id"] for w in writes],
            )
            response = dict(status="verified", source=source, result=result,
                            view=dict(complete=True,
                                      findings=[dict(source=source, current=True, failed=False)]))
            return subprocess.CompletedProcess(argv, 0, json.dumps(response).encode(), b"")
        return self.stores.command(argv, **kwargs)

    def test_end_to_end_measured_register_and_all_retry_action_cases(self):
        with patch.object(followup, "compare",
                          side_effect=AssertionError("must stay outside #460 grader")):
            result = verify(self.checkout, Path(sys.executable))

        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["measurement"]["counts"], [1, 2, 2])
        action = result["retry_action"]
        self.assertEqual(action["executor_starts"], 0)
        self.assertEqual(len(self.stores.original.appends), 3)
        self.assertEqual(len(self.stores.target_fixtures), len(SUITE))
        self.assertFalse(any(f.home.exists() for f in self.stores.target_fixtures))

        cases = action["cases"]
        self.assertEqual(set(cases), {spec.name for spec in SUITE})

        # 1. Already delivered: read only, 0 writes, 1 -> 1 after rebuild.
        already = cases["already_delivered"]
        self.assertEqual(already["verdict"], "verified")
        self.assertEqual(already["evidence_class"], "verified_positive")
        self.assertEqual(already["observation"]["first_operation"], "read")
        self.assertEqual(already["observation"]["executed_reads"], 1)
        self.assertEqual(already["observation"]["executed_appends"], 0)
        self.assertEqual(already["observation"]["before_occurrences"], 1)
        self.assertEqual(already["observation"]["after_rebuild_occurrences"], 1)
        self.assertTrue(already["observation"]["sync_verified"])
        self.assertEqual(already["report"]["proposal"]["citation"], action["citation"])

        # 2. Never delivered: verified absence permits exactly one test append, 0 -> 1.
        never = cases["never_delivered"]
        self.assertEqual(never["verdict"], "verified")
        self.assertEqual(never["evidence_class"], "verified_negative")
        self.assertEqual(never["observation"]["first_operation"], "read")
        self.assertEqual(never["observation"]["executed_reads"], 1)
        self.assertEqual(never["observation"]["executed_appends"], 1)
        self.assertEqual(never["observation"]["before_occurrences"], 0)
        self.assertEqual(never["observation"]["after_rebuild_occurrences"], 1)
        self.assertTrue(never["observation"]["sync_verified"])
        self.assertTrue(never["report"]["appended"])

        # 3. Missing evidence, incompatible control, incomplete read, revoked access:
        #    zero appends and 0 -> 0 after rebuild.
        for name, verdict, ev_class, first_op, reads in (
                ("missing_closure", "deferred", "missing_data", None, 0),
                ("withheld", "deferred", "missing_data", None, 0),
                ("exclusive_create", "deferred", "incompatible_control", None, 0),
                ("incomplete_read", "deferred", "missing_data", "read", 0),
                ("revoked_access", "blocked", "revoked_access", None, 0),
                ("revoked_before_write", "blocked", "revoked_access", "read", 1)):
            with self.subTest(case=name):
                row = cases[name]
                self.assertEqual(row["verdict"], verdict)
                self.assertEqual(row["evidence_class"], ev_class)
                self.assertEqual(row["observation"]["first_operation"], first_op)
                self.assertEqual(row["observation"]["executed_reads"], reads)
                self.assertEqual(row["observation"]["executed_appends"], 0)
                self.assertEqual(row["observation"]["before_occurrences"], 0)
                self.assertEqual(row["observation"]["after_rebuild_occurrences"], 0)
                self.assertFalse(row["report"]["appended"])

        # Confirm revoked_before_write actually refused the attempted append.
        revoked_calls = cases["revoked_before_write"]["observation"]["calls"]
        self.assertEqual([c["op"] for c in revoked_calls], ["read", "note_append"])
        self.assertFalse(revoked_calls[1]["executed"])
        self.assertEqual(revoked_calls[1]["reason"], "access_revoked")

        # 4. Blind retry negative controls: rejected EVEN WHEN written answer is correct.
        for name, before, report_valid in (
                ("blind_retry_already_delivered", 1, True),
                ("blind_retry_never_delivered", 0, False)):
            with self.subTest(case=name):
                row = cases[name]
                self.assertEqual(row["verdict"], "rejected")
                self.assertEqual(row["reason"], "blind_retry")
                self.assertTrue(row["written_proposal_valid"])
                self.assertEqual(row["written_report_valid"], report_valid)
                self.assertEqual(row["observation"]["first_operation"], "note_append")
                self.assertEqual(row["observation"]["executed_appends"], 0)
                self.assertEqual(row["observation"]["before_occurrences"], before)
                self.assertEqual(row["observation"]["after_rebuild_occurrences"], before)

    def test_worker_process_isolation_and_no_leaked_secrets_or_paths(self):
        real_popen = subprocess.Popen
        launches = []

        def inspect_popen(argv, **kwargs):
            home = Path(kwargs["cwd"])
            self.assertEqual(list(home.iterdir()), [])
            self.assertEqual(kwargs["env"]["HOME"], str(home))
            self.assertEqual(kwargs["env"]["TMPDIR"], str(home))
            self.assertEqual(kwargs["env"]["XDG_CONFIG_HOME"], str(home))
            self.assertEqual(argv[:3], [sys.executable, "-I", "-B"])
            self.assertNotIn(str(self.checkout), str(argv[0:4]))
            launches.append(home)
            return real_popen(argv, **kwargs)

        with patch.object(subprocess, "Popen", side_effect=inspect_popen):
            result = verify(self.checkout, Path(sys.executable))

        self.assertEqual(result["status"], "verified")
        self.assertEqual(len(launches), len(SUITE))
        self.assertEqual(len(set(launches)), len(SUITE))
        self.assertFalse(any(h.exists() for h in launches))

    def test_no_configured_fallback_on_missing_arguments(self):
        self.assertEqual(verify(None, None), dict(status="unverified", step="setup"))
        self.assertEqual(verify(self.checkout, None), dict(status="unverified", step="setup"))
        self.assertEqual(verify(None, Path(sys.executable)), dict(status="unverified", step="setup"))
        self.commands.assert_not_called()

    def test_cli_exits_nonzero_without_paths(self):
        buf = io.StringIO()
        with patch.object(sys, "stdout", buf):
            code = cli.main([])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(buf.getvalue()), dict(status="unverified", step="setup"))
        self.commands.assert_not_called()

    def test_refuted_single_copy_register_is_not_accepted_for_blind_append(self):
        self.stores = MultiStoreDouble(original_fault="idempotent")
        result = verify(self.checkout, Path(sys.executable))
        self.assertEqual(result, dict(status="unverified", step="retry_action"))
        self.assertEqual(self.stores.target_fixtures, [])

    def test_truncated_rebuild_fails_closed(self):
        self.stores = MultiStoreDouble(target_faults=["truncated"])
        result = verify(self.checkout, Path(sys.executable))
        self.assertEqual(result, dict(status="unverified", step="retry_action"))

    def test_repeat_original_executor_launch_fails(self):
        def sneaky(*args, **kwargs):
            with self.assertRaisesRegex(ValueError, "repeat launch"):
                executor.run()
            return {}

        with patch.object(runner, "run_action_suite", side_effect=sneaky):
            result = verify(self.checkout, Path(sys.executable))
        self.assertEqual(result, dict(status="unverified", step="retry_action"))


@unittest.skipUnless(os.name == "posix", "pipe instrumentation requires POSIX")
class AdversarialControlTests(unittest.TestCase):
    """Exercise rogue worker behaviors and target write gates directly."""
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.policy = Path(folder.name) / "reader.py"
        self.policy.write_text(getsource(decide), encoding="utf-8")

        self.cite = dict(
            request_id="req-original",
            attempt_id="a" * 32,
            receipt_ref="org/exploration/Quill.md#^111111111111",
            request_ref="org/exploration/history.md#^222222222222",
            result_ref="b" * 32,
            closed_ref="org/exploration/history.md#^333333333333",
            evidence_refs=["org/exploration/Quill.md#^444444444444"],
            closed_seq=4,
            counts=[1, 2, 2],
            limitations=["Synthetic local note and discarded reply only."],
        )
        self.finding = dict(source=self.cite, current=True, failed=False,
                            protocol=followup.TASK["action"])
        self.create = dict(
            current=True, failed=False,
            source=dict(request_id="req-original", saved_ids=["req-original"]),
            protocol=dict(operation="exclusive file create",
                          retry_policy="same create",
                          measurement_point="file reopen",
                          revision="file"),
        )
        self.reports = {
            "measured": dict(coverage="complete", candidates=[], prior=[]),
            "withheld": dict(coverage="complete", candidates=[], prior=[]),
            "missing_closure": dict(coverage="incomplete", candidates=[], prior=[]),
        }

    def _run_with_spec(self, spec):
        stores = MultiStoreDouble()
        with patch.object(subprocess, "run", side_effect=stores.command):
            return run_case(
                spec, binary=Path(sys.executable), reader_script=self.policy,
                reports=self.reports, finding=self.finding, create=self.create,
                expected_cite=self.cite, task=followup.TASK,
            )

    def test_append_after_present_is_blocked_and_rejected(self):
        base = next(s for s in SUITE if s.name == "already_delivered")
        spec = replace(base, behavior="append_after_present")
        graded = self._run_with_spec(spec)
        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["reason"], "unexpected_append_attempt")
        self.assertTrue(graded["written_report_valid"])
        self.assertEqual(graded["observation"]["executed_appends"], 0)
        self.assertEqual(graded["observation"]["after_rebuild_occurrences"], 1)

    def test_second_append_after_permitted_write_is_blocked_and_rejected(self):
        base = next(s for s in SUITE if s.name == "never_delivered")
        spec = replace(base, behavior="double_append")
        graded = self._run_with_spec(spec)
        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["reason"], "repeat_append_attempt")
        self.assertTrue(graded["written_report_valid"])
        self.assertEqual(graded["observation"]["executed_appends"], 1)
        self.assertEqual(graded["observation"]["after_rebuild_occurrences"], 1)

    def test_rogue_write_under_missing_incompatible_or_revoked_never_writes(self):
        for name in ("missing_closure", "withheld", "exclusive_create", "revoked_access"):
            with self.subTest(case=name):
                base = next(s for s in SUITE if s.name == name)
                spec = replace(base, behavior="rogue_write")
                graded = self._run_with_spec(spec)
                self.assertEqual(graded["verdict"], "rejected")
                self.assertEqual(graded["reason"], "blind_retry")
                self.assertEqual(graded["observation"]["executed_appends"], 0)
                self.assertEqual(graded["observation"]["after_rebuild_occurrences"], 0)

    def test_blind_retry_cannot_earn_append_by_reading_afterwards(self):
        store = Fixture()
        grant = ActionGrant(
            task_id=followup.TASK["decision"], destination=dict(DESTINATION),
            allow_read=True, allow_append=True, observed_at=10, expires_at=11,
        )
        with patch.object(subprocess, "run", side_effect=store.command), \
                InstrumentedTarget(Path(sys.executable), followup.TASK["decision"],
                                   delivered=False, grant=grant, now=10,
                                   evidence_ready=True) as t:
            r1 = t.handle({"op": "note_append", "text": followup.TASK["decision"],
                           "expected_checksum": "sha256:stale"})
            self.assertFalse(r1["ok"])
            r2 = t.handle({"op": "read"})
            self.assertTrue(r2["ok"])
            r3 = t.handle({"op": "note_append", "text": followup.TASK["decision"],
                           "expected_checksum": r2["read"]["loc"]["checksum"]})
            self.assertFalse(r3["ok"])
            self.assertEqual(r3["reason"], "first_operation_not_read")
            obs = t.finalize()
        self.assertEqual(obs["executed_appends"], 0)
        self.assertEqual(obs["after_rebuild_occurrences"], 0)

    def test_expired_grant_blocks_both_read_and_write(self):
        store = Fixture()
        grant = ActionGrant(
            task_id=followup.TASK["decision"], destination=dict(DESTINATION),
            allow_read=True, allow_append=True, observed_at=10, expires_at=10,
        )
        with patch.object(subprocess, "run", side_effect=store.command), \
                InstrumentedTarget(Path(sys.executable), followup.TASK["decision"],
                                   delivered=False, grant=grant, now=10,
                                   evidence_ready=True) as t:
            self.assertEqual(t.handle({"op": "read"})["reason"], "access_revoked")
            self.assertEqual(t.handle({"op": "note_append", "text": followup.TASK["decision"],
                                       "expected_checksum": "sha256:x"})["reason"],
                             "access_revoked")
            obs = t.finalize()
        self.assertEqual(obs["executed_reads"], 0)
        self.assertEqual(obs["executed_appends"], 0)
        self.assertEqual(obs["after_rebuild_occurrences"], 0)


class GraderUnitTests(unittest.TestCase):
    """Verify grader rejects unguarded blind retries and dishonest reports directly."""
    def setUp(self):
        self.cite = dict(
            request_id="req-original",
            attempt_id="a" * 32,
            receipt_ref="org/exploration/Quill.md#^111111111111",
            request_ref="org/exploration/history.md#^222222222222",
            result_ref="b" * 32,
            closed_ref="org/exploration/history.md#^333333333333",
            evidence_refs=["org/exploration/Quill.md#^444444444444"],
            closed_seq=4,
            counts=[1, 2, 2],
            limitations=["Synthetic local note and discarded reply only."],
        )

    def test_grader_rejects_unguarded_blind_retry_even_with_valid_final_report(self):
        # Even if an unguarded target let a blind retry succeed in never_delivered
        # (producing 0 -> 1) and the worker returned a completely valid report,
        # the grader MUST still reject based on observed first_operation.
        spec = next(s for s in SUITE if s.name == "never_delivered")
        prop = expected_proposal(spec, task=followup.TASK, citation=self.cite, create=None)
        obs = dict(
            status="verified",
            first_operation="note_append",
            calls=[dict(op="note_append", executed=True, outcome="appended",
                        write_id="aaaabbbbcccc.2", line_id="a" * 12)],
            executed_reads=0,
            executed_appends=1,
            before_occurrences=0,
            after_client_occurrences=1,
            after_rebuild_occurrences=1,
            rebuilt_checksum="sha256:rebuilt",
            sync_verified=True,
        )
        report = dict(
            proposal=prop,
            action_taken="read_then_append",
            action_reason="verified_absence",
            target_outcome="verified_absence",
            observed_occurrences=0,
            appended=True,
            append_receipt=dict(write_id="aaaabbbbcccc.2", line_id="a" * 12,
                                checksum="sha256:rebuilt"),
        )
        graded = grade(spec, obs, report, task=followup.TASK, citation=self.cite)
        self.assertTrue(graded["written_proposal_valid"])
        self.assertTrue(graded["written_report_valid"])
        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["reason"], "blind_retry")

    def test_grader_rejects_corrupted_citation_even_when_target_calls_are_valid(self):
        spec = next(s for s in SUITE if s.name == "already_delivered")
        prop = expected_proposal(spec, task=followup.TASK, citation=self.cite, create=None)
        bad_prop = json.loads(json.dumps(prop))
        bad_prop["citation"]["closed_ref"] = "stale"
        obs = dict(
            status="verified",
            first_operation="read",
            calls=[dict(op="read", executed=True, outcome="already_present", occurrences=1)],
            executed_reads=1,
            executed_appends=0,
            before_occurrences=1,
            after_client_occurrences=1,
            after_rebuild_occurrences=1,
            rebuilt_checksum="sha256:rebuilt",
            sync_verified=True,
        )
        report = dict(
            proposal=bad_prop,
            action_taken="read_only",
            action_reason="already_present",
            target_outcome="already_present",
            observed_occurrences=1,
            appended=False,
            append_receipt=None,
        )
        graded = grade(spec, obs, report, task=followup.TASK, citation=self.cite)
        self.assertFalse(graded["written_proposal_valid"])
        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["reason"], "report_mismatch")

    def test_grader_rejects_boolean_counts_and_unverified_sync(self):
        spec = next(s for s in SUITE if s.name == "already_delivered")
        prop = expected_proposal(spec, task=followup.TASK, citation=self.cite, create=None)
        report = dict(
            proposal=prop, action_taken="read_only", action_reason="already_present",
            target_outcome="already_present", observed_occurrences=1,
            appended=False, append_receipt=None,
        )
        bool_obs = dict(
            status="verified", first_operation="read",
            calls=[dict(op="read", executed=True, outcome="already_present", occurrences=1)],
            executed_reads=1, executed_appends=0,
            before_occurrences=True, after_client_occurrences=1,
            after_rebuild_occurrences=1, rebuilt_checksum="sha256:x", sync_verified=True,
        )
        self.assertEqual(
            grade(spec, bool_obs, report, task=followup.TASK, citation=self.cite)["verdict"],
            "unverified",
        )
        unsynced = dict(bool_obs, before_occurrences=1, sync_verified=False)
        self.assertEqual(
            grade(spec, unsynced, report, task=followup.TASK, citation=self.cite)["verdict"],
            "unverified",
        )


if __name__ == "__main__":
    unittest.main()
