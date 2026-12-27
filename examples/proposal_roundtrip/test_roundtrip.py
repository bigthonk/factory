from contextlib import ExitStack
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.proposal_roundtrip import roundtrip
from examples.proposal_roundtrip.__main__ import replay
from examples.proposal_roundtrip.roundtrip import FIXTURE, run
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

    def test_one_execution_and_two_writes_in_one_disposable_store(self):
        with patch.object(roundtrip, "_save", wraps=roundtrip._save) as save:
            report = replay()
        self.execute.assert_called_once()
        self.assertEqual(report.pop("trials"), 1)
        result = report.pop("authorized")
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
            "observation": "single_save", "outcome": "refuted",
            "artifact": {"request_id": request["id"], "executor_id": FIXTURE.executor_id,
                         "sources": [asdict(s) for s in SOURCES], "saved_ids": [request["id"]]},
        })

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
        def append(path, record):
            with path.open("ab") as stream:
                stream.write(record)
            return True

        with patch.object(roundtrip, "_save", append):
            result = self.submit()
        self.assertEqual(result["artifact"]["saved_ids"], [result["request_id"]] * 2)
        self.assertEqual(result["observation"], "duplicate_save")
        self.assertEqual(result["outcome"], "supported")
        self.assertEqual(self.history[0].outcome, "supported")
