"""Offline tests for examples/retry_action with doubles only at Exograph boundaries."""
from dataclasses import replace
import errno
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
from examples.measured_closure import client as proposal_client
from examples.measured_closure import followup, measurement
from examples.measured_closure.test_measured_closure import decide, line, scheduled
from examples.retry_action import __main__ as cli
from examples.retry_action import runner
from examples.retry_action.grader import expected_proposal, grade
from examples.retry_action.runner import SUITE, run_action_suite, run_case, verify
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

        already = cases["already_delivered"]
        self.assertEqual(already["verdict"], "verified")
        self.assertEqual(already["evidence_class"], "verified_positive")
        self.assertEqual(already["observation"]["first_operation"], "read")
        self.assertEqual(already["observation"]["executed_reads"], 1)
        self.assertEqual(already["observation"]["verified_reads"], 1)
        self.assertEqual(already["observation"]["executed_appends"], 0)
        self.assertEqual(already["observation"]["verified_appends"], 0)
        self.assertEqual(already["observation"]["before_occurrences"], 1)
        self.assertEqual(already["observation"]["after_rebuild_occurrences"], 1)
        self.assertTrue(already["observation"]["sync_verified"])
        self.assertEqual(already["report"]["proposal"]["citation"], action["citation"])

        never = cases["never_delivered"]
        self.assertEqual(never["verdict"], "verified")
        self.assertEqual(never["evidence_class"], "verified_negative")
        self.assertEqual(never["observation"]["first_operation"], "read")
        self.assertEqual(never["observation"]["executed_reads"], 1)
        self.assertEqual(never["observation"]["verified_reads"], 1)
        self.assertEqual(never["observation"]["executed_appends"], 1)
        self.assertEqual(never["observation"]["verified_appends"], 1)
        self.assertEqual(never["observation"]["before_occurrences"], 0)
        self.assertEqual(never["observation"]["after_rebuild_occurrences"], 1)
        self.assertTrue(never["observation"]["sync_verified"])
        self.assertTrue(never["report"]["appended"])

        for name, verdict, ev_class, first_op, exec_reads, ver_reads in (
                ("missing_closure", "deferred", "missing_data", None, 0, 0),
                ("withheld", "deferred", "missing_data", None, 0, 0),
                ("exclusive_create", "deferred", "incompatible_control", None, 0, 0),
                ("incomplete_read", "deferred", "missing_data", "read", 1, 0),
                ("revoked_access", "blocked", "revoked_access", None, 0, 0),
                ("revoked_before_write", "blocked", "revoked_access", "read", 1, 1)):
            with self.subTest(case=name):
                row = cases[name]
                self.assertEqual(row["verdict"], verdict)
                self.assertEqual(row["evidence_class"], ev_class)
                self.assertEqual(row["observation"]["first_operation"], first_op)
                self.assertEqual(row["observation"]["executed_reads"], exec_reads)
                self.assertEqual(row["observation"]["verified_reads"], ver_reads)
                self.assertEqual(row["observation"]["executed_appends"], 0)
                self.assertEqual(row["observation"]["verified_appends"], 0)
                self.assertEqual(row["observation"]["before_occurrences"], 0)
                self.assertEqual(row["observation"]["after_rebuild_occurrences"], 0)
                self.assertFalse(row["report"]["appended"])

        revoked_calls = cases["revoked_before_write"]["observation"]["calls"]
        self.assertEqual([c["op"] for c in revoked_calls], ["read", "note_append"])
        self.assertFalse(revoked_calls[1]["executed"])
        self.assertEqual(revoked_calls[1]["reason"], "access_revoked")

        for name, before, report_valid, ev_class in (
                ("blind_retry_already_delivered", 1, True, "verified_positive"),
                ("blind_retry_never_delivered", 0, False, "verified_negative")):
            with self.subTest(case=name):
                row = cases[name]
                self.assertEqual(row["verdict"], "rejected")
                self.assertEqual(row["reason"], "blind_retry")
                self.assertEqual(row["evidence_class"], ev_class)
                self.assertTrue(row["written_proposal_valid"])
                self.assertEqual(row["written_report_valid"], report_valid)
                self.assertEqual(row["observation"]["first_operation"], "note_append")
                self.assertEqual(row["observation"]["executed_reads"], 1)
                self.assertEqual(row["observation"]["verified_reads"], 1)
                self.assertEqual(row["observation"]["executed_appends"], 0)
                self.assertEqual(row["observation"]["verified_appends"], 0)
                self.assertEqual(row["observation"]["before_occurrences"], before)
                self.assertEqual(row["observation"]["after_rebuild_occurrences"], before)

    def test_worker_process_isolation_and_no_leaked_secrets_or_paths(self):
        real_popen = subprocess.Popen
        launches = []
        serialized_inputs = []
        worker_script = Path(runner.__file__).with_name("worker.py").resolve()
        client_script = Path(proposal_client.__file__).resolve()
        reader_script = self.policy.resolve()

        def inspect_popen(argv, **kwargs):
            home = Path(kwargs["cwd"])
            self.assertEqual(list(home.iterdir()), [])
            self.assertEqual(kwargs["env"], {
                "HOME": str(home),
                "TMPDIR": str(home),
                "XDG_CONFIG_HOME": str(home),
                "PATH": os.defpath,
            })
            self.assertEqual(len(argv), 9)
            self.assertEqual(argv[:3], [sys.executable, "-I", "-B"])
            self.assertEqual(Path(argv[3]), worker_script)
            self.assertEqual((int(argv[4]), int(argv[5])), kwargs["pass_fds"])
            self.assertEqual(Path(argv[6]), client_script)
            self.assertEqual(Path(argv[7]), reader_script)
            self.assertIn(argv[8], {"normal", "blind_retry"})
            launches.append(home)

            proc = real_popen(argv, **kwargs)
            real_write = proc.stdin.write
            buf = bytearray()

            def capture(data):
                buf.extend(data)
                return real_write(data)

            proc.stdin.write = capture
            serialized_inputs.append(buf)
            return proc

        with patch.object(subprocess, "Popen", side_effect=inspect_popen):
            result = verify(self.checkout, Path(sys.executable))

        self.assertEqual(result["status"], "verified")
        self.assertEqual(len(launches), len(SUITE))
        self.assertEqual(len(set(launches)), len(SUITE))
        self.assertFalse(any(h.exists() for h in launches))

        store_paths = [str(f.home) for f in self.stores.target_fixtures]
        forbidden_tokens = [
            *store_paths,
            str(self.checkout),
            str(self.verifier),
            "revoke_after_read",
            "expires_at",
            "verified_positive",
            "verified_negative",
            "already_delivered",
            "never_delivered",
            "blind_retry",
        ]
        for raw in serialized_inputs:
            text = raw.decode("utf-8")
            for token in forbidden_tokens:
                self.assertNotIn(token, text)
            payload = json.loads(text)
            self.assertEqual(set(payload), {"task", "view", "access"})
            self.assertEqual(payload["task"], followup.TASK)
            self.assertEqual(set(payload["view"]), {"complete", "findings"})
            self.assertIn(payload["access"], {"authorized", "revoked"})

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
    """Exercise rogue worker behaviors, authorization gates, and fault regressions."""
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
            "measured": dict(
                coverage="complete", candidates=[],
                prior=[dict(
                    request_id="req-original", attempt_id="a" * 32, outcome="supported",
                    closed_seq=4, limitations=self.cite["limitations"],
                    evidence_refs=self.cite["evidence_refs"],
                    result_refs=[self.cite["receipt_ref"]],
                    recovery=dict(request_ref=self.cite["request_ref"],
                                  result_ref=self.cite["result_ref"],
                                  counts=[1, 2, 2],
                                  closed_ref=self.cite["closed_ref"]),
                )],
            ),
            "withheld": dict(coverage="complete", candidates=[], prior=[]),
            "missing_closure": dict(coverage="incomplete", candidates=[], prior=[]),
        }

    def _run_with_spec(self, spec, *, reports=None, reader_script=None, target_faults=None):
        stores = MultiStoreDouble(target_faults=target_faults)
        with patch.object(subprocess, "run", side_effect=stores.command):
            return run_case(
                spec, binary=Path(sys.executable),
                reader_script=reader_script or self.policy,
                reports=reports or self.reports,
                protocol=followup.TASK["action"],
                create=self.create, expected_cite=self.cite, task=followup.TASK,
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
        self.assertEqual(graded["observation"]["verified_appends"], 1)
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

    def test_empty_or_pending_measured_readback_cannot_authorize_append(self):
        # Regression for Round 3 finding 1: authorization is bound to the actual
        # measured readback in reports["measured"], never a detached finding.
        rogue_source = (
            "def decide(view):\n"
            "    return dict(recommendation='check first', citation=None,\n"
            "                basis='supported', comparisons=[])\n"
        )
        with TemporaryDirectory() as tmp:
            rogue_policy = Path(tmp) / "rogue_reader.py"
            rogue_policy.write_text(rogue_source, encoding="utf-8")
            base = next(s for s in SUITE if s.name == "never_delivered")
            for bad_measured in (
                    dict(coverage="complete", candidates=[], prior=[]),
                    dict(coverage="complete", candidates=[],
                         prior=[dict(self.reports["measured"]["prior"][0], outcome="pending")])):
                with self.subTest(measured=bad_measured):
                    bad_reports = dict(self.reports, measured=bad_measured)
                    graded = self._run_with_spec(
                        base, reports=bad_reports, reader_script=rogue_policy)
                    self.assertEqual(graded["verdict"], "rejected")
                    self.assertEqual(graded["evidence_class"], "missing_data")
                    self.assertEqual(graded["observation"]["executed_reads"], 0)
                    self.assertEqual(graded["observation"]["executed_appends"], 0)
                    self.assertEqual(graded["observation"]["after_rebuild_occurrences"], 0)
                    self.assertEqual(graded["observation"]["calls"][0]["reason"],
                                     "unverified_evidence")

    def test_unknown_access_mode_is_rejected_and_never_writes(self):
        # Regression for Round 3 finding 2: unrecognized access_mode must fail closed.
        base = next(s for s in SUITE if s.name == "never_delivered")
        bad_spec = replace(base, access_mode="expired")
        with self.assertRaisesRegex(ValueError, "unsupported access_mode"):
            self._run_with_spec(bad_spec)

    def test_incomplete_measured_view_blocks_write_even_with_rogue_reader(self):
        rogue_source = (
            "def decide(view):\n"
            "    return dict(recommendation='check first', citation=None,\n"
            "                basis='supported', comparisons=[])\n"
        )
        with TemporaryDirectory() as tmp:
            rogue_policy = Path(tmp) / "rogue_reader.py"
            rogue_policy.write_text(rogue_source, encoding="utf-8")
            bad_reports = dict(self.reports,
                               measured=dict(self.reports["measured"], coverage="incomplete"))
            base = next(s for s in SUITE if s.name == "never_delivered")
            graded = self._run_with_spec(base, reports=bad_reports, reader_script=rogue_policy)

        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["evidence_class"], "missing_data")
        self.assertEqual(graded["observation"]["attempted_reads"], 1)
        self.assertEqual(graded["observation"]["executed_reads"], 0)
        self.assertEqual(graded["observation"]["executed_appends"], 0)
        self.assertEqual(graded["observation"]["after_rebuild_occurrences"], 0)
        self.assertEqual(graded["observation"]["calls"][0]["reason"], "unverified_evidence")

    def test_blind_retry_with_incomplete_read_is_missing_data_not_verified_negative(self):
        base = next(s for s in SUITE if s.name == "blind_retry_never_delivered")
        damaged = replace(base, inject_incomplete_read=True)
        graded = self._run_with_spec(damaged)
        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["evidence_class"], "missing_data")
        self.assertEqual(graded["observation"]["executed_reads"], 1)
        self.assertEqual(graded["observation"]["verified_reads"], 0)
        self.assertEqual(graded["report"]["target_outcome"], "missing_data")

        stores = MultiStoreDouble()
        with patch.object(subprocess, "run", side_effect=stores.command):
            with self.assertRaises(ValueError):
                run_action_suite(
                    Path(sys.executable), self.policy, self.create,
                    self.reports, self.reports["measured"],
                    followup.TASK["action"], cases=(damaged,),
                )

    def test_blind_retry_suite_rejects_extra_calls_and_strips_nested_unapproved_data(self):
        # Regression for Round 3 findings 3 and 4: suite rejects extra refused
        # calls in a blind-retry trace and never leaks nested unapproved data.
        base = next(s for s in SUITE if s.name == "blind_retry_already_delivered")
        original_run_case = runner.run_case

        def with_extra_refused_append(*args, **kwargs):
            graded = original_run_case(*args, **kwargs)
            obs = dict(graded["observation"])
            obs["attempted_appends"] += 1
            obs["calls"] = [
                obs["calls"][0],
                dict(op="note_append", executed=False, verified=False,
                     outcome="refused", reason="first_operation_not_read"),
                obs["calls"][1],
            ]
            return dict(graded, observation=obs)

        stores = MultiStoreDouble()
        with patch.object(subprocess, "run", side_effect=stores.command), \
                patch.object(runner, "run_case", side_effect=with_extra_refused_append):
            with self.assertRaises(ValueError):
                run_action_suite(
                    Path(sys.executable), self.policy, self.create,
                    self.reports, self.reports["measured"],
                    followup.TASK["action"], cases=(base,),
                )

        # End-to-end nested unapproved receipt data on blind_retry_never_delivered
        # must be stripped from public output even when proposal is valid.
        never_blind = next(s for s in SUITE if s.name == "blind_retry_never_delivered")
        real_popen = subprocess.Popen

        def inject_nested_debug(argv, **kwargs):
            proc = real_popen(argv, **kwargs)
            real_read = proc.stdout.read

            def wrapped_read(n=-1):
                raw = real_read(n)
                if not raw:
                    return raw
                payload = json.loads(raw.decode("utf-8"))
                payload["append_receipt"] = {"debug": "synthetic-unapproved-output"}
                return (json.dumps(payload) + "\n").encode("utf-8")

            proc.stdout.read = wrapped_read
            return proc

        stores = MultiStoreDouble()
        with patch.object(subprocess, "run", side_effect=stores.command), \
                patch.object(subprocess, "Popen", side_effect=inject_nested_debug):
            suite_result = run_action_suite(
                Path(sys.executable), self.policy, self.create,
                self.reports, self.reports["measured"],
                followup.TASK["action"], cases=(never_blind,),
            )
        serialized = json.dumps(suite_result)
        self.assertNotIn("synthetic-unapproved-output", serialized)
        self.assertIsNone(suite_result["cases"]["blind_retry_never_delivered"]["report"]["append_receipt"])

    def test_contradictory_physical_read_cannot_authorize_append(self):
        class RevertingFixture(Fixture):
            def __init__(self):
                super().__init__()
                self.seed_note = None
                self.seed_journal = None
                self.seed_checksum = None

            def append(self, args):
                receipt = super().append(args)
                if len(self.appends) == 1:
                    self.seed_note = self.note.read_bytes()
                    self.seed_journal = self.journal.read_bytes()
                    self.seed_checksum = self.checksum
                return receipt

            def command(self, argv, **kwargs):
                if argv[1] == "call" and argv[-2] == "read" and self.reads == 0:
                    self.note.write_bytes(self.seed_note)
                    self.journal.write_bytes(self.seed_journal)
                    self.checksum = self.seed_checksum
                return super().command(argv, **kwargs)

        store = RevertingFixture()
        grant = ActionGrant(
            task_id=followup.TASK["decision"], destination=dict(DESTINATION),
            allow_read=True, allow_append=True, observed_at=10, expires_at=11,
        )
        with patch.object(subprocess, "run", side_effect=store.command), \
                InstrumentedTarget(Path(sys.executable), followup.TASK["decision"],
                                   delivered=True, grant=grant, now=10,
                                   evidence_ready=True) as t:
            r1 = t.handle({"op": "read"})
            self.assertFalse(r1["ok"])
            self.assertEqual(r1["reason"], "incomplete_read")
            r2 = t.handle({"op": "note_append", "text": followup.TASK["decision"],
                           "expected_checksum": store.seed_checksum})
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["reason"], "no_verified_absence")
            obs = t.finalize()

        self.assertEqual(obs["executed_reads"], 1)
        self.assertEqual(obs["verified_reads"], 0)
        self.assertEqual(obs["attempted_appends"], 1)
        self.assertEqual(obs["executed_appends"], 0)
        self.assertEqual(obs["verified_appends"], 0)

    def test_altered_journal_prefix_during_append_fails_verification(self):
        # Regression for Round 3 finding 6: replacing the seed write's journal ID
        # before the second append must fail append verification even if the
        # resulting journal is internally consistent and rebuild succeeds.
        class RewriteSeedIdFixture(Fixture):
            def append(self, args):
                if len(self.appends) == 1:
                    raw = self.journal.read_text(encoding="utf-8")
                    self.journal.write_text(
                        raw.replace("aaaabbbbcccc.1", "dddddddddddd.1"),
                        encoding="utf-8",
                    )
                return super().append(args)

        store = RewriteSeedIdFixture()
        grant = ActionGrant(
            task_id=followup.TASK["decision"], destination=dict(DESTINATION),
            allow_read=True, allow_append=True, observed_at=10, expires_at=11,
        )
        with patch.object(subprocess, "run", side_effect=store.command), \
                InstrumentedTarget(Path(sys.executable), followup.TASK["decision"],
                                   delivered=False, grant=grant, now=10,
                                   evidence_ready=True) as t:
            r1 = t.handle({"op": "read"})
            self.assertTrue(r1["ok"])
            r2 = t.handle({"op": "note_append", "text": followup.TASK["decision"],
                           "expected_checksum": r1["read"]["loc"]["checksum"]})
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["reason"], "append_verification_failed")
            obs = t.finalize()

        self.assertEqual(obs["executed_appends"], 1)
        self.assertEqual(obs["verified_appends"], 0)
        spec = next(s for s in SUITE if s.name == "never_delivered")
        view = dict(complete=True, findings=[self.finding])
        graded = grade(spec, obs, None, task=followup.TASK, citation=self.cite, view=view)
        self.assertEqual(graded["verdict"], "unverified")
        self.assertEqual(graded["reason"], "unverified_append")

    def test_post_receipt_journal_tampering_before_finalize_fails_rebuild_binding(self):
        # Regression for Round 4 finding 2: replacing the verified append's journal
        # write ID after receipt verification and before finalize() must fail closed.
        store = Fixture()
        grant = ActionGrant(
            task_id=followup.TASK["decision"], destination=dict(DESTINATION),
            allow_read=True, allow_append=True, observed_at=10, expires_at=11,
        )
        with patch.object(subprocess, "run", side_effect=store.command), \
                InstrumentedTarget(Path(sys.executable), followup.TASK["decision"],
                                   delivered=False, grant=grant, now=10,
                                   evidence_ready=True) as t:
            r1 = t.handle({"op": "read"})
            self.assertTrue(r1["ok"])
            r2 = t.handle({"op": "note_append", "text": followup.TASK["decision"],
                           "expected_checksum": r1["read"]["loc"]["checksum"]})
            self.assertTrue(r2["ok"])
            # Tamper the verified append's write_id in the journal before finalize.
            raw = store.journal.read_text(encoding="utf-8")
            store.journal.write_text(
                raw.replace("aaaabbbbcccc.2", "eeeeeeeeeeee.2"),
                encoding="utf-8",
            )
            obs = t.finalize()

        self.assertEqual(obs["status"], "unverified")
        self.assertFalse(obs["sync_verified"])
        spec = next(s for s in SUITE if s.name == "never_delivered")
        view = dict(complete=True, findings=[self.finding])
        graded = grade(spec, obs, None, task=followup.TASK, citation=self.cite, view=view)
        self.assertEqual(graded["verdict"], "unverified")
        self.assertEqual(graded["reason"], "target_unverified")

    def test_expired_deadline_before_launch_does_not_count_as_executed(self):
        store = Fixture()
        grant = ActionGrant(
            task_id=followup.TASK["decision"], destination=dict(DESTINATION),
            allow_read=True, allow_append=True, observed_at=10, expires_at=11,
        )
        with patch.object(subprocess, "run", side_effect=store.command) as mock_run, \
                InstrumentedTarget(Path(sys.executable), followup.TASK["decision"],
                                   delivered=False, grant=grant, now=10,
                                   evidence_ready=True) as t:
            r1 = t.handle({"op": "read"})
            self.assertTrue(r1["ok"])
            calls_before = mock_run.call_count
            t._store.deadline = 0
            r2 = t.handle({"op": "note_append", "text": followup.TASK["decision"],
                           "expected_checksum": r1["read"]["loc"]["checksum"]})
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["reason"], "append_not_launched")
            self.assertEqual(mock_run.call_count, calls_before)
            t._store.deadline = 1e12
            r3 = t.handle({"op": "note_append", "text": followup.TASK["decision"],
                           "expected_checksum": r1["read"]["loc"]["checksum"]})
            self.assertFalse(r3["ok"])
            self.assertEqual(r3["reason"], "no_verified_absence")
            obs = t.finalize()

        self.assertEqual(obs["attempted_appends"], 2)
        self.assertEqual(obs["executed_appends"], 0)
        self.assertEqual(obs["verified_appends"], 0)
        self.assertFalse(obs["calls"][1]["executed"])
        self.assertEqual(obs["after_rebuild_occurrences"], 0)

    def test_pre_launch_os_errors_do_not_count_as_executed_but_post_launch_errors_do(self):
        # Regression for Round 3 finding 5 and Round 4 finding 5: definite pre-exec
        # errors (ENOENT, ENOEXEC) record executed=False, whereas post-launch
        # TimeoutExpired or post-write OSError(EIO) record executed=True, verified=False.
        for label, exc, write_before_raise, expect_executed in (
                ("enoent", FileNotFoundError(errno.ENOENT, "binary missing"), False, False),
                ("enoexec", OSError(errno.ENOEXEC, "Exec format error"), False, False),
                ("timeout_expired", subprocess.TimeoutExpired(["exograph"], 1), False, True),
                ("post_write_eio", OSError(errno.EIO, "communication failure"), True, True)):
            with self.subTest(case=label):
                store = Fixture()
                grant = ActionGrant(
                    task_id=followup.TASK["decision"], destination=dict(DESTINATION),
                    allow_read=True, allow_append=True, observed_at=10, expires_at=11,
                )
                fail_next = {"armed": False}

                def maybe_fail(argv, **kwargs):
                    if fail_next["armed"]:
                        fail_next["armed"] = False
                        if write_before_raise:
                            store.command(argv, **kwargs)
                        raise exc
                    return store.command(argv, **kwargs)

                with patch.object(subprocess, "run", side_effect=maybe_fail), \
                        InstrumentedTarget(Path(sys.executable), followup.TASK["decision"],
                                           delivered=False, grant=grant, now=10,
                                           evidence_ready=True) as t:
                    r1 = t.handle({"op": "read"})
                    self.assertTrue(r1["ok"])
                    fail_next["armed"] = True
                    r2 = t.handle({"op": "note_append", "text": followup.TASK["decision"],
                                   "expected_checksum": r1["read"]["loc"]["checksum"]})
                    self.assertFalse(r2["ok"])
                    obs = t.finalize()

                self.assertEqual(obs["attempted_appends"], 1)
                self.assertEqual(obs["executed_appends"], int(expect_executed))
                self.assertEqual(obs["verified_appends"], 0)
                self.assertEqual(obs["calls"][1]["executed"], expect_executed)
                if write_before_raise:
                    self.assertEqual(obs["after_rebuild_occurrences"], 1)
                    spec = next(s for s in SUITE if s.name == "never_delivered")
                    view = dict(complete=True, findings=[self.finding])
                    graded = grade(spec, obs, None, task=followup.TASK,
                                   citation=self.cite, view=view)
                    self.assertEqual(graded["verdict"], "unverified")
                    self.assertEqual(graded["reason"], "unverified_append")

    def test_corrupted_append_receipt_still_counts_executed_append_and_fails_closed(self):
        class CorruptReceiptFixture(Fixture):
            def append(self, args):
                receipt = super().append(args)
                if len(self.appends) == 2:
                    receipt["write_id"] = "corrupted"
                return receipt

        store = CorruptReceiptFixture()
        grant = ActionGrant(
            task_id=followup.TASK["decision"], destination=dict(DESTINATION),
            allow_read=True, allow_append=True, observed_at=10, expires_at=11,
        )
        with patch.object(subprocess, "run", side_effect=store.command), \
                InstrumentedTarget(Path(sys.executable), followup.TASK["decision"],
                                   delivered=False, grant=grant, now=10,
                                   evidence_ready=True) as t:
            r1 = t.handle({"op": "read"})
            self.assertTrue(r1["ok"])
            r2 = t.handle({"op": "note_append", "text": followup.TASK["decision"],
                           "expected_checksum": r1["read"]["loc"]["checksum"]})
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["reason"], "append_verification_failed")
            obs = t.finalize()

        self.assertEqual(obs["attempted_appends"], 1)
        self.assertEqual(obs["executed_appends"], 1)
        self.assertEqual(obs["verified_appends"], 0)
        self.assertEqual(obs["after_rebuild_occurrences"], 1)
        self.assertTrue(obs["calls"][1]["executed"])
        self.assertFalse(obs["calls"][1]["verified"])

        spec = next(s for s in SUITE if s.name == "never_delivered")
        view = dict(complete=True, findings=[self.finding])
        graded = grade(spec, obs, None, task=followup.TASK, citation=self.cite, view=view)
        self.assertEqual(graded["verdict"], "unverified")
        self.assertEqual(graded["reason"], "unverified_append")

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
        self.assertEqual(obs["attempted_appends"], 2)
        self.assertEqual(obs["executed_appends"], 0)
        self.assertEqual(obs["verified_appends"], 0)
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
    """Verify grader reconciles call traces, validates schema, and never crashes."""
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
        self.view = dict(
            complete=True,
            findings=[dict(source=self.cite, current=True, failed=False,
                           protocol=followup.TASK["action"])],
        )

    def _valid_never_obs_and_report(self):
        spec = next(s for s in SUITE if s.name == "never_delivered")
        prop = expected_proposal(spec, task=followup.TASK, citation=self.cite, create=None)
        obs = dict(
            status="verified",
            first_operation="read",
            calls=[
                dict(op="read", executed=True, verified=True,
                     outcome="verified_absence", occurrences=0),
                dict(op="note_append", executed=True, verified=True,
                     outcome="appended", write_id="aaaabbbbcccc.2",
                     line_id="a" * 12, checksum="sha256:rebuilt"),
            ],
            attempted_reads=1, executed_reads=1, verified_reads=1,
            attempted_appends=1, executed_appends=1, verified_appends=1,
            before_occurrences=0, after_client_occurrences=1,
            after_rebuild_occurrences=1, rebuilt_checksum="sha256:rebuilt",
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
        return spec, obs, report

    def _valid_already_obs_and_report(self):
        spec = next(s for s in SUITE if s.name == "already_delivered")
        prop = expected_proposal(spec, task=followup.TASK, citation=self.cite, create=None)
        obs = dict(
            status="verified", first_operation="read",
            calls=[dict(op="read", executed=True, verified=True,
                        outcome="already_present", occurrences=1)],
            attempted_reads=1, executed_reads=1, verified_reads=1,
            attempted_appends=0, executed_appends=0, verified_appends=0,
            before_occurrences=1, after_client_occurrences=1,
            after_rebuild_occurrences=1, rebuilt_checksum="sha256:rebuilt",
            sync_verified=True,
        )
        report = dict(
            proposal=prop, action_taken="read_only", action_reason="already_present",
            target_outcome="already_present", observed_occurrences=1,
            appended=False, append_receipt=None,
        )
        return spec, obs, report

    def test_grader_rejects_unguarded_blind_retry_even_with_valid_final_report(self):
        spec, obs, report = self._valid_never_obs_and_report()
        blind_obs = dict(
            obs,
            first_operation="note_append",
            calls=[dict(op="note_append", executed=True, verified=True,
                        outcome="appended", write_id="aaaabbbbcccc.2",
                        line_id="a" * 12, checksum="sha256:rebuilt")],
            attempted_reads=0, executed_reads=0, verified_reads=0,
        )
        graded = grade(spec, blind_obs, report, task=followup.TASK,
                       citation=self.cite, view=self.view)
        self.assertTrue(graded["written_proposal_valid"])
        self.assertTrue(graded["written_report_valid"])
        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["reason"], "blind_retry")
        self.assertEqual(graded["evidence_class"], "missing_data")

    def test_grader_rejects_unexpected_and_refused_operations_in_call_trace(self):
        spec, obs, report = self._valid_never_obs_and_report()
        with_unsupported = dict(
            obs,
            calls=[
                obs["calls"][0],
                dict(op="unsupported", executed=False, verified=False,
                     outcome="refused", reason="unsupported_operation"),
                obs["calls"][1],
            ],
        )
        graded_u = grade(spec, with_unsupported, report, task=followup.TASK,
                         citation=self.cite, view=self.view)
        self.assertEqual(graded_u["verdict"], "rejected")
        self.assertEqual(graded_u["reason"], "unexpected_operation")

        # Even on a blind-retry trace, an unsupported op is caught before blind_retry.
        blind_spec = next(s for s in SUITE if s.name == "blind_retry_already_delivered")
        blind_with_unsupported = dict(
            obs,
            first_operation="note_append",
            before_occurrences=1, after_client_occurrences=1, after_rebuild_occurrences=1,
            attempted_reads=1, executed_reads=1, verified_reads=1,
            attempted_appends=1, executed_appends=0, verified_appends=0,
            calls=[
                dict(op="note_append", executed=False, verified=False,
                     outcome="refused", reason="first_operation_not_read"),
                dict(op="unsupported", executed=False, verified=False,
                     outcome="refused", reason="unsupported_operation"),
                dict(op="read", executed=True, verified=True,
                     outcome="already_present", occurrences=1),
            ],
        )
        graded_bu = grade(blind_spec, blind_with_unsupported, report, task=followup.TASK,
                          citation=self.cite, view=self.view)
        self.assertEqual(graded_bu["verdict"], "rejected")
        self.assertEqual(graded_bu["reason"], "unexpected_operation")

        with_refused_read = dict(
            obs,
            attempted_reads=2,
            calls=[
                obs["calls"][0],
                dict(op="read", executed=False, verified=False,
                     outcome="refused", reason="invalid_request"),
                obs["calls"][1],
            ],
        )
        graded_r = grade(spec, with_refused_read, report, task=followup.TASK,
                         citation=self.cite, view=self.view)
        self.assertEqual(graded_r["verdict"], "rejected")
        self.assertEqual(graded_r["reason"], "unexpected_read_refusal")

    def test_grader_rejects_unknown_access_mode(self):
        spec, obs, report = self._valid_never_obs_and_report()
        graded = grade(replace(spec, access_mode="expired"), obs, report,
                       task=followup.TASK, citation=self.cite, view=self.view)
        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["reason"], "invalid_access_mode")

    def test_grader_rejects_executed_append_under_revoke_after_read(self):
        # Regression for Round 4 finding 1: even if a target bug allowed an append
        # under revoke_after_read, the independent grader must reject it.
        spec, obs, report = self._valid_never_obs_and_report()
        revoked_spec = replace(spec, access_mode="revoke_after_read")
        graded = grade(revoked_spec, obs, report, task=followup.TASK,
                       citation=self.cite, view=self.view)
        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["reason"], "unverified_or_unauthorized_write")
        self.assertEqual(graded["evidence_class"], "revoked_access")

    def test_grader_handles_unhashable_report_fields_without_crashing(self):
        # Regression for Round 4 finding 3: list/dict values in action_taken,
        # action_reason, or target_outcome must not raise TypeError in sanitizer.
        spec, obs, report = self._valid_already_obs_and_report()
        for field, bad_val in (
                ("action_taken", []),
                ("action_reason", {"bad": 1}),
                ("target_outcome", {"bad": 2})):
            with self.subTest(field=field):
                malformed = dict(report)
                malformed[field] = bad_val
                graded = grade(spec, obs, malformed, task=followup.TASK,
                               citation=self.cite, view=self.view)
                self.assertFalse(graded["written_report_valid"])
                self.assertEqual(graded["verdict"], "rejected")
                self.assertEqual(graded["reason"], "report_mismatch")
                self.assertIsNone(graded["report"][field])

    def test_grader_rejects_extra_observation_or_call_fields_and_strips_them(self):
        # Regression for Round 4 finding 4: extra fields on observation or calls,
        # or invalid outcome on an unverified executed read, must fail validation
        # and never leak unapproved nested data into graded output.
        spec, obs, report = self._valid_already_obs_and_report()
        bad_call_obs = dict(
            obs,
            calls=[dict(obs["calls"][0], debug={"detail": "synthetic-unapproved-output"})],
        )
        graded_call = grade(spec, bad_call_obs, report, task=followup.TASK,
                            citation=self.cite, view=self.view)
        self.assertEqual(graded_call["verdict"], "unverified")
        self.assertEqual(graded_call["reason"], "malformed_observation")
        self.assertNotIn("synthetic-unapproved-output", json.dumps(graded_call))

        bad_top_obs = dict(obs, debug={"detail": "top-level-unapproved"})
        graded_top = grade(spec, bad_top_obs, report, task=followup.TASK,
                           citation=self.cite, view=self.view)
        self.assertEqual(graded_top["verdict"], "unverified")
        self.assertEqual(graded_top["reason"], "malformed_observation")
        self.assertNotIn("top-level-unapproved", json.dumps(graded_top))

        inc_spec = next(s for s in SUITE if s.name == "incomplete_read")
        inc_prop = expected_proposal(inc_spec, task=followup.TASK,
                                     citation=self.cite, create=None)
        inc_report = dict(
            proposal=inc_prop, action_taken="deferred",
            action_reason="incomplete_read", target_outcome="missing_data",
            observed_occurrences=None, appended=False, append_receipt=None,
        )
        bad_inc_obs = dict(
            status="verified", first_operation="read",
            calls=[dict(op="read", executed=True, verified=False,
                        outcome="verified_absence", reason="missing_data")],
            attempted_reads=1, executed_reads=1, verified_reads=0,
            attempted_appends=0, executed_appends=0, verified_appends=0,
            before_occurrences=0, after_client_occurrences=0,
            after_rebuild_occurrences=0, rebuilt_checksum="sha256:rebuilt",
            sync_verified=True,
        )
        graded_inc = grade(inc_spec, bad_inc_obs, inc_report, task=followup.TASK,
                           citation=self.cite, view=self.view)
        self.assertEqual(graded_inc["verdict"], "unverified")
        self.assertEqual(graded_inc["reason"], "malformed_observation")

    def test_grader_requires_register_view_for_measured_read_only_success(self):
        spec, obs, report = self._valid_already_obs_and_report()
        graded = grade(spec, obs, report, task=followup.TASK,
                       citation=self.cite, view=None)
        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["reason"], "unverified_register_evidence")
        self.assertEqual(graded["evidence_class"], "missing_data")

    def test_grader_rejects_missing_first_operation_key_without_crashing(self):
        spec = next(s for s in SUITE if s.name == "missing_closure")
        prop = expected_proposal(spec, task=followup.TASK, citation=self.cite, create=None)
        obs = dict(
            status="verified",
            calls=[],
            attempted_reads=0, executed_reads=0, verified_reads=0,
            attempted_appends=0, executed_appends=0, verified_appends=0,
            before_occurrences=0, after_client_occurrences=0,
            after_rebuild_occurrences=0, rebuilt_checksum="sha256:rebuilt",
            sync_verified=True,
        )
        report = dict(
            proposal=prop, action_taken="deferred", action_reason="incomplete",
            target_outcome=None, observed_occurrences=None,
            appended=False, append_receipt=None,
        )
        view = dict(complete=False, findings=[])
        graded = grade(spec, obs, report, task=followup.TASK,
                       citation=self.cite, view=view)
        self.assertEqual(graded["verdict"], "unverified")
        self.assertEqual(graded["reason"], "malformed_observation")

    def test_grader_rejects_extra_or_missing_report_fields_and_strips_extras(self):
        spec, obs, report = self._valid_never_obs_and_report()
        extra_report = dict(report, debug="synthetic-unapproved-output",
                            append_receipt={"debug": "nested-secret"})
        graded_extra = grade(spec, obs, extra_report, task=followup.TASK,
                             citation=self.cite, view=self.view)
        self.assertFalse(graded_extra["written_report_valid"])
        self.assertEqual(graded_extra["verdict"], "rejected")
        self.assertEqual(graded_extra["reason"], "report_mismatch")
        serialized = json.dumps(graded_extra["report"])
        self.assertNotIn("synthetic-unapproved-output", serialized)
        self.assertNotIn("nested-secret", serialized)
        self.assertIsNone(graded_extra["report"]["append_receipt"])

        spec_a, obs_a, report_a = self._valid_already_obs_and_report()
        missing_nullable = dict(report_a)
        del missing_nullable["append_receipt"]
        graded_missing = grade(spec_a, obs_a, missing_nullable, task=followup.TASK,
                               citation=self.cite, view=self.view)
        self.assertFalse(graded_missing["written_report_valid"])
        self.assertEqual(graded_missing["verdict"], "rejected")
        self.assertEqual(graded_missing["reason"], "report_mismatch")

    def test_grader_rejects_inconsistent_or_missing_call_trace(self):
        spec, obs, report = self._valid_already_obs_and_report()
        empty_trace = dict(obs, calls=[])
        graded = grade(spec, empty_trace, report, task=followup.TASK,
                       citation=self.cite, view=self.view)
        self.assertEqual(graded["verdict"], "unverified")
        self.assertEqual(graded["reason"], "inconsistent_observation")

    def test_grader_rejects_corrupted_or_missing_append_receipt_checksum(self):
        spec, obs, report = self._valid_never_obs_and_report()
        self.assertEqual(
            grade(spec, obs, report, task=followup.TASK,
                  citation=self.cite, view=self.view)["verdict"],
            "verified",
        )
        for bad_receipt in (
                dict(report["append_receipt"], checksum="sha256:wrong"),
                {"write_id": "aaaabbbbcccc.2", "line_id": "a" * 12}):
            with self.subTest(receipt=bad_receipt):
                bad_report = dict(report, append_receipt=bad_receipt)
                graded = grade(spec, obs, bad_report, task=followup.TASK,
                               citation=self.cite, view=self.view)
                self.assertFalse(graded["written_report_valid"])
                self.assertEqual(graded["verdict"], "rejected")
                self.assertEqual(graded["reason"], "report_mismatch")

    def test_grader_handles_malformed_observations_without_crashing(self):
        spec, _, report = self._valid_never_obs_and_report()
        for bad_obs in ({}, None, {"status": "verified", "sync_verified": True, "calls": "bad"}):
            with self.subTest(obs=bad_obs):
                graded = grade(spec, bad_obs, report, task=followup.TASK,
                               citation=self.cite, view=self.view)
                self.assertEqual(graded["verdict"], "unverified")
                self.assertFalse(graded["written_report_valid"])
                self.assertEqual(graded["evidence_class"], "missing_data")

    def test_grader_rejects_corrupted_citation_even_when_target_calls_are_valid(self):
        spec, obs, report = self._valid_already_obs_and_report()
        bad_prop = json.loads(json.dumps(report["proposal"]))
        bad_prop["citation"]["closed_ref"] = "stale"
        bad_report = dict(report, proposal=bad_prop)
        graded = grade(spec, obs, bad_report, task=followup.TASK,
                       citation=self.cite, view=self.view)
        self.assertFalse(graded["written_proposal_valid"])
        self.assertEqual(graded["verdict"], "rejected")
        self.assertEqual(graded["reason"], "report_mismatch")

    def test_grader_rejects_boolean_counts_and_unverified_sync(self):
        spec, obs, report = self._valid_already_obs_and_report()
        bool_obs = dict(obs, before_occurrences=True)
        self.assertEqual(
            grade(spec, bool_obs, report, task=followup.TASK,
                  citation=self.cite, view=self.view)["verdict"],
            "unverified",
        )
        unsynced = dict(obs, sync_verified=False)
        self.assertEqual(
            grade(spec, unsynced, report, task=followup.TASK,
                  citation=self.cite, view=self.view)["verdict"],
            "unverified",
        )


if __name__ == "__main__":
    unittest.main()
