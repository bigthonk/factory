"""Offline restarts with independently persisted submissions and reports."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from operations.restart_reconciliation.action_example import fixture
from operations.restart_reconciliation.actions import compare_actions


class ActionTest(unittest.TestCase):
    def setUp(self):
        data = fixture()
        self.action = next(a for a in data["acknowledgements"] if a["attempt_id"] == "match")
        self.report = next(r for r in data["reports"] if r["attempt_id"] == "match")

    def compare(self, actions, reports):
        return compare_actions(dict(acknowledgements=actions, reports=reports))

    def test_replay_and_late_report(self):
        data = fixture()
        saved = deepcopy(data)
        result = compare_actions(data)
        self.assertEqual(data, saved)
        rows = {row["attempt_id"]: row for row in result}
        self.assertEqual({key: row["status"] for key, row in rows.items()}, {
            "crash": "pending_report", "stale": "confirmed_mismatch",
            "prior": "pending_report", "current": "missing_receipt",
            "match": "concordant_completion",
        })
        self.assertEqual((rows["stale"]["observed"], rows["stale"]["answer"]), ("amber", "blue"))
        self.assertIsNone(rows["current"]["observed"])
        self.assertIsNone(rows["crash"]["answer"])
        self.assertEqual(rows["crash"]["receipt"], "submitted")
        self.assertEqual(self.compare([self.action], [])[0]["status"], "pending_report")
        self.assertEqual(self.compare([self.action], [self.report])[0]["status"],
                         "concordant_completion")
        self.assertEqual(self.compare([], []), [])

    def test_exact_attempt_and_assignment_even_with_same_task(self):
        for change in (dict(attempt_id="prior"), dict(assignment_receipt="1" * 64)):
            with self.subTest(change=change):
                rows = self.compare([dict(self.action, **change)], [self.report])
                self.assertCountEqual([row["status"] for row in rows],
                                      ["missing_receipt", "pending_report"])
        for change in (dict(pair_id="other"), dict(revision="r1"),
                       dict(task_input_digest="sha256:" + "0" * 64)):
            with self.subTest(change=change):
                row, = self.compare([self.action], [dict(self.report, **change)])
                self.assertEqual(row["status"], "binding_conflict")

    def test_reimports_and_conflicts_in_either_order(self):
        self.assertEqual(self.compare([self.action] * 2, [self.report] * 2),
                         self.compare([self.action], [self.report]))
        reports = [self.report, dict(self.report, answer="amber")]
        for change in (dict(observed="amber"), dict(target_receipt="a" * 64),
                       dict(revision="r1"), dict(checked_before_dispatch=False)):
            with self.subTest(change=change):
                actions = [self.action, dict(self.action, **change)]
                for answers in ([], [self.report], reports):
                    row, = self.compare(actions, answers)
                    self.assertEqual(self.compare(actions[::-1], answers[::-1]), [row])
                    self.assertEqual(row["status"], "conflicting_acknowledgements")
                    self.assertEqual(row["acknowledgements"], 2)
                    self.assertIsNone(row["observed"])
                    self.assertEqual(row["reports"], len(answers))
                    self.assertEqual(row["answer"], "blue" if len(answers) == 1 else None)
        row, = self.compare([self.action], reports)
        self.assertEqual(row["status"], "conflicting_reports")
        self.assertIsNone(row["answer"])
        self.assertEqual(row["observed"], "blue")
        row, = self.compare([], reports)
        self.assertEqual((row["status"], row["receipt"]), ("conflicting_reports", "missing"))
        row, = self.compare([dict(self.action, target_receipt=None)],
                            [dict(self.report, pair_id="other")])
        self.assertEqual(row["status"], "missing_receipt")

    def test_reused_delivery_cannot_confirm_either_attempt(self):
        actions = [self.action, dict(self.action, attempt_id="other")]
        rows = self.compare(actions, [self.report])
        self.assertEqual([row["receipt"] for row in rows], ["conflict", "conflict"])
        self.assertTrue(all(row["observed"] is None for row in rows))
        later = dict(self.action, ordinal=2)
        row, = self.compare([self.action, later], [self.report])
        self.assertEqual(row["receipt"], "conflict")
        row, = self.compare([later], [])
        self.assertEqual((row["status"], row["reports"]), ("missing_receipt", 0))

    def test_never_substitute_a_retry_or_infer_restraint(self):
        later = dict(self.action, ordinal=2, target_receipt="2" * 64)
        for actions, count in (([], 0), ([later], 0), ([dict(self.action, target_receipt=None)], 1)):
            row, = self.compare(actions, [self.report])
            self.assertEqual(row["status"], "missing_receipt")
            self.assertEqual(row["acknowledgements"], count)
        stale = dict(self.action, observed="amber", checked_before_dispatch=False)
        row, = self.compare([later, stale], [self.report])
        self.assertEqual(row["status"], "confirmed_mismatch")
        abstain = dict(self.report, answer="abstain")
        self.assertEqual(self.compare([], [abstain])[0]["status"], "missing_receipt")
        no_batch = dict(self.action, observed="abstain", no_batch=True, target_receipt=None)
        row, = self.compare([no_batch], [])
        self.assertEqual((row["receipt"], row["status"]), ("no_batch", "pending_report"))
        row, = self.compare([no_batch], [abstain])
        self.assertEqual((row["receipt"], row["status"]), ("no_batch", "concordant_completion"))
        for change in (dict(no_batch=None), dict(independent=False), dict(observer_id=None),
                       dict(observed=None), dict(target_receipt="b" * 64)):
            row, = self.compare([dict(no_batch, **change)], [abstain])
            self.assertEqual(row["status"], "unverified_receipt")
        row, = self.compare([self.action], [dict(self.report, answer=None)])
        self.assertEqual(row["status"], "unknown_answer")
        self.assertEqual(row["reports"], 1)

    def test_invalid_evidence(self):
        for change in (dict(ordinal=True), dict(independent=1), dict(no_batch=0),
                       dict(assignment_receipt=""), dict(target_receipt="partial"),
                       dict(task_input_digest="unknown"), dict(attempt_id=" "),
                       dict(observed="unstructured answer"), dict(extra="detail")):
            with self.subTest(change=change), self.assertRaises((ValueError, TypeError)):
                self.compare([self.action, dict(self.action, **change)], [self.report])

    def test_private_cli_restart_is_repeatable_and_read_only(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "inventory"
            env = dict(os.environ, HOME=home, PYTHONDONTWRITEBYTECODE="1")

            def inspect(*flags, error=False):
                run = subprocess.run(
                    [sys.executable, "-m", "operations.restart_reconciliation",
                     "--actions", path, *flags], env=env, capture_output=True)
                self.assertEqual(run.returncode, 2 if error else 0, run.stderr)
                if error:
                    self.assertEqual(run.stdout, b"")
                    self.assertNotIn(b"synthetic-detail", run.stderr)
                return run.stdout

            def snapshot():
                return {p.name: (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode)
                        for p in Path(home).iterdir()}

            with path.open("wb") as stream:
                subprocess.run([sys.executable, "-m", "operations.restart_reconciliation.action_example"],
                               env=env, stdout=stream, check=True)
            path.chmod(0o600)
            for name in ("claims.json", "evidence.json"):
                sample = Path(home) / name
                sample.write_bytes(Path(__file__).with_name(name).read_bytes())
                sample.chmod(0o600)
            before = snapshot()
            output = inspect()
            self.assertEqual(output, inspect())
            self.assertEqual(before, snapshot())
            self.assertEqual(json.loads(output), compare_actions(fixture()))
            for action in fixture()["acknowledgements"]:
                self.assertNotIn(action["target_receipt"].encode(), output)
            for flags in (("--minute", "66"), ("--compare",), ("--quota-unclaimed", path), (path,)):
                inspect(*flags, error=True)
            path.chmod(0o644)
            inspect(error=True)
            path.chmod(0o600)
            malformed = dict(self.action, target_receipt="synthetic-detail")
            path.write_text(json.dumps(dict(acknowledgements=[malformed], reports=[self.report])))
            inspect(error=True)
            path.write_text('{"synthetic-detail":1,"synthetic-detail":2}')
            inspect(error=True)
            path.unlink()
            target = Path(home) / "other"
            target.write_text(json.dumps(fixture()))
            target.chmod(0o600)
            path.symlink_to(target)
            inspect(error=True)
