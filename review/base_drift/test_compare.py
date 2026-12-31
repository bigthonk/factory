"""Synthetic, offline histories for the held finding comparison."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from review.base_drift.compare import compare


ROOT = Path(__file__).resolve().parents[2]
PATH = "src/journal.py"
BASE = b"def finish(cursor):\n    return True\n\n"
FIX = BASE.replace(b"True", b"cursor.rowcount == 1")
FINDING = dict(id="lost", side="reviewed_base", path=PATH, start=2, end=2)


class DriftTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.env = dict(PATH=os.defpath, HOME=home.name, GIT_CONFIG_NOSYSTEM="1",
                        GIT_ALLOW_PROTOCOL="", GIT_AUTHOR_NAME="Fixture",
                        GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_NAME="Fixture",
                        GIT_COMMITTER_EMAIL="fixture@example.invalid")
        self.repo = self.home / "fixture"
        self.repo.mkdir()
        self.git("init", "-q", "--template=")
        self.base = self.save(BASE)
        self.proposed = self.save(FIX, self.base)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env).decode().strip()

    def save(self, body, parent=None, extra=None):
        file = self.repo / PATH
        file.parent.mkdir(exist_ok=True)
        if body is None:
            file.unlink(missing_ok=True)
        else:
            file.write_bytes(body)
        for name, data in (extra or {}).items():
            (self.repo / name).write_bytes(data)
        return self.snapshot(parent)

    def snapshot(self, parent):
        self.git("add", "-A")
        parents = ["-p", parent] if parent else []
        return self.git("commit-tree", self.git("write-tree"), *parents, "-m", "snapshot")

    def result(self, current, row=FINDING, allowed=(PATH,)):
        return compare(self.repo, self.base, self.proposed, current,
                       list(allowed), [row])["locations"][0]

    def cli(self, current, data, code=0, repo=None):
        findings = self.home / "locations.json"
        findings.write_text(data, encoding="utf-8")
        run = subprocess.run(
            [sys.executable, "-m", "review.base_drift.compare", "--repo", str(repo or self.repo),
             "--reviewed-base", self.base, "--proposed", self.proposed,
             "--current-base", current, "--path", PATH, str(findings)],
            env=self.env, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(run.returncode, code, run.stderr)
        if code:
            self.assertFalse(run.stdout)
            self.assertNotIn(data, run.stderr)
            return None
        return json.loads(run.stdout)

    def test_untouched_context_with_unrelated_change(self):
        self.proposed = self.save(BASE + b"def retry(): pass\n", self.base)
        current = self.save(BASE + b"def count(): pass\n", self.base)
        row = self.result(current)
        for key in ("counterpart", "from_reviewed_base", "from_proposed"):
            self.assertEqual(row[key]["state"], "untouched")
        self.assertEqual(row["required_review"], "recheck_finding")

    def test_current_already_matches_proposal_then_drops_fix(self):
        applied = self.save(FIX + b"more\n", self.base)
        dropped = self.save(BASE + b"more\n", applied)
        for side in ("reviewed_base", "proposed"):
            with self.subTest(side=side):
                row = self.result(applied, dict(FINDING, side=side))
                self.assertEqual(row["from_reviewed_base"]["state"], "overlap")
                self.assertEqual(row["from_proposed"]["state"], "untouched")
                self.assertEqual(row["required_review"], "compare_both_edits")
                row = self.result(dropped, dict(FINDING, side=side))
                self.assertEqual(row["from_reviewed_base"]["state"], "untouched")
                self.assertEqual(row["from_proposed"]["state"], "overlap")
                self.assertEqual(row["required_review"], "compare_both_edits")

    def test_same_line_changed_differently_on_both_sides(self):
        row = self.result(self.save(BASE.replace(b"True", b"False"), self.base))
        for key in ("counterpart", "from_reviewed_base", "from_proposed"):
            self.assertEqual(row[key], dict(state="overlap",
                                            candidates=[dict(path=PATH, start=2, end=2)]))

    def test_adjacent_edit_and_insertion(self):
        self.proposed = self.base
        change = self.save(BASE.replace(b"finish", b"complete"), self.base)
        row = self.result(change)
        self.assertEqual(row["from_reviewed_base"]["state"], "adjacent")
        self.assertEqual(row["required_review"], "inspect_surrounding_code")
        insertion = self.save(BASE.replace(b"    return", b"    log()\n    return"), change)
        result = self.result(insertion)["from_reviewed_base"]
        self.assertEqual(result["state"], "moved")
        self.assertTrue(result["adjacent_changed"])
        self.assertEqual(result["candidates"][0]["start"], 3)

    def test_move_to_new_file_and_multiple_locations(self):
        current = self.save(None, self.base, {"new.py": b"# moved\n" + BASE})
        rows = [dict(FINDING, start=1), FINDING]
        report = compare(self.repo, self.base, self.proposed, current, [PATH, "new.py"], rows)
        self.assertEqual([row["finding"] for row in report["locations"]], rows)
        result = report["locations"][0]["from_reviewed_base"]
        self.assertEqual(result["state"], "moved")
        self.assertEqual(result["candidates"], [dict(path="new.py", start=2, end=3)])
        restricted = self.result(current)
        self.assertNotIn("new.py", json.dumps(restricted))
        self.assertEqual(restricted["from_reviewed_base"]["state"], "deleted")

    def test_reordered_code_in_file(self):
        other = b"def count():\n    return 2\n"
        self.base = self.save(BASE + other)
        self.proposed = self.base
        current = self.save(other + BASE, self.base)
        row = self.result(current, dict(FINDING, start=1))
        self.assertEqual(row["from_reviewed_base"]["state"], "moved")
        self.assertEqual(row["from_reviewed_base"]["candidates"][0]["start"], 3)
        self.assertEqual(row["required_review"], "inspect_surrounding_code")

    def test_deleted_range_file_and_empty_file(self):
        for new in (BASE.replace(b"    return True\n", b""), None, b""):
            with self.subTest(new=new):
                row = self.result(self.save(new, self.base))
                self.assertEqual(row["from_reviewed_base"], dict(state="deleted", candidates=[]))
                self.assertEqual(row["required_review"], "inspect_removal_and_intent")

    def test_ambiguous_target_or_origin_never_selects_a_copy(self):
        copies = self.save(BASE * 2, self.base)
        row = self.result(copies)
        result = row["from_reviewed_base"]
        self.assertEqual(result["state"], "insufficient")
        self.assertEqual([hit["start"] for hit in result["candidates"]], [2, 5])
        self.assertEqual(row["required_review"], "reconstruct_location")
        self.base = copies
        row = self.result(self.save(BASE, copies))
        self.assertEqual(row["from_reviewed_base"]["reason"], "repeated_origin")
        self.assertEqual(row["from_proposed"]["reason"], "no_unique_origin")

    def test_ambiguous_changed_flanks(self):
        current = self.save(FIX + b"\n", self.base)
        row = self.result(current)
        self.assertEqual(row["from_reviewed_base"]["reason"], "uncertain_boundaries")
        self.assertIsNone(row["from_reviewed_base"]["candidates"])
        self.assertEqual(row["required_review"], "reconstruct_location")

    def test_exact_copy_can_compete_with_an_edit_at_the_original_site(self):
        current = self.save(FIX + b"def retry():\n    return True\n", self.base)
        row = self.result(current)
        result = row["from_reviewed_base"]
        self.assertEqual(result["reason"], "competing_edit")
        self.assertEqual([hit["start"] for hit in result["candidates"]], [5, 2])
        self.assertEqual(row["required_review"], "reconstruct_location")

    def test_repeated_flanks_cannot_rule_out_a_competing_edit(self):
        self.base = self.save(b"pad\nx\nTARGET\nx\n")
        self.proposed = self.base
        current = self.save(b"pad\nx\nCHANGED\nx\nTARGET\n", self.base)
        row = self.result(current, dict(FINDING, start=3, end=3))
        for key in ("from_reviewed_base", "from_proposed"):
            self.assertEqual(row[key]["state"], "insufficient")
            self.assertEqual(row[key]["candidates"], [dict(path=PATH, start=5, end=5)])
        self.assertEqual(row["required_review"], "reconstruct_location")

    def test_head_only_finding_has_no_base_origin(self):
        self.base = self.save(None)
        self.proposed = self.save(FIX, self.base)
        row = self.result(self.base, dict(FINDING, side="proposed"))
        self.assertEqual(row["counterpart"]["state"], "deleted")
        self.assertIsNone(row["from_reviewed_base"])
        self.assertEqual(row["from_proposed"]["state"], "deleted")
        self.assertEqual(row["required_review"], "inspect_removal_and_intent")

    def test_missing_commit_or_location_preserves_other_comparisons(self):
        for current in (None, "a" * 40, self.git("rev-parse", self.base + ":" + PATH)):
            row = self.result(current)
            self.assertEqual(row["counterpart"]["state"], "overlap")
            self.assertIsNone(row["from_reviewed_base"]["candidates"])
            self.assertEqual(row["required_review"], "reconstruct_location")
        for row in (dict(FINDING, end=4), dict(FINDING, path="missing")):
            result = self.result(self.base, row, (PATH, "missing"))
            self.assertEqual(result["counterpart"]["reason"], "invalid_origin")
        self.proposed = None
        result = self.result(self.base)
        self.assertEqual(result["from_reviewed_base"]["state"], "untouched")
        self.assertEqual(result["required_review"], "reconstruct_location")

    def test_missing_blob_is_not_deletion(self):
        current = self.save(b"new content\n", self.base)
        oid = self.git("rev-parse", current + ":" + PATH)
        (self.repo / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
        report = self.cli(current, json.dumps([FINDING]))
        self.assertEqual(report["unavailable"], ["current_base"])
        self.assertIsNone(report["locations"][0]["from_reviewed_base"]["candidates"])

    def test_unsupported_content_link_and_partial_repo(self):
        for body in (b"\0", b"\xff"):
            row = self.result(self.save(body, self.base))
            self.assertEqual(row["from_reviewed_base"]["reason"], "snapshot_unavailable")
        file = self.repo / PATH
        file.unlink()
        file.symlink_to("unread")
        current = self.snapshot(self.base)
        self.assertEqual(self.result(current)["required_review"], "reconstruct_location")
        self.git("config", "remote.fixture.promisor", "true")
        report = self.cli(self.base, json.dumps([FINDING]))
        self.assertEqual(set(report["unavailable"]), set(report["pins"]))

    def test_literal_paths_and_invalid_input(self):
        name = "src/*.py"
        row = dict(FINDING, path=name)
        tip = self.save(BASE, self.base, {name: BASE})
        result = compare(self.repo, tip, tip, tip, [name], [row])
        self.assertEqual(result["locations"][0]["counterpart"]["state"], "untouched")
        for changes in (dict(path="unlisted"), dict(path="../other"), dict(start=True),
                        dict(start=3), dict(end=0), dict(side="current_base"), dict(command="bad")):
            self.cli(tip, json.dumps([dict(FINDING, **changes)]), code=2)
        self.cli(tip, '[{"id":"one","id":"two"}]', code=2)
        self.cli("HEAD", json.dumps([FINDING]), code=2)
        self.cli(tip, json.dumps([FINDING]), code=2, repo=self.repo / "src")

    def test_dirty_checkout_index_and_refs_are_untouched(self):
        self.git("replace", self.base, self.proposed)
        self.git("config", "diff.external", "false")
        file = self.repo / PATH
        file.write_bytes(b"dirty\n")
        index = self.repo / ".git/index"
        original = index.read_bytes(), self.git("for-each-ref"), file.read_bytes()
        report = self.cli(self.base, json.dumps([FINDING]))
        self.assertEqual(report["locations"][0]["from_proposed"]["state"], "overlap")
        self.assertEqual(original, (index.read_bytes(), self.git("for-each-ref"), file.read_bytes()))
        self.assertNotIn("cursor", json.dumps(report))
        self.assertNotIn(str(self.repo), json.dumps(report))
        self.assertEqual(set(report["locations"][0]), {
            "finding", "counterpart", "from_reviewed_base", "from_proposed", "required_review"})
