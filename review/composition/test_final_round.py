"""Replay the final review with synthetic case receipts and held dispositions."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review.composition.final_round import classify
from review.disposition_state.state import AccessDenied
from review.test_receipts.receipt import receipt


FIXTURES = Path(__file__).resolve().with_name("fixtures")
BLOCKER = dict(id="B1", severity="blocker", scope="in", claim="Wide rows disappear")
PROOF = dict(command="grid wide", observed="All rows present")


class FinalRoundTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.events = [json.loads(line) for line in
                       (FIXTURES / "final.jsonl").read_text().splitlines()]
        self.final = self.events[-1]
        self.nit = self.final["findings"][0]
        self.inventory = json.loads((FIXTURES / "inventory.json").read_text())
        self.receipts = [receipt(FIXTURES / "inventory.json", [FIXTURES / "report.json"])]
        self.options = dict(issue="grid", head="grid-b")

    def check(self, expected):
        result = classify(self.events, self.inventory, self.receipts, **self.options)
        self.assertEqual(result["classification"], expected, result)
        return result

    def invoke(self, code=0):
        history = self.home / "history"
        history.write_text("\n".join(map(json.dumps, self.events)))
        path = self.home / "receipt"
        path.write_text(json.dumps(self.receipts[0]))
        options = ["--issue", self.options["issue"], "--head", self.options["head"]]
        for key, flag in (("eligible", "--eligible"), ("humans", "--human")):
            for actor in self.options.get(key, []):
                options.extend([flag, actor])
        if "policy" in self.options:
            policy = self.home / "policy"
            policy.write_text(json.dumps(self.options["policy"]))
            options.extend(["--policy", policy])
        run = subprocess.run(
            [sys.executable, "-m", "review.composition.final_round", history,
             FIXTURES / "inventory.json", path, *options],
            cwd=FIXTURES.parents[2], capture_output=True, text=True, timeout=10,
            env=dict(HOME=str(self.home), PATH=os.defpath, PYTHONDONTWRITEBYTECODE="1",
                     PYTHONNOUSERSITE="1"))
        self.assertEqual(run.returncode, code, run)
        if code == 2:
            self.assertEqual(run.stdout, "")
            self.assertEqual(run.stderr, "Access unavailable\n")
        else:
            return json.loads(run.stdout)

    def test_acknowledged_nit_is_advisory_while_gate_remains(self):
        before = deepcopy((self.events, self.inventory, self.receipts))
        result = self.check("advisory_only")
        self.assertEqual(result, self.invoke())
        self.assertEqual(result["disposition"]["reason"], "missing held disposition")
        self.assertIsNone(result["disposition"]["recommendation"])
        self.assertEqual(result["findings"]["wording"]["reason"], "acknowledged_nit")
        self.assertEqual(before, (self.events, self.inventory, self.receipts))

    def test_explicit_absence_differs_from_omitted_findings(self):
        self.final["findings"] = []
        self.assertEqual(self.check("no_open_findings")["findings"], {})
        del self.final["findings"]
        self.assertIn("incomplete_events", self.check("held")["problems"])

    def test_acknowledgment_must_be_explicit_and_current(self):
        del self.nit["acknowledged"]
        self.nit["claim"] = "Acknowledged nit"
        self.check("held")
        for value in (1, False, "true", None):
            self.nit["acknowledged"] = value
            self.check("held")
        self.nit.update(scope="out", severity="should-fix")
        row = self.check("advisory_only")["findings"]["wording"]
        self.assertEqual(row["reason"], "out_of_scope")
        self.assertEqual(row["scope"], "out")

    def test_unresolved_B1_survives_omission_and_matching_receipt(self):
        self.events[1]["findings"] = [BLOCKER]
        result = self.check("independent_review")
        self.assertEqual(result["composition"]["status"], "matched")
        self.assertEqual(result["findings"]["B1"]["reason"], "unresolved_blocker")
        self.assertEqual(result["findings"]["wording"]["category"], "follow_up")
        self.assertEqual(result["disposition"]["unresolved"], ["B1"])

    def test_disputed_alias_cannot_downgrade_a_blocker(self):
        self.events[3]["findings"] = [BLOCKER]
        self.nit["same_as"] = "B1"
        row = self.check("independent_review")["findings"]["B1"]
        self.assertEqual(row["severity"], "blocker")
        self.assertEqual(row["reports"], ["r3", "r5"])
        self.assertEqual(row["reason"], "disputed_rating")

    def test_blocker_remains_visible_under_stale_or_missing_evidence_hold(self):
        self.events[1]["findings"] = [BLOCKER]
        self.options["head"] = "grid-c"
        stale = self.check("held")
        self.assertIn("current_revision", stale["problems"])
        self.options["head"] = "grid-b"
        self.receipts.clear()
        missing = self.check("held")
        self.assertIn("missing_current_receipt", missing["composition"]["problems"])
        for result in (stale, missing):
            self.assertEqual(result["findings"]["B1"]["category"], "independent_review")
            self.assertEqual(result["disposition"]["unresolved"], ["B1"])

    def test_explicit_dispute_even_without_competing_rating(self):
        self.nit["severity_disputed"] = True
        self.check("independent_review")

    def test_new_fifth_round_should_fix_and_later_verification_regression(self):
        self.final["findings"].append(dict(BLOCKER, severity="should-fix", acknowledged=True))
        row = self.check("independent_review")["findings"]["B1"]
        self.assertEqual(row["reason"], "unresolved_should-fix")
        self.events.append(dict(id="verify", minute=6, kind="verification", issue="grid",
                                verifier="checker", revision="grid-b",
                                findings=[dict(BLOCKER, id="B2")]))
        result = self.check("held")
        self.assertEqual(result["findings"]["B2"]["category"], "independent_review")
        self.assertEqual(result["findings"]["B2"]["reason"], "verification_regression")
        self.assertEqual(result["disposition"]["status"], "refused")

    def test_free_form_and_missing_ratings_never_become_follow_ups(self):
        for value in ("Nit", "minor", "nit ", None, []):
            self.nit["severity"] = value
            result = self.check("held")
            self.assertIsNone(result["findings"])
            self.assertIn("wording: unknown_severity", result["problems"])
        del self.nit["severity"]
        self.check("held")

    def test_report_all_invalid_findings_without_partial_classification(self):
        self.nit.update(scope="maybe", claim="   ")
        self.final["findings"].append(dict(BLOCKER, severity="Nit"))
        self.final["findings"].append(dict(id="B2", severity="blocker", scope="in"))
        result = self.check("held")
        self.assertIsNone(result["findings"])
        self.assertEqual(result["problems"], [
            "wording: unknown_scope", "wording: missing_claim",
            "B1: unknown_severity", "B2: missing_claim"])

    def test_stale_head_or_incomplete_fifth_review(self):
        self.options["head"] = "grid-c"
        self.assertIn("current_revision", self.check("held")["problems"])
        self.options["head"] = "grid-b"
        for change in (dict(reviewer="WRITER"), dict(verdict="clean"), dict(authenticated=False)):
            self.events[-1] = dict(self.final, **change)
            self.check("held")
        self.events.pop()
        self.check("held")
        self.events.extend([self.final, dict(self.final, id="extra", minute=6)])
        self.check("held")

    def test_missing_receipt_and_failed_test_are_different_holds(self):
        self.receipts.clear()
        missing = self.check("held")["composition"]
        self.assertIn("missing_current_receipt", missing["problems"])
        self.assertEqual(missing["cases"][1]["observed"], [])
        report = json.loads((FIXTURES / "report.json").read_text())
        report["results"]["wide"] = "failed"
        path = self.home / "report"
        path.write_text(json.dumps(report))
        self.receipts.append(receipt(FIXTURES / "inventory.json", [path]))
        failed = self.check("held")["composition"]
        self.assertEqual(failed["cases"][1]["observed"], ["failed"])

    def prepare_review_fix(self):
        self.events[0]["revision"] = self.events[1]["revision"] = "grid-a"
        self.events[1]["findings"] = [BLOCKER]
        self.events.insert(2, dict(self.events[0], kind="revised", revision="grid-b",
                                   id="edit", minute=2))
        self.final["fixed"] = [dict(id="B1", evidence=PROOF)]

    def test_downgrade_survives_simultaneous_eligible_fix(self):
        self.prepare_review_fix()
        self.options["eligible"] = ["reader"]
        self.final["findings"].append(dict(self.nit, id="B1"))
        result = self.check("independent_review")
        self.assertEqual(result["disposition"]["unresolved"], [])
        row = result["findings"]["B1"]
        self.assertEqual(row["reason"], "disputed_rating")
        self.assertEqual((row["severity"], row["scope"]), ("blocker", "in"))

    def test_only_eligible_current_fix_removes_an_earlier_blocker(self):
        self.prepare_review_fix()
        self.check("independent_review")
        self.options["eligible"] = ["reader"]
        row = self.check("advisory_only")["findings"]["B1"]
        self.assertEqual(row["category"], "resolved")
        self.assertEqual(row["reason"], "verified_fix")
        self.assertEqual(row["judgments"], [dict(event="r5", decision="fixed")])
        self.final["findings"] = []
        self.assertEqual(self.check("no_open_findings")["findings"]["B1"], row)
        self.events.append(dict(
            id="later", issue="grid", minute=6, kind="adjudication", revision="grid-b",
            review="r5", adjudicator="arbiter", disposition="clear",
            decisions=[dict(id="B1", decision="dismiss", reason="No issue", evidence=PROOF)]))
        self.options["eligible"].append("arbiter")
        refused = self.check("held")
        self.assertIn("unaccepted_disposition", refused["problems"])
        self.assertEqual(refused["findings"]["B1"], row)

    def test_disposition_requires_trusted_policy_or_confirmed_human(self):
        self.options["eligible"] = ["arbiter"]
        self.final["findings"].append(BLOCKER)
        self.events.append(dict(
            id="decision", issue="grid", minute=6, kind="adjudication", revision="grid-b",
            review="r5", adjudicator="arbiter", disposition="clear",
            decisions=[dict(id="B1", decision="dismiss", reason="Required width works",
                            evidence=PROOF)]))
        self.assertEqual(self.check("held")["disposition"]["status"], "missing")
        policy = json.loads((FIXTURES.parents[1] / "disposition_state/policy.json").read_text())
        policy.update(head="grid-b", human_only=True)
        self.options["policy"] = policy
        refused = self.check("held")
        self.assertEqual(refused, self.invoke())
        self.assertEqual(refused["disposition"]["reason"], "human required")
        self.assertEqual(refused["findings"]["B1"]["category"], "independent_review")
        policy["human_only"] = False
        agent = self.check("advisory_only")
        self.assertEqual(agent, self.invoke())
        self.assertEqual(agent["disposition"]["status"], "routed")
        self.assertEqual(agent["findings"]["B1"]["reason"], "dismissed")
        del self.options["policy"]
        self.options["humans"] = ["arbiter"]
        human = self.check("advisory_only")
        self.assertEqual(human, self.invoke())
        self.assertEqual(human["disposition"]["recommendation"], "check")
        self.assertEqual(human["findings"]["B1"]["reason"], "dismissed")

    def test_explicit_dispute_survives_routed_dismissal(self):
        self.options.update(eligible=["arbiter"], humans=["arbiter"])
        self.final["findings"].append(dict(BLOCKER, severity_disputed=True))
        self.events.append(dict(
            id="decision", issue="grid", minute=6, kind="adjudication", revision="grid-b",
            review="r5", adjudicator="arbiter", disposition="clear",
            decisions=[dict(id="B1", decision="dismiss", reason="Required width works",
                            evidence=PROOF)]))
        result = self.check("independent_review")
        self.assertEqual(result["disposition"]["status"], "routed")
        self.assertEqual(result["findings"]["B1"]["reason"], "disputed_rating")

    def test_access_precedes_unknown_severity_and_covers_all_sources(self):
        self.nit["severity"] = "unclear"
        self.options["policy"] = {}
        for source in (self.nit, self.inventory, self.receipts[0], self.options["policy"]):
            source["authorized"] = None
            with self.assertRaises(AccessDenied):
                classify(self.events, self.inventory, self.receipts, **self.options)
            del source["authorized"]
        self.receipts[0]["authorized"] = False
        self.invoke(2)
