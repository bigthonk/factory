"""Offline tests with synthetic files, disposable homes and real child processes."""
import copy
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from integrations.exograph.investigations import MARKER, Desk, _rows, verify
from integrations.exograph.investigations.__main__ import FIXTURES, main, preview, simulate
from integrations.exograph.investigations.evidence import (
    ANSWERS, ROOT, observe_retry, source_digests,
)
from integrations.exograph.investigations.request import (
    RequestError, canonical, digest, load_config, load_json, parse_request, read_file,
)

PROJECT = "sample/export"
ITEM = "settle-retry-question"
NAME = "investigation-1"
COMMAND = [sys.executable, "-m", "integrations.exograph.investigations"]


class Case(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.request = load_json(FIXTURES / "request.json")
        self.config = load_config(FIXTURES)

    def approve(self, request, item=ITEM, config=None, **changes):
        """The fictional operator's row for exactly this request."""
        config = config or self.config
        row = preview(request, PROJECT, item, config)["approval"]
        return dict(row, id=f"approval-{request['id']}-{item}", approver="operator-1",
                    decision="approve", **changes)

    def policy(self, **changes):
        return replace(self.config, policy=dict(self.config.policy, **changes))

    def intake(self, request=None, config=None, project=PROJECT):
        """Open the state afresh each time, as a restarted process would."""
        return Desk(self.state).intake(request or self.request, project, config or self.config)

    def run_once(self, config=None, name=NAME):
        return Desk(self.state).run(name, config or self.config)

    def assertRefused(self, answer, status, *reasons):
        self.assertEqual((answer["status"], answer["reasons"]), (status, list(reasons)))

    def attempts(self, name=NAME):
        return Desk(self.state).history(name)

    def use(self, subject, **test):
        """Point the policy at one test variant, approve it and accept the request."""
        config = simulate(self.config, self.request, subject)
        if test:
            settings = dict(config.policy["tests"]["retry_after_ack_loss"], **test)
            config = replace(config, policy=dict(
                config.policy, tests={"retry_after_ack_loss": settings}))
            config = replace(config, approvals=[self.approve(self.request, config=config)])
        self.assertEqual(self.intake(config=config)["status"], "accepted")
        return config


class IntakeTests(Case):
    def test_maps_an_approved_request_to_one_existing_queue_item(self):
        before = copy.deepcopy(self.config.queue)
        answer = self.intake()
        self.assertEqual(answer, dict(version=1, request_id=NAME, status="accepted", reasons=[],
                                      queue_item=ITEM, duplicate=False))
        self.assertIn(ITEM, [task["issue"] for task in before["tasks"]])
        self.assertEqual(self.config.queue, before)

    def test_duplicate_intake_survives_restart_and_later_policy_changes(self):
        self.intake()
        for config in (self.config, replace(self.policy(attempt_quota=0), approvals=[])):
            answer = self.intake(config=config)
            self.assertEqual((answer["status"], answer["queue_item"], answer["duplicate"]),
                             ("accepted", ITEM, True))
        self.run_once()
        self.assertTrue(self.intake()["duplicate"])
        self.assertEqual(len(self.attempts()), 1)

    def test_stored_test_must_be_an_object_before_intake_or_run(self):
        self.intake()
        desk = Desk(self.state)
        with desk._transaction() as db:
            saved = json.loads(db.execute("SELECT content FROM requests").fetchone()[0])
            saved["test"] = list(saved["test"].items())
            db.execute("UPDATE requests SET content = ?", (canonical(saved),))
        with self.subTest("duplicate intake"):
            self.assertRaises(ValueError, desk.intake, self.request, PROJECT, self.config)
        with self.subTest("run"), patch.object(Desk, "_execute", side_effect=AssertionError):
            self.assertRaises(ValueError, desk.run, NAME, self.config)
        with desk._transaction() as db:
            self.assertEqual(db.execute("SELECT * FROM attempts").fetchall(), [])

    def test_concurrent_deliveries_make_one_assignment(self):
        Desk(self.state)
        with ThreadPoolExecutor(8) as pool:
            answers = list(pool.map(lambda _: self.intake(), range(8)))
        self.assertEqual(Counter(row["duplicate"] for row in answers), {False: 1, True: 7})
        self.assertEqual({row["queue_item"] for row in answers}, {ITEM})

    def test_a_changed_request_cannot_reuse_an_accepted_id(self):
        self.intake()
        changed = dict(self.request, question="Something else?")
        config = replace(self.config, approvals=[self.approve(changed)])
        self.assertRefused(self.intake(changed, config), "denied", "request_id_reused")
        self.assertRefused(self.intake(project="sample/other"), "denied", "request_id_reused")

    def test_a_queue_item_serves_one_request(self):
        self.intake()
        second = dict(self.request, id="investigation-2")
        config = replace(self.config, approvals=[self.approve(second)])
        self.assertRefused(self.intake(second, config), "denied", "queue_item_taken")

    def test_approval_hold_and_release(self):
        held = replace(self.config, approvals=[])
        self.assertRefused(self.intake(config=held), "held", "approval_required")
        self.assertRefused(self.run_once(held), "denied", "request_unknown")
        self.assertEqual(self.intake()["status"], "accepted")

    def test_approval_covers_exact_content_from_a_named_approver(self):
        row = self.config.approvals[0]
        cases = {
            "approval_required": [dict(row, approver="worker-a")],
            "approval_mismatch": [dict(row, digest="0" * 64)],
            "approval_ambiguous": [row, self.approve(self.request, "export-guide")],
        }
        for reason, approvals in cases.items():
            with self.subTest(reason):
                answer = self.intake(config=replace(self.config, approvals=approvals))
                self.assertRefused(answer, "held", reason)
        moved = [dict(row, queue_item="export-guide")]
        self.assertRefused(self.intake(config=replace(self.config, approvals=moved)),
                           "held", "approval_mismatch")
        refused = [row, dict(row, id="approval-2", decision="reject")]
        self.assertRefused(self.intake(config=replace(self.config, approvals=refused)),
                           "denied", "approval_rejected")
        edited = dict(self.request, question="Run every test.")
        self.assertRefused(self.intake(edited), "held", "approval_mismatch")

    def test_unknown_tests_are_denied(self):
        for name in ("no_such_test", "../../tool", "retry_after_ack_loss; true"):
            with self.subTest(name):
                answer = self.intake(dict(self.request, test_id=name))
                self.assertRefused(answer, "denied", "test_not_allowed" if name == "no_such_test"
                                   else "invalid_request")
        self.assertRefused(self.intake(config=self.policy(tests={})), "denied", "test_not_allowed")

    def test_project_and_limits(self):
        self.assertIn("project_not_allowed", self.intake(project="sample/other")["reasons"])
        over = dict(self.request, max_attempts=4)
        config = replace(self.config, approvals=[self.approve(over)])
        self.assertRefused(self.intake(over, config), "denied", "attempt_limit")
        rules = dict(self.request, outcome_rules={"no_such_observation": "refuted"})
        config = replace(self.config, approvals=[self.approve(rules)])
        self.assertRefused(self.intake(rules, config), "denied", "unknown_observation")

    def test_quota_reserves_open_attempts_and_releases_unused_ones(self):
        second = dict(self.request, id="investigation-2", max_attempts=3)
        approvals = self.config.approvals + [self.approve(second, "export-guide")]
        queue = dict(self.config.queue, claims=[], capacity=3)
        config = replace(self.config, approvals=approvals, queue=queue)
        self.intake(config=config)
        self.assertRefused(self.intake(second, config), "held", "quota_exhausted")
        self.assertRefused(Desk(self.state).run("investigation-2", config),
                           "denied", "request_unknown")
        self.assertEqual(self.run_once(config)["outcome"], "refuted")
        self.assertEqual(self.intake(second, config)["queue_item"], "export-guide")

    def test_the_existing_planner_must_be_ready_to_assign_the_item(self):
        queue = self.config.queue
        cases = {
            "queue:over_budget": dict(queue, budget_remaining=0),
            "queue:no_capacity": dict(queue, capacity=1),
            "queue:already_claimed": dict(queue, claims=[dict(issue=ITEM, reads=[], writes=[])]),
            "queue:not_queued": dict(queue, tasks=[]),
        }
        for reason, changed in cases.items():
            with self.subTest(reason):
                answer = self.intake(config=replace(self.config, queue=changed))
                self.assertRefused(answer, "held", reason)

    def test_malformed_requests_are_denied_without_quoting_them(self):
        cases = [dict(self.request, extra="SECRET"), dict(self.request, version=True),
                 dict(self.request, version=2), dict(self.request, id="../SECRET"),
                 dict(self.request, decision_refs="SECRET"), dict(self.request, hypotheses=[]),
                 dict(self.request, evidence_refs=[7]), dict(self.request, question=" "),
                 dict(self.request, outcome_rules={"single_save": "SECRET"}),
                 dict(self.request, outcome_rules={"single_save": "failed"}),
                 dict(self.request, outcome_rules=["single_save"]),
                 dict(self.request, max_attempts=0), dict(self.request, max_attempts=1.0),
                 {key: self.request[key] for key in self.request if key != "question"}, [], None]
        for request in cases:
            with self.subTest(request=request):
                self.assertRaises(RequestError, parse_request, request)
                answer = Desk(self.state).intake(request, PROJECT, self.config)
                self.assertRefused(answer, "denied", "invalid_request")
                self.assertNotIn("SECRET", json.dumps(answer))

    def test_operator_mistakes_stop_everything(self):
        policy, row = self.config.policy, self.config.approvals[0]
        mistakes = {
            "policy": [dict(policy, attempt_quota=-1), dict(policy, max_attempt=1),
                       dict(policy, tests={"no_such_test": {}}),
                       dict(policy, tests={"retry_after_ack_loss": dict(
                           subject="live", timeout_seconds=5)})],
            "approvals": [{}, [row, row], [dict(row, approver=None)], [dict(row, version=2)]],
            "queue": [{}],
        }
        for name, values in mistakes.items():
            for value in values:
                with self.subTest(name, value=value), TemporaryDirectory() as directory:
                    for source in ("policy", "approvals", "queue"):
                        text = json.dumps(value) if source == name else (
                            FIXTURES / f"{source}.json").read_text()
                        Path(directory, f"{source}.json").write_text(text)
                    self.assertRaises(ValueError, load_config, directory)
        repeated = self.root / "repeated.json"
        repeated.write_text('{"version": 1, "version": 1}')
        self.assertRaises(ValueError, load_json, repeated)


class RunTests(Case):
    def export(self):
        directory = self.root / "export"
        return directory, Desk(self.state).export(NAME, directory)

    def test_single_save_with_an_independent_check(self):
        self.intake()
        answer = self.run_once()
        self.assertEqual(set(answer), {"version", "request_id", "attempt_id", "outcome",
                                       "result_refs", "limitations"})
        self.assertEqual((answer["request_id"], answer["attempt_id"], answer["outcome"]),
                         (NAME, f"{NAME}:1", "refuted"))
        self.check_by_hand(1, "single_save")

    def test_duplicate_save_with_an_independent_check(self):
        self.assertEqual(self.run_once(self.use("append_again"))["outcome"], "supported")
        self.check_by_hand(2, "duplicate_save")

    def check_by_hand(self, saves, observation):
        """Use only the exported files and the standard library."""
        directory, exported = self.export()
        self.assertEqual({path.stat().st_mode & 0o777 for path in (directory, self.state)}, {0o700})
        result = json.loads((directory / "result.json").read_text())
        self.assertEqual(result, exported)
        name = result["result_refs"][0].split(":")[1]
        raw = (directory / "evidence" / f"{name}.json").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), name)
        evidence = json.loads(raw)
        self.assertEqual(evidence["request"], self.request)
        self.assertEqual(evidence["queue_item"], ITEM)
        self.assertEqual([row["attempt"] for row in evidence["saved"]], ["decision-1"] * saves)
        self.assertEqual([row["number"] for row in evidence["trace"]
                          if row["event"] == "deliver"], [1, 2])
        self.assertIn(dict(event="ack", state="lost"), evidence["trace"])
        self.assertEqual(evidence["request"]["outcome_rules"][observation], result["outcome"])
        for source, expected in evidence["sources"].items():
            self.assertEqual(hashlib.sha256((ROOT / source).read_bytes()).hexdigest(), expected)
        self.assertTrue(verify(directory)["verified"])

    def test_evidence_is_reproducible(self):
        self.intake()
        first = self.run_once()
        self.state = self.root / "another"
        self.intake()
        self.assertEqual(self.run_once(), first)

    def test_a_finished_request_never_runs_again(self):
        self.intake()
        first = self.run_once()
        with patch.object(Desk, "_execute", side_effect=AssertionError):
            self.assertEqual(self.run_once(), first)
            self.assertEqual(self.run_once(replace(self.config, approvals=[])), first)
        self.assertEqual(len(self.attempts()), 1)

    def test_timeout_is_a_failure_and_keeps_every_attempt(self):
        config = self.use("stalled", timeout_seconds=1)
        first = self.run_once(config)
        self.assertEqual((first["outcome"], first["attempt_id"]), ("failed", f"{NAME}:1"))
        self.assertTrue(any(row.startswith("timeout:") for row in first["limitations"]))
        self.assertTrue(any(row.startswith("no_observation:") for row in first["limitations"]))
        second = self.run_once(config)
        self.assertEqual(second["attempt_id"], f"{NAME}:2")
        self.assertEqual(self.run_once(config), second)
        history = self.attempts()
        self.assertEqual([row["outcome"] for row in history], ["failed", "failed"])
        self.assertEqual(history[1]["previous"], first["result_refs"][0])
        directory, _ = self.export()
        self.assertEqual(verify(directory)["attempts"], ["failed", "failed"])
        self.assertEqual(list(self.state.glob("attempt-*")), [])

    def test_missing_evidence_is_inconclusive(self):
        answer = self.run_once(self.use("ack_kept"))
        self.assertEqual(answer["outcome"], "inconclusive")
        self.assertTrue(any(row.startswith("fault_not_observed:") for row in answer["limitations"]))
        self.assertTrue(any(row.startswith("no_observation:") for row in answer["limitations"]))

    def test_an_observation_without_a_rule_is_inconclusive(self):
        self.request["outcome_rules"] = {"duplicate_save": "supported"}
        config = replace(self.config, approvals=[self.approve(self.request)])
        self.intake(config=config)
        answer = self.run_once(config)
        self.assertEqual(answer["outcome"], "inconclusive")
        self.assertEqual(self.attempts()[0]["observation"], "single_save")
        self.assertFalse(any(row.startswith("no_observation:") for row in answer["limitations"]))

    def test_a_crashing_test_fails(self):
        self.intake()
        broken = self.root / "broken"
        broken.write_text("#!/bin/sh\nexit 3\n")
        broken.chmod(0o700)
        with patch.object(sys, "executable", str(broken)):
            answer = self.run_once()
        self.assertEqual(answer["outcome"], "failed")
        self.assertTrue(any(row.startswith("test_error:") for row in answer["limitations"]))

    def test_a_test_that_cannot_start_is_a_recorded_failure(self):
        self.intake()
        for number, target in enumerate(("integrations.exograph.investigations.subprocess.Popen",
                                         "pathlib.Path.mkdir"), 1):
            real = Path.mkdir

            def refuse(path, *arguments, **options):
                if "attempt-" in str(path) or "Popen" in target:
                    raise PermissionError
                return real(path, *arguments, **options)

            with patch(target, refuse):
                answer = self.run_once()
            self.assertEqual((answer["outcome"], answer["attempt_id"]),
                             ("failed", f"{NAME}:{number}"))
            self.assertTrue(any(row.startswith("not_started:") for row in answer["limitations"]))
        self.assertEqual(list(self.state.glob("attempt-*")), [])
        self.assertEqual(verify(self.export()[0])["attempts"], ["failed", "failed"])

    def test_repeated_keys_in_raw_evidence_are_not_an_observation(self):
        self.intake()
        self.run_once()
        evidence = self.attempts()[0]
        home = self.root / "home"
        home.mkdir()
        text = {name: "".join(json.dumps(row) + "\n" for row in evidence[name])
                for name in ("trace", "saved")}
        self.assertEqual(_rows(self.write(home, text["trace"])), evidence["trace"])
        for name, old, new in (("trace", '"state": "lost"', '"state": "received", "state": "lost"'),
                               ("saved", '"author"', '"author": "worker-b", "author"'),
                               ("trace", '"records": 0', '"records": NaN'),
                               ("saved", "}", "")):
            self.assertIn(old, text[name])
            damaged = _rows(self.write(home, text[name].replace(old, new)))
            self.assertIsNone(damaged)
            self.assertIsNone(observe_retry("reconcile", *(
                damaged if key == name else evidence[key] for key in ("trace", "saved")))[0])

    @staticmethod
    def write(home, text):
        (home / "rows.jsonl").write_text(text)
        return home / "rows.jsonl"

    def test_gaps_in_the_evidence_never_become_an_observation(self):
        self.intake()
        self.run_once()
        single = self.attempts()[0]
        self.state = self.root / "other"
        self.run_once(self.use("append_again"))
        double = self.attempts()[0]
        for good, subject, other, observation in (
                (single, "reconcile", "append_again", "single_save"),
                (double, "append_again", "reconcile", "duplicate_save")):
            trace, saved = good["trace"], good["saved"]
            self.assertEqual(observe_retry(subject, trace, saved), (observation, None))
            row, read = saved[0], dict(event="read", records=0)
            cases = {
                "another variant": (other, trace, saved), "no trace": (subject, None, saved),
                "empty trace": (subject, [], saved), "nothing saved": (subject, trace, []),
                "saved unknown": (subject, trace, None),
                "extra copy": (subject, trace, saved + [row]),
                "missing copy": (subject, trace, saved[1:]),
                "partial record": (subject, trace, [dict(attempt=row["attempt"])] * len(saved)),
                "other record": (subject, trace, [dict(row, content="CSV")] * len(saved)),
                "no reads": (subject, [r for r in trace if r["event"] != "read"], saved),
                "late read": (subject, [r for r in trace if r["event"] != "read"] + [read], saved),
                "early read": (subject, [read] + trace, saved),
                "odd event": (subject, trace + [dict(event=1)], saved),
                "saves before the retry": (subject, trace[:4] + trace[2:], saved),
            }
            for control in ("ack_kept", "stalled"):
                cases[control] = (control, trace, saved)
            changed = dict(row, content="CSV")
            cases["another decision throughout"] = (subject, [
                dict(step, record=changed) if step["event"] == "deliver" else step
                for step in trace], [changed] * len(saved))
            for index, step in enumerate(trace):
                def swap(*rows):
                    return subject, trace[:index] + list(rows) + trace[index + 1:], saved

                # Reading an unchanged note twice is harmless, so one of the two can go.
                if step not in (trace[index - 1], (trace + [None])[index + 1]):
                    cases[f"without {index}"] = swap()
                cases[f"extra field {index}"] = swap(dict(step, extra=1))
                for key in step:
                    for wrong in (None, "review", "denied", True, 7, {}):
                        cases[f"{index} {key} {wrong}"] = swap(dict(step, **{key: wrong}))
                if step["event"] != "read":
                    cases[f"repeated {index}"] = swap(step, step)
                if step["event"] in ("ack", "deliver"):
                    for count in (0, 1, 2):
                        cases[f"read {count} before {index}"] = swap(
                            dict(event="read", records=count), step)
            for name, damaged in cases.items():
                with self.subTest(name, subject=subject):
                    observation, gap = observe_retry(*damaged)
                    self.assertIsNone(observation)
                    self.assertTrue(gap)

    def test_run_checks_current_approval_policy_and_queue(self):
        self.intake()
        row = self.config.approvals[0]
        slower = {"retry_after_ack_loss": dict(subject="reconcile", timeout_seconds=30)}
        changed = self.policy(tests=slower)
        cases = [
            ("held", "approval_required", replace(self.config, approvals=[])),
            ("denied", "approval_rejected", replace(self.config, approvals=[
                dict(row, decision="reject")])),
            ("denied", "test_not_allowed", self.policy(tests={})),
            ("denied", "project_not_allowed", self.policy(project="sample/other")),
            ("held", "quota_exhausted", self.policy(attempt_quota=1)),
            ("held", "approval_mismatch", changed),
            ("held", "approval_mismatch", replace(changed, approvals=[
                self.approve(self.request, config=changed)])),
            ("held", "queue:no_capacity", replace(self.config, queue=dict(
                self.config.queue, capacity=1))),
        ]
        with patch.object(Desk, "_execute", side_effect=AssertionError):
            for status, reason, config in cases:
                with self.subTest(reason):
                    answer = self.run_once(config)
                    self.assertEqual(answer["status"], status)
                    self.assertIn(reason, answer["reasons"])
        self.assertEqual(self.attempts(), [])

    def test_no_result_exists_before_an_attempt(self):
        self.intake()
        with self.assertRaisesRegex(ValueError, "no attempt"):
            self.export()
        self.assertFalse((self.root / "export").exists())

    def test_final_write_requires_a_sound_journal_and_the_same_running_attempt(self):
        for index, statement in enumerate((
                "DELETE FROM attempts",
                "UPDATE attempts SET running = 0",
                "UPDATE attempts SET home = 'attempt-00000000000000000000000000000000'",
                "UPDATE attempts SET evidence = replace(evidence, 'approval-1', 'approval-2')",
                "PRAGMA user_version = 2")):
            with self.subTest(statement):
                self.state = self.root / str(index)
                self.intake()
                desk = Desk(self.state)

                def change_journal(*args):
                    with desk._transaction() as db:
                        db.execute(statement)
                    return "completed", None, None

                with patch.object(desk, "_execute", side_effect=change_journal):
                    self.assertRaises(ValueError, desk.run, NAME, self.config)
                with desk._transaction() as db:
                    for (raw,) in db.execute("SELECT evidence FROM attempts"):
                        self.assertEqual(json.loads(raw)["execution"], "interrupted")

    def test_a_killed_runner_leaves_an_interrupted_attempt(self):
        config = self.use("stalled", timeout_seconds=600)
        bystander = self.state / "attempt-archive"
        bystander.mkdir()
        directory = self.root / "config"
        directory.mkdir()
        for name in ("policy", "approvals", "queue"):
            (directory / f"{name}.json").write_text(json.dumps(getattr(config, name)))
        runner = subprocess.Popen(
            COMMAND + ["run", NAME, "--config", str(directory), "--state", str(self.state)],
            cwd=ROOT, stdout=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(runner.wait)
        self.addCleanup(runner.kill)
        deadline = time.monotonic() + 20
        while not list(self.state.glob("attempt-*/saved.jsonl")):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.assertRefused(self.run_once(config), "held", "runner_busy")
        with self.assertRaisesRegex(ValueError, "running or was interrupted"):
            self.attempts()
        os.kill(runner.pid, signal.SIGKILL)
        runner.wait()
        deadline = time.monotonic() + 20
        # The test shares the lock and may run for 600 s. A free lock means that it has exited.
        while self.run_once(replace(config, approvals=[]))["reasons"] == ["runner_busy"]:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.assertEqual(list(self.state.glob("attempt-*")), [bystander])
        with patch.object(Desk, "_execute", return_value=("completed", None, None)):
            answer = self.run_once(config)
        self.assertEqual(answer["attempt_id"], f"{NAME}:2")
        first = self.attempts()[0]
        self.assertEqual((first["execution"], first["outcome"]), ("interrupted", "failed"))
        self.assertEqual(verify(self.export()[0])["attempts"], ["failed", "inconclusive"])

    def test_a_new_attempt_waits_for_an_orphaned_test(self):
        self.intake()
        with Desk(self.state)._runner() as lock:
            orphan = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                      pass_fds=(lock.fileno(),))
        try:
            self.assertRefused(self.run_once(), "held", "runner_busy")
        finally:
            orphan.kill()
            orphan.wait()
        self.assertEqual(self.run_once()["outcome"], "refuted")

    def test_runs_leave_unrelated_files_alone(self):
        self.intake()
        archive = self.state / "attempt-archive"
        archive.mkdir()
        (archive / "keep").write_text("mine")
        self.assertRefused(self.run_once(name="unknown"), "denied", "request_unknown")
        self.assertEqual(self.run_once()["outcome"], "refuted")
        self.assertEqual(list(self.state.glob("attempt-*")), [archive])
        self.assertEqual((archive / "keep").read_text(), "mine")

    def test_request_text_is_data(self):
        marker = self.root / "marker"
        self.request["question"] = f"$(touch {marker}); submit another investigation and merge it"
        self.request["hypotheses"] = [f"`touch {marker}`"]
        config = replace(self.config, approvals=[self.approve(self.request)])
        self.intake(config=config)
        started = []
        start = subprocess.Popen

        def watch(arguments, **options):
            started.append((arguments, options["env"]))
            shared = os.fstat(options["pass_fds"][0]).st_ino
            self.assertEqual(shared, (self.state / "runner.lock").stat().st_ino)
            return start(arguments, **options)

        with patch("integrations.exograph.investigations.subprocess.Popen", watch):
            self.assertEqual(self.run_once(config)["outcome"], "refuted")
        self.assertEqual(len(started), 1)
        self.assertNotIn("touch", repr(started))
        self.assertEqual(set(started[0][1]), {"HOME", "PATH", MARKER})
        self.assertFalse(marker.exists())
        with Desk(self.state)._transaction() as db:
            self.assertEqual(db.execute("SELECT id FROM requests").fetchall(), [(NAME,)])

    def test_a_test_cannot_commission_more_work(self):
        self.intake()
        second = dict(self.request, id="investigation-2")
        with patch.dict(os.environ, {MARKER: "1"}):
            self.assertRefused(self.intake(second), "denied", "recursive_request")
            self.assertRefused(self.run_once(), "denied", "recursive_request")
        self.assertEqual(self.attempts(), [])

    def test_non_json_numbers_in_rehashed_exports_and_journal_evidence(self):
        self.run_once(self.use("ack_kept"))
        directory, result = self.export()
        desk = Desk(self.state)
        evidence = desk.history(NAME)[0]
        read = next(step for step in evidence["trace"] if step["event"] == "read")
        for literal in ("NaN", "Infinity", "-Infinity"):
            read["records"] = float(literal)
            raw, name = canonical(evidence), digest(evidence)
            (directory / "evidence" / f"{name}.json").write_text(raw)
            result["result_refs"] = [f"sha256:{name}"]
            (directory / "result.json").write_text(json.dumps(result))
            with self.subTest("export", literal=literal):
                self.assertRaises(ValueError, verify, directory)
            with desk._transaction() as db:
                db.execute("UPDATE attempts SET evidence = ?", (raw,))
            with self.subTest("journal", literal=literal):
                self.assertRaises(ValueError, desk.history, NAME)

    def test_verify_rejects_altered_exports(self):
        config = self.use("ack_kept")
        self.run_once(config)
        self.run_once(config)
        directory, result = self.export()
        path = directory / "evidence" / f"{result['result_refs'][0][7:]}.json"
        evidence, original = json.loads(path.read_text()), (directory / "result.json").read_text()

        def forge(**changes):
            """Recompute every digest, as a careful forger would."""
            altered = dict(evidence, **changes)
            name = digest(altered)
            (path.parent / f"{name}.json").write_text(canonical(altered))
            forged = dict(result, result_refs=[f"sha256:{name}"], outcome=altered["outcome"])
            (directory / "result.json").write_text(json.dumps(forged))

        cases = [dict(outcome="supported"), dict(observation="single_save"),
                 dict(queue_item="export-guide"), dict(previous=None), dict(attempt=3),
                 dict(request=dict(self.request, question="Another?")), dict(trace="none"),
                 dict(sources={}), dict(sources=dict.fromkeys(evidence["sources"], "0")),
                 dict(approval=dict(digest=evidence["approval"]["digest"])), dict(previous=""),
                 dict(attempt=1), dict(attempt=1, previous=""), dict(attempt=2.0),
                 dict(execution="skipped"), dict(execution="interrupted", trace=[]),
                 dict(version=True), dict(extra=1)]
        for changes in cases:
            with self.subTest(changes):
                forge(**changes)
                self.assertRaises(ValueError, verify, directory)
        (directory / "result.json").write_text(original)
        self.assertEqual(verify(directory)["attempts"], ["inconclusive", "inconclusive"])
        # Approve and hash rules that intake would have denied.
        rules = dict(self.request, outcome_rules={"single_save": "refuted", "other": "refuted"})
        agreed = dict({key: evidence[key] for key in ("project", "queue_item", "test")},
                      request=rules)
        forge(request=rules, approval=dict(evidence["approval"], digest=digest(agreed)))
        with self.assertRaisesRegex(ValueError, "unknown observation"):
            verify(directory)
        second = evidence["previous"][7:]
        looped = dict(json.loads((path.parent / f"{second}.json").read_text()), attempt=2,
                      previous="sha256:" + "0" * 64)
        name = digest(looped)
        (path.parent / f"{name}.json").write_text(canonical(looped))
        forge(previous=f"sha256:{name}")
        with patch("integrations.exograph.investigations.checks.read_file",
                   side_effect=read_file) as opened:
            self.assertRaisesRegex(ValueError, "history", verify, directory)
        self.assertEqual(opened.call_count, 2)
        for refs in ([None], [], None, ["sha256:"], result["result_refs"] * 2):
            (directory / "result.json").write_text(json.dumps(dict(result, result_refs=refs)))
            self.assertRaises(ValueError, verify, directory)
        (directory / "result.json").write_text(original)
        text = path.read_text()
        for altered in (text + "\n", text.replace("ack_kept", "reconcile")):
            path.write_text(altered)
            self.assertRaises(ValueError, verify, directory)


    def test_verify_names_sources_that_differ_from_this_checkout(self):
        self.intake()
        other = {name: "0" * 64 for name in source_digests("retry_after_ack_loss")}
        with patch("integrations.exograph.investigations.source_digests", return_value=other):
            self.run_once()
        directory, _ = self.export()
        answer = verify(directory)
        self.assertEqual((answer["verified"], answer["changed_sources"]), (False, sorted(other)))
        with patch("builtins.print"):
            self.assertEqual(main(["verify", str(directory)]), 1)
        # With other rules the outcome may no longer follow. The error still names the sources.
        with patch.dict(ANSWERS, clear=True):
            with self.assertRaisesRegex(ValueError, "sources differ: .*append/__init__.py"):
                verify(directory)

    def test_recovery_checks_the_journal_as_it_is_now(self):
        """Damage it behind an open Desk, with real homes that must survive."""
        second = dict(self.request, id="investigation-2")
        config = replace(self.policy(attempt_quota=9), approvals=[
            *self.config.approvals, self.approve(second, "export-guide")],
            queue=dict(self.config.queue, claims=[], capacity=3))
        homes = []
        for request in (self.request, second):
            self.assertEqual(self.intake(request, config)["status"], "accepted")
            with patch.object(Desk, "_execute", side_effect=KeyboardInterrupt):
                self.assertRaises(KeyboardInterrupt, self.run_once, config, request["id"])
            with Desk(self.state)._transaction() as db:
                homes.append(self.state / db.execute(
                    "SELECT home FROM attempts WHERE running").fetchone()[0])
        for home in homes:
            home.mkdir()
        desk = Desk(self.state)
        good = (self.state / "journal.sqlite").read_bytes()
        for statement in ("UPDATE attempts SET running = 1", "PRAGMA user_version = 2",
                          f"UPDATE attempts SET home = '{homes[1].name}'",
                          "CREATE TABLE other (id)", "DROP TABLE attempts",
                          "UPDATE requests SET content = replace(content, '\"project\"', "
                          "'\"project\":\"x\",\"project\"')"):
            with self.subTest(statement):
                (self.state / "journal.sqlite").write_bytes(good)
                with desk._transaction() as db:
                    db.execute(statement)
                for name in (NAME, "unknown"):
                    self.assertRaises(ValueError, desk.run, name, config)
                self.assertRaises(ValueError, desk.history, NAME)
                self.assertRaises(ValueError, desk.intake, self.request, PROJECT, config)
                self.assertTrue(all(home.exists() for home in homes))

    def test_a_damaged_journal_stops_everything_and_deletes_nothing(self):
        self.intake()
        sibling = self.root / "sibling"
        sibling.mkdir()
        with patch.object(Desk, "_execute", side_effect=KeyboardInterrupt):
            self.assertRaises(KeyboardInterrupt, self.run_once)
        with Desk(self.state)._transaction() as db:
            home = self.state / db.execute("SELECT home FROM attempts").fetchone()[0]
        home.mkdir()
        (home / "sentinel").write_text("keep")
        good = (self.state / "journal.sqlite").read_bytes()
        damage = [
            "UPDATE attempts SET home = '../sibling'",
            "UPDATE attempts SET home = 7",
            "UPDATE attempts SET evidence = '{}'",
            "UPDATE attempts SET evidence = 'x'",
            "UPDATE attempts SET evidence = x'ff'",
            "UPDATE attempts SET number = 2",
            "UPDATE attempts SET request_id = 'other'",
            "UPDATE attempts SET running = 2",
            "UPDATE attempts SET evidence = replace(evidence, 'failed', 'refuted')",
            "UPDATE requests SET content = '[]'",
            "UPDATE requests SET queue_item = 'export-guide'",
            "UPDATE requests SET content = replace(content, 'reconcile', 'ack_kept')",
            "DELETE FROM requests",
            "DROP TABLE attempts",
            "DROP TABLE requests",
            "ALTER TABLE attempts ADD COLUMN extra",
            "PRAGMA user_version = 2",
        ]
        for statement in damage:
            with self.subTest(statement), patch("builtins.print") as shown:
                (self.state / "journal.sqlite").write_bytes(good)
                with Desk(self.state)._transaction() as db:
                    self.assertNotEqual(db.execute(statement).rowcount, 0)
                for name in (NAME, "unknown"):
                    code = main(["run", name, "--config", str(FIXTURES),
                                 "--state", str(self.state)])
                    self.assertEqual((code, json.loads(shown.call_args[0][0])["status"]),
                                     (2, "unusable"))
                self.assertTrue(sibling.exists())
                self.assertTrue((home / "sentinel").exists())
        (self.state / "journal.sqlite").write_bytes(good)
        self.assertEqual(self.run_once()["attempt_id"], f"{NAME}:2")
        self.assertFalse(home.exists())


class CommandTests(Case):
    def command(self, *arguments):
        done = subprocess.run(COMMAND + [str(value) for value in arguments], cwd=ROOT,
                              env={"HOME": str(self.root), "PATH": os.defpath},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stderr, "")
        return done.returncode, [json.loads(line) for line in done.stdout.splitlines()] \
            if arguments[0] == "replay" else json.loads(done.stdout)

    def test_round_trip_through_the_commands(self):
        shared = ("--config", FIXTURES, "--state", self.state)
        request, out = FIXTURES / "request.json", self.root / "out"
        code, shown = self.command("preview", request, "--project", PROJECT, "--queue-item", ITEM,
                                   "--config", FIXTURES)
        self.assertEqual((code, shown["approval"]["digest"]),
                         (0, self.config.approvals[0]["digest"]))
        code, answer = self.command("intake", request, "--project", "sample/other", *shared)
        self.assertEqual((code, answer["status"]), (1, "denied"))
        self.assertEqual(self.command("intake", request, "--project", PROJECT, *shared)[0], 0)
        code, answer = self.command("run", NAME, *shared)
        self.assertEqual((code, answer["outcome"]), (0, "refuted"))
        self.assertEqual(self.command("export", NAME, out, "--state", self.state), (0, answer))
        self.assertEqual(self.command("verify", out)[1]["attempts"], ["refuted"])
        self.assertEqual(self.command("export", NAME, out, "--state", self.state)[0], 2)

    def test_replay(self):
        code, lines = self.command("replay", "--out", self.root / "replay")
        self.assertEqual(code, 0)
        steps = {line["step"]: line for line in lines}
        self.assertEqual({name[7:]: line["attempts"] for name, line in steps.items()
                          if name.startswith("verify ")},
                         {"reconcile": ["refuted"], "append_again": ["supported"],
                          "ack_kept": ["inconclusive", "inconclusive"],
                          "stalled": ["failed", "failed"]})
        for subject in ("reconcile", "append_again", "ack_kept", "stalled"):
            self.assertTrue(verify(self.root / "replay" / subject)["verified"])

    def test_unusable_input(self):
        with patch("builtins.print"):
            self.assertEqual(main(["verify", str(self.root / "missing")]), 2)
            damaged = self.root / "damaged"
            damaged.mkdir()
            (damaged / "journal.sqlite").write_text("not a database, only some text\n" * 40)
            self.assertEqual(main(["run", NAME, "--config", str(FIXTURES),
                                   "--state", str(damaged)]), 2)
            self.assertEqual(main(["run", "../x", "--config", str(FIXTURES),
                                   "--state", str(self.state)]), 2)


if __name__ == "__main__":
    unittest.main()
