"""Exercise the held workflow with real local Git objects in isolated homes."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from review import route
from review.repair_evidence.recommend import recommend
from review.repair_scope import verify
from review.repair_scope.test_verify import journal


ROOT = Path(__file__).resolve().parents[2]


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.env = dict(HOME=home.name, PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1",
                        GIT_ALLOW_PROTOCOL="", GIT_AUTHOR_NAME="Fixture",
                        GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
        self.repo = self.home / "fixture"
        self.repo.mkdir()
        self.git("init", "-q", "--template=")
        self.source = self.repo / "journal.py"
        self.source.write_text("def finish(cursor): return True\n")
        self.held = self.commit("held")
        self.source.write_text("def finish(cursor): return cursor.rowcount == 1\n")
        self.reviewed = self.commit("independent reference", self.held)
        self.tip = self.commit("proposed", self.held)
        self.events = journal(self.held, self.tip)
        del self.events[8]["scope_only"]
        self.review = dict(issue="journal", held=self.held, repaired=self.tip,
                           reviewed=self.reviewed, reviewer="checker", decision="d",
                           repair="edit", verification="v",
                           changes=[dict(id="lost", paths=["journal.py"])])

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env).decode().strip()

    def commit(self, message, parent=None):
        self.git("add", "-A")
        parents = ["-p", parent] if parent else []
        return self.git("commit-tree", self.git("write-tree"), *parents, "-m", message)

    def move_repair(self):
        self.tip = self.commit("new repair", self.held)
        for event in self.events[7:]:
            event["revision"] = self.tip

    def run_case(self):
        return recommend(self.repo, self.held, self.tip, self.events, self.review)

    def cli(self, code, review=True, duplicate=None):
        history = self.home / "events.jsonl"
        lines = [json.dumps(e) for e in self.events]
        if duplicate == "history":
            lines[8] = '{"id":"other",' + lines[8][1:]
        history.write_text("\n".join(lines) + "\n")
        args = [sys.executable, "-m", "review.repair_evidence.recommend", "--repo",
                str(self.repo), "--held", self.held, "--repaired", self.tip, str(history)]
        if review:
            record = self.home / "review.json"
            body = json.dumps(self.review)
            if duplicate == "review":
                body = '{"reviewer":"other",' + body[1:]
            record.write_text(body)
            args.extend(["--review", str(record)])
        result = subprocess.run(args, cwd=ROOT, env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, code, result.stderr)
        if code == 2:
            self.assertEqual(result.stdout, "")
            self.assertIn("Keep the hold", result.stderr)
            self.assertNotIn("withheld", result.stderr)
            return
        return json.loads(result.stdout)

    def test_only_in_memory_scope_changes_at_router(self):
        original = deepcopy((self.events, self.review))
        self.assertNotEqual(self.tip, self.reviewed)
        raw = route.route(self.events, held_head=self.tip)["issues"]["journal"]
        self.assertEqual(raw["recommendation"], "escalate")
        with patch.object(route, "route", wraps=route.route) as router:
            result = self.run_case()
        replay, = router.call_args.args
        expected = deepcopy(self.events)
        expected[8]["scope_only"] = True
        self.assertEqual(replay, expected)
        self.assertEqual(router.call_args.kwargs, {"held_head": self.tip})
        self.assertEqual((self.events, self.review), original)
        self.assertEqual(result["mode"], "recommendation only")
        self.assertEqual(result["review_rounds_remaining"], 0)
        self.assertEqual(result["unresolved"], [])
        self.assertEqual(result["recommendation"], "operator decision")

    def test_same_proof_with_unrelated_file(self):
        self.assertEqual(self.cli(0)["recommendation"], "operator decision")
        (self.repo / "extra").write_text("unrelated\n")
        self.move_repair()
        # The earlier self-report would still get past the router on this head.
        claimed = deepcopy(self.events)
        claimed[8]["scope_only"] = True
        row = route.route(claimed, held_head=self.tip)["issues"]["journal"]
        self.assertEqual(row["recommendation"], "operator decision")
        result = self.cli(1)
        self.assertIs(result["review_binding"], False)
        self.assertIs(result["diff_scope"], False)
        self.assertEqual(result["unresolved"], ["lost"])
        self.assertEqual(result["recommendation"], "escalate")
        # Even rebinding the metadata cannot make the incomplete declaration pass.
        self.review.update(repaired=self.tip, reviewed=self.tip)
        result = self.cli(1)
        self.assertIs(result["review_binding"], True)
        self.assertIs(result["scope_only"], False)

    def test_same_path_unreviewed_hunk(self):
        self.source.write_text(self.source.read_text() + "retry_limit = 9\n")
        self.move_repair()
        self.review["repaired"] = self.tip
        result = self.run_case()
        self.assertIs(result["review_binding"], True)
        self.assertIs(result["diff_scope"], False)
        self.assertEqual(result["recommendation"], "escalate")

    def test_owners_and_substituted_verifier(self):
        self.events[7]["author"] = "builder"
        for name in (" BUILDER ", "Writer", "unrelated"):
            with self.subTest(name=name):
                self.review["reviewer"] = name
                self.events[8]["verifier"] = "checker" if name == "unrelated" else name
                result = self.cli(1)
                self.assertIs(result["diff_scope"], True)
                self.assertIs(result["review_binding"], False)
                self.assertIs(result["scope_only"], False)
                self.assertEqual(result["recommendation"], "escalate")

    def test_review_pins_even_when_trees_match(self):
        for key in ("issue", "decision", "repair", "verification", "held", "repaired", "changes"):
            with self.subTest(key=key):
                value = self.reviewed if key == "repaired" else "other"
                if key == "changes":
                    value = [dict(id="other", paths=["journal.py"])]
                with patch.dict(self.review, {key: value}):
                    result = self.run_case()
                    self.assertIs(result["diff_scope"], True)
                    self.assertIs(result["review_binding"], False)
                    self.assertEqual(result["recommendation"], "escalate")

    def test_two_findings_require_exact_paths_per_id(self):
        (self.repo / "checks.py").write_text("assert not finish(empty)\n")
        self.move_repair()
        self.review.update(repaired=self.tip, reviewed=self.tip)
        self.events[5]["findings"].append(dict(id="empty", severity="should-fix",
                                               scope="in", claim="missing test"))
        self.events[6]["decisions"].append(dict(self.events[6]["decisions"][0],
                                               id="empty", paths=["checks.py"]))
        self.events[8]["results"].append(dict(self.events[8]["results"][0], id="empty"))
        self.events[7]["changes"].append(dict(id="empty", paths=["checks.py"]))
        self.review["changes"] = deepcopy(self.events[7]["changes"])
        self.assertEqual(self.run_case()["recommendation"], "operator decision")
        first, second = self.review["changes"]
        first["paths"], second["paths"] = second["paths"], first["paths"]
        result = self.run_case()
        self.assertIs(result["diff_scope"], True)
        self.assertIs(result["review_binding"], False)
        self.assertEqual(result["unresolved"], ["lost", "empty"])

    def test_stale_history_and_duplicate_verification(self):
        with patch.dict(self.events[7], base=self.tip):
            self.cli(2)
        for change in (dict(repair="other"), dict(revision=self.held)):
            with patch.dict(self.events[8], change):
                self.assertIs(self.run_case()["scope_only"], False)
        self.events.insert(9, self.events[8].copy())
        self.assertEqual(self.run_case()["recommendation"], "operator decision")
        self.events[9]["id"] = "another"
        self.assertEqual(self.run_case()["recommendation"], "escalate")
        self.assertIs(self.run_case()["scope_only"], False)

    def test_unknown_and_negative_are_distinct(self):
        result = self.cli(1, review=False)
        self.assertIsNone(result["scope_only"])
        self.assertIsNone(result["review_binding"])
        self.assertIsNone(result["diff_scope"])
        del self.review["reviewed"]
        result = self.cli(1)
        self.assertIsNone(result["review_binding"])
        self.assertIsNone(result["scope_only"])
        for pin in (None, "0" * len(self.tip), self.tip[:10], self.commit("wrong base", self.tip)):
            self.review["reviewed"] = pin
            result = self.run_case()
            self.assertIsNone(result["scope_only"])
            self.assertEqual(result["recommendation"], "escalate")
        self.source.write_bytes(b"binary\0data")
        self.move_repair()
        self.review.update(repaired=self.tip, reviewed=self.tip)
        self.assertIsNone(self.run_case()["scope_only"])
        self.events[7]["changes"][0]["paths"] = ["other"]
        self.assertIs(self.run_case()["scope_only"], False)

    def test_router_keeps_tests_regressions_and_checks_separate(self):
        with patch.dict(self.events[8]["results"][0], result="failed"):
            result = self.run_case()
            self.assertIs(result["scope_only"], True)
            self.assertEqual(result["recommendation"], "escalate")
            self.assertIn("verification failed for lost", result["reason"])
        with patch.dict(self.events[8], findings=[dict(id="new", severity="blocker",
                                                     scope="in", claim="regression")]):
            self.assertEqual(self.run_case()["unresolved"], ["lost", "new"])
        self.events.pop()
        self.assertEqual(self.run_case()["recommendation"], "check")
        self.events.pop()
        result = self.run_case()
        self.assertEqual(result["recommendation"], "verify")
        self.assertIsNone(result["scope_only"])

    def test_reject_overrides_and_denied_access_before_git(self):
        with patch.object(verify, "inspect") as inspect:
            for record in (self.review, self.events[8], self.events[8]["results"][0]["evidence"]):
                for key, value in (("scope_only", True), ("scope_only", False), ("coverage", None),
                                   ("authorized", None), ("authenticated", False)):
                    with self.subTest(key=key), patch.dict(record, {key: value}):
                        with self.assertRaises(ValueError):
                            self.run_case()
            inspect.assert_not_called()
        self.events[8].update(authorized=False, verifier="withheld")
        self.cli(2)

    def test_reject_ambiguous_json_and_unexpected_review_fields(self):
        self.cli(2, duplicate="history")
        self.cli(2, duplicate="review")
        self.review["note"] = "withheld"
        self.cli(2)

    def test_cli_keeps_source_and_commands_private(self):
        marker = self.home / "marker"
        command = "touch " + str(marker)
        self.events[6]["decisions"][0]["command"] = command
        self.events[8]["results"][0]["evidence"]["command"] = command
        index = self.repo / ".git/index"
        before = index.read_bytes()
        report = json.dumps(self.cli(0))
        for field in (command, "journal.py", "checker", "missing attempt", self.tip):
            self.assertNotIn(field, report)
        self.assertFalse(marker.exists())
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(self.git("for-each-ref"), "")
