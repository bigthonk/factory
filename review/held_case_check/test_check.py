"""Offline comparisons against the exporter, classifier and actual held handoff."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review import route
from review.composition.final_round import classify
from review.disposition_state.state import assess
from review.finding_history.export import prepare
from review.held_case_check.check import check
from review.test_receipts.receipt import read_object, receipt


DATA = Path(__file__).resolve().with_name("fixtures")
DISPOSITION = DATA.parents[1] / "disposition_state"


class HeldCaseTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.events = route.load(DATA / "history.jsonl")
        self.metadata = read_object(DATA / "metadata.json")
        self.inventory = read_object(DATA / "inventory.json")
        self.receipts = [receipt(DATA / "inventory.json", [DATA / "report.json"])]
        self.policy = read_object(DISPOSITION / "policy.json")
        self.options = dict(decision_id="decision", candidate="arbiter",
                            eligible=["arbiter"], policy=self.policy)

    def report(self):
        return check(self.events, self.metadata, self.inventory, self.receipts, **self.options)

    def compare(self, expected="independent_review"):
        """Use the original annotated findings for the separate severity report."""
        facts, replay = prepare(self.events, self.metadata)
        pins = dict(issue="grid", head="g1")
        separate = classify(self.events[:-1] + [dict(self.events[-1], verdict="complete")],
                            self.inventory, self.receipts, **pins)
        router = route.route(replay, held_head="g1")["issues"]["grid"]
        result = self.report()
        self.assertEqual(expected, result["classification"])
        self.assertEqual(result["router"], router["recommendation"])
        self.assertEqual(result["outstanding_ids"],
                         sorted(row["id"] for row in facts["held"]["unresolved"]))
        for key in ("classification", "findings", "disposition"):
            self.assertEqual(result[key], separate[key])
        self.assertEqual(result["evidence"], separate["composition"])
        return result

    def handoff(self):
        # Compare with a separately recorded synthetic decision. The checker
        # never consumes this decision or predicts that it will be accepted.
        _, replay = prepare(self.events, self.metadata)
        decision = route.load(DISPOSITION / "events.jsonl")[-1]
        return assess(replay + [decision], issue="grid", head="g1", route_held=True,
                      eligible=["arbiter"], policy=self.policy)

    def test_downgrade_and_omitted_earlier_finding_survive(self):
        before = deepcopy(self.events)
        result = self.compare()
        self.assertEqual(result["next_reviewer_class"], "independent_agent")
        self.assertEqual(result["outstanding_ids"], ["empty", "width"])
        self.assertEqual(result["findings"]["empty"]["reason"], "disputed_rating")
        self.assertEqual(result["findings"]["empty"]["reports"], ["r1", "r5"])
        self.assertEqual(result["disposition"]["reason"], "missing held disposition")
        self.assertEqual(result["review_rounds_remaining"], 0)
        self.assertEqual(self.events, before)
        self.assertEqual(self.handoff()["status"], "routed")

    def test_advisory_still_needs_an_independent_decision(self):
        self.events[1].update(findings=[], verdict="clean")
        self.events[2].pop("claimed")
        self.events[-1]["findings"][0].pop("same_as")
        result = self.compare("advisory_only")
        self.assertEqual(result["outstanding_ids"], [])
        self.assertEqual(result["next_reviewer_class"], "independent_agent")
        self.assertEqual(result["router"], "adjudicate")
        nit = self.events[-1]["findings"][0]
        nit["severity_disputed"] = True
        self.assertEqual(self.report()["outstanding_ids"], ["zero"])
        nit.pop("severity_disputed")
        nit.pop("acknowledged")
        self.assertIsNone(self.report()["next_reviewer_class"])

    def test_human_only_refuses_agent_and_keeps_both_ids(self):
        self.policy.update(human_only=True, decision_class="reserved")
        result = self.compare()
        self.assertEqual(result["next_reviewer_class"], "independent_human")
        self.assertEqual(result["candidate_status"], "refused")
        separate = self.handoff()
        self.assertEqual(result["reason"], separate["reason"])
        self.assertEqual(result["outstanding_ids"], separate["unresolved"])
        self.policy["kind"] = "human"
        self.assertEqual(self.report()["candidate_status"], "missing")
        self.options["humans"] = ["ARBITER"]
        self.assertEqual(self.report()["candidate_status"], "eligible")
        self.options.pop("policy")
        self.assertEqual(self.report()["next_reviewer_class"], "independent_human")

    def test_scope_change_invalidates_the_permission(self):
        for key in ("case", "issue", "head", "review", "disposition", "adjudicator"):
            with self.subTest(key=key):
                original = self.policy[key]
                self.policy[key] = "other"
                result = self.compare()
                self.assertEqual(result["reason"], self.handoff()["reason"])
                self.assertIsNone(result["next_reviewer_class"])
                self.policy[key] = original
        self.events[-1]["findings"][0].update(scope="out", severity="blocker")
        self.assertEqual(self.compare()["findings"]["empty"]["reason"], "disputed_rating")

    def test_missing_authority_and_explicit_refusal_differ(self):
        self.events[-1]["policy"] = deepcopy(self.policy)
        self.options.pop("policy")
        self.assertEqual(self.report()["candidate_status"], "missing")
        self.options["policy"] = self.policy
        for value, status in ((None, "missing"), (False, "refused")):
            self.policy["verified"] = value
            result = self.report()
            self.assertIsNone(result["next_reviewer_class"])
            self.assertEqual(result["candidate_status"], status)
        self.policy["verified"] = True
        self.options["eligible"] = ["reader"]
        self.assertEqual(self.report()["candidate_status"], "refused")

    def test_alias_of_prior_reviewer_and_unknown_owner(self):
        self.events[1]["reviewer"] = self.metadata["reviewers"][0]["reviewer"] = "earlier"
        self.assertEqual(self.report()["candidate_status"], "missing")
        self.policy["owners"]["earlier"] = " ASH "
        self.assertEqual(self.report()["reason"], "shared ownership")
        self.assertEqual(self.handoff()["reason"], "shared ownership")
        self.options.update(candidate="reader", humans=["reader"], eligible=["reader"], policy=None)
        self.assertEqual(self.report()["candidate_status"], "refused")

    def test_missing_and_failed_rollback_receipts(self):
        report = read_object(DATA / "report.json")
        report["results"].pop("rollback")
        path = self.home / "report.json"
        for expected in ("absent", "failed"):
            if expected == "failed":
                report["results"]["rollback"] = "failed"
            path.write_text(json.dumps(report))
            self.receipts = [receipt(DATA / "inventory.json", [path])]
            result = self.compare("held")
            self.assertIsNone(result["next_reviewer_class"])
            rollback = result["evidence"]["cases"][1]
            self.assertEqual((rollback["suite"], rollback["case"]), ("grid:layout", "rollback"))
            self.assertEqual(rollback["observed"], [expected])
        self.receipts.clear()
        gap = self.compare("held")["evidence"]
        self.assertEqual(gap["cases"][1]["observed"], [])
        self.assertIn("missing_current_receipt", gap["problems"])

    def test_stale_receipt_and_missing_citation(self):
        self.receipts[0]["revision"] = "g0"
        self.assertIn("receipt 1: stale_receipt", self.compare("held")["evidence"]["problems"])
        self.receipts[0]["revision"] = "g1"
        self.events[-1]["test_refs"].pop()
        self.assertEqual(self.compare("held")["evidence"]["cases"][1]["problems"], ["uncited"])

    def test_partial_export_and_moved_pin(self):
        self.metadata["head"] = "g2"
        self.assertIn("head (conflict)", self.report()["export_problems"])
        self.metadata["head"] = "g1"
        self.events[-1].pop("verdict")
        result = self.report()
        self.assertIn("r5.verdict", result["export_problems"])
        self.assertEqual(result["outstanding_ids"], ["empty", "width"])
        self.assertIsNone(result["next_reviewer_class"])

    def test_incomplete_earlier_review_is_not_an_implicit_clean_verdict(self):
        self.events[1]["verdict"] = None
        self.metadata["reviewers"][0]["verdict_complete"] = False
        result = self.report()
        self.assertIn("r1.verdict", result["export_problems"])
        self.assertIsNone(result["next_reviewer_class"])
        self.assertEqual(result["outstanding_ids"], ["empty", "width"])

    def test_cannot_reuse_event_id_or_claim_both_agent_and_human(self):
        self.policy["disposition"] = self.options["decision_id"] = "r5"
        self.assertEqual(self.report()["candidate_status"], "refused")
        self.policy["disposition"] = self.options["decision_id"] = "decision"
        self.options["humans"] = ["arbiter"]
        self.assertEqual(self.report()["candidate_status"], "refused")
        self.assertIsNone(self.report()["next_reviewer_class"])

    def test_export_filters_unsupported_fix_and_preserves_checked_fix(self):
        self.metadata["access_boundary"] = dict(source="local", target="local", redacted=True)
        self.events[1]["findings"][1].update(reproducible=True,
                                            evidence=dict(command="measure", observed="truncated"))
        fix = dict(id="width", evidence=dict(command="measure", observed="visible"))
        self.events[-1]["fixed"] = [fix]
        self.options["eligible"].append("reader")
        self.assertEqual(self.report()["outstanding_ids"], ["empty", "width"])
        fix.update(retest_of="r1", passed=True)
        self.assertEqual(self.report()["outstanding_ids"], ["empty"])
        self.options["eligible"].remove("reader")
        self.assertEqual(self.report()["outstanding_ids"], ["empty", "width"])

    def invoke(self, code, *extra):
        path = self.home / "receipt.json"
        path.write_text(json.dumps(self.receipts[0]))
        metadata = self.home / "metadata.json"
        metadata.write_text(json.dumps(self.metadata))
        policy = self.home / "policy.json"
        policy.write_text(json.dumps(self.policy))
        run = subprocess.run(
            [sys.executable, "-m", "review.held_case_check.check", DATA / "history.jsonl",
             metadata, DATA / "inventory.json", path, "--candidate", "arbiter",
             "--decision-id", "decision", "--eligible", "arbiter", "--policy", policy, *extra],
            cwd=DATA.parents[2], capture_output=True, text=True, timeout=10,
            env=dict(HOME=str(self.home), PATH=os.defpath, PYTHONDONTWRITEBYTECODE="1",
                     PYTHONNOUSERSITE="1"))
        self.assertEqual(run.returncode, code, run)
        if code == 2:
            self.assertEqual(run.stdout, "")
            self.assertNotIn(str(self.home), run.stderr)
        else:
            self.assertEqual(json.loads(run.stdout), self.report())
            return run.stdout

    def test_cli_redaction_and_exit_codes(self):
        self.metadata["access_boundary"] = dict(source="local", target="local", redacted=True)
        output = self.invoke(0)
        for value in ("writer", "reader", "arbiter", "oak", "elm", "ash", "drops a row"):
            self.assertNotIn(value, output)
        self.policy["human_only"] = True
        self.invoke(1)
        self.invoke(2, "--policy", DISPOSITION / "policy.json")

    def test_cli_denied_nested_or_mixed_source_even_on_export_gap(self):
        self.metadata["head"] = "g2"
        self.receipts[0]["extra"] = [{"authorized": None}]
        self.invoke(2)
        self.receipts[0]["extra"] = dict(access_boundary=dict(source="local", target="local",
                                                              redacted=True))
        self.invoke(2)
        self.receipts[0].pop("extra")
        self.policy["authorized"] = False
        self.invoke(2)

    def test_refuse_already_decided_history(self):
        self.events.append(route.load(DISPOSITION / "events.jsonl")[-1])
        with self.assertRaises(ValueError):
            self.report()
