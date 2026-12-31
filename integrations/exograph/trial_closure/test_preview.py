"""Synthetic #314 recovery, #316 admission and #1194 register compatibility."""
from copy import deepcopy
from dataclasses import replace
import json
from unittest import TestCase
from unittest.mock import patch

from examples.exograph_retry_executor import executor
from examples.proposal_roundtrip.roundtrip import FILE_CREATE
from experiments.proposal_intake.__main__ import OFFER, POLICY, SOURCES
from integrations.exograph.trial_closure.preview import FINDINGS, preview
from integrations.exograph.trial_closure.sample import sample


class PreviewTests(TestCase):
    def denied(self, args, **changes):
        self.assertEqual(preview(**dict(args, **changes)), {"status": "withheld"})

    def test_public_recovery_fixture_and_read_only_replay(self):
        with sample() as args:
            history = args["history"].copy()
            before = args["fixture"].read_bytes()
            with patch("subprocess.Popen", side_effect=AssertionError), \
                    patch("socket.socket", side_effect=AssertionError):
                first = preview(**args)
                self.assertEqual(first, preview(**args))
            self.assertEqual(args["fixture"].read_bytes(), before)
            self.assertEqual(args["history"], history)
            self.assertEqual(args["closures"], [])
            self.assertEqual([t.outcome for t in history], ["outage", "supported"])

            # Values from the dated #1194 fixture, using the authorized Quill
            # destination for the receipt in place of the example's Atlas.
            request = json.loads(OFFER)["request"]
            request["evidence_refs"] = ["org/exploration/Quill.md#^d01356a04e09",
                                        "org/exploration/Atlas.md#^df85f254396e",
                                        "org/exploration/Loft.md#^0cfec4a7efee"]
            self.assertEqual(first, dict(
                status="preview", scope=args["report"]["scope"], budget=args["report"]["budget"],
                request=request,
                receipt=dict(request_ref="org/exploration/history.md#^2eb99e8d33a0",
                             attempt=dict(id="a" * 32, ref="b" * 32, error=None, counts=[1, 2, 2])),
                closed=dict(closed_seq=9, receipt_ref="org/exploration/Quill.md#^18089827b231",
                            result=dict(version=1, request_id=request["id"], attempt_id="a" * 32,
                                        result_refs=["b" * 32], outcome="supported",
                                        limitations=["Synthetic local note and discarded reply only."]))))

    def test_reuse_with_manual_or_recovered_closures(self):
        with sample() as args:
            closed = preview(**args)["closed"]
            self.denied(args, closures=[closed], closed_seq=10)
            manual = dict(closed_seq=6, result=dict(closed["result"], request_id="other",
                                                   result_refs=["context"]))
            self.denied(args, closures=[manual])
            manual["result"]["attempt_id"] = "manual"
            self.assertEqual(preview(**dict(args, closures=[manual]))["status"], "preview")
            self.denied(args, closures=[manual, manual])
            for key in ("attempt_id", "request_id", "result_refs"):
                prior = deepcopy(closed)
                prior.update(closed_seq=7)
                prior["result"].update(attempt_id="c" * 32, request_id="other",
                                       result_refs=["d" * 32])
                prior["result"][key] = closed["result"][key]
                self.denied(args, closures=[prior])
            for rows in (None, {}, [{}]):
                self.denied(args, closures=rows)
            for seq in (None, True, 2, 3, 9.0):
                self.denied(args, closed_seq=seq)

    def test_missing_approval_expiry_or_revoked_recipient_prevents_recovery(self):
        with sample() as args, patch("integrations.exograph.trial_closure.preview.reconcile",
                                     side_effect=AssertionError):
            handoff, current = args["handoff"], args["current"]
            self.denied(args, handoff=None)
            self.denied(args, handoff=replace(handoff, approval=None))
            self.denied(args, current=None)
            self.denied(args, now=11)
            limited = replace(POLICY, granted_projects=POLICY.granted_projects - {"Atlas"})
            for change in (dict(recipient="other"), dict(destination="Atlas"),
                           dict(policy=limited), dict(readable=SOURCES[:-1]),
                           dict(observed_at=9), dict(expires_at=10)):
                self.denied(args, current=replace(current, **change))
            expired = replace(handoff.approval, expires_at=10)
            self.denied(args, handoff=replace(handoff, approval=expired))

    def test_changed_premise_and_swapped_result(self):
        with sample() as args:
            changed = (replace(SOURCES[0], revision="r2"), *SOURCES[1:])
            self.denied(args, current=replace(args["current"], readable=changed))
            self.denied(args, findings=FINDINGS[::-1])
            self.denied(args, findings=None)
            self.denied(args, result=replace(args["result"], result_ref="d" * 32))
            handoff = args["handoff"]
            other = replace(handoff.approval, result_ref="d" * 32)
            self.denied(args, handoff=replace(handoff, approval=other))
            for invalid in ("", None, "abc", "G" * 32):
                self.denied(args, handoff=replace(handoff, attempt_id=invalid))
                approval = replace(handoff.approval, result_ref=invalid)
                self.denied(args, handoff=replace(handoff, approval=approval),
                            result=replace(args["result"], result_ref=invalid))

    def test_incompatible_operations_and_damaged_evidence(self):
        with sample(operation=executor.READ_FIRST) as args:
            self.assertEqual(args["result"].trial.outcome, "refuted")
            self.denied(args)
        with sample() as args:
            self.denied(args, report=dict(args["report"], scope=vars(FILE_CREATE)))
            self.denied(args, handoff=replace(args["handoff"], receipt=None))
            report = deepcopy(args["report"])
            report["evidence"]["writes"].pop()
            self.denied(args, report=report)
            args["fixture"].unlink()
            self.denied(args)

    def test_measurement_must_be_the_charged_completion(self):
        with sample() as args:
            charge, completion = args["history"]
            for history in (None, [], [charge], [completion]):
                self.denied(args, history=history)
            for outcome in ("pending", "outage", None, "inconclusive", "failed", "refuted"):
                trial = replace(completion, outcome=outcome)
                self.denied(args, result=replace(args["result"], trial=trial),
                            history=[charge, trial])

    def test_only_verified_single_copy_after_retry_refutes(self):
        with sample(fault="idempotent") as args:
            response = preview(**args)
            self.assertEqual(response["receipt"]["attempt"]["counts"], [1, 1, 1])
            self.assertEqual(response["closed"]["result"]["outcome"], "refuted")
        with sample(fault="partial") as args:
            self.assertIsNone(args["result"])
            self.denied(args)
