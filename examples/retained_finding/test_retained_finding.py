"""End-to-end tests against isolated Git repositories and synthetic decisions."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from examples.retained_finding import follow
from examples.retained_finding.demo import Example, SCOPE, inputs
from examples.retained_finding.history import MAX_COMMITS
from integrations.exograph.artifact_observer import observe


class FindingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.example = Example(self.home)
        self.repo = self.example.repo
        self.revisions = self.example.revisions

    def check(self, plan, snapshots):
        return follow(self.repo, plan, snapshots, **SCOPE)

    def test_real_revert_repair_and_supersession_at_each_tip(self):
        git = self.example.git
        expected = ["retained", "reversal", "restoration", "replacement"]
        self.assertEqual(git("rev-list", "--first-parent", "--max-count=4", "HEAD").splitlines(),
                         self.revisions[::-1])
        git("checkout", "-q", "--detach", self.example.proposal)
        for slot, revision in enumerate(self.revisions, 1):
            plan, snapshots = inputs(self.revisions[:slot])
            tree = json.loads(git("show", revision + ":pool.json"))
            self.assertEqual(tree["pool"], ["large", "small", "large", "medium"][slot - 1])
            _, status = observe(self.repo, snapshots[revision], plan["rules"][revision])
            self.assertEqual(status, "match" if tree["pool"] == "large" else "mismatch")
            frozen = copy.deepcopy((plan, snapshots))
            result = self.check(plan, dict(reversed(list(snapshots.items()))))
            self.assertEqual((plan, snapshots), frozen)
            self.assertEqual(result["current"], expected[slot - 1])
            self.assertEqual(result["review_request"], dict(claim=1, slot=2) if slot == 2 else None)
            report = result["report"]
            self.assertIs(report["original"]["retained"], True)
            self.assertIs(report["original"]["reverted"], False)
            window = report["window"]
            self.assertEqual([r["state"] for r in window["history"]], expected[1:slot])
            self.assertEqual(window["verified"], slot - 1)
        self.assertEqual(window["first"], dict(reversal=2, restoration=3, replacement=4))
        self.assertEqual(self.example.head(), self.example.proposal)
        self.assertEqual(git("status", "--porcelain"), "")

    def test_edit_reverted_before_merge_never_opens_a_window(self):
        git = self.example.git
        git("switch", "-qc", "review", self.example.proposal)
        git("revert", "--no-edit", "--signoff", self.example.proposal)
        git("switch", "-qc", "base", self.example.proposal + "^")
        git("merge", "--no-ff", "--signoff", "-qm", "reviewed", "review")
        landing = self.example.head()
        later = self.example.commit("large")
        result = self.check(*inputs([landing, later]))
        self.assertEqual(result["current"], "reverted_at_landing")
        self.assertIs(result["report"]["original"]["reverted"], True)
        self.assertIsNone(result["report"]["window"])
        self.assertIsNone(result["review_request"])

    def test_only_the_correct_authorized_value_explains_a_mismatch(self):
        for change in (dict(authorized=False), dict(revision=self.revisions[2])):
            plan, data = inputs(self.revisions)
            plan["replacement"]["decision"].update(change)
            result = self.check(plan, data)
            self.assertEqual(result["review_request"], dict(claim=1, slot=4))
        plan, data = inputs(self.revisions)
        plan["replacement"]["target"] = "small"
        self.assertEqual(self.check(plan, data)["current"], "reversal")
        repeated = self.example.commit("medium")
        different = self.example.commit("tiny")
        result = self.check(*inputs(self.revisions + [repeated, different]))
        self.assertEqual([r["state"] for r in result["report"]["window"]["history"]][-3:],
                         ["replacement", "replacement", "reversal"])
        self.assertEqual(result["review_request"], dict(claim=1, slot=6))

    def test_missing_trial_and_inconclusive_tip_are_unknown(self):
        plan, data = inputs(self.revisions[:3])
        tip = self.revisions[2]
        del plan["rules"][tip], data[tip]
        result = self.check(plan, data)
        self.assertEqual(result["current"], "unknown")
        self.assertIsNone(result["review_request"])
        self.assertEqual(result["report"]["window"]["history"][-1],
                         dict(slot=3, state="unknown", reason="missing"))
        missing = self.example.commit(None)
        result = self.check(*inputs(self.revisions + [missing]))
        self.assertEqual(result["report"]["window"]["history"][-1],
                         dict(slot=5, state="unknown", reason="unverified"))
        self.assertIsNone(result["review_request"])

    def test_unavailable_commit_breaks_the_chain_without_erasing_history(self):
        for slot in (4, 3, 1):
            oid = self.revisions[slot - 1]
            path = self.repo / ".git" / "objects" / oid[:2] / oid[2:]
            saved = self.home / "saved"
            path.rename(saved)
            try:
                result = self.check(*inputs(self.revisions))
            finally:
                saved.rename(path)
            self.assertEqual(result["current"], "unknown")
            self.assertIsNone(result["review_request"])
            if slot == 1:
                self.assertIsNone(result["report"]["original"]["reverted"])
                self.assertIsNone(result["report"]["window"])
            else:
                window = result["report"]["window"]
                self.assertEqual(window["gaps"], list(range(slot, 5)))
                self.assertEqual(window["first"]["reversal"], 2)

    def test_contradictory_edge_rejected_even_without_an_open_window(self):
        reverted = self.revisions[1]
        unknown = self.example.commit(None)
        for start in (reverted, unknown):
            with self.subTest(start=start), self.assertRaisesRegex(ValueError, "first parent"):
                self.check(*inputs([start, self.example.proposal]))

    def test_skips_second_parents_and_unbounded_ranges_rejected(self):
        start, revert, repair, _ = self.revisions
        for revisions in ([start, repair], [self.example.proposal, start], [start, start],
                          [start, "HEAD"], [start, revert[:12]], [start, "f" * 64],
                          [start] + ["%040x" % n for n in range(MAX_COMMITS)]):
            with self.subTest(revisions=revisions), self.assertRaises(ValueError):
                self.check(*inputs(revisions))

    def test_scope_claim_predicate_and_authority_must_match(self):
        tip = self.revisions[1]
        for key, value in (("project", "p1"), ("repository", "other"), ("vault", "other"),
                           ("revision", self.revisions[0]), ("artifact", "other"),
                           ("expected", "other"), ("evidence", "other"), ("path", "other"),
                           ("field", "other"), ("value", "other"), ("op", "at_least"),
                           ("by", "READER"), ("independent", False), ("minute", 5)):
            plan, data = inputs(self.revisions)
            plan["rules"][tip][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.check(plan, data)
        for key, value in (("writer", "Author"), ("check", {"observed": "large"})):
            plan, data = inputs(self.revisions)
            data[tip]["trials"][0][key] = value
            with self.assertRaises(ValueError):
                self.check(plan, data)
        for change in (dict(value="different"), dict(original=tip), dict(vault="other"),
                       dict(writer="Author"), dict(evidence="other"), dict(authorized=1)):
            plan, data = inputs(self.revisions)
            plan["replacement"]["decision"].update(change)
            with self.assertRaises(ValueError):
                self.check(plan, data)
        plan, data = inputs(self.revisions)
        data[tip]["acceptance"]["revision"] = self.revisions[0]
        with self.assertRaises(ValueError):
            self.check(plan, data)

    def test_packed_sha256_ignores_replacement_refs_and_environment(self):
        example = Example(self.home, "sha256")
        example.git("replace", example.revisions[1], example.revisions[2])
        example.git("gc", "--quiet")
        with patch.dict(os.environ, {"GIT_DIR": str(self.home), "GIT_CONFIG_COUNT": "bogus"}):
            result = follow(example.repo, *inputs(example.revisions[:2]), **SCOPE)
        self.assertEqual(result["current"], "reversal")

    def test_cli_redacts_success_and_errors(self):
        plan, data = inputs(self.revisions[:2])
        source, rules = self.home / "input", self.home / "plan"
        source.write_text(json.dumps(data), encoding="ascii")

        def cli(raw):
            rules.write_text(raw, encoding="ascii")
            return subprocess.run(
                [sys.executable, "-m", "examples.retained_finding", "--repo", self.repo,
                 "--input", source, "--plan", rules, "--project", "p0",
                 "--repository", "sample/pools", "--vault", "demo"],
                capture_output=True, text=True, env=self.example.env, timeout=10)

        result = cli(json.dumps(plan))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.check(plan, data))
        for private in (*self.revisions, "private-fixture", "pool", "large", "small",
                        "author", "reader", "limit-r2", str(self.home)):
            self.assertNotIn(private, result.stdout + result.stderr)
        for raw in ('{"private":1,"private":2}', "[]" * 140000, '{"private":NaN}',
                    json.dumps(dict(plan, writer="other"))):
            result = cli(raw)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr,
                             "Invalid arguments, authorization, range or evidence. See --help.\n")
