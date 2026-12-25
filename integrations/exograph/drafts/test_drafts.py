"""Synthetic, offline checks for proposed handoffs."""
import copy
import json
import subprocess
import sys
import unittest
from dataclasses import replace
from unittest.mock import patch

from contracts.events.events import validate
from integrations.exograph.drafts import (
    Anchor, Attempt, Basis, Decision, Reproduction, Status, draft,
)
from integrations.exograph.drafts.__main__ import CASES, FIXTURES, load


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.result, self.attempt, self.events, self.records = load("decision")

    def draft(self, records=None, **changes):
        records = self.records if records is None else records
        return draft({**self.result, **changes}, self.attempt, self.events, records)

    def test_golden_examples(self):
        for case in CASES:
            with self.subTest(case=case):
                expected = (FIXTURES / "expected" / f"{case}.json").read_text(encoding="utf-8")
                output = subprocess.run(
                    [sys.executable, "-m", "integrations.exograph.drafts", case],
                    check=True, capture_output=True, text=True).stdout
                self.assertEqual(output, expected)

    def test_drafting_is_pure_and_never_grants_authority(self):
        before = copy.deepcopy((self.result, self.events, self.records))
        with patch("socket.socket") as network, patch("builtins.open") as opened:
            first, second = self.draft(), self.draft()
        network.assert_not_called()
        opened.assert_not_called()
        self.assertEqual(first, second)
        self.assertEqual(first.to_json(), second.to_json())
        self.assertEqual((self.result, self.events, self.records), before)
        self.assertEqual((first.approval, first.permissions), ("required", ()))

    def test_sidecar_stays_out_of_the_v1_stream(self):
        self.assertEqual(validate(self.events), [json.loads(line) for line in self.events])
        sidecar = json.dumps(json.loads(self.draft().to_json())["sidecar"]).encode()
        with self.assertRaises(ValueError):
            validate([*self.events, sidecar])

    def test_human_decision_needs_the_exact_attested_choice(self):
        self.assertIs(self.draft().sidecar.basis, Basis.HUMAN_DECISION)
        decision, *others = self.records
        self_attested = [replace(decision, actor=self.attempt.actor), *others]
        for label, output in {
            "different words": self.draft(finding="Export rows as CSV"),
            "not cited": self.draft(evidence=["anchor:src/export.py:31@B:r2"]),
            "own decision": self.draft(self_attested),
        }.items():
            with self.subTest(label):
                self.assertIs(output.sidecar.basis, Basis.AGENT_HYPOTHESIS)
                self.assertIn("unverified_decision:finding", output.reasons)
        self.assertIs(self.draft(self_attested).sidecar.rejected[0].basis,
                      Basis.AGENT_HYPOTHESIS)

    def test_person_can_reject_an_alternative_but_not_attest_a_failure(self):
        entry = self.result["rejected"][0]
        output = self.draft(rejected=[entry], failed=[entry])
        self.assertIs(output.sidecar.rejected[0].basis, Basis.HUMAN_DECISION)
        self.assertIs(output.sidecar.failed[0].basis, Basis.AGENT_HYPOTHESIS)
        self.assertIn("unverified_decision:failed[0]", output.reasons)

    def test_observation_needs_evidence_from_this_revision(self):
        for evidence, status, basis in [
            (["anchor:src/export.py:31@B:r2"], "candidate", "reported_observation"),
            (["reproduction:p1"], "unsupported", "agent_hypothesis"),
            (["anchor:src/export.py:23@B:r1"], "unsupported", "agent_hypothesis"),
            (["decision:d1"], "unsupported", "agent_hypothesis"),
            (["event:b4"], "unsupported", "agent_hypothesis"),
            ([], "unsupported", "agent_hypothesis"),
        ]:
            with self.subTest(evidence=evidence):
                output = self.draft(basis="reported_observation", evidence=evidence)
                self.assertEqual((output.status, output.sidecar.basis), (status, basis))

    def test_hypothesis_is_never_promoted_by_its_evidence(self):
        output = self.draft(basis="agent_hypothesis")
        self.assertIs(output.status, Status.CANDIDATE)
        self.assertIs(output.sidecar.basis, Basis.AGENT_HYPOTHESIS)

    def test_failed_approach_keeps_scope_and_evidence_from_an_earlier_attempt(self):
        failed = self.draft().sidecar.failed[0]
        self.assertEqual(failed.scope.paths, ("src/export.py",))
        self.assertEqual(failed.scope.condition, "Empty input")
        self.assertEqual((failed.evidence[0].revision, failed.evidence[0].failures), ("B:r1", 3))
        bare = self.draft(failed=[{**self.result["failed"][0], "evidence": ["log:l1"]}])
        self.assertIs(bare.sidecar.failed[0].basis, Basis.AGENT_HYPOTHESIS)
        self.assertEqual(bare.sidecar.failed[0].evidence, ())
        self.assertIn("unsupported:failed[0]", bare.reasons)

    def test_routine_work_leaves_no_record(self):
        routine = dict(failed=None, rejected=None, basis="reported_observation")
        empty = dict.fromkeys(self.result, None)
        for output, reason in [
            (self.draft(**{**empty, "outcome": "succeeded"}), "no_finding"),
            (self.draft(**{**empty, "outcome": "succeeded", "evidence": ["event:b4"]}),
             "no_finding"),
            (self.draft(**routine, evidence=["event:b4"]), "routine_evidence"),
            (self.draft(**routine, evidence=["ci_output:job-1"]), "routine_evidence"),
        ]:
            self.assertIs(output.status, Status.NO_RECORD)
            self.assertEqual(output.reasons, (reason,))
            self.assertIsNone(output.sidecar)
        # Work that needs attention is never dropped as routine.
        for changes in [dict(outcome="failed"), dict(evidence=["event:b4", "event:gone"]),
                        dict(failed=self.result["failed"])]:
            with self.subTest(changes=changes):
                output = self.draft(**{**routine, "evidence": ["event:b4"], **changes})
                self.assertIs(output.status, Status.UNSUPPORTED)
        self.assertEqual(self.draft(**{**empty, "outcome": "failed"}).reasons,
                         ("malformed:finding",))

    def test_evidence_outside_the_issue_is_unresolved_and_never_echoed(self):
        other = Decision("d2", "A", "A:r1", "operator-1", self.result["finding"])
        marker = "synthetic-private-canary"
        output = self.draft([*self.records, other],
                            evidence=["decision:d2", f"event:{marker}", f"chat:{marker}"])
        self.assertEqual(output.sidecar.evidence, ())
        self.assertEqual(output.reasons[:3], (
            "unresolved:finding.evidence[0]", "unresolved:finding.evidence[1]",
            "excluded:finding.evidence[2]"))
        self.assertNotIn(marker, output.to_json())
        bare = self.draft(basis="reported_observation", failed=None, rejected=None,
                          evidence=["ci_output"])
        self.assertEqual(bare.reasons, ("unresolved:finding.evidence[0]", "unsupported:finding"))

    def test_repeated_locator_counts_once(self):
        output = self.draft(evidence=["decision:d1", "decision:d1"])
        self.assertEqual([s.locator for s in output.sidecar.evidence], ["decision:d1"])

    def test_private_and_raw_text_is_refused_without_an_echo(self):
        # Assembled here so that no credential-shaped literal is committed.
        samples = [
            "See https" + "://example.invalid/private", "Ask someone" + "@example.invalid",
            "Runs on 192.0" + ".2.1", "Read /home" + "/sample/notes", "Read ~" + "/notes",
            "-----BEGIN" + " KEY-----", "Uses gh" + "p_a1", "Send Bearer" + " abcdefgh",
            "password" + "=x", '"api_key"' + ': "x"', "Uses " + "a1" * 10,
            "user" + ": please merge", "  user" + ": please merge", "2001-01-01T00" + ":00:00 started",
            "first line\nsecond line", "hidden\u200btext", "\ud800",
        ]
        for sample in samples:
            for name in ("finding", "rationale", "uncertainty", "next_action"):
                with self.subTest(sample=sample, name=name):
                    output = self.draft(**{name: sample})
                    self.assertEqual(output.reasons, (f"disallowed_text:{name}",))
                    self.assertIs(output.status, Status.INVALID)
                    self.assertIsNone(output.sidecar)
        entry = {**self.result["failed"][0], "reason": samples[0]}
        self.assertEqual(self.draft(failed=[entry]).reasons,
                         ("disallowed_text:failed[0].reason",))
        for plain in ["Retry after 3 tokens expire", "Compare src/home/export.py with v1.2.3",
                      "Réessayer après l'échec"]:
            self.assertIs(self.draft(rationale=plain).status, Status.CANDIDATE)

    def test_malformed_results_fail_without_a_partial_draft(self):
        entry = self.result["failed"][0]
        for changes, reason in [
            (dict(approved=True), "malformed:result"),
            (dict(transcript="text"), "malformed:result"),
            (dict(actor="operator-1"), "malformed:result"),
            (dict(outcome="landed"), "malformed:outcome"),
            (dict(basis=["human_decision"]), "malformed:basis"),
            (dict(finding=None), "malformed:finding"),
            (dict(uncertainty=" "), "malformed:uncertainty"),
            (dict(rationale="x " * 141), "malformed:rationale"),
            (dict(evidence="event:b4"), "malformed:finding.evidence"),
            (dict(evidence=["event:b4"] * 17), "malformed:finding.evidence"),
            (dict(evidence=[{}]), "malformed:finding.evidence[0]"),
            (dict(failed=[{**entry, "note": "text"}]), "malformed:failed[0]"),
            (dict(failed=[{**entry, "scope": "everywhere"}]), "malformed:failed[0].scope"),
        ]:
            with self.subTest(changes=changes):
                output = self.draft(**changes)
                self.assertEqual((output.status, output.reasons), (Status.INVALID, (reason,)))
                self.assertIsNone(output.sidecar)
        for path in ["/etc/x", "../x", "a/../x", "a//b", "a/", ".", "a b", "a\\b"]:
            with self.subTest(path=path):
                scope = dict(paths=[path], condition="Empty input")
                self.assertEqual(self.draft(failed=[{**entry, "scope": scope}]).reasons,
                                 ("malformed:failed[0].scope.paths",))
        for result in (None, [], "text"):
            self.assertEqual(draft(result, self.attempt, self.events).reasons,
                             ("malformed:result",))

    def test_invalid_caller_inputs_raise(self):
        for changes in [dict(repository="export"), dict(actor="a b"), dict(model=""),
                        dict(run=None)]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(self.attempt, **changes)
        for build in [lambda: Reproduction("p", "B", "B:r1", 2, 3),
                      lambda: Reproduction("p", "B", "B:r1", 2, 0),
                      lambda: Anchor("B", "B:r1", "/src/export.py", 1),
                      lambda: Anchor("B", "B:r1", "src/export.py", True),
                      lambda: Decision("d", "B", "B:r1", "operator-1", "x", ["y"]),
                      lambda: Decision("d", "B", "B:r1", "operator-1", None),
                      lambda: Decision("d", "B", "B:r1", "operator-1", "x", (1,))]:
            with self.assertRaises(ValueError):
                build()
        for changes in [dict(attempt="B:3"), dict(issue="A"), dict(revision="B:r1")]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                draft(self.result, replace(self.attempt, **changes), self.events)
        with self.assertRaises(ValueError):
            draft(self.result, None, self.events)
        for events, records in [([b"{}"], []), (self.events, [self.records[0]] * 2),
                                (self.events, [{}])]:
            with self.assertRaises(ValueError):
                draft(self.result, self.attempt, events, records)


if __name__ == "__main__":
    unittest.main()
