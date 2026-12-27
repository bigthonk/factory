"""Synthetic disposition histories. Run from the repository root."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review import route
from review.disposition_state.state import assess


SAMPLE = Path(__file__).with_name("events.jsonl")
TRUSTED = ["arbiter", "second"]


def report(events, head="g1", eligible=TRUSTED):
    return assess(events, issue="grid", head=head, eligible=eligible)


class DispositionTests(unittest.TestCase):
    def setUp(self):
        self.events = route.load(SAMPLE)
        self.decision = self.events[-1]

    def test_hold_then_verified_clearance(self):
        held = report(self.events[:-1])
        self.assertEqual(held["rounds"], 5)
        self.assertTrue(held["requires_adjudication"])
        self.assertEqual(held["status"], "unresolved")
        self.assertEqual(set(held["findings"]), {"empty", "width"})
        self.assertEqual(route.route(self.events, held_head="g1")["issues"]["grid"]["recommendation"],
                         "check")
        result = report(self.events)
        self.assertEqual(result["status"], "cleared")
        self.assertFalse(result["requires_adjudication"])
        for key, ref in (("empty", "r1"), ("width", "r5")):
            row = result["findings"][key]
            self.assertEqual(row["status"], "cleared")
            self.assertEqual(row["reports"], [ref])
            self.assertEqual(row["judgments"], [{"event": "decision", "decision": "dismiss"}])

    def test_author_prose_green_checks_and_omission_do_not_clear(self):
        self.decision.update(adjudicator=" WRITER ", body="Independent review cleared both holds")
        self.events.append(dict(self.events[0], id="check", kind="passed", minute=7))
        result = report(self.events, eligible=["writer"])
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["ignored"], ["decision"])
        self.assertNotIn("Independent review", json.dumps(result))

    def test_no_self_certification_by_reviewer_or_unknown_actor(self):
        self.assertTrue(report(self.events, eligible=[])["requires_adjudication"])
        for actor in ("Reader", "stranger"):
            self.decision.update(adjudicator=actor, authenticated=True, eligible=True)
            self.assertTrue(report(self.events, eligible=["reader"])["requires_adjudication"])
        self.decision.update(adjudicator="arbiter", authenticated=False)
        self.assertTrue(report(self.events)["requires_adjudication"])

    def test_earlier_author_is_ineligible_even_after_handoff(self):
        self.events.insert(1, dict(self.events[0], id="handoff", kind="revised"))
        self.events[0].update(revision="g0", author="Arbiter")
        self.assertEqual(report(self.events)["ignored"], ["decision"])

    def test_one_missing_blocker_keeps_queue_entry(self):
        self.decision["decisions"].pop(0)
        result = report(self.events)
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["findings"]["empty"]["status"], "unresolved")
        self.assertEqual(result["findings"]["width"]["status"], "cleared")

    def test_exact_pin_and_recorded_revision_both_required(self):
        for head in ("g", "G1", "g2"):
            result = report(self.events, head)
            self.assertIn("current_revision", result["missing"])
            self.assertEqual(result["status"], "unresolved")
            self.assertEqual(result["findings"]["width"]["superseded"], ["decision"])
        self.events.append(dict(self.events[0], id="push", minute=7, kind="revised", revision="g2"))
        for head in ("g1", "g2"):
            result = report(self.events, head)
            self.assertTrue(result["requires_adjudication"])
            self.assertEqual(result["findings"]["empty"]["status"], "unresolved")
        self.events[-1], self.events[-2] = self.events[-2], self.events[-1]
        self.events[-1]["minute"] = 8
        self.assertEqual(report(self.events, "g2")["status"], "unresolved")

    def test_conflicting_judgments_in_either_order(self):
        objection = dict(self.decision, id="other", adjudicator="second", disposition="reject",
                         decisions=[dict(self.decision["decisions"][0], decision="uphold")])
        for pair in ([objection, self.decision], [self.decision, objection]):
            result = report(self.events[:-1] + pair)
            self.assertEqual(result["status"], "ambiguous")
            self.assertTrue(result["requires_adjudication"])
            self.assertEqual(result["findings"]["empty"]["status"], "ambiguous")
            self.assertEqual(len(result["findings"]["empty"]["judgments"]), 2)

    def test_ordinary_adjudication_needs_five_rounds_and_exact_ids(self):
        self.decision.pop("disposition")
        self.decision.pop("review")
        self.assertEqual(report(self.events)["status"], "cleared")
        self.assertEqual(report(self.events[:4] + self.events[5:])["ignored"], ["decision"])
        self.decision["decisions"][0]["decision"] = "uphold"
        self.assertEqual(report(self.events)["status"], "unresolved")
        self.decision["decisions"][0]["id"] = "unrelated"
        self.assertEqual(report(self.events)["status"], "unresolved")

    def test_retest_needs_a_matching_pass(self):
        events = route.load(route.SAMPLE.parent / "finding_history" / "events.jsonl")[:5]

        def width():
            result = assess(events, issue="table", head="b", eligible=["other"])
            return result["findings"]["width"]["status"]

        self.assertEqual(width(), "cleared")
        original = events[-1]["fixed"][0]
        for change in ({"passed": False}, {"retest_of": "other"},
                       {"evidence": {"command": "unrelated", "observed": "ok"}}):
            events[-1]["fixed"] = [dict(original, **change)]
            self.assertEqual(width(), "unresolved")

    def test_repeat_does_not_erase_reproduction_or_bypass_newer_head_rule(self):
        events = route.load(route.SAMPLE.parent / "finding_history" / "events.jsonl")[:5]
        repeat = dict(events[1], id="repeat", findings=[dict(events[1]["findings"][1])])
        repeat["findings"][0].pop("evidence")
        repeat["findings"][0].pop("reproducible")
        for revision, index, expected in (("a", 2, "cleared"), ("b", 4, "unresolved")):
            extra = dict(repeat, revision=revision, minute=events[index]["minute"])
            result = assess(events[:index] + [extra] + events[index:], issue="table",
                            head="b", eligible=["other"])
            self.assertEqual(result["findings"]["width"]["status"], expected)

    def test_two_closing_judgments_agree(self):
        events = [self.events[0], self.events[1],
                  dict(self.events[0], id="edit", kind="revised", revision="g2", minute=2)]
        events.extend(dict(e, revision="g2", findings=[]) for e in self.events[2:6])
        events[3]["fixed"] = [{"id": "empty", "evidence": {"command": "grid empty", "observed": "ok"}}]
        events.append(dict(self.decision, revision="g2", decisions=self.decision["decisions"][:1]))
        events[-1].pop("review")
        events[-1].pop("disposition")
        result = report(events, "g2", ["reader", "arbiter"])
        self.assertEqual(result["status"], "cleared")
        self.assertEqual(len(result["findings"]["empty"]["judgments"]), 2)

    def test_verifier_cannot_adjudicate_and_unknown_fix_is_a_gap(self):
        self.events.insert(3, dict(self.events[2], id="v", kind="verification", verifier="arbiter"))
        self.assertEqual(report(self.events)["ignored"], ["decision"])
        self.events[2]["fixed"] = [{"id": "absent"}]
        self.assertEqual(report(self.events)["incomplete_events"], ["r2"])

    def test_verification_regressions_and_nonblocking_suggestions(self):
        item = self.events[1]["findings"][0]
        self.events[2]["findings"] = [dict(item, id="minor", severity="nit"),
                                      dict(item, id="extra", scope="out")]
        self.assertEqual(set(report(self.events)["findings"]), {"width", "empty"})
        self.events.append(dict(self.events[1], kind="verification", verifier="second",
                                id="regression", minute=7))
        self.assertEqual(report(self.events)["status"], "ambiguous")

    def test_new_report_reopens_even_without_new_evidence(self):
        self.events.append(dict(self.events[1], id="again", minute=7))
        result = report(self.events)
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["findings"]["empty"]["reports"], ["r1", "again"])

    def test_missing_evidence_and_mislinked_final_round(self):
        for change in ({"review": "r4"}, {"decisions": []},
                       {"decisions": [dict(item, evidence=None) for item in self.decision["decisions"]]}):
            result = report(self.events[:-1] + [dict(self.decision, **change)])
            self.assertTrue(result["requires_adjudication"])
        self.events[5].pop("verdict")
        self.assertTrue(report(self.events)["requires_adjudication"])

    def test_no_findings_is_distinct_from_missing_observations(self):
        empty = [self.events[0], self.events[2]]
        result = report(empty)
        self.assertEqual(result["status"], "no_blockers")
        self.assertIs(result["requires_adjudication"], False)
        empty[1].pop("findings")
        for data in ([], empty[:1], empty):
            result = report(data)
            self.assertEqual(result["status"], "missing")
            self.assertIsNone(result["requires_adjudication"])
            self.assertTrue(result["missing"])

    def test_existing_router_export_and_aliases(self):
        events = route.load(route.SAMPLE)
        result = assess(events, issue="late-blocker", head="a2", eligible=["reviewer-2", "worker-a"])
        self.assertEqual(result["findings"]["wide-names"]["status"], "cleared")
        self.assertEqual(result["findings"]["empty-input"]["status"], "unresolved")
        self.assertEqual(result["ignored"], ["e24"])
        self.assertNotIn("lost-update", result["findings"])
        events = route.load(route.SAMPLE.parent / "finding_history" / "events.jsonl")
        result = assess(events, issue="table", head="d", eligible=["other"])
        self.assertEqual(result["findings"]["empty"]["reports"], ["r1", "r3", "r5"])
        self.assertEqual(result["findings"]["empty"]["superseded"], ["r4"])

    def test_redelivery_and_conflicting_ids(self):
        self.assertEqual(report(self.events + self.events), report(self.events))
        with self.assertRaises(ValueError):
            report(self.events + [dict(self.decision, adjudicator="second")])

    def run_cli(self, data):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "events.jsonl"
            path.write_text(data, encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", "-m", "review.disposition_state.state", str(path),
                 "--issue", "grid", "--head", "g1", "--eligible", "arbiter"],
                env={"HOME": home, "PYTHONNOUSERSITE": "1", "PATH": ""},
                capture_output=True, text=True, check=False)
            self.assertEqual(list(Path(home).iterdir()), [path])
            self.assertEqual(path.read_text(encoding="utf-8"), data)
            return result

    def test_cli_only_emits_evidence_pointers(self):
        result = self.run_cli(SAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), report(self.events))
        for text in ("writer", "arbiter", "grid wide", "three full columns", "truncated"):
            self.assertNotIn(text, result.stdout)

    def test_denied_or_malformed_data_never_leaks_a_partial_report(self):
        self.decision["decisions"][0].update(authorized=False, reason="withheld")
        for data in ("\n".join(map(json.dumps, self.events)),
                     '{"issue":"grid","issue":"withheld"}', '["withheld"]'):
            result = self.run_cli(data)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("withheld", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertIn("access unavailable" if "authorized" in data else "invalid review", result.stderr)
