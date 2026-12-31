"""Synthetic South decisions presented after the producer and ledger are gone."""
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.direct_replay.__main__ import ACCESS, APPROVAL, SAMPLES
from experiments.direct_replay.adapter import INPUTS, Survey, execute, initialize
from experiments.proposal_intake.gap_demo import PREMISE, SOURCES, SOUTH
from integrations.exograph.direct_replay_export.applicability import Decision, check
from integrations.exograph.direct_replay_export.evidence import export, verify


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def reviewed(decision, *, sources=SOURCES, **updates):
    """Issue a new, independently readable synthetic revision with a valid v1 ID."""
    request = dict(json.loads(SOUTH), **updates)
    del request["id"]
    request["id"] = "gap-" + sha256(canonical(request).encode()).hexdigest()
    premise = replace(PREMISE, proposal=canonical(request), sources=sources)
    return replace(decision, premise=premise, access=replace(decision.access, readable=sources))


def procedure(**changes):
    prefix, plan = json.loads(SOUTH)["question"].rsplit("\n", 1)
    return prefix + "\n" + canonical(dict(json.loads(plan), **changes))


class ApplicabilityTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        reader = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, HOME=reader))
        self.directory = Path(stack.enter_context(TemporaryDirectory()))
        self.proof = Path(reader) / "receipt"
        self.current = replace(ACCESS, observed_at=12)
        self.decision = Decision(PREMISE, self.current, 3000, dict(INPUTS))

    def save(self, **readings):
        with TemporaryDirectory() as producer, patch.dict(os.environ, HOME=producer):
            ledger = Path(producer) / "survey"
            initialize(ledger)
            survey = Survey({key: readings.get(key[0], value) for key, value in SAMPLES.items()})
            grant = dict(approval=APPROVAL, current=ACCESS, now=10)
            result = execute(ledger, SOUTH, instrument=survey, **grant)
            self.assertEqual(survey.starts, 1)
            ref = (result["result"]["result_refs"][0] if result["status"] == "measured"
                   else result["result_ref"])
            receipt = export(ledger, self.directory, SOUTH, ref, **grant)
            self.assertEqual(receipt["status"], "exported")
            self.proof.write_bytes((canonical(receipt) + "\n").encode())
            self.thresholds = {receipt["sha256"]: 3000}
            self.artifact = self.directory / (ref + ".json")
        self.assertFalse(ledger.exists())
        self.receipt = json.loads(self.proof.read_bytes())

    def compare(self, **changes):
        args = dict(current=self.current, approval=APPROVAL, now=12,
                    thresholds=self.thresholds, decision=self.decision)
        artifact, proof = self.artifact.read_bytes(), self.proof.read_bytes()
        with patch.object(Survey, "start", side_effect=AssertionError("repeat trial")):
            report = check(self.directory, self.receipt, **dict(args, **changes))
        self.assertEqual(self.artifact.read_bytes(), artifact)
        self.assertEqual(self.proof.read_bytes(), proof)
        self.assertEqual(self.receipt, json.loads(proof))
        return report

    def test_verify_revise_withdraw_restore_and_replay(self):
        self.save()
        artifact, proof = self.artifact.read_bytes(), self.proof.read_bytes()
        verified = verify(self.directory, SOUTH, self.receipt, approval=APPROVAL,
                          current=replace(ACCESS, observed_at=11), now=11)
        self.assertEqual(verified["result"]["outcome"], "supported")
        d = self.decision
        for change, status, changed, missing in (
                (dict(threshold_mm=3100), "changed", ["threshold_mm"], []),
                (dict(inputs=dict(d.inputs, east="other")), "changed", ["inputs.east"], []),
                (dict(inputs=dict(d.inputs, tank="other")), "changed", ["inputs.tank"], []),
                (dict(inputs={k: v for k, v in INPUTS if k != "tank"}),
                 "incomplete", [], ["inputs.tank"])):
            with self.subTest(change=change):
                self.assertEqual(self.compare(decision=replace(d, **change)),
                                 dict(history="measured", applicability=status,
                                      changed=changed, missing=missing))
        revoked = replace(ACCESS, observed_at=13, granted_projects=frozenset())
        self.assertEqual(self.compare(now=13, current=revoked, decision=replace(d, access=revoked)),
                         {"status": "withheld"})
        fresh = replace(ACCESS, observed_at=14)
        self.assertEqual(self.compare(now=14, current=fresh, decision=replace(d, access=fresh)),
                         dict(history="measured", applicability="applicable", changed=[],
                              missing=[], outcome="supported"))
        self.assertEqual(self.artifact.read_bytes(), artifact)
        self.assertEqual(self.proof.read_bytes(), proof)

    def test_revised_question_procedure_and_prediction(self):
        self.save()
        request = json.loads(SOUTH)
        yes, no = request["hypotheses"]
        prediction = dict(json.loads(yes)["predict"], west="fail")
        rules = request["outcome_rules"]
        rules[canonical(prediction)] = rules.pop(canonical(json.loads(yes)["predict"]))
        for update, field in (
                (dict(question=request["question"].replace("depth", "revised depth")), "question"),
                (dict(question=procedure(replace={"yes": "other line"})), "replace"),
                (dict(hypotheses=[canonical(dict(json.loads(yes), predict=prediction)), no],
                      outcome_rules=rules), "hypotheses.yes.predict")):
            with self.subTest(field=field):
                fresh = reviewed(self.decision, **update)
                self.assertEqual(self.compare(decision=fresh),
                                 dict(history="measured", applicability="changed",
                                      changed=[field], missing=[]))

    def test_authorized_revision_identifies_exact_source(self):
        self.save()
        for i, field in enumerate(("decision_refs", "evidence_refs")):
            old = SOURCES[i]
            new = replace(old, revision="sha256:" + "f" * 64)
            sources = SOURCES[:i] + (new,) + SOURCES[i + 1:]
            pins = [s.replace(old.revision, new.revision) for s in json.loads(SOUTH)[field]]
            fresh = reviewed(self.decision, sources=sources, **{field: pins})
            with self.subTest(field=field):
                self.assertEqual(self.compare(decision=fresh),
                                 dict(history="measured", applicability="changed",
                                      changed=[f"{field}[{old.ref}].revision"], missing=[]))
                # Neither revision can stand in for the other's grant.
                self.assertEqual(self.compare(decision=replace(fresh, access=self.current)),
                                 {"status": "withheld"})
                self.assertEqual(self.compare(decision=fresh, current=fresh.access),
                                 {"status": "withheld"})

    def test_unrelated_edits_preserve_a_refutation(self):
        self.save(east="fail", west="fail")
        fresh = reviewed(self.decision, question=procedure(max_cost=4))
        self.assertNotEqual(json.loads(fresh.premise.proposal)["id"], APPROVAL.request_id)
        other = replace(SOURCES[0], ref="unrelated")
        access = replace(self.current, readable=SOURCES + (other,))
        pretty = replace(PREMISE, proposal=json.dumps(json.loads(SOUTH), indent=2))
        for decision in (self.decision, fresh, replace(self.decision, premise=pretty, access=access)):
            self.assertEqual(self.compare(decision=decision),
                             dict(history="measured", applicability="applicable",
                                  changed=[], missing=[], outcome="refuted"))
        self.assertEqual(self.compare(decision=replace(self.decision, threshold_mm=2900)),
                         dict(history="measured", applicability="changed",
                              changed=["threshold_mm"], missing=[]))

    def test_broken_pins_are_distinct_from_revoked_read_access(self):
        self.save()
        pins = json.loads(SOUTH)["evidence_refs"]
        dropped = reviewed(self.decision, sources=SOURCES[:-1], evidence_refs=pins[:-1])
        self.assertEqual(self.compare(decision=dropped),
                         dict(history="measured", applicability="incomplete", changed=[],
                              missing=[f"evidence_refs[{SOURCES[-1].ref}]"]))
        pins[0] = SOURCES[1].ref + "@sha256:" + "c" * 64
        stale = reviewed(self.decision, evidence_refs=pins)
        self.assertEqual(self.compare(decision=stale),
                         dict(history="measured", applicability="incomplete", changed=[],
                              missing=[f"evidence_refs[{SOURCES[1].ref}].revision"]))
        denied = replace(stale.access, readable=SOURCES[1:])
        self.assertEqual(self.compare(decision=replace(stale, access=denied)),
                         {"status": "withheld"})

    def test_incomplete_plan_still_reports_threshold_change(self):
        self.save()
        revised = reviewed(self.decision, question=procedure(controls=[]))
        self.assertEqual(self.compare(decision=replace(revised, threshold_mm=3100)),
                         dict(history="measured", applicability="incomplete",
                              changed=["threshold_mm"], missing=["controls"]))

    def test_open_and_incomplete_never_refute(self):
        for readings in (dict(tank="fail"), dict(west="fail")):
            with self.subTest(readings=readings):
                self.save(**readings)
                self.assertEqual(self.compare(), dict(history="open", applicability="open",
                                                      changed=[], missing=[]))
                self.artifact.write_bytes(b"{}")
                self.assertEqual(self.compare(), dict(history="incomplete", applicability="incomplete",
                                                      changed=[], missing=["evidence"]))

    def test_missing_conditions_and_invalid_requests(self):
        self.save()
        d = self.decision
        for options, field in (
                (dict(thresholds={"other": 3000}), "original.threshold_mm"),
                (dict(thresholds=None), "original.threshold_mm"),
                (dict(decision=replace(d, threshold_mm=True)), "threshold_mm"),
                (dict(decision=replace(d, inputs=None)), "inputs"),
                (dict(decision=reviewed(d, question=procedure(controls=[]))), "controls"),
                (dict(decision=replace(d, premise=replace(PREMISE, proposal="{}"))), "id"),
                (dict(decision=replace(d, premise=replace(PREMISE, proposal=SOUTH.replace(
                    "threshold?", "different threshold?")))), "id")):
            with self.subTest(field=field):
                self.assertEqual(self.compare(**options),
                                 dict(history="measured", applicability="incomplete",
                                      changed=[], missing=[field]))

    def test_both_views_checked_before_opening_artifact(self):
        self.save()
        with patch.object(Path, "lstat", side_effect=AssertionError("storage accessed")):
            for change in (dict(observed_at=11), dict(expires_at=12), dict(recipient="other"),
                           dict(attempt_id="b" * 32), dict(granted_projects=frozenset({"Harbour"})),
                           dict(readable=SOURCES[:-1]), dict(readable=SOURCES + SOURCES)):
                denied = replace(self.current, **change)
                with self.subTest(change=change):
                    self.assertEqual(self.compare(current=denied), {"status": "withheld"})
                    self.assertEqual(self.compare(decision=replace(self.decision, access=denied)),
                                     {"status": "withheld"})
            for options in (dict(approval=None), dict(decision=None), dict(current=None),
                            dict(approval=replace(APPROVAL, expires_at=12))):
                self.assertEqual(self.compare(**options), {"status": "withheld"})
