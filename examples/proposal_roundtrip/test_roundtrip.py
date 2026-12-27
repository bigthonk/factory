from contextlib import ExitStack
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.proposal_roundtrip import roundtrip
from examples.proposal_roundtrip.__main__ import note_sample, replay
from examples.proposal_roundtrip.roundtrip import FILE_CREATE, FIXTURE, NOTE_APPEND, reuse, run
from experiments.proposal_intake.__main__ import OFFER, POLICY, PREMISE, SOURCES
from experiments.proposal_intake.intake import Premise, Source, check
from experiments.repeat_guard.guard import Trial


class RoundTripTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, HOME=home))
        for name in ("socket.socket.connect", "socket.getaddrinfo", "subprocess.Popen",
                     "os.system", "scheduling.exploration.scheduler.Scheduler.claim",
                     "providers.budget.ledger.Ledger.reserve"):
            stack.enter_context(patch(name, side_effect=AssertionError(name)))
        self.history = []
        self.execute = stack.enter_context(patch.object(
            roundtrip, "_execute", wraps=roundtrip._execute))

    def submit(self, **changes):
        options = dict(offer=OFFER, premise=PREMISE, current=SOURCES, policy=POLICY,
                       executor=FIXTURE, history=self.history)
        return run(**dict(options, **changes))

    def interpret(self, artifact, **changes):
        options = dict(offer=OFFER, premise=PREMISE, current=SOURCES, policy=POLICY)
        return reuse(artifact, **dict(options, **changes))

    def test_one_execution_and_two_writes_in_one_disposable_store(self):
        with patch.object(roundtrip, "_save", wraps=roundtrip._save) as save:
            report = replay()
        self.execute.assert_called_once()
        self.assertEqual(report.pop("trials"), 1)
        result = report.pop("authorized")
        comparison = report.pop("comparison")
        note = comparison.pop("synthetic_note")
        self.assertEqual(note["request_id"], result["request_id"])
        self.assertEqual(note["sources"], result["artifact"]["sources"])
        self.assertEqual(note["saved_ids"], [result["request_id"]] * 2)
        self.assertEqual(comparison, {
            "file_for_file": {"status": "reusable", "observation": "single_save",
                              "outcome": "refuted"},
            "note_for_note": {"status": "reusable", "observation": "duplicate_save",
                              "outcome": "supported"},
            "file_for_note": {"status": "incompatible", "observation": "single_save",
                              "reason": "operation_mismatch"},
            "note_for_file": {"status": "incompatible", "observation": "duplicate_save",
                              "reason": "operation_mismatch"},
            "missing_target": {"status": "incomplete", "observation": "single_save",
                               "reason": "missing_target"},
            "changed_retry": {"status": "incompatible", "observation": "duplicate_save",
                              "reason": "retry_policy_mismatch"},
        })
        self.assertEqual(report, {
            "replay": {"status": "equivalent"},
            "changed_premise": {"status": "changed"},
            "denied_project": {"status": "denied"},
            "two_attempts": {"status": "incompatible"},
            "missing_source": {"status": "incomplete"},
        })
        self.assertEqual(save.call_count, 2)
        first, retry = save.call_args_list
        self.assertEqual(first, retry)
        path, record = first.args
        self.assertFalse(path.parent.exists())
        request = json.loads(OFFER)["request"]
        self.assertEqual(record, (request["id"] + "\n").encode("ascii"))
        self.assertEqual(result, {
            "status": "measured", "request_id": request["id"],
            "executor_id": FIXTURE.executor_id, "max_attempts": 1,
            "budget": {"attempt_seconds": 60, "total_seconds": 360,
                       "attempt_tokens": 2, "total_tokens": 2, "spend_cents": 0},
            "observation": "single_save",
            "artifact": {"request_id": request["id"], "executor_id": FIXTURE.executor_id,
                         "scope": asdict(FILE_CREATE),
                         "sources": [asdict(s) for s in SOURCES], "saved_ids": [request["id"]]},
        })

    def test_scope_fields_are_independently_required_on_both_sides(self):
        artifact = self.submit()["artifact"]
        original = json.loads(json.dumps(artifact))
        self.assertEqual(self.interpret(artifact), {
            "status": "incomplete", "reason": "missing_target",
            "artifact": original, "observation": "single_save",
        })
        for field in ("operation", "retry_policy", "implementation_revision", "durability_boundary"):
            for value in ("different", " ", None, True):
                with self.subTest(field=field, value=value):
                    target = replace(FILE_CREATE, **{field: value})
                    result = self.interpret(artifact, target=target)
                    self.assertEqual(result["artifact"], original)
                    self.assertEqual(result["observation"], "single_save")
                    self.assertNotIn("outcome", result)
                    if value == "different":
                        self.assertEqual(result["reason"], field + "_mismatch")
                    else:
                        self.assertEqual(result["reason"], "missing_" + field)
            partial = dict(artifact, scope=artifact["scope"].copy())
            del partial["scope"][field]
            result = self.interpret(partial, target=FILE_CREATE)
            self.assertEqual(result["reason"], "missing_scope")
            self.assertEqual(result["artifact"], partial)
            self.assertNotIn("outcome", result)
        self.assertEqual(self.interpret(artifact, target=FILE_CREATE)["outcome"], "refuted")
        self.execute.assert_called_once()

    def test_metadata_cannot_relabel_the_control_or_supply_a_verdict(self):
        control = self.submit()["artifact"]
        for changes, reason in [
            ({"scope": asdict(NOTE_APPEND)}, "executor_scope_mismatch"),
            ({"scope": dict(control["scope"], extra="unknown")}, "executor_scope_mismatch"),
            ({"executor_id": "another"}, "unknown_executor"),
            ({"scope": None}, "missing_scope"),
        ]:
            artifact = dict(control, **changes)
            result = self.interpret(artifact, target=NOTE_APPEND)
            self.assertEqual(result["reason"], reason)
            self.assertEqual(result["artifact"], artifact)
            self.assertNotIn("outcome", result)
        stale = dict(control, outcome="supported", observation="duplicate_save")
        result = self.interpret(stale, target=NOTE_APPEND)
        self.assertNotIn("outcome", result)
        self.assertEqual(result["artifact"], control)
        stale["saved_ids"].clear()
        self.assertEqual(result["artifact"]["saved_ids"], [control["request_id"]])

    def test_reuse_rechecks_access_and_bindings_before_returning_data(self):
        note = note_sample()
        for project in POLICY.granted_projects:
            policy = replace(POLICY, granted_projects=POLICY.granted_projects - {project})
            self.assertEqual(self.interpret(note, policy=policy, target=NOTE_APPEND),
                             {"status": "denied"})
        self.assertEqual(self.interpret(note, current=None, target=NOTE_APPEND),
                         {"status": "incomplete"})
        changed = SOURCES[:2] + (replace(SOURCES[2], revision="r2"),)
        self.assertEqual(self.interpret(note, current=changed, target=NOTE_APPEND),
                         {"status": "changed"})
        for changes in (dict(request_id="different"), dict(sources=[])):
            self.assertEqual(self.interpret(dict(note, **changes), target=NOTE_APPEND),
                             {"status": "incompatible", "reason": "binding_mismatch"})
        self.execute.assert_not_called()

    def test_missing_or_invalid_recordings_are_never_negative_results(self):
        note = note_sample()
        self.assertEqual(self.interpret(None, target=NOTE_APPEND),
                         {"status": "incomplete", "reason": "missing_artifact"})
        for ids in (None, [], ["other"], note["saved_ids"] * 2):
            self.assertEqual(self.interpret(dict(note, saved_ids=ids), target=NOTE_APPEND),
                             {"status": "incomplete", "reason": "invalid_recording"})

    def test_intake_envelope_and_bindings_reach_guard_executor_and_history(self):
        item = json.loads(OFFER)
        item["request"]["decision_refs"] = ["d1"]
        offer = json.dumps(item)
        sources = SOURCES + (Source("d1", "Atlas", "v2"),)
        premise = Premise(offer, sources)
        options = dict(premise=premise, current=sources, policy=POLICY)
        candidate = check(offer, **options).candidate
        with patch.object(roundtrip, "assess", wraps=roundtrip.assess) as guard:
            result = self.submit(offer=offer, **options)
        proposal, executor, bindings = self.execute.call_args.args
        self.assertEqual(guard.call_args.args[1], proposal)
        self.assertEqual(proposal.candidate, candidate.envelope)
        self.assertEqual(proposal.evidence_revisions, {s.ref: s.revision for s in SOURCES})
        self.assertEqual(executor, FIXTURE)
        self.assertEqual(bindings, sources)
        self.assertEqual(result["artifact"]["sources"], [asdict(s) for s in sources])
        self.assertEqual(self.history, [Trial(proposal, "refuted")])

    def test_no_commission_without_current_authority(self):
        for project in POLICY.granted_projects:
            policy = replace(POLICY, granted_projects=POLICY.granted_projects - {project})
            self.assertEqual(self.submit(policy=policy), {"status": "denied"})
        changed = (replace(SOURCES[0], revision="r2"),) + SOURCES[1:]
        self.assertEqual(self.submit(current=changed), {"status": "changed"})
        self.assertEqual(self.submit(current=None), {"status": "incomplete"})
        self.assertEqual(self.submit(offer=OFFER.replace("a1", "a2")), {"status": "changed"})
        self.assertEqual(self.submit(policy=None), {"status": "denied"})
        self.assertEqual(self.submit(history=None), {"status": "review"})
        self.assertEqual(self.submit(history=()), {"status": "review"})
        self.execute.assert_not_called()
        self.assertEqual(self.history, [])

    def test_changed_or_invalid_record_keys_never_reach_the_store(self):
        item = json.loads(OFFER)
        item["request"]["id"] = "another-id"
        self.assertEqual(self.submit(offer=json.dumps(item)), {"status": "changed"})
        for identity in ("explore-one\nexplore-two", "explore-caf\u00e9"):
            item["request"]["id"] = identity
            text = json.dumps(item)
            result = self.submit(offer=text, premise=Premise(text, SOURCES))
            self.assertEqual(result, {"status": "invalid"})
        self.execute.assert_not_called()
        self.assertEqual(self.history, [])

    def test_incompatible_even_before_any_measurement(self):
        for change in (dict(attempts=2), dict(attempts=True), dict(seconds=61),
                       dict(tokens=3), dict(test_id="other"), dict(executor_id="other"),
                       dict(accepts_original_id=False), dict(accepts_original_id=1)):
            with self.subTest(change=change):
                self.assertEqual(self.submit(executor=replace(FIXTURE, **change)),
                                 {"status": "incompatible"})
        self.assertEqual(self.submit(executor=None), {"status": "incompatible"})
        self.execute.assert_not_called()
        self.assertEqual(self.history, [])

    def test_outage_does_not_refute_or_allow_another_attempt(self):
        for failure in (dict(side_effect=OSError), dict(return_value=b""),
                        dict(return_value=b"unknown\n")):
            with self.subTest(failure=failure), patch.object(Path, "read_bytes", **failure):
                history = []
                result = self.submit(history=history)
                self.assertEqual(result["status"], "outage")
                self.assertNotIn("outcome", result)
                self.assertNotIn("artifact", result)
                self.assertEqual(self.submit(history=history), {"status": "review"})
                self.assertEqual([t.outcome for t in history], ["outage"])
        self.assertEqual(self.execute.call_count, 3)

    def test_retry_cannot_replace_a_missing_first_save(self):
        save = roundtrip._save

        def lose_first_write(path, record):
            inserted = save(path, record)
            if attempt.call_count == 1:
                path.unlink()
            return inserted

        with patch.object(roundtrip, "_save", side_effect=lose_first_write) as attempt:
            result = self.submit()
        self.assertEqual(result["status"], "outage")
        self.assertNotIn("outcome", result)

    def test_interpretation_comes_from_the_recording(self):
        record = (json.loads(OFFER)["request"]["id"] + "\n").encode("ascii")
        with patch.object(Path, "read_bytes", return_value=record * 2):
            result = self.submit()
        self.assertEqual(result["artifact"]["saved_ids"], [result["request_id"]] * 2)
        self.assertEqual(result["observation"], "duplicate_save")
        verdict = self.interpret(result["artifact"], target=FILE_CREATE)
        self.assertEqual(verdict["outcome"], "supported")
        self.assertEqual(self.history[0].outcome, "supported")
