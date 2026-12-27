"""Exercise the authorized snapshot through the real disposition, evidence and slot planners."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review import route
from review.disposition_state.state import AccessDenied
from review.test_receipts.receipt import receipt
from scheduling.reviewer_reserve.outstanding import preview


HERE = Path(__file__).resolve().parent
REVIEW = HERE.parents[1] / "review"


class OutstandingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.data = json.loads((HERE / "outstanding.json").read_text(encoding="utf-8"))
        self.case = self.data["cases"][0]
        self.events = self.case["events"]
        self.decision = route.load(REVIEW / "disposition_state/events.jsonl")[-1]

    def invoke(self, data, code=0):
        source = self.home / "private-input"
        source.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "scheduling.reviewer_reserve.outstanding", source],
            cwd=HERE.parents[1], capture_output=True, text=True, timeout=10,
            env={"HOME": str(self.home), "PATH": os.defpath, "PYTHONNOUSERSITE": "1",
                 "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(proc.returncode, code, proc)
        if code:
            self.assertEqual(proc.stdout, "")
            for private in (str(source), "grid", "sensitive"):
                self.assertNotIn(private, proc.stderr)
            return proc.stderr
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout)

    def another(self, key):
        item = deepcopy(self.case)
        self.data["cases"].append(item)
        item.update(case="start-" + key, issue="orchard#" + key)
        item["events"][0]["id"] = item["case"]
        for event in item["events"]:
            event["issue"] = key
        for record in [item["inventory"], *item["receipts"], *item["events"][-1]["test_refs"]]:
            record["run_id"] = "run-" + key
        return item

    def generate(self, item, results):
        inventory = self.home / "inventory"
        report = self.home / "report"
        source = json.loads((REVIEW / "composition/fixtures/report.json").read_text(encoding="utf-8"))
        inventory.write_text(json.dumps(item["inventory"]), encoding="utf-8")
        source.update(run_id=item["inventory"]["run_id"], revision=item["revision"], results=results)
        report.write_text(json.dumps(source), encoding="utf-8")
        item["receipts"] = [receipt(inventory, [report])]

    def deferred(self):
        result = preview(self.data)
        self.assertEqual((result["pending"], result["proposed"], result["closed"]), (0, 0, []))
        record, = result["deferred"]
        return record

    def test_mixed_snapshot_with_duplicate_and_real_partial_receipt(self):
        closed = self.another("closed")
        closed["events"].append(dict(self.decision, issue="closed"))
        changed = self.another("changed")
        changed["events"].append(dict(self.decision, issue="changed"))
        changed["revision"] = "g2"
        changed["events"].append(dict(changed["events"][0], id="edit", minute=7,
                                      kind="revised", revision="g2"))
        self.generate(self.another("partial"), {"empty": "passed"})
        self.data["cases"].append(deepcopy(self.case))
        original = deepcopy(self.data)
        result = preview(self.data)
        self.assertEqual(self.data, original)
        self.assertEqual(self.invoke(self.data), result)
        self.assertEqual((result["pending"], result["proposed"]), (1, 1))
        row, = result["cases"]
        self.assertEqual((row["case"], row["age"], row["reviewer"]), ("start", 5, "arbiter"))
        self.assertEqual(row["excluded"], {"reader": "owner_conflict", "cedar": "human_only"})
        self.assertEqual(row["unresolved"], ["empty", "width"])
        cleared, = result["closed"]
        self.assertEqual((cleared["case"], cleared["unresolved"]), ("start-closed", []))
        updated, partial = result["deferred"]
        self.assertEqual(updated["revision"], "g2")
        self.assertEqual(updated["unresolved"], ["empty", "width"])
        self.assertEqual(partial["unresolved"], ["empty", "width"])
        self.assertEqual(partial["evidence"]["cases"][1]["observed"], ["absent"])

    def test_one_batch_across_cases_and_duplicate_events(self):
        second = self.another("second")
        second.update(human_only=False, eligible=["cedar"])
        second["events"].append(deepcopy(second["events"][-1]))
        self.data["cases"].extend(deepcopy(self.data["cases"]))
        result = preview(self.data)
        self.assertEqual((result["pending"], result["proposed"]), (2, 2))
        self.assertEqual([(r["case"], r["reviewer"]) for r in result["cases"]],
                         [("start", "arbiter"), ("start-second", "cedar")])
        second["excluded"].append("codex")
        self.data["cases"] = self.data["cases"][:2]
        self.assertEqual(preview(self.data)["proposed"], 1)

    def test_only_verified_fixes_drop_out_and_all_prior_owners_stay_excluded(self):
        self.events[0].update(revision="old", author="ARBITER")
        self.events[1]["revision"] = "old"
        self.events.insert(2, dict(self.events[0], id="edit", kind="revised", minute=1,
                                   revision="g1", author="writer"))
        self.events[3]["fixed"] = [dict(id="empty", evidence={"command":"check", "observed":"ok"})]
        row, = preview(self.data)["cases"]
        self.assertEqual(row["unresolved"], ["width"])
        self.assertEqual(row["excluded"]["arbiter"], "owner_conflict")
        self.case["resolvers"] = []
        self.assertEqual(preview(self.data)["cases"][0]["unresolved"], ["empty", "width"])

    def test_prose_and_display_names_have_no_authority(self):
        self.events[0]["display_name"] = "arbiter"
        self.events[-1]["body"] = "All blockers resolved"
        row, = preview(self.data)["cases"]
        self.assertEqual((row["reviewer"], row["unresolved"]), ("arbiter", ["empty", "width"]))
        del self.events[0]["author"]
        self.invoke(self.data, 2)

    def test_unconfirmed_or_partial_decision_neither_clears_nor_reassigns(self):
        self.events.append(self.decision)
        self.decision["adjudicator"] = "cedar"
        self.case["resolvers"].append("cedar")
        self.assertEqual(self.deferred()["unresolved"], ["empty", "width"])
        self.decision["adjudicator"] = "arbiter"
        self.decision["decisions"].pop()
        self.assertEqual(self.deferred()["unresolved"], ["empty", "width"])

    def test_old_head_unknown_history_and_incomplete_fifth(self):
        self.events.append(self.decision)
        self.case["revision"] = "g2"
        self.assertEqual(self.deferred()["unresolved"], ["empty", "width"])
        self.case["revision"] = "g1"
        self.events.pop()
        del self.events[-1]["verdict"]
        self.assertEqual(self.deferred()["unresolved"], ["empty", "width"])
        self.events.clear()
        self.assertIsNone(self.deferred()["unresolved"])

    def test_missing_and_negative_are_distinct(self):
        self.events.append(dict(issue="grid", id="check", minute=6, kind="failed", revision="g1"))
        self.assertEqual(self.deferred()["reason"], "failed_checks")
        self.events.pop()
        self.generate(self.case, {"empty":"passed", "wide":"failed"})
        self.assertEqual(self.deferred()["evidence"]["cases"][1]["observed"], ["failed"])
        self.case["receipts"] = []
        self.assertIn("missing_current_receipt", self.deferred()["evidence"]["problems"])
        self.case["inventory"] = None
        self.assertEqual(self.deferred()["reason"], "missing_inventory")

    def test_run_and_citation_must_match(self):
        report = self.case["receipts"][0]
        for key in ("run_id", "platform", "revision"):
            with self.subTest(key=key):
                self.case["receipts"] = [dict(report, **{key:"other"})]
                self.assertIn("receipt 1: stale_receipt", self.deferred()["evidence"]["problems"])
        self.case["receipts"] = [report]
        self.events[-1]["test_refs"].pop()
        self.assertIn("uncited", self.deferred()["evidence"]["cases"][1]["problems"])

    def test_missing_policy_cannot_expand_permissions(self):
        for key in ("eligible", "excluded", "human_only"):
            data = deepcopy(self.data)
            data["cases"][0][key] = None
            self.assertEqual(preview(data)["cases"][0]["action"], "refresh_evidence")
        self.case["eligible"] = []
        self.assertEqual(preview(self.data)["cases"][0]["action"], "no_eligible_reviewer")

    def test_stale_or_missing_queue_is_not_empty(self):
        self.data["observed"] = 8
        self.data["minute"] = 14
        self.assertIsNone(preview(self.data)["deferred"])
        self.data["minute"] = 10
        self.data["cases"] = None
        self.assertIsNone(preview(self.data)["proposed"])
        self.data["cases"] = []
        self.assertEqual(preview(self.data)["proposed"], 0)

    def test_reject_mixed_pins_before_planning(self):
        for key, value in (("case", "other"), ("issue", "orchard#other"), ("snapshot", "other")):
            data = deepcopy(self.data)
            data["cases"][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                preview(data)
        self.data["roster"]["snapshot"] = "other"
        with self.assertRaises(ValueError):
            preview(self.data)
        self.data["roster"]["snapshot"] = "batch-7"
        self.events[-1]["minute"] = 11
        with self.assertRaises(ValueError):
            preview(self.data)

    def test_reject_conflicting_duplicates_and_shared_runs(self):
        for change in (dict(revision="g2"), dict(human_only=1), dict(case="other")):
            self.data["cases"] = [self.case, dict(self.case, **change)]
            with self.assertRaises(ValueError):
                preview(self.data)
        self.data["cases"] = [self.case]
        self.another("second")["inventory"] = self.case["inventory"]
        with self.assertRaises(ValueError):
            preview(self.data)

    def test_denied_nested_data_in_other_case_refuses_whole_batch(self):
        other = self.another("sensitive")
        other["receipts"][0]["authorized"] = None
        with self.assertRaises(AccessDenied):
            preview(self.data)
        self.assertIn("access unavailable", self.invoke(self.data, 2))
        self.invoke('{"snapshot":"sensitive","snapshot":"other"}', 2)
