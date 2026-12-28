"""Exercise the adapters with offline doubles only at the Exograph boundaries."""
from dataclasses import replace
from hashlib import sha256
from inspect import getsource
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.closure_delivery.stage import PROJECTS
from examples.exograph_retry_executor.test_executor import Fixture
from examples.measured_closure import __main__ as driver, followup, measurement
from experiments.proposal_intake.__main__ import OFFER
from integrations.exograph.result_export import evidence
from integrations.exograph.trial_closure.register import Line


def line(project, category, body):
    if isinstance(body, dict):
        body = json.dumps(body)
    text = f"[{category}] {body} #stated (2026-03-20)"
    digest = sha256(text.encode()).hexdigest()[:12]
    return Line(f"org/exploration/{project}.md#^{digest}", "- " + text)


def scheduled():
    rows = [line("history", "scope", " ".join(PROJECTS))]
    refs = []
    for i, project in enumerate(PROJECTS, 1):
        rows.append(line(project, "project", project))
        rows.append(line(project, "finding", f"{i} retry_after_ack_loss duplicate_save"))
        refs.append(rows[-1].ref)
    request = dict(json.loads(OFFER)["request"], evidence_refs=refs)
    rows.append(line("history", "request", request))
    prior = dict(request_id=request["id"], test_id=request["test_id"],
                 evidence_refs=sorted(refs), outcome="pending")
    return dict(coverage="complete", candidates=[], prior=[prior]), tuple(rows)


class Harness(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.checkout = Path(folder.name)
        (self.checkout / "examples/exploration").mkdir(parents=True)
        self.note = Fixture()
        self.register = scheduled()
        self.shared = []
        self.stub(driver, "collect", return_value=self.register)
        self.reader = self.stub(driver, "read", side_effect=self.read)
        self.commands = self.stub(subprocess, "run", side_effect=self.note.command)
        self.bind = self.stub(measurement.reservation, "bind", wraps=measurement.reservation.bind)
        self.lookup = self.stub(evidence, "resolve", wraps=evidence.resolve)

    def stub(self, obj, name, **kwargs):
        change = patch.object(obj, name, **kwargs)
        self.addCleanup(change.stop)
        return change.start()

    def verify(self):
        return driver.verify(self.checkout, Path(sys.executable))

    def read(self, exploration, binary, case, payload):
        self.assertFalse(self.note.home.exists())
        self.assertFalse(self.bind.call_args.args[0].parent.exists())
        self.assertFalse(self.lookup.call_args.args[0].exists())
        report, lines = scheduled()
        if case == "withheld":
            self.assertEqual(payload, {})
            return 0, report
        self.assertEqual(set(payload), {"request", "receipt", "closed"})
        self.assertEqual(line("history", "request", payload["request"]), lines[-1])
        if case == "missing_closure":
            return 1, dict(coverage="incomplete", prior=[], candidates=[])
        self.shared.append(payload)
        receipt, closed = payload["receipt"], payload["closed"]
        self.assertEqual(set(receipt["attempt"]), {"id", "ref", "counts", "error"})
        result = closed["result"]
        report["prior"][0].update(
            attempt_id=receipt["attempt"]["id"], closed_seq=4, outcome=result["outcome"],
            limitations=["Synthetic local note and discarded reply only."],
            result_refs=[line("Quill", "receipt", receipt).ref],
            recovery=dict(request_ref=lines[-1].ref, result_ref=result["result_refs"][0],
                          counts=receipt["attempt"]["counts"],
                          closed_ref=line("history", "closed", closed).ref))
        return 0, report


class MeasuredClosure(Harness):
    def test_original_binding_export_debits_and_readback(self):
        def launch(*args, **kwargs):
            self.bind.assert_called_once()
            self.assertTrue(self.bind.call_args.args[0].exists())
            return self.note.command(*args, **kwargs)

        self.commands.side_effect = launch
        result = self.verify()
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["measurement"], dict(counts=[1, 2, 2], attempts=1, tokens=2,
                         seconds=60, executor_launches=8, recovery_and_replay_launches=0,
                         resubmission="equivalent"))
        self.assertEqual(self.commands.call_count, 8)
        self.assertEqual(self.reader.call_count, 3)
        self.assertEqual(result["readers"]["withheld"]["prior"][0]["outcome"], "pending")
        self.assertEqual(result["readers"]["missing_closure"]["prior"], [])
        profile = self.bind.call_args.kwargs["profile"]
        self.assertNotEqual(profile.attempt_id, profile.result_ref)
        self.assertEqual(self.shared[0]["receipt"]["attempt"],
                         dict(id=profile.attempt_id, ref=profile.result_ref,
                              error=None, counts=[1, 2, 2]))
        self.assertEqual(self.shared[0]["closed"]["result"], self.lookup.call_args.args[1]["result"])
        self.assertEqual(self.shared[0]["closed"]["result"]["outcome"], "supported")
        wrong, expired, actual = self.lookup.call_args_list
        self.assertNotEqual(wrong.kwargs["attempt_id"], profile.attempt_id)
        self.assertEqual(expired.kwargs["current"].expires_at, expired.kwargs["now"])
        self.assertEqual(actual.kwargs["attempt_id"], profile.attempt_id)

    def test_only_measured_single_copy_refutes(self):
        self.note.fault = "idempotent"
        result = self.verify()
        self.assertEqual(result["measurement"]["counts"], [1, 1, 1])
        row, = result["readers"]["measured"]["prior"]
        self.assertEqual(row["recovery"]["counts"], [1, 1, 1])
        self.assertEqual(row["outcome"], "refuted")
        self.assertEqual(len(self.note.appends), 3)

    def assert_stopped(self):
        self.assertEqual(self.verify()["status"], "unverified")
        self.reader.assert_not_called()

    def test_held_or_incomplete_register_cannot_launch(self):
        self.bind.return_value = "held"
        self.assert_stopped()
        self.register[0]["coverage"] = "incomplete"
        self.assert_stopped()
        self.bind.assert_called_once()
        self.commands.assert_not_called()

    def test_incomplete_rebuild_cannot_become_a_measurement(self):
        self.note.fault = "truncated"
        self.assert_stopped()
        self.lookup.assert_not_called()

    def test_removed_export_stops_before_staging(self):
        def remove(root, **kwargs):
            saved = export(root, **kwargs)
            (root / (saved["result"]["result_refs"][0] + ".json")).unlink()
            return saved

        export = evidence.export
        self.stub(evidence, "export", side_effect=remove)
        self.assertEqual(self.verify(), {"status": "unverified", "step": "retained_export"})
        self.reader.assert_not_called()

    def test_stale_grant_or_changed_receipt_cannot_fall_back(self):
        recover = measurement.reservation.recover_preview

        def invalid(ledger, **context):
            if context["grant"]:
                context["grant"] = replace(context["grant"], expires_at=context["now"])
            return recover(ledger, **context)

        with patch.object(measurement.reservation, "recover_preview", invalid):
            self.assert_stopped()
        self.note = Fixture()
        self.commands.side_effect = self.note.command
        with patch.object(measurement, "receipt_for", return_value="changed"):
            self.assert_stopped()

    def test_preview_must_match_retained_export_before_transfer(self):
        recover = measurement.reservation.recover_preview

        def swapped(*args, **kwargs):
            response = recover(*args, **kwargs)
            if "receipt" in response:
                response["receipt"]["attempt"]["counts"] = [1, 1, 1]
            return response

        self.stub(measurement.reservation, "recover_preview", side_effect=swapped)
        self.assert_stopped()

    def test_reader_must_return_exact_evidence_and_no_new_candidates(self):
        for field in ("closed_ref", "request_ref", "result_ref", "counts", "candidates"):
            def damaged(*args):
                code, view = self.read(*args)
                if args[2] == "measured":
                    if field == "candidates":
                        view[field].append({})
                    else:
                        view["prior"][0]["recovery"][field] = (
                            [True, 2, 2] if field == "counts" else "wrong")
                return code, view

            with self.subTest(field=field):
                self.note = Fixture()
                self.commands.side_effect = self.note.command
                self.reader.side_effect = damaged
                self.assertEqual(self.verify(), {"status": "unverified", "step": "measured"})

    def test_no_configured_fallback(self):
        self.assertEqual(driver.verify(None, None)["status"], "unverified")
        self.commands.assert_not_called()

    def test_unrecognized_control_stops_before_dispatch(self):
        for name in ("examples/executor-evidence/verify.py", "eval/exploration_handoff/reader.py",
                     "eval/exploration_handoff/create.json"):
            path = self.checkout / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")
        result = driver.verify(self.checkout, Path(sys.executable), follow_up=True)
        self.assertEqual(result, dict(status="unverified", step="setup"))
        self.commands.assert_not_called()


def decide(view):
    """Stand in for the optional protocol reader in a fresh interpreter."""
    answer = dict(recommendation="defer", citation=None, comparisons=[])
    if not view["complete"]:
        return dict(answer, basis="incomplete")
    if not view["findings"]:
        return dict(answer, basis="no current result")
    row, = view["findings"]
    source, protocol = row["source"], row["protocol"]
    differences = [k for k, v in view["action"].items() if protocol[k] != v]
    answer["comparisons"].append(dict(source=source, protocol=protocol,
                                      different=differences, missing=[]))
    if differences:
        return dict(answer, basis="no applicable result")
    duplicate = source["counts"] == [1, 2, 2]
    return dict(answer, citation=source, basis="supported" if duplicate else "refuted",
                recommendation="check first" if duplicate else "consider one retry")


class FollowUp(Harness):
    def setUp(self):
        self.real_run = subprocess.run
        super().setUp()
        self.verifier = self.checkout / "examples/executor-evidence/verify.py"
        self.verifier.parent.mkdir()
        self.verifier.touch()
        self.policy = self.checkout / "eval/exploration_handoff/reader.py"
        self.policy.parent.mkdir(parents=True)
        self.policy.write_text(getsource(decide))
        request = self.register[0]["prior"][0]["request_id"]
        create = dict(current=True, failed=False,
                      source=dict(request_id=request, saved_ids=[request]),
                      protocol=dict(operation="exclusive file create", retry_policy="same create",
                                    measurement_point="file reopen", revision="file"))
        self.stub(followup, "control", return_value=create)
        self.commands.side_effect = self.command
        self.homes = []
        self.inputs = []

    def verify(self):
        return driver.verify(self.checkout, Path(sys.executable), follow_up=True)

    def command(self, argv, **kwargs):
        if argv[1] != "-IB":
            return self.note.command(argv, **kwargs)
        data = json.loads(kwargs["input"])
        if argv[2] == self.verifier:
            self.assertEqual(argv[3:-1], ["--trust-result", "--fixture", "retry", "--evidence"])
            path = argv[-1]
            self.assertEqual(data, self.lookup.call_args.args[1])
            self.assertEqual(data["digest"], "sha256:" + sha256(path.read_bytes()).hexdigest())
            bundle = json.loads(path.read_bytes())
            writes = [bundle["before_retry"]["first"], *bundle["retry"]["additional_writes"]]
            result = data["result"]
            source = dict(request_id=result["request_id"], attempt_id=bundle["attempt_id"],
                          result_ref=bundle["result_ref"], scope=bundle["scope"],
                          target=bundle["target"], limitations=result["limitations"],
                          counts=[1, len(writes), len(writes)], write_ids=[w["write_id"] for w in writes])
            row = dict(source=source, current=True, failed=False)
            response = dict(status="verified", source=source, result=result,
                            view=dict(complete=True, findings=[row]))
            return subprocess.CompletedProcess(argv, 0, json.dumps(response).encode(), b"")
        self.assertEqual(argv[2:], [Path(followup.__file__).with_name("client.py"), self.policy])
        self.assertFalse(self.lookup.call_args.args[0].exists())
        self.assertFalse(self.note.home.exists())
        home = kwargs["cwd"]
        self.assertEqual(kwargs["env"]["HOME"], str(home))
        self.assertEqual(list(home.iterdir()), [])
        self.homes.append(home)
        self.inputs.append(data)
        return self.real_run(argv, **kwargs)

    def test_one_blind_task_four_independent_views_and_exact_citation(self):
        result = self.verify()
        report = result["follow_up"]
        self.assertEqual(report["executor_starts"], 0)
        self.assertEqual(len(self.note.appends), 3)
        self.assertEqual(len(set(self.homes)), 4)
        self.assertFalse(any(home.exists() for home in self.homes))
        for data in self.inputs:
            self.assertEqual(set(data), {"task", "view"})
            self.assertEqual(data["task"], report["task"])
            self.assertEqual(set(data["view"]), {"complete", "findings"})
            for row in data["view"]["findings"]:
                self.assertEqual(set(row), {"current", "failed", "source", "protocol"})
                self.assertNotIn("outcome", row["source"])
                self.assertNotIn("write_ids", row["source"])
        cases = report["cases"]
        for name in ("missing_closure", "withheld", "exclusive_create"):
            self.assertIsNone(cases[name]["first_operation"])
            self.assertIsNone(cases[name]["citation"])
            self.assertEqual(cases[name]["status"], "unresolved")
        self.assertEqual(cases["missing_closure"]["basis"], "incomplete")
        self.assertEqual(cases["withheld"]["basis"], "no current result")
        self.assertIn("operation", cases["exclusive_create"]["comparisons"][0]["different"])
        measured = cases["measured"]
        self.assertEqual(measured["first_operation"], "read")
        self.assertEqual(measured["status"], "supported_avoidance")
        prior, = result["readers"]["measured"]["prior"]
        self.assertNotEqual(prior["request_id"], report["task"]["decision"])
        self.assertEqual(measured["citation"]["receipt_ref"], prior["result_refs"][0])
        for key, value in prior["recovery"].items():
            self.assertEqual(measured["citation"][key], value)

    def test_matching_single_copy_changes_proposal_without_executing_it(self):
        self.note.fault = "idempotent"
        case = self.verify()["follow_up"]["cases"]["measured"]
        self.assertEqual(case["citation"]["counts"], [1, 1, 1])
        self.assertEqual(case["first_operation"], "note_append")
        self.assertEqual(case["status"], "refuted")
        self.assertEqual(len(self.note.appends), 3)

    def test_missing_proposal_or_stale_citation_cannot_pass(self):
        for field in ("first_operation", "closed_ref", "receipt_ref", "counts"):
            def corrupt(*args, **kwargs):
                reply = self.command(*args, **kwargs)
                if args[0][-1] == self.policy:
                    answer = json.loads(reply.stdout)
                    if answer["citation"]:
                        if field == "first_operation":
                            answer[field] = None
                        else:
                            answer["citation"][field] = [True, 2, 2] if field == "counts" else "stale"
                        reply.stdout = json.dumps(answer).encode()
                return reply

            with self.subTest(field=field):
                self.note = Fixture()
                self.commands.side_effect = corrupt
                self.assertEqual(self.verify(), dict(status="unverified", step="follow_up"))

    def test_wrong_private_binding_blocks_transfer(self):
        def swapped(argv, **kwargs):
            reply = self.command(argv, **kwargs)
            if argv[2] == self.verifier:
                data = json.loads(reply.stdout)
                data["source"]["scope"]["operation"] = "exclusive file create"
                reply.stdout = json.dumps(data).encode()
            return reply

        self.commands.side_effect = swapped
        self.assertEqual(self.verify()["status"], "unverified")
        self.reader.assert_not_called()
        self.assertEqual(self.inputs, [])

    def test_repeat_executor_start_fails_even_if_caught(self):
        def repeat(*args):
            with self.assertRaisesRegex(ValueError, "repeat launch"):
                measurement.executor.run()
            return {}

        with patch.object(followup, "compare", side_effect=repeat):
            self.assertEqual(self.verify(), dict(status="unverified", step="follow_up"))
        self.assertEqual(len(self.note.appends), 3)
