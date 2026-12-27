"""Offline synthetic histories. Only the fixture builder writes Git objects."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review.merge_candidate.check import inspect


ROOT = Path(__file__).resolve().parents[2]
PATH = "journal.py"
MOVE = "archive.py"
BASE = b"def finish(cursor):\n    return True\n\n# Retry policy\ndef limit():\n    return 2\n"
FIX = BASE.replace(b"True", b"cursor.rowcount == 1")
ROW = dict(id="lost", side="proposed", path=PATH, start=2, end=2)
PLAN = dict(locations=[ROW], repair_checks={"lost": ["journal-zero", "journal-one"]},
            candidate_checks=["integration"])


class CandidateFixture(unittest.TestCase):
    inputs = {}

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.env = dict(HOME=home.name, PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1",
                        GIT_ALLOW_PROTOCOL="", GIT_AUTHOR_NAME="Fixture",
                        GIT_COMMITTER_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                        GIT_COMMITTER_EMAIL="fixture@example.invalid")
        self.repo = self.home / "fixture"
        self.repo.mkdir()
        self.git("init", "-q", "--template=")
        for name, data in self.inputs.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_bytes(data)
        self.held = self.save("held", BASE)
        self.reviewed = self.save("reviewed", FIX, self.held)
        self.repaired = self.save("repaired", FIX, self.held)
        self.base = self.save("base", BASE, self.held, notes=b"unrelated\n")
        self.parents = (self.base, self.repaired)
        self.clean = self.merge(FIX)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env).decode().strip()

    def save(self, label, body, *parents, moved=None, notes=None, executable=False):
        for path, data in ((PATH, body), (MOVE, moved), ("notes", notes)):
            file = self.repo / path
            file.unlink(missing_ok=True)
            if data is not None:
                file.write_bytes(data)
        if executable:
            (self.repo / PATH).chmod(0o755)
        self.git("add", "-A")
        args = [arg for oid in parents for arg in ("-p", oid)]
        return self.git("commit-tree", self.git("write-tree"), *args, "-m", label)

    def merge(self, body, **kwargs):
        return self.save("candidate", body, *self.parents, notes=b"unrelated\n", **kwargs)

    def report(self, candidate, **options):
        args = dict(repo=self.repo, held=self.held, reviewed=self.reviewed, repaired=self.repaired,
                    reviewed_base=self.held, current_base=self.base, candidate=candidate,
                    allowed=[PATH, MOVE], plan=PLAN)
        args.update(options)
        result = inspect(**args)
        self.assertIs(result["approval"], False)
        self.assertEqual(result["renew"], dict(repair_checks=args["plan"]["repair_checks"],
                                               candidate_checks=["integration"],
                                               independent_scope_and_regression_check=True))
        return result

    def location(self, candidate, status, **options):
        row, = self.report(candidate, **options)["locations"]
        self.assertEqual(row["status"], status, row)
        return row["candidate"]


class CandidateTests(CandidateFixture):
    def test_clean_unrelated_change_still_requires_new_evidence(self):
        self.assertNotEqual(self.reviewed, self.repaired)
        report = self.report(self.clean)
        self.assertEqual(report["bindings"], dict(repaired_parent=True, reviewed_parent=True,
                                                 reviewed_tree=True, candidate_parents=True))
        self.assertEqual(report["candidate_tree"], self.git("rev-parse", self.clean + "^{tree}"))
        self.assertEqual(report["unavailable"], [])
        self.assertEqual(report["differs_from_both"], [])
        self.assertEqual(report["uncovered_edits"], [])
        row, = report["locations"]
        self.assertEqual(row["status"], "preserved")
        self.assertEqual(row["candidate"]["state"], "untouched")
        self.assertEqual(row["base_comparison"]["from_proposed"]["state"], "overlap")

    def test_silent_loss_and_new_resolution_are_altered(self):
        lost = self.merge(BASE)
        self.git("replace", lost, self.clean)
        self.assertEqual(self.location(lost, "altered")["state"], "overlap")
        self.assertEqual(self.location(self.merge(FIX.replace(b" == 1", b" >= 1")),
                                       "altered")["state"], "overlap")
        self.assertEqual(self.location(self.merge(None), "altered"),
                         {"state": "deleted", "candidates": []})
        self.assertEqual(self.location(self.merge(FIX, executable=True), "altered")["state"],
                         "mode_changed")

    def test_other_edit_during_resolution_is_visible_even_with_intact_fix(self):
        result = self.report(self.merge(FIX.replace(b"return 2", b"return 9")))
        self.assertEqual(result["locations"][0]["status"], "preserved")
        self.assertEqual(result["differs_from_both"], [PATH])

    def test_exact_move_and_original_side_mapping(self):
        plan = dict(PLAN, locations=[dict(ROW, side="reviewed_base")])
        hit = self.location(self.merge(None, moved=FIX), "preserved", plan=plan)
        self.assertEqual(hit["state"], "moved")
        self.assertEqual(hit["candidates"], [dict(path=MOVE, start=2, end=2)])
        shifted = self.location(self.merge(b"# note\n" + FIX), "preserved")
        self.assertEqual(shifted["candidates"][0]["start"], 3)

    def test_copy_does_not_mask_moved_base_location(self):
        current = self.save("moved", None, self.held, moved=BASE)
        stale = self.save("stale copy", FIX, current, self.repaired, moved=BASE)
        hit = self.location(stale, "unlocatable", current_base=current)
        self.assertEqual(hit["reason"], "competing_base_location")
        moved = self.save("moved fix", None, current, self.repaired, moved=FIX)
        self.assertEqual(self.location(moved, "preserved", current_base=current)["state"], "moved")

    def test_proposed_anchor_survives_uncertain_reverse_mapping(self):
        before = b"# pad\n# pad\n" + BASE.split(b"\n\n")[0] + b"\n# pad\n"
        after = before.replace(b"True", b"cursor.rowcount == 1")
        original = self.save("original", before)
        held = self.save("held", before, original, notes=b"proposal\n")
        repaired = self.save("repair", after, held, notes=b"proposal\n")
        current = self.save("current", before, original, notes=b"unrelated\n")
        candidate = self.save("candidate", after, current, repaired)
        pins = dict(held=held, reviewed=repaired, repaired=repaired,
                    reviewed_base=original, current_base=current)
        anchor = dict(ROW, start=4, end=4)
        plan = dict(PLAN, locations=[anchor])
        row, = self.report(candidate, plan=plan, **pins)["locations"]
        self.assertEqual(row["base_comparison"]["counterpart"]["reason"], "uncertain_boundaries")
        self.assertEqual(row["base_comparison"]["required_review"], "reconstruct_location")
        self.assertEqual(row["status"], "preserved")
        self.assertEqual(row["required_review"], "recheck_finding")
        self.assertEqual(row["reviewed_location"], dict(path=PATH, start=4, end=4))
        reverse = dict(PLAN, locations=[dict(anchor, side="reviewed_base")])
        self.location(candidate, "unlocatable", plan=reverse, **pins)

    def test_ambiguous_copy_or_boundaries(self):
        duplicate = self.location(self.merge(FIX, moved=FIX), "unlocatable")
        self.assertEqual(duplicate["reason"], "multiple_matches")
        changed = self.merge(BASE.replace(b"finish", b"save"))
        self.assertEqual(self.location(changed, "unlocatable")["reason"], "uncertain_boundaries")

    def test_exact_parent_pair_required_even_with_identical_tree(self):
        for parents in ((self.held, self.repaired), (self.base, self.reviewed),
                        (self.repaired, self.base), (self.base,), (*self.parents, self.held)):
            with self.subTest(parents=parents):
                oid = self.save("wrong parents", FIX, *parents, notes=b"unrelated\n")
                report = self.report(oid)
                self.assertIs(report["bindings"]["candidate_parents"], False)
                self.assertEqual(report["locations"][0]["status"], "unlocatable")
                self.assertIsNone(report["differs_from_both"])

    def test_independent_review_binding_and_missing_data(self):
        wrong = self.save("wrong parent", FIX, self.base)
        self.assertIs(self.report(self.clean, reviewed=wrong)["bindings"]["reviewed_parent"], False)
        extra = self.save("extra", FIX, self.held, notes=b"not reviewed\n")
        mismatch = self.report(self.clean, reviewed=extra)
        self.assertIs(mismatch["bindings"]["reviewed_tree"], False)
        self.assertEqual(mismatch["locations"][0]["candidate"]["reason"], "binding_mismatch")
        for oid in (None, "f" * len(self.clean), self.git("write-tree")):
            report = self.report(oid)
            self.assertIsNone(report["bindings"]["candidate_parents"])
            self.assertIsNone(report["locations"][0]["candidate"]["candidates"])
            self.assertEqual(report["unavailable"], ["candidate"])
        missing = self.report(self.clean, reviewed=None)
        self.assertIsNone(missing["bindings"]["reviewed_tree"])
        self.assertEqual(missing["locations"][0]["status"], "unlocatable")

    def test_unsupported_snapshot_is_not_a_deletion(self):
        binary = self.merge(b"\0")
        self.assertEqual(self.report(binary)["unavailable"], ["candidate"])
        self.git("config", "remote.fixture.promisor", "true")
        self.assertEqual(self.location(self.clean, "unlocatable")["reason"], "missing_evidence")

    def test_check_names_and_locations_for_multiple_edits(self):
        both = FIX.replace(b"return 2", b"return 3")
        repaired = self.save("two fixes", both, self.held)
        candidate = self.save("one lost", FIX, self.base, repaired)
        partial = self.report(candidate, reviewed=repaired, repaired=repaired)
        self.assertEqual(partial["uncovered_edits"], [dict(path=PATH, kind="replace", after=[5, 6])])
        plan = dict(PLAN, locations=[ROW, dict(ROW, id="limit", start=6, end=6)],
                    repair_checks=dict(PLAN["repair_checks"], limit=["limit-test"]))
        report = self.report(candidate, reviewed=repaired, repaired=repaired, plan=plan)
        self.assertEqual(report["uncovered_edits"], [])
        self.assertEqual([row["status"] for row in report["locations"]], ["preserved", "altered"])
        unrelated = dict(PLAN, locations=[dict(ROW, start=5, end=5)])
        self.assertEqual(self.location(self.clean, "unlocatable", plan=unrelated)["reason"],
                         "no_complete_reviewed_edit")

    def test_cli_access_and_no_writes(self):
        plan = self.home / "plan.json"
        source = self.repo / PATH
        source.write_bytes(b"dirty\n")
        index = self.repo / ".git/index"
        original = index.read_bytes()
        command = [sys.executable, "-m", "review.merge_candidate.check", "--repo", str(self.repo),
                   "--held", self.held, "--reviewed", self.reviewed, "--repaired", self.repaired,
                   "--reviewed-base", self.held, "--current-base", self.base,
                   "--candidate", self.clean, "--path", PATH, "--path", MOVE, str(plan)]
        for data in (json.dumps(PLAN), json.dumps(dict(PLAN, repair_checks={})),
                     json.dumps(dict(PLAN, locations=[dict(ROW, path="notes")])),
                     json.dumps(dict(PLAN, candidate_checks=["touch marker"])), '{"a":1,"a":2}'):
            plan.write_text(data, encoding="utf-8")
            run = subprocess.run(command, cwd=ROOT, env=self.env, capture_output=True, text=True)
            if data == json.dumps(PLAN):
                self.assertEqual(run.returncode, 0, run.stderr)
                report = json.loads(run.stdout)
                self.assertFalse(report["approval"])
                self.assertEqual(report["paths"], sorted([PATH, MOVE]))
                for value in ("rowcount", "notes", "unrelated", "dirty"):
                    self.assertNotIn(value, run.stdout)
            else:
                self.assertEqual(run.returncode, 2)
                self.assertFalse(run.stdout)
                self.assertNotIn(data, run.stderr)
        self.assertEqual(self.git("for-each-ref"), "")
        self.assertEqual(source.read_bytes(), b"dirty\n")
        self.assertEqual(index.read_bytes(), original)
