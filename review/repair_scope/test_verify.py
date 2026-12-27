"""Offline end-to-end checks against disposable commits and the published held case."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review.repair_scope.verify import check
from review.route import route


ROOT = Path(__file__).resolve().parents[2]
HELD = """def finish(cursor):
    return True


def retry_limit():
    return 2
"""
FIX = HELD.replace("return True", "return cursor.rowcount == 1")
EXTRA = FIX.replace("return 2", "return 9")


def journal(held, repaired, names=("journal.py",)):
    guide = (ROOT / "review/README.md").read_text(encoding="utf-8")
    sample = guide.split("```jsonl\n", 1)[1].split("```", 1)[0]
    events = [json.loads(line) for line in sample.splitlines()]
    for event in events:
        event["revision"] = held if event["revision"] == "a" else repaired
    events[6]["decisions"][0]["paths"] = list(names)
    events[7]["base"] = held
    events[7]["changes"][0]["paths"] = list(names)
    return events


class RepairTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.repo = self.home / "fixture"
        self.repo.mkdir()
        self.env = dict(PATH=os.defpath, HOME=home.name, GIT_CONFIG_NOSYSTEM="1",
                        GIT_ALLOW_PROTOCOL="", GIT_AUTHOR_NAME="Fixture",
                        GIT_COMMITTER_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_EMAIL="fixture@example.invalid")
        self.git("init", "-q", "--template=")
        self.source = self.repo / "journal.py"
        self.source.write_text(HELD)
        (self.repo / "notes").write_text("unchanged\n")
        self.held = self.commit("held")
        self.source.write_text(FIX)
        self.reviewed = self.commit("reviewed", self.held)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env).decode().strip()

    def commit(self, message, parent=None):
        self.git("add", "-A")
        parents = ["-p", parent] if parent else []
        return self.git("commit-tree", self.git("write-tree"), *parents, "-m", message)

    def run_case(self, repaired, names=("journal.py",)):
        return check(self.repo, self.held, repaired, self.reviewed,
                     journal(self.held, repaired, names))

    def cli(self, repaired, events, reviewed=None, code=0):
        path = self.home / "case.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in events))
        args = [sys.executable, "-m", "review.repair_scope.verify",
                "--repo", str(self.repo), "--held", self.held, "--repaired", repaired]
        if reviewed:
            args.extend(["--reviewed", reviewed])
        result = subprocess.run([*args, str(path)], cwd=ROOT, env=self.env, text=True,
                                capture_output=True)
        self.assertEqual(result.returncode, code, result.stderr)
        if code == 2:
            self.assertFalse(result.stdout)
            self.assertIn("review required", result.stderr)
            return
        return json.loads(result.stdout)

    def test_reviewed_tree_and_inert_commands(self):
        tip = self.commit("actual", self.held)
        self.assertNotEqual(tip, self.reviewed)
        events = journal(self.held, tip)
        command = "touch " + str(self.home / "marker")
        events[6]["decisions"][0]["command"] = command
        events[8]["results"][0]["evidence"]["command"] = command
        self.source.write_text(EXTRA)  # the checkout is neither snapshot
        self.git("config", "diff.external", command)
        self.git("config", "diff.runner.textconv", command)
        (self.repo / ".gitattributes").write_text("*.py diff=runner\n")
        index = self.repo / ".git/index"
        original = index.read_bytes()
        result = self.cli(tip, events, self.reviewed)
        self.assertEqual(result["recommendation"], "operator decision")
        self.assertEqual(result["review_rounds_remaining"], 0)
        self.assertIs(result["evidence"]["scope_only"], True)
        self.assertEqual(result["evidence"]["unreviewed"], [])
        self.assertNotIn(command, json.dumps(result))
        self.assertFalse((self.home / "marker").exists())
        self.assertEqual(index.read_bytes(), original)
        self.assertEqual(self.source.read_text(), EXTRA)
        self.assertEqual(self.git("for-each-ref"), "")

    def test_trusted_report_alone_misroutes_second_hunk(self):
        self.source.write_text(EXTRA)
        tip = self.commit("also change retries", self.held)
        self.git("replace", tip, self.reviewed)
        events = journal(self.held, tip)
        trusted = route(events, held_head=tip)["issues"]["journal"]
        self.assertEqual(trusted["recommendation"], "operator decision")
        result = self.cli(tip, events, self.reviewed, code=1)
        self.assertEqual(result["recommendation"], "escalate")
        self.assertEqual(result["unresolved"], ["lost"])
        evidence = result["evidence"]
        self.assertIs(evidence["scope_only"], False)
        self.assertEqual(evidence["unreported"], [])
        self.assertEqual(len(evidence["changes"][0]["hunks"]), 2)
        self.assertEqual(evidence["unreviewed"][0]["hunks"],
                         [{"before": [5, 6], "after": [5, 6]}])

    def test_move_and_mode(self):
        (self.repo / "notes").rename(self.repo / "new notes")
        self.source.chmod(0o755)
        tip = self.commit("move and chmod", self.held)
        result = self.run_case(tip)
        self.assertEqual(result["recommendation"], "escalate")
        evidence = result["evidence"]
        self.assertEqual(evidence["unreported"], ["new notes", "notes"])
        changes = {item["kind"]: item for item in evidence["unreviewed"]}
        self.assertEqual(changes["R"]["paths"], ["notes", "new notes"])
        self.assertEqual(changes["M"]["modes"], ["100644", "100755"])
        self.assertEqual(changes["M"]["hunks"], [])
        # Reporting every path cannot cover a mode or move absent from patch evidence.
        names = ("journal.py", "notes", "new notes")
        self.assertIs(self.run_case(tip, names)["evidence"]["scope_only"], False)
        self.reviewed = tip
        self.assertIs(self.run_case(tip, names)["evidence"]["scope_only"], True)

    def test_insertion_before_repeated_lines(self):
        self.source.write_text(FIX + "# note\n" * 250)
        self.reviewed = self.commit("repeated lines", self.held)
        self.source.write_text(FIX + "# extra\n" + "# note\n" * 250)
        tip = self.commit("one insertion", self.held)
        evidence = self.run_case(tip)["evidence"]
        self.assertEqual(evidence["unreviewed"][0]["hunks"],
                         [{"before": [6, 6], "after": [6, 7]}])

    def test_even_a_reviewed_edit_needs_an_allowed_path(self):
        (self.repo / "notes").unlink()
        (self.repo / "extra").write_text("different\n")
        self.reviewed = self.commit("delete and add", self.held)
        evidence = self.run_case(self.reviewed)["evidence"]
        self.assertEqual(evidence["outside_plan"], ["extra", "notes"])
        self.assertEqual(evidence["unreviewed"], [])
        self.assertIs(evidence["scope_only"], False)

    def test_binary_is_unknown_even_when_reported_and_reviewed(self):
        self.source.write_bytes(b"result\0data")
        self.reviewed = self.commit("binary", self.held)
        result = self.run_case(self.reviewed)
        self.assertEqual(result["recommendation"], "escalate")
        self.assertIsNone(result["evidence"]["scope_only"])
        self.assertIsNone(result["evidence"]["changes"][0]["hunks"])
        self.assertTrue(result["evidence"]["unknown"])

    def test_unsupported_link_and_incomplete_repository(self):
        self.source.unlink()
        self.source.symlink_to("notes")
        self.reviewed = self.commit("link", self.held)
        evidence = self.run_case(self.reviewed)["evidence"]
        self.assertIsNone(evidence["scope_only"])
        self.assertEqual(evidence["changes"][0]["modes"], ["100644", "120000"])
        self.git("config", "remote.fixture.promisor", "true")
        evidence = self.run_case(self.reviewed)["evidence"]
        self.assertIsNone(evidence["changes"])
        self.assertIn("partial repository", evidence["unknown"][0])

    def test_only_mode_differs_from_evidence(self):
        self.source.chmod(0o755)
        tip = self.commit("also chmod", self.held)
        result = self.run_case(tip)
        self.assertEqual(result["recommendation"], "escalate")
        self.assertEqual(result["evidence"]["unreported"], [])
        self.assertEqual(result["evidence"]["unreviewed"][0]["hunks"], [])
        self.assertIs(result["evidence"]["scope_only"], False)

    def test_missing_object_and_ambiguous_history(self):
        tip = self.commit("actual", self.held)
        for reviewed in (None, "HEAD", tip[:10], "f" * len(tip), self.git("write-tree"),
                         self.commit("different parent", tip)):
            with self.subTest(reviewed=reviewed):
                result = self.cli(tip, journal(self.held, tip), reviewed, code=1)
                self.assertEqual(result["recommendation"], "escalate")
                self.assertEqual(result["evidence"]["reviewed"], reviewed)
                self.assertIsNone(result["evidence"]["scope_only"])
                self.assertIsNone(result["evidence"]["unreviewed"])
        missing = "e" * len(tip)
        for base, head in ((missing, tip), (self.held, missing)):
            result = check(self.repo, base, head, self.reviewed, journal(base, head))
            for field in ("changes", "unreviewed", "outside_plan", "unreported", "absent"):
                self.assertIsNone(result["evidence"][field])
            self.assertEqual(result["recommendation"], "escalate")

    def test_missing_blob(self):
        blob = self.git("rev-parse", self.reviewed + ":journal.py")
        (self.repo / ".git/objects" / blob[:2] / blob[2:]).unlink()
        result = self.run_case(self.reviewed)
        self.assertIsNone(result["evidence"]["scope_only"])
        self.assertEqual(result["recommendation"], "escalate")

    def test_no_upgrade_or_mutation_of_verification(self):
        tip = self.reviewed
        events = journal(self.held, tip)
        self.assertEqual(check(self.repo, self.held, tip, tip, events[:8])["recommendation"],
                         "verify")
        for value in (False, None, 1):
            events[8]["scope_only"] = value
            result = check(self.repo, self.held, tip, tip, events)
            self.assertEqual(result["recommendation"], "escalate")
        events[8]["scope_only"] = True
        events[8]["results"][0]["result"] = "failed"
        result = check(self.repo, self.held, tip, tip, events)
        self.assertEqual(result["recommendation"], "escalate")
        self.assertIn("verification failed for lost", result["reason"])
        self.assertEqual(result["escalation_owner"], "operator")
        check(self.repo, self.held, tip, "", events)
        self.assertIs(events[8]["scope_only"], True)

    def test_stale_event_pins_and_missing_plan(self):
        tip = self.reviewed
        self.cli(tip, journal(self.held, "stale"), tip, code=2)
        self.cli(tip, journal(self.held, tip)[:6], tip, code=2)
        events = journal(self.held, tip)
        events[7]["changes"][0]["paths"] = ["notes"]
        result = self.cli(tip, events, tip, code=1)
        self.assertEqual(result["evidence"]["unreported"], ["journal.py"])
        self.assertEqual(result["evidence"]["absent"], ["notes"])
        self.assertEqual(result["recommendation"], "escalate")

    def test_missing_event_kind_uses_router_validation(self):
        tip = self.reviewed
        events = journal(self.held, tip)
        del events[-1]["kind"]
        with self.assertRaisesRegex(ValueError, "kind"):
            check(self.repo, self.held, tip, tip, events)
