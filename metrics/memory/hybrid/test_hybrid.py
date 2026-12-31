"""Offline replay tests. All custom snapshots live in a temporary home."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from metrics.memory import selection
from metrics.memory import hybrid as replay
from metrics.memory.hybrid.__main__ import main
from metrics.memory.hybrid.rules import _select
from metrics.memory.report import FIXTURES, InputError


class HybridTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = patch.dict(os.environ, HOME=folder.name)
        home.start()
        self.addCleanup(home.stop)
        self.snapshot = Path(folder.name) / "sample"
        self.labels = Path(folder.name) / "truth"
        self.data = json.loads((replay.HOLDOUT / "selection.json").read_text(encoding="utf-8"))
        self.truth = json.loads((replay.HOLDOUT / "selection_labels.json").read_text(encoding="utf-8"))

    def run_audit(self, **limits):
        self.snapshot.write_text(json.dumps(self.data), encoding="utf-8")
        self.labels.write_text(json.dumps(self.truth), encoding="utf-8")
        return replay.audit(self.snapshot, self.labels, authorized=True, **limits)

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(args)
        return status, out.getvalue(), err.getvalue()

    def fixture(self, name, *limits):
        status, out, err = self.cli("--fixture", name, *limits)
        self.assertEqual((status, err), (0, ""))
        report = json.loads(out)
        self.assertEqual(report["unscored"], 0)
        return report["overall"]

    def test_large_budget_reproduces_v1(self):
        old = selection.audit(FIXTURES / "selection.json", FIXTURES / "selection_labels.json",
                              authorized=True)["overall"]
        new = self.fixture("existing", "--bytes", "512", "--items", "4")
        self.assertEqual(new["path_vs_title"], dict(recovered=4, displaced=1))
        for arm in selection.ARMS:
            self.assertEqual(new[arm]["over_budget"], 0)
            for key in ("bytes", "selected", "missed", "false_inclusions", "blocked"):
                self.assertEqual(new[arm][key], old[arm][key])

    def test_existing_at_default_and_tight_limits(self):
        group = self.fixture("existing")
        self.assertEqual((group["tasks"], group["relevant"]), (10, 8))
        self.assertEqual(group["hybrid_vs_title"], dict(recovered=4, displaced=0))
        self.assertEqual(group["hybrid_vs_path"], dict(recovered=1, displaced=0))
        self.assertEqual(group["hybrid"], dict(selected=11, missed=0, false_inclusions=3,
                                               bytes=1220, blocked=5, over_budget=1,
                                               scope_violations=0))
        tight = self.fixture("existing", "--bytes", "128", "--items", "1")
        self.assertEqual(tight["hybrid_vs_title"], dict(recovered=2, displaced=0))
        self.assertEqual(tight["hybrid"]["bytes"], 855)

    def test_held_out_swaps_and_costs(self):
        group = self.fixture("holdout")
        self.assertEqual(group, self.run_audit()["overall"])
        self.assertEqual((group["tasks"], group["relevant"]), (7, 6))
        self.assertEqual(group["hybrid_vs_title"], dict(recovered=1, displaced=1))
        self.assertEqual(group["hybrid_vs_path"], dict(recovered=2, displaced=1))
        for arm, expected in zip(replay.ARMS, [(2, 1, 702), (3, 3, 832), (2, 2, 750)]):
            counts = group[arm]
            self.assertEqual((counts["missed"], counts["false_inclusions"], counts["bytes"]),
                             expected)
            self.assertEqual(counts["scope_violations"], 0)

    def test_collisions_exact_fit_skip_and_item_limit(self):
        tasks, refs, _ = selection.validate(self.data, self.truth)
        task = tasks["d"]
        result = _select(task, refs, "keywords", 256, 2)
        self.assertEqual(result["path"][0], {"alarm", "offset"})
        self.assertEqual(result["hybrid"], ({"expiry"}, set(), 3))
        # Oversized agreement must not prevent a later exact fit.
        self.assertEqual(_select(task, refs, "keywords", 128, 2)["hybrid"][0], {"alarm"})
        self.assertEqual(_select(task, refs, "keywords", 512, 1)["path"][0], {"alarm"})
        for byte_limit, item_limit in ((0, 5), (512, 0), (127, 2)):
            for selected, _, _ in _select(task, refs, "keywords", byte_limit, item_limit).values():
                self.assertEqual(selected, set())

    def test_revoked_match_filtered_before_packing_even_with_unknown_cost(self):
        tasks, refs, _ = selection.validate(self.data, self.truth)
        refs["withdrawn"]["bytes"] = None
        result = _select(tasks["e"], refs, "keywords", 176, 1)
        for arm in replay.ARMS:
            self.assertEqual(result[arm], ({"drain"}, {"withdrawn"}, 1))
        self.assertEqual(self.run_audit()["unscored"], 0)

    def test_captured_candidates_and_empty_scope_fallback(self):
        self.data["baseline"] = "captured"
        for task in self.data["tasks"]:
            task["title_hits"] = []
        task = self.data["tasks"][0]
        task.update(title_hits=["drain", "withdrawn"], writes=[])
        counts = self.run_audit()["by_case"]["irrelevant_keyword"]
        for arm in replay.ARMS:
            self.assertEqual((counts[arm]["selected"], counts[arm]["bytes"]), (1, 176))
            self.assertEqual(counts[arm]["blocked"], 1)
        task["title_hits"] = None
        self.assertEqual(self.run_audit()["missing"], {"title_hits": 1})

    def test_order_and_relevance_do_not_direct_selection(self):
        original = self.run_audit()
        self.data["references"].reverse()
        self.data["tasks"].reverse()
        self.truth["labels"].reverse()
        for task in self.data["tasks"]:
            task["eligible"].reverse()
        self.assertEqual(original, self.run_audit())
        for label in self.truth["labels"]:
            label["relevant"] = []
        changed = self.run_audit()
        for arm in replay.ARMS:
            counts = changed["overall"][arm]
            self.assertEqual(counts["false_inclusions"], counts["selected"])
            for key in ("selected", "bytes", "over_budget", "blocked"):
                self.assertEqual(counts[key], original["overall"][arm][key])

    def test_missing_inputs_exclude_all_arms_but_known_empty_is_scored(self):
        tasks = self.data["tasks"]
        tasks[0]["eligible"] = None
        tasks[1].update(title=None, writes=None)
        self.data["references"][3]["bytes"] = None
        self.truth["labels"][3]["relevant"] = None
        del self.truth["labels"][4:6]
        report = self.run_audit()
        self.assertEqual(report["missing"], dict(eligible=1, title=1, writes=1, bytes=1, labels=3))
        self.assertEqual((report["unscored"], report["overall"]["tasks"]), (6, 1))
        for arm in replay.ARMS:
            counts = report["overall"][arm]
            self.assertEqual((counts["bytes"], counts["missed"], counts["blocked"]), (0, 0, 2))
        tasks[-1]["eligible"] = None
        self.assertIsNone(self.run_audit()["overall"])

    def test_bad_authority_or_limits_refused_before_read(self):
        with patch.object(Path, "read_text", side_effect=AssertionError):
            for access in (None, False, 1, "yes"):
                with self.assertRaises(InputError):
                    replay.audit(self.snapshot, self.labels, authorized=access)
            for key in ("byte_limit", "item_limit"):
                for value in (-1, True, 1.5, None):
                    with self.assertRaises(InputError):
                        replay.audit(self.snapshot, self.labels, authorized=True, **{key: value})
            status, out, _ = self.cli("--snapshot", "sample", "--labels", "truth")
            self.assertEqual((status, out), (2, ""))

    def test_invalid_allowlists_and_contradictions_stop_before_selection(self):
        task = self.data["tasks"][0]
        with patch.object(replay, "_select", side_effect=AssertionError):
            for invalid in (False, "cache", ["unknown"], ["cache", "cache"], ["cache"]):
                with patch.dict(task, eligible=invalid), self.assertRaises(InputError):
                    self.run_audit()
            self.truth["snapshot"] = "mismatch"
            with self.assertRaises(InputError):
                self.run_audit()

    def test_custom_cli_only_emits_aggregates_or_fixed_error(self):
        self.data["tasks"][0]["title"] = "canary"
        expected = self.run_audit()
        args = ("--authorized", "--snapshot", str(self.snapshot), "--labels", str(self.labels))
        status, out, err = self.cli(*args)
        self.assertEqual((status, json.loads(out), err), (0, expected, ""))
        for value in ("canary", "withdrawn", "bounded-sample", "store/cache.py"):
            self.assertNotIn(value, out)
        self.snapshot.write_text('{"eligible":[],"eligible":["canary"]}', encoding="utf-8")
        self.assertEqual(self.cli(*args), (2, "", "invalid or unreadable selection input\n"))
