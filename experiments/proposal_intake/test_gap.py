from contextlib import ExitStack
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from experiments.proposal_intake.gap import Compatibility, check_export
from experiments.proposal_intake.gap_demo import GRANTS, PREMISE, SOURCES, SOUTH, SURVEY, replay


def canonical(data):
    return json.dumps(data, separators=(",", ":"), sort_keys=True)


def evaluate(text=SOUTH, **options):
    inputs = dict(executor=SURVEY, current=SOURCES, premise=PREMISE,
                  granted_projects=GRANTS, cost_unit="survey points")
    return check_export(text, **dict(inputs, **options))


def reviewed(request, *, executor=SURVEY, sources=SOURCES):
    """Re-pin a synthetic alternative to exercise checks beyond identity."""
    fields = dict(request)
    del fields["id"]
    identity = "gap-" + sha256(canonical(fields).encode()).hexdigest()
    text = canonical(dict(fields, id=identity))
    return evaluate(text, premise=replace(PREMISE, proposal=text, sources=sources),
                    executor=executor, current=sources)


class GapTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, HOME=home))
        self.request = json.loads(SOUTH)
        self.identity = self.request["id"]

    def test_public_bytes_and_no_launches(self):
        self.assertEqual(len(SOUTH.encode()), 1568)
        self.assertEqual(sha256(SOUTH.encode()).hexdigest(),
                         "60d4c09875ad4b94a6c6785f726617d90a2de7b066ab88f4cba1e16b4b3ad842")
        with ExitStack() as stack:
            blocked = [stack.enter_context(patch(target, side_effect=AssertionError(target)))
                       for target in ("subprocess.Popen", "os.system", "socket.socket.connect",
                                      "socket.getaddrinfo", "experiments.proposal_intake.intake.check",
                                      "scheduling.exploration.scheduler.Scheduler.claim",
                                      "providers.budget.ledger.Ledger.reserve", "builtins.open", "io.open")]
            results = replay()
            for call in blocked:
                call.assert_not_called()
        self.assertEqual(results, {
            "retry_only": Compatibility("unsupported", self.identity, ("test_id",)),
            "missing_control": Compatibility("unsupported", self.identity, ("controls",)),
            "wrong_unit": Compatibility("unsupported", self.identity, ("cost_unit",)),
            "stale": Compatibility("incomplete", self.identity, ("references",)),
            "exact": Compatibility("compatible", self.identity),
        })
        for result in results.values():
            self.assertEqual(result.clearance, "human_required")
            self.assertEqual(set(asdict(result)), {"status", "request_id", "fields", "clearance"})

    def test_each_declared_capability_and_all_shortfalls(self):
        for field, value in (
                ("name", "another survey"), ("failed", frozenset({"east"})),
                ("replace", {"no": "calibrated sounding line"}),
                ("causes", dict(SURVEY["causes"], yes={"kind": "test", "name": "South gauge"})),
                ("supported", dict(SURVEY["supported"], east="fail")),
                ("refuted", dict(SURVEY["refuted"], west="pass")),
                ("observations", frozenset({"east", "tank"}))):
            with self.subTest(field=field):
                result = evaluate(executor=dict(SURVEY, **{field: value}))
                self.assertEqual(result, Compatibility("unsupported", self.identity, (field,)))
        executor = dict(SURVEY, observations=frozenset(), controls=frozenset(), cost_bound=3)
        self.assertEqual(evaluate(executor=executor).fields, ("controls", "observations", "max_cost"))
        self.assertEqual(evaluate(executor=dict(SURVEY, observations=SURVEY["observations"] | {"extra"},
                                                cost_bound=1)).status, "compatible")

    def test_absence_is_not_a_declared_mismatch(self):
        for field in SURVEY:
            with self.subTest(field=field):
                profile = SURVEY.copy()
                del profile[field]
                self.assertEqual(evaluate(executor=profile).status, "incomplete")
        for options in (dict(cost_unit=None), dict(executor=None), dict(premise=None),
                        dict(executor=dict(SURVEY, cost_bound=True)), dict(granted_projects=None)):
            self.assertEqual(evaluate(**options).status, "incomplete")

    def test_each_pin_needs_current_access_without_disclosing_sources(self):
        withheld = Compatibility("incomplete", self.identity, ("references",))
        for n, source in enumerate(SOURCES):
            with self.subTest(n=n):
                rest = SOURCES[:n] + SOURCES[n + 1:]
                self.assertEqual(evaluate(current=rest), withheld)
                self.assertEqual(evaluate(current=SOURCES + (source,)), withheld)
                self.assertEqual(evaluate(granted_projects=GRANTS - {source.project}), withheld)
                for changed in (replace(source, revision="sha256:" + "a" * 64),
                                replace(source, project="Elsewhere")):
                    self.assertEqual(evaluate(current=rest + (changed,)), withheld)
                stale = rest + (replace(source, revision="sha256:" + "a" * 64),)
                self.assertEqual(evaluate(current=stale, premise=replace(PREMISE, sources=stale)),
                                 withheld)

    def test_missing_receipt_even_if_remaining_refs_are_readable(self):
        self.request["evidence_refs"].pop()
        self.assertEqual(reviewed(self.request, sources=SOURCES[:-1]).fields, ("references",))
        self.request["evidence_refs"].append(self.request["evidence_refs"][-1])
        self.assertEqual(reviewed(self.request, sources=SOURCES[:-1]).fields, ("references",))

    def test_measurement_is_separate_from_the_final_two_procedure_lines(self):
        question = self.request["question"]
        multiline = question.replace("threshold?", "threshold?\nUse the recorded survey.")
        self.assertEqual(reviewed(dict(self.request, question=multiline)).status, "compatible")
        human = question.removeprefix("measurable: ")
        self.assertEqual(reviewed(dict(self.request, question=human)).fields, ("question",))

    def test_non_object_and_oversize_canonical_export(self):
        for text in ("null", "[]"):
            self.assertEqual(evaluate(text), Compatibility("incomplete", None, ("request",)))
        fields = dict(self.request)
        del fields["id"]
        fields["decision_refs"] = [
            "org:" + "\U0001f600" * 165 + f".md#^{n:012x}@" + SOURCES[0].revision
            for n in range(32)]
        identity = "gap-" + sha256(canonical(fields).encode()).hexdigest()
        request = dict(fields, id=identity)
        text = json.dumps(request, ensure_ascii=False)
        self.assertLess(len(text.encode()), 65536)
        self.assertGreater(len(canonical(request)), 65536)
        self.assertEqual(evaluate(text), Compatibility("incomplete", identity, ("request",)))

    def test_another_reviewed_plan_with_headroom_and_different_prediction(self):
        prefix, raw = self.request["question"].rsplit("\n", 1)
        plan = dict(json.loads(raw), replace={"yes": "another instrument"}, max_cost=3)
        self.request["question"] = prefix + "\n" + canonical(plan)
        yes = json.loads(self.request["hypotheses"][0])
        prediction = dict(yes["predict"], west="fail")
        self.request["hypotheses"][0] = canonical(dict(yes, predict=prediction))
        rules = self.request["outcome_rules"]
        rules[canonical(prediction)] = rules.pop(canonical(yes["predict"]))
        self.assertEqual(reviewed(self.request).fields, ("replace", "supported"))
        executor = dict(SURVEY, replace=plan["replace"], supported=prediction, cost_bound=3)
        result = reviewed(self.request, executor=executor)
        self.assertEqual(result.status, "compatible")
        self.assertNotEqual(result.request_id, self.identity)
        executor["cost_bound"] = 4
        self.assertEqual(reviewed(self.request, executor=executor).fields, ("max_cost",))

    @patch("experiments.proposal_intake.intake.parse", side_effect=AssertionError)
    @patch("experiments.proposal_intake.intake.check", side_effect=AssertionError)
    def test_invalid_or_changed_export_never_uses_the_retry_parser(self, intake, parser):
        for text in ("{}", None, " " * 65537, '{"id":1,"id":2}', "[" * 1500,
                     SOUTH.replace("tank", "another"), SOUTH.replace('"version":1', '"version":true')):
            self.assertEqual(evaluate(text).status, "incomplete")
        self.assertEqual(evaluate(json.dumps(self.request)), evaluate())
        for retained in ("{}", "{", '{"id":1,"id":2}'):
            self.assertEqual(evaluate(premise=replace(PREMISE, proposal=retained)),
                             Compatibility("incomplete", self.identity, ("premise",)))
        for change in (dict(max_attempts=True), dict(max_attempts=2), dict(approval=True),
                       dict(test_id="retry_after_ack_loss"), dict(question="Repeat as needed")):
            self.assertEqual(reviewed(dict(self.request, **change)).status, "incomplete")
        intake.assert_not_called()
        parser.assert_not_called()

    def test_only_fixture_labels_use_output_links(self):
        prefix, raw = self.request["question"].rsplit("\n", 1)
        for answer, status in (("yes", "incomplete"), ("no", "compatible")):
            change = {answer: "output:setup"}
            plan = dict(json.loads(raw), replace=change)
            self.request["question"] = prefix + "\n" + canonical(plan)
            self.assertEqual(reviewed(self.request, executor=dict(SURVEY, replace=change)).status,
                             status)

    def test_entire_prediction_must_fit_the_v1_observation_key(self):
        request = json.loads(SOUTH.replace("east", "e" * 70))
        self.assertTrue(all(len(key) > 100 for key in request["outcome_rules"]))
        self.assertEqual(reviewed(request).fields, ("outcome_rules",))

    def test_plan_requires_direct_changes_controls_and_a_bounded_cost(self):
        prefix, raw = self.request["question"].rsplit("\n", 1)
        for changes in (dict(controls=[]), dict(controls=["east"]), dict(failed=["east"]),
                        dict(failed=["east", "east"]),
                        dict(replace={}), dict(replace={"yes": "output:setup"}),
                        dict(replace={"yes": "South gauge"}), dict(cost=True), dict(cost=3),
                        dict(max_cost=0), dict(max_cost=2.0), dict(extra=True)):
            with self.subTest(changes=changes):
                plan = dict(json.loads(raw), **changes)
                self.request["question"] = prefix + "\n" + canonical(plan)
                self.assertEqual(reviewed(self.request).status, "incomplete")
        self.request["question"] = prefix + '\n{"cost":1,' + raw[1:]
        self.assertEqual(reviewed(self.request).fields, ("procedure",))

    def test_missing_reading_and_failed_control_cannot_be_negative_results(self):
        for index in (0, 1):
            for bad in ({"east": "fail", "west": "fail"},
                        {"east": "fail", "west": "fail", "tank": "fail"},
                        {"east": "pass", "west": "pass", "tank": "pass", "other": "pass"}):
                request = json.loads(SOUTH)
                hypothesis = json.loads(request["hypotheses"][index])
                rules = request["outcome_rules"]
                rules[canonical(bad)] = rules.pop(canonical(hypothesis["predict"]))
                request["hypotheses"][index] = canonical(dict(hypothesis, predict=bad))
                self.assertEqual(reviewed(request).fields, (("supported", "refuted")[index],))

    def test_outcome_rules_cannot_swap_or_collapse_predictions(self):
        rules = self.request["outcome_rules"]
        for key, value in rules.items():
            rules[key] = "supported" if value == "refuted" else "refuted"
        self.assertEqual(reviewed(self.request).fields, ("outcome_rules",))
        no = json.loads(self.request["hypotheses"][1])
        self.request["hypotheses"][1] = canonical(dict(no, predict=SURVEY["supported"]))
        self.assertEqual(reviewed(self.request).fields, ("outcome_rules",))
