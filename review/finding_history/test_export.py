"""Offline ledger-to-router checks, including a simulated journal hold."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review import route
from review.finding_history.export import prepare
from review.finding_history.ledger import SAMPLE, ledger


FIXTURES = SAMPLE.parent / "fixtures"
HISTORY = FIXTURES / "pr118_journal.jsonl"
METADATA = FIXTURES / "pr118_metadata.json"
REPAIRED = FIXTURES / "pr118_repair_metadata.json"
VERIFIED = FIXTURES / "pr118_verified.jsonl"
PENDING = ["b1-final-write", "s1-cleanup-collision", "s2-nan-evidence",
           "s3-stored-test-pairs", "s4-first-delivery-dup"]


class ExportTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.history = route.load(HISTORY)
        self.metadata = json.loads(METADATA.read_text(encoding="utf-8"))
        self.follow = route.load(VERIFIED)
        self.repaired = json.loads(REPAIRED.read_text(encoding="utf-8"))

    def cli(self, *args, status=0, module="review.finding_history.export"):
        # Use only the checkout and standard library, independent of user settings.
        result = subprocess.run([sys.executable, "-m", module, *args], text=True,
                                capture_output=True, env={"HOME": str(self.home)},
                                cwd=SAMPLE.resolve().parents[2])
        self.assertEqual(result.returncode, status, result.stderr + result.stdout)
        return result

    def follow_path(self, events):
        path = self.home / "follow.jsonl"
        path.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
        return path

    def run_case(self, follow, metadata):
        facts, replay = prepare(self.history + follow, metadata)
        self.assertEqual(facts["missing_or_conflicting"], [])
        row = route.route(replay, held_head=facts["head"])["issues"][facts["issue"]]
        self.assertEqual((row["review_rounds"], row["review_rounds_remaining"]), (5, 0))
        return row

    def test_journal_cli_and_exact_held_input(self):
        for suffix, meta, action, pending in (
                (None, METADATA, "adjudicate", PENDING),
                ("disposition", METADATA, "repair", PENDING[:4]),
                ("repair", REPAIRED, "verify", PENDING[:4]),
                ("verified", REPAIRED, "operator decision", [])):
            with self.subTest(action=action):
                output = self.home / action
                args = ["--follow-up", FIXTURES / f"pr118_{suffix}.jsonl"] if suffix else []
                result = self.cli(HISTORY, meta, *args, "--output", output)
                facts, report = map(json.loads, result.stdout.splitlines())
                self.assertEqual(facts["held"], ledger(self.history, True)["issues"][facts["issue"]])
                self.assertEqual(facts["final_review"], "r5")
                self.assertEqual(facts["review_rounds"], 5)
                self.assertEqual(report["review_rounds_remaining"], 0)
                self.assertEqual(report["mode"], "recommendation only")
                self.assertEqual((report["recommendation"], report["unresolved"]), (action, pending))
                self.assertEqual(output.stat().st_mode & 0o077, 0)
                replay = self.cli("--held", facts["head"], output, module="review.route")
                row = json.loads(replay.stdout)["issues"][facts["issue"]]
                self.assertEqual(row["recommendation"], action)
                self.assertEqual(row["review_rounds_remaining"], 0)
                self.assertEqual([item["id"] for item in row["unresolved"]], pending)
                if suffix is None:
                    self.assertIn("adjudication.adjudicator", facts["next_inputs"])
                    self.assertIsNone(row["disposition"])
                    self.assertEqual([f["id"] for f in row["nits"]], ["n1-guide-settings"])
                if suffix == "repair":
                    self.assertIn("verification.results", facts["next_inputs"])
                    self.assertIn("head check", facts["next_inputs"])
                    self.assertEqual(report["checks"], "missing")

    def test_missing_verdict_never_inferred_from_metadata_or_disposition(self):
        del self.history[-1]["verdict"]
        partial = self.home / "partial"
        partial.write_text("\n".join(map(json.dumps, self.history)), encoding="utf-8")
        output = self.home / "held"
        result = self.cli(partial, METADATA, "--follow-up", FIXTURES / "pr118_disposition.jsonl",
                          "--output", output, status=1)
        facts = json.loads(result.stdout)
        self.assertIn("r5.verdict", facts["missing_or_conflicting"])
        self.assertEqual(facts["next_inputs"], facts["missing_or_conflicting"])
        self.assertIn("reviewers[4].verdict_complete (conflict)", facts["missing_or_conflicting"])
        self.assertEqual(facts["review_rounds_remaining"], 0)
        self.assertFalse(facts["held"]["last_review_complete"])
        self.assertEqual({f["id"] for f in facts["held"]["unresolved"]},
                         set(PENDING + ["raw-json-strict"]))
        self.assertFalse(output.exists())
        self.assertNotIn("recommendation", facts)
        self.metadata["reviewers"][-1]["verdict_complete"] = False
        self.assertEqual(prepare(self.history, self.metadata)[0]["missing_or_conflicting"], ["r5.verdict"])

    def test_missing_list_is_unknown_and_empty_is_observed(self):
        final = self.history[-1]
        del final["findings"]
        facts, replay = prepare(self.history, self.metadata)
        self.assertIn("r5.findings", facts["missing_or_conflicting"])
        self.assertFalse(replay)
        final["findings"] = []
        row = self.run_case([], self.metadata)
        self.assertEqual((row["recommendation"], row["unresolved"]), ("adjudicate", []))

    def test_metadata_pins_and_round_limit(self):
        del self.metadata["head"]
        del self.metadata["reviewers"][0]["reviewer"]
        self.metadata["reviewers"][1]["round"] = True
        self.metadata["reviewers"][2]["revision"] = "rev-5"
        self.metadata["revisions"][4]["author"] = "other"
        self.metadata["reviewers"][4]["verdict_complete"] = 1
        facts, replay = prepare(self.history, self.metadata)
        self.assertEqual(facts["missing_or_conflicting"], [
            "head", "revisions[4].author (conflict)", "reviewers[0].reviewer",
            "reviewers[1].round (conflict)", "reviewers[2].revision (conflict)",
            "reviewers[4].verdict_complete (conflict)"])
        self.assertFalse(replay)
        sixth = dict(self.history[-1], id="r6", fixed=[],
                     findings=[dict(self.history[-1]["findings"][0], id="late")])
        for events in (self.history[:-1], self.history + [sixth]):
            with self.subTest(count=len(events)):
                facts, replay = prepare(events, json.loads(METADATA.read_text(encoding="utf-8")))
                self.assertIn("expected exactly five review events", facts["missing_or_conflicting"])
                self.assertFalse(replay)
                if facts["review_rounds"] == 6:
                    self.assertEqual(facts["held"], ledger(self.history, True)["issues"][facts["issue"]])

    def test_canonical_alias_retest_and_negative_report(self):
        # Without ledger filtering, the raw router would accept this unrelated retest.
        self.history[11]["fixed"][1]["retest_of"] = "r1"
        facts, replay = prepare(self.history * 2, self.metadata)
        self.assertEqual(len(replay), len(self.history))
        self.assertEqual(replay[8]["findings"][1]["id"], "missing-evidence")
        self.assertEqual([f["id"] for f in replay[11]["fixed"]], ["journal-schema"])
        self.assertEqual(replay[-1]["verdict"], "complete")
        self.assertEqual(self.history[-1]["verdict"], "changes-requested")
        self.assertIn("missing-evidence", [f["id"] for f in facts["held"]["unresolved"]])
        repeat = dict(self.history[2]["findings"][0], reproducible=False)
        self.history[-1]["findings"].append(repeat)
        row = self.run_case([], self.metadata)
        self.assertEqual([f["id"] for f in row["unresolved"]], ["missing-evidence", *PENDING])

    def test_independence_and_unsupported_adjudication_fix(self):
        decision = self.follow[0]
        for actor in ("worker-1", " REVIEWER-1 "):
            follow = self.follow_path([dict(decision, adjudicator=actor)])
            result = self.cli(HISTORY, METADATA, "--follow-up", follow, status=1)
            facts, report = map(json.loads, result.stdout.splitlines())
            self.assertEqual(facts["missing_or_conflicting"], [])
            self.assertEqual(report["recommendation"], "escalate")
            self.assertEqual(report["unresolved"], PENDING)
            self.assertEqual(report["review_rounds_remaining"], 0)
        decision["decisions"][0]["decision"] = "fixed"
        facts, replay = prepare(self.history + [decision], self.metadata)
        self.assertIn("adj-1.decisions (unsupported fix)", facts["missing_or_conflicting"])
        self.assertFalse(replay)

    def test_verification_regression_uses_canonical_id_without_another_round(self):
        regression = dict(self.history[-1]["findings"][0], id="write-again", same_as=PENDING[0])
        self.follow[2]["findings"] = [regression]
        row = self.run_case(self.follow, self.repaired)
        self.assertEqual(row["recommendation"], "escalate")
        self.assertEqual(row["verification"]["findings"][0]["id"], PENDING[0])
        self.assertEqual([f["id"] for f in row["unresolved"]], PENDING[:4])

    def test_missing_and_failed_checks_are_distinct(self):
        row = self.run_case(self.follow[:-1], self.repaired)
        self.assertEqual((row["recommendation"], row["checks"]), ("check", "missing"))
        self.follow[-1]["kind"] = "failed"
        row = self.run_case(self.follow, self.repaired)
        self.assertEqual((row["recommendation"], row["checks"]), ("escalate", "failed"))

    def test_local_redaction_retains_equivalence_and_hides_free_text(self):
        self.repaired["access_boundary"] = dict(source="local", target="local", redacted=True)
        self.follow[0]["extra"] = "private-detail"
        self.follow[2]["results"][0]["evidence"]["extra"] = "private-detail"
        meta = self.home / "metadata"
        meta.write_text(json.dumps(self.repaired), encoding="utf-8")
        output = self.home / "held"
        result = self.cli(HISTORY, meta, "--follow-up", self.follow_path(self.follow), "--output", output)
        self.assertIn("operator decision", result.stdout)
        _, replay = prepare(self.history + self.follow, self.repaired)
        self.assertEqual(route.load(output), replay)
        for fragment in ("private-detail", "worker-1", "reviewer-5", "checker-1", "arbiter-1",
                         "Final attempt", "journal-test", "journal.py", "Preserve", "rows updated"):
            self.assertNotIn(fragment, output.read_text(encoding="utf-8") + result.stdout + result.stderr)
        for index, changes in ((0, dict(adjudicator=" REVIEWER-2 ")),
                               (2, dict(verifier=" Worker-1 ")), (2, dict(scope_only=False))):
            follow = copy.deepcopy(self.follow)
            follow[index].update(changes)
            self.assertEqual(self.run_case(follow, self.repaired)["recommendation"], "escalate")
        self.follow[2]["results"][0]["evidence"]["command"] = "another test"
        self.assertEqual(self.run_case(self.follow, self.repaired)["recommendation"], "escalate")

    def test_late_router_error_has_facts_only_and_no_file(self):
        self.follow[2]["revision"] = "unknown"
        output = self.home / "held"
        result = self.cli(HISTORY, REPAIRED, "--follow-up", self.follow_path(self.follow),
                          "--output", output, status=2)
        facts = json.loads(result.stdout)
        self.assertEqual(facts["head"], "rev-6")
        self.assertNotIn("recommendation", facts)
        self.assertFalse(output.exists())

    def test_boundaries_malformed_input_and_existing_file(self):
        for access in (None, dict(self.metadata["access_boundary"], redacted=0),
                       dict(source="local", target="local", redacted=1),
                       dict(source="local", target="public-synthetic", redacted=True),
                       dict(source="local", target="local", redacted=False)):
            with self.assertRaises(ValueError):
                prepare(self.history, dict(self.metadata, access_boundary=access))
        for edit in (dict(authorized=False), dict(issue="other"), dict(access_boundary={}),
                     dict(access_boundary=dict(self.metadata["access_boundary"], redacted=0)),
                     dict(kind="landed"), dict(minute=-1)):
            with self.assertRaises(ValueError):
                prepare(self.history[:-1] + [dict(self.history[-1], **edit)], self.metadata)
        bad = self.home / "private-detail"
        for line in ('{"private-detail":1,"private-detail":2}', "[]", "{"):
            bad.write_text(line, encoding="utf-8")
            result = self.cli(bad, METADATA, status=2)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("private-detail", result.stderr)
        self.cli(HISTORY, METADATA, "--output", bad, status=2)
        self.assertEqual(bad.read_text(encoding="utf-8"), "{")
