"""Offline briefing replay in an isolated home."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from metrics.memory import selection
from metrics.memory.brief_rules import compare
from metrics.memory.report import FIXTURES, InputError


class SelectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = patch.dict(os.environ, HOME=folder.name)
        home.start()
        self.addCleanup(home.stop)
        self.snapshot = Path(folder.name) / "private-snapshot"
        self.labels = Path(folder.name) / "private-labels"
        self.data = json.loads((FIXTURES / "selection.json").read_text(encoding="utf-8"))
        self.truth = json.loads((FIXTURES / "selection_labels.json").read_text(encoding="utf-8"))

    def run_audit(self):
        self.snapshot.write_text(json.dumps(self.data), encoding="utf-8")
        self.labels.write_text(json.dumps(self.truth), encoding="utf-8")
        return selection.audit(self.snapshot, self.labels, authorized=True)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = selection.main(args)
        return status, out.getvalue(), err.getvalue()

    def test_frozen_holdout(self):
        status, out, err = self.cli("--fixture")
        self.assertEqual((status, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(report, self.run_audit())
        self.assertEqual(report["unscored"], 0)
        self.assertEqual(report["overall"], dict(
            tasks=10, relevant=8, recovered=4, lost=1,
            title=dict(selected=6, missed=4, false_inclusions=2, bytes=635,
                       unknown_sizes=0, blocked=3, scope_violations=0),
            path=dict(selected=9, missed=1, false_inclusions=2, bytes=1135,
                      unknown_sizes=0, blocked=4, scope_violations=0)))
        self.assertEqual(set(report["by_case"]), set(selection.CASES))
        for case, counts in report["by_case"].items():
            self.assertEqual(counts["tasks"], 2)
            self.assertEqual(counts["lost"], int(case == "renamed_code"))
        self.assertEqual(report["by_case"]["irrelevant_keyword"]["title"]["false_inclusions"], 2)
        self.assertEqual(report["by_case"]["shared_filename"]["path"]["false_inclusions"], 1)
        self.assertEqual(report["by_case"]["vague_title"]["recovered"], 2)

    def test_order_and_labels_cannot_change_selection(self):
        original = self.run_audit()
        self.data["tasks"].reverse()
        self.data["references"].reverse()
        self.truth["labels"].reverse()
        self.assertEqual(original, self.run_audit())
        for row in self.truth["labels"]:
            row["relevant"] = []
        new = self.run_audit()["overall"]
        for arm in selection.ARMS:
            for measure in ("selected", "bytes", "blocked"):
                self.assertEqual(new[arm][measure], original["overall"][arm][measure])
            self.assertEqual(new[arm]["false_inclusions"], new[arm]["selected"])

    def test_whole_words_case_and_literal_file_boundaries(self):
        refs = {"a": dict(keywords=["word"], paths=["mod/main.py"]),
                "b": dict(keywords=["parser"], paths=["other/main.py"]),
                "c": dict(keywords=["test"], paths=["mod/main.py.bak"])}
        task = dict(title="Words, TEST_parser parser", writes=["mod/*.py", "MOD/"],
                    eligible=["a", "b", "c"])
        self.assertEqual(compare(task, refs, "keywords"),
                         dict(title=({"b", "c"}, set()), path=({"a"}, set())))
        task["writes"] = ["mod", "mod/main.py"]
        self.assertEqual(compare(task, refs, "keywords")["path"], ({"a", "c"}, set()))

    def test_captured_baseline_and_fallback_obey_exact_audience(self):
        self.data["baseline"] = "captured"
        for task in self.data["tasks"]:
            task["title_hits"] = []
        task = self.data["tasks"][0]
        task.update(title_hits=["batch", "restricted"], writes=[])
        group = self.run_audit()["by_case"]["vague_title"]
        self.assertEqual(group["title"]["selected"], 1)
        self.assertEqual(group["title"]["blocked"], 1)
        self.assertEqual(group["path"]["blocked"], 2)
        self.assertEqual(group["path"]["scope_violations"], 0)
        task["title_hits"] = None
        self.assertEqual(self.run_audit()["missing"], {"title_hits": 1})

    def test_missing_is_not_an_observed_zero(self):
        tasks = self.data["tasks"]
        tasks[0]["eligible"] = None
        tasks[1].update(writes=None, title=None)
        self.truth["labels"][2]["relevant"] = None
        del self.truth["labels"][3]
        report = self.run_audit()
        self.assertEqual(report["missing"], dict(eligible=1, writes=1, title=1, labels=2))
        self.assertEqual((report["unscored"], report["overall"]["tasks"]), (4, 6))
        self.truth["labels"] = []
        self.assertIsNone(self.run_audit()["overall"])
        self.truth["labels"] = [dict(issue="10", case="other", relevant=[])]
        measured = self.run_audit()["overall"]
        self.assertEqual(measured["tasks"], 1)
        for arm in selection.ARMS:
            self.assertEqual(measured[arm]["bytes"], 0)
            self.assertEqual(measured[arm]["blocked"], 2)
            self.assertEqual(measured[arm]["false_inclusions"], 0)

    def test_unknown_byte_cost_only_affects_arms_using_that_reference(self):
        self.data["references"][3]["bytes"] = None
        result = self.run_audit()
        self.assertEqual(result["overall"]["title"]["unknown_sizes"], 2)
        self.assertIsNone(result["overall"]["path"]["bytes"])
        self.assertEqual(result["by_case"]["renamed_code"]["title"]["bytes"], 90)
        self.assertEqual(result["overall"]["path"]["missed"], 1)

    def test_denied_or_unknown_access_never_opens_files(self):
        with patch.object(Path, "read_text", side_effect=AssertionError):
            for access in (None, False, 1, "yes"):
                with self.assertRaises(InputError):
                    selection.audit(self.snapshot, self.labels, authorized=access)
            status, out, err = self.cli("--snapshot", str(self.snapshot), "--labels", str(self.labels))
            self.assertEqual((status, out), (2, ""))
            self.assertNotIn("private", err)

    def test_public_output_and_errors_are_aggregate_only(self):
        self.data["tasks"][0]["title"] = "canary title"
        self.data["tasks"][0]["writes"] = ["canary/file"]
        self.run_audit()
        args = ("--authorized", "--snapshot", str(self.snapshot), "--labels", str(self.labels))
        status, out, err = self.cli(*args)
        self.assertEqual(status, 0)
        for value in ("canary", "restricted", "sample-v1", "private"):
            self.assertNotIn(value, out + err)
        for content in (b'{"eligible":[],"eligible":["canary"]}', b"\xff", b"canary", b"{}"):
            self.snapshot.write_bytes(content)
            status, out, err = self.cli(*args)
            self.assertEqual((status, out), (2, ""))
            self.assertEqual(err, "invalid or unreadable selection input\n")

    def test_contradictions_and_malformed_snapshots_fail_closed(self):
        tasks, refs = self.data["tasks"], self.data["references"]
        labels = self.truth["labels"]
        for row, key, invalid in [
                (self.truth, "snapshot", "wrong"), (self.data, "baseline", "other"),
                (self.data, "tasks", tasks + tasks), (self.data, "references", refs + refs),
                (self.truth, "labels", labels + labels), (labels[0], "case", "free text"),
                (labels[0], "issue", "orphan"), (labels[0], "relevant", ["restricted"]),
                (tasks[0], "eligible", ["absent"]), (tasks[0], "eligible", ["parse", "parse"]),
                (tasks[0], "writes", ["../escape"]), (refs[0], "paths", ["/absolute"]),
                (refs[0], "bytes", True), (refs[0], "paths", None),
                (refs[0], "keywords", ["two words"]), (refs[0], "extra", "canary")]:
            with self.subTest(key=key), patch.dict(row, {key: invalid}):
                with self.assertRaises(InputError):
                    self.run_audit()
