"""Offline follow-through from the original five reviews to one disposition."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review.disposition_state.state import assess
from review.finding_history.export import prepare
from review.held_case_check.check import read_history
from review.held_case_check.reconcile import reconcile
from review.test_receipts.receipt import read_object, receipt


DATA = Path(__file__).resolve().with_name("fixtures")


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.history = read_history(DATA / "history.jsonl")
        self.metadata = read_object(DATA / "metadata.json")
        self.inventory = read_object(DATA / "inventory.json")
        self.receipts = [receipt(DATA / "inventory.json", [DATA / "report.json"])]
        self.policy = read_object(DATA.parents[1] / "disposition_state" / "policy.json")
        self.options = dict(candidate="arbiter", decision_id="decision",
                            eligible=["arbiter"], policy=self.policy)
        self.decision, = read_history(DATA / "clear.jsonl")

    def report(self, *tail):
        return reconcile(self.history, self.metadata, self.inventory, self.receipts,
                         follow_up=tail, **self.options)

    def held(self, status, reason, *tail):
        result = self.report(*tail)
        self.assertEqual((result["status"], result["reason"]), (status, reason))
        self.assertIsNone(result["disposition"])
        self.assertEqual(result["outstanding_ids"], ["empty", "width"])
        for row in result["findings"].values():
            self.assertEqual(row["status"], "pending")
        return result["findings"]

    def test_five_round_snapshots_and_exact_sources(self):
        keys = ("history", "metadata", "inventory", "receipts", "options", "decision")
        before = {key: deepcopy(vars(self)[key]) for key in keys}
        self.held("missing", "adjudication")
        partial = dict(self.decision, decisions=self.decision["decisions"][:1])
        rows = self.held("partial", "width.decision", partial)
        self.assertEqual(rows["empty"]["source"], dict(event="decision", reported_as="zero",
                                                        decision="dismiss"))
        self.assertEqual(rows["width"]["missing"], "decision")
        self.held("stale", "adjudication.revision", dict(self.decision, revision="g0"))
        self.held("refused", "different disposition ID", dict(self.decision, id="reused"))
        result = self.report(self.decision)
        self.assertEqual(result["status"], "cleared")
        self.assertEqual(result["outstanding_ids"], [])
        self.assertEqual(result["findings"]["empty"]["reports"],
                         [dict(event="r1", reported_as="empty"), dict(event="r5", reported_as="zero")])
        self.assertEqual(result["findings"]["width"]["reports"], [dict(event="r1", reported_as="width")])
        _, replay = prepare(self.history + [self.decision], self.metadata)
        gate = assess(replay, issue="grid", head="g1", eligible=["arbiter"],
                      route_held=True, policy=self.policy)
        self.assertEqual(gate["status"], "routed")
        self.assertEqual(result["disposition"], gate["disposition"])
        for key, row in result["findings"].items():
            judgment, = gate["assessment"]["findings"][key]["judgments"]
            self.assertEqual(row["status"], judgment["decision"])
            self.assertEqual(row["source"]["event"], judgment["event"])
        self.assertEqual(result, self.report(self.decision, deepcopy(self.decision)))
        self.assertEqual(result, self.report(self.decision))
        for key in keys:
            self.assertEqual(vars(self)[key], before[key])

    def test_decision_requires_exact_scope_and_order(self):
        for field, value, status, reason in (
                ("issue", "other", "refused", "different issue or case"),
                ("case", "replacement", "refused", "different issue or case"),
                ("review", "r4", "stale", "adjudication.review"),
                ("minute", 5, "stale", "follow-up predates referral"),
                ("adjudicator", "other", "refused", "different adjudicator")):
            with self.subTest(field=field):
                self.held(status, reason, dict(self.decision, **{field: value}))
        for field in ("decisions", "review", "disposition", "revision", "adjudicator"):
            event = self.decision.copy()
            del event[field]
            self.held("missing", "adjudication." + field, event)

    def test_reused_policy_or_second_approval_cannot_fill_a_gap(self):
        for key in ("case", "issue", "head", "review", "disposition"):
            with self.subTest(field=key):
                self.options["policy"] = dict(self.policy, **{key: "other"})
                self.held("refused", "policy outside held case", self.decision)
        self.options["policy"] = self.policy
        other = dict(self.decision, id="another")
        self.held("refused", "multiple dispositions", other, self.decision)
        with self.assertRaises(ValueError):
            self.report(self.decision, dict(self.decision, disposition="reject"))
        self.options["decision_id"] = self.policy["disposition"] = "r5"
        self.held("refused", "decision ID already used")
        with self.assertRaises(ValueError):
            self.report(dict(self.decision, id="r5"))

    def test_repeated_alias_cannot_substitute_for_second_finding(self):
        self.decision["decisions"][1]["id"] = "empty"
        with self.assertRaises(ValueError):
            self.report(self.decision)
        self.decision["decisions"][1]["id"] = "new"
        self.held("refused", "unexpected finding", self.decision)

    def test_invalid_deliveries_take_precedence_over_a_missing_receipt(self):
        self.receipts.clear()
        missing_id = self.decision.copy()
        del missing_id["id"]
        for tail in ((self.decision, dict(self.decision, disposition="reject")),
                     (self.decision, dict(self.decision, id="earlier", minute=6)),
                     (dict(self.decision, id="r5"),), (missing_id,)):
            with self.subTest(tail=tail), self.assertRaises(ValueError):
                self.report(*tail)
        self.held("missing", "missing_current_receipt", self.decision, self.decision)
        self.decision["decisions"][0]["evidence"]["command"] = " "
        with self.assertRaises(ValueError):
            self.report(self.decision)

    def test_recheck_owner_and_trust_before_assigning_evidence(self):
        self.history[1]["reviewer"] = self.metadata["reviewers"][0]["reviewer"] = "first"
        self.held("missing", "missing owner identity", self.decision)
        self.policy["owners"]["first"] = " ASH "
        self.held("refused", "shared ownership", self.decision)
        self.policy["owners"]["first"] = "elm"
        self.policy.update(human_only=True, decision_class="reserved")
        self.held("refused", "human required", self.decision)
        self.policy["kind"] = "human"
        self.held("missing", "missing human confirmation", self.decision)
        self.options["humans"] = [" ARBITER "]
        self.assertEqual(self.report(self.decision)["status"], "cleared")
        self.policy["verified"] = False
        self.held("refused", "verification failed", self.decision)
        self.options.update(policy=None, candidate="reader", eligible=["reader"], humans=["reader"])
        self.held("refused", "candidate involved in the change", dict(self.decision, adjudicator="reader"))

    def test_rejection_and_repair_are_decisions_without_case_clearance(self):
        self.options.update(policy=None, humans=["arbiter"])
        self.decision["decisions"][1].update(decision="uphold", paths=["grid.py"], command="grid wide")
        rejected = self.report(dict(self.decision, disposition="reject"))
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["disposition"], "decision")
        self.assertEqual(rejected["findings"]["width"]["status"], "uphold")
        repair = self.report(dict(self.decision, disposition="repair"))
        self.assertEqual(repair["status"], "repair")
        self.assertEqual(repair["outstanding_ids"], ["width"])
        self.held("refused", "disposition contradicts its decisions", self.decision)

    def test_retest_must_pass_the_ledger(self):
        width = self.decision["decisions"][1]
        width.update(decision="fixed")
        self.held("partial", "width.retest_of", self.decision)
        self.history[1]["findings"][1].update(reproducible=True,
                                              evidence=dict(command="grid wide", observed="cut"))
        width.update(passed=True, retest_of="r1")
        result = self.report(self.decision)
        self.assertEqual(result["findings"]["width"]["status"], "fixed")
        width["passed"] = False
        self.held("refused", "decision.decisions (unsupported fix)", self.decision)

    def test_missing_proof_is_localized_and_earlier_gaps_take_precedence(self):
        self.decision["decisions"][0]["evidence"].pop("observed")
        self.held("partial", "empty.evidence.observed", self.decision)
        self.receipts.clear()
        self.held("missing", "missing_current_receipt", self.decision)
        self.history[-1].pop("verdict")
        self.held("missing", "r5.verdict", self.decision)

    def test_missing_result_and_failed_result_are_distinct(self):
        report = read_object(DATA / "report.json")
        del report["results"]["rollback"]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "report.json"
            path.write_text(json.dumps(report))
            self.receipts = [receipt(DATA / "inventory.json", [path])]
            self.held("missing", "grid:layout/rollback: absent", self.decision)
            report["results"]["rollback"] = "failed"
            path.write_text(json.dumps(report))
            self.receipts = [receipt(DATA / "inventory.json", [path])]
            self.held("refused", "grid:layout/rollback: failed", self.decision)
            self.history[-1]["test_refs"].pop()
            self.held("refused", "grid:layout/rollback: uncited, failed", self.decision)

    def test_moved_pin_stale_fifth_and_later_revision(self):
        changed = dict(id="edit2", kind="revised", issue="grid", minute=8,
                       revision="g2", author="writer")
        self.held("stale", "revision or review changed after referral", self.decision, changed)
        self.metadata["head"] = "g2"
        self.held("stale", "head (conflict)", self.decision)
        self.metadata["head"] = "g1"
        self.history[-1]["revision"] = self.metadata["reviewers"][-1]["revision"] = "g0"
        self.held("stale", "fifth review on another revision", self.decision)

    def test_advisory_only_needs_an_explicit_empty_disposition(self):
        self.history[1].update(verdict="clean", findings=[])
        del self.history[2]["claimed"]
        del self.history[-1]["findings"][0]["same_as"]
        self.assertEqual(self.report()["status"], "missing")
        self.assertEqual(self.report()["findings"], {})
        self.decision["decisions"] = []
        self.assertEqual(self.report(self.decision)["status"], "cleared")
        self.history[-1]["findings"][0]["severity_disputed"] = True
        disputed = self.report(self.decision)
        self.assertEqual(disputed["outstanding_ids"], ["zero"])
        self.assertEqual(disputed["status"], "missing")
        self.assertEqual(disputed["reason"], "zero: disputed_rating")
        self.assertIsNone(disputed["disposition"])
        self.decision["decisions"] = read_history(DATA / "clear.jsonl")[0]["decisions"][:1]
        self.assertEqual(self.report(self.decision), disputed)

    def test_cli_redaction_and_access_even_before_referral_is_complete(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            self.metadata["access_boundary"] = dict(source="local", target="local", redacted=True)
            args = [sys.executable, "-m", "review.held_case_check.reconcile", DATA / "history.jsonl",
                    home / "metadata", DATA / "inventory.json", home / "receipt", "--candidate",
                    "arbiter", "--decision-id", "decision", "--eligible", "arbiter", "--policy",
                    DATA.parents[1] / "disposition_state" / "policy.json", "--follow-up", home / "tail"]
            (home / "receipt").write_text(json.dumps(self.receipts[0]))

            def run(code, *, follow_up=True, extra=()):
                (home / "metadata").write_text(json.dumps(self.metadata))
                (home / "tail").write_text("\n".join(map(json.dumps, [self.decision, *extra])))
                result = subprocess.run(args if follow_up else args[:-2],
                                        cwd=DATA.parents[2], timeout=10, text=True,
                                        capture_output=True, env=dict(HOME=temp, PATH=os.defpath,
                                                                     PYTHONNOUSERSITE="1",
                                                                     PYTHONDONTWRITEBYTECODE="1"))
                self.assertEqual(result.returncode, code, result)
                if code == 2:
                    self.assertEqual(result.stdout, "")
                for text in (temp, "writer", "reader", "arbiter", "ash", "grid wide", "three full"):
                    self.assertNotIn(text, result.stdout + result.stderr)
                return result.stdout

            self.assertEqual(json.loads(run(1, follow_up=False)), self.report())
            self.assertEqual(json.loads(run(0)), self.report(self.decision))
            self.decision["decisions"][0]["reason"] = None
            self.assertEqual(json.loads(run(1))["reason"], "empty.reason")
            self.decision["decisions"][0]["reason"] = ""
            run(2)
            self.decision, = read_history(DATA / "clear.jsonl")
            self.metadata["head"] = "changed"
            run(1)
            run(2, extra=[dict(self.decision, disposition="reject")])
            for denial in ({"authorized": False}, {"authenticated": None},
                           {"access_boundary": dict(source="public-synthetic",
                                                    target="public-synthetic", redacted=False)}):
                self.decision["decisions"][0]["evidence"]["extra"] = [denial]
                run(2)
