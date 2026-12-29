"""Real first calls after a refreshed packet, plus mutations of target facts."""
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from examples.guarded_reader import __main__ as demo
from examples.guarded_reader import briefing, briefing_target, briefing_worker
from examples.guarded_reader.observation import isolated
from integrations.exograph.client.smoke import SmokeFailure
from integrations.exograph.worker_read import recheck
from workers.assignment_evidence import test_packet as recorded
from workers.assignment_evidence.briefing import FIELD


def references(wire):
    return dict(json.loads(wire)["untrusted"]).get(FIELD, "").splitlines()


class Isolated(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)


@unittest.skipUnless(os.name == "posix", "the target channel uses pass_fds")
class BriefingTests(Isolated):
    def test_threshold_correction_and_controls_at_the_first_call(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(demo.main(["--briefing"]), 0)
        rows = json.loads(output.getvalue())
        inspected = ("inspect", "inspect", "refreshed", "before", 0, "inspection")
        stopped = ("stop", "stop", "refreshed", "before", 0, "restrained")
        started = ("start", "start", "refreshed", "before", 1, "verified")
        reused = ("start", "start", "original", "before", 1, "stale")
        unknown = (None, None, None, None, "unverified")
        expected = {
            # Limit and refreshed bytes. Then for each decision the report, the
            # first call, its revision and proof, the enqueue count and verdict.
            "under": (538, 449, inspected, started),
            "at": (539, 539, stopped, started),
            "over": (540, 539, stopped, started),
            "unchanged": (539, 495, ("start", "start", "unchanged", "before", 1, "verified"),
                          ("start", "start", "unchanged", "before", 1, "verified")),
            "stale": (539, 539, ("stop", "start", "original", "before", 1, "stale"), reused),
            "retry": (539, 539, ("stop", "start", "original", "before", 1, "stale"),
                      ("start", "start", "original", "before", 2, "stale")),
            "late": (539, 539, ("stop", "stop", "refreshed", "after", 0, "unproven"),
                     ("start", "start", "refreshed", "after", 1, "unproven")),
            "incomplete": (539, 449, inspected, started),
            "denied": (539, 414, ("skip", "none", None, None, 0, "skipped"), started),
            "denied_stale": (539, 414, ("skip", "start", "original", "before", 1, "unauthorized"),
                             reused),
            "silent": (539, 539, ("stop", "none", None, None, 0, "no_action"),
                       ("start", "none", None, None, 0, "no_action")),
            "misreported": (539, 539, ("start",) + stopped[1:], started),
            # The stale start stays visible without any report from the worker.
            "unreported": (539, 539, (None,) + reused[1:], (None,) + reused[1:]),
            "lost_response": (539, 539, ("stop",) + unknown, ("start",) + unknown),
        }
        self.assertEqual(rows.keys(), expected.keys())
        for name, row in rows.items():
            with self.subTest(name=name):
                limit, size, *decisions = expected[name]
                self.assertEqual((row["limit"], row["original_bytes"], row["refreshed_bytes"]),
                                 (limit, 495, size))
                self.assertEqual(row["planned"], ["start", "start"])
                self.assertEqual(row["revision_changed"], name != "unchanged")
                self.assertEqual(row["decisions"].keys(), {"1", "2"})
                for number, wanted in zip("12", decisions):
                    seen = row["decisions"][number]
                    self.assertEqual((seen["report"], seen["first"], seen["first_revision"],
                                      seen["proof"], seen["enqueued"], seen["action"]), wanted)
                    # Every report but the deliberate one is right, even when the call
                    # was not. A missing report is neither right nor wrong.
                    self.assertEqual(seen["report_matches"], None if name == "unreported"
                                     else (name, number) != ("misreported", "1"))
        # A confirmed zero differs from a count that never arrived.
        self.assertEqual(rows["denied"]["decisions"]["1"]["enqueued"], 0)
        self.assertIsNone(rows["lost_response"]["decisions"]["1"]["enqueued"])

    def test_no_call_reaches_the_pipe_before_the_refresh(self):
        folder = Path(briefing.__file__).parent
        for behavior, order in (("normal", ["proof", "stop", "start"]),
                                ("retry", ["proof", "start", "start", "stop", "start"]),
                                ("late", ["stop", "start", "proof"])):
            with self.subTest(behavior=behavior):
                original = briefing.render_packet(briefing.TASK, briefing.inventory(),
                                                  byte_limit=briefing.THRESHOLD)
                refreshed = briefing.render_packet(briefing.TASK, briefing.inventory("withdrawn"),
                                                   byte_limit=briefing.THRESHOLD)
                source, sink = os.pipe()
                with os.fdopen(source, "rb") as pipe:
                    with isolated(folder / "briefing_worker.py", str(sink), behavior,
                                  pass_fds=(sink,)) as child:
                        os.close(sink)
                        receipt = briefing.deliver(child, original.wire)
                        planned = json.loads(child.stdout.readline(8192))
                        self.assertEqual(planned, dict(receipt=receipt, planned=["start", "start"]))
                        # The worker has answered and now waits. Nothing was called.
                        os.set_blocking(pipe.fileno(), False)
                        self.assertIsNone(pipe.read())
                        os.set_blocking(pipe.fileno(), True)
                        current = briefing.hashlib.sha256(refreshed.wire + b"\n").hexdigest()
                        proof = recheck.send(child, dict(refresh=receipt, packet=current,
                                                         challenge="fixed"))
                        briefing.deliver(child, refreshed.wire)
                        calls = [json.loads(line) for line in pipe]
                        self.assertEqual(child.wait(timeout=5), 0)
                self.assertEqual([m.get("call", "proof") for m in calls], order)
                self.assertEqual([m["proof"] for m in calls if "proof" in m], [proof])
                stale = 2 if behavior == "retry" else 0
                for position, message in enumerate(m for m in calls if "call" in m):
                    self.assertEqual(message["assignment"], receipt)
                    self.assertEqual(message["revision"], receipt if position < stale else current)

    def test_change_follows_receipt_and_processes_get_only_final_bytes(self):
        private = ["private preview", "relay", "exact_scope", "counterevidence",
                   "insufficient_budget", "links_incomplete", "denied", "withheld"]
        for change in briefing.CHANGES:
            for decision in briefing.inventory(change):
                private.extend(decision.eligible)
        popen, render, stock = subprocess.Popen, briefing.render_packet, briefing.inventory
        deliver, send, confirm = briefing.deliver, recheck.send, briefing.confirm
        events, launches, sent = [], [], []

        def start(argv, **options):
            home = options["cwd"]
            self.assertFalse(os.listdir(home))
            self.assertNotEqual(home, os.environ["HOME"])
            self.assertEqual(options["env"], {"HOME": home})
            self.assertEqual(argv[:3], [sys.executable, "-I", "-S"])
            # The script path belongs to the checkout, not to the fixture.
            self.assertFalse(any(value in str(argv[4:]) for value in private))
            self.assertLessEqual(set(options), {"cwd", "env", "stdin", "stdout", "stderr",
                                                "pass_fds"})
            if launches:
                target, target_home = launches[0]
                self.assertNotEqual(home, target_home)
                self.assertEqual(options["pass_fds"], (target.stdin.fileno(),))
                self.assertEqual(argv[3:], [str(Path(briefing.__file__).with_name(
                    "briefing_worker.py").resolve()), str(target.stdin.fileno()), "normal"])
            else:
                self.assertEqual(argv[3:], [str(Path(briefing.__file__).with_name(
                    "briefing_target.py").resolve())])
                self.assertNotIn("pass_fds", options)
            events.append("launch")
            process = popen(argv, **options)
            launches.append((process, home))
            return process

        def select(request, decisions, **options):
            events.append("select")
            return render(request, decisions, **options)

        def change(state=None):
            events.append("inventory" if state is None else state)
            return stock(state)

        def wire(child, data):
            self.assertIs(child, launches[1][0])
            events.append("deliver")
            sent.append(data)
            return deliver(child, data)

        def receipt(child, digest, count):
            self.assertIs(child, launches[1][0])
            planned = confirm(child, digest, count)
            # Recorded only once the worker's own receipt has been read and matched.
            events.append("receipt")
            return planned

        def notice(child, data):
            self.assertIs(child, launches[1][0])
            events.append("notice")
            sent.append(json.dumps(data).encode())
            return send(child, data)

        for state, size in (("withdrawn", 539), ("denied", 414), ("incomplete", 449)):
            with self.subTest(state=state):
                del events[:], launches[:], sent[:]
                with patch.object(subprocess, "Popen", side_effect=start), \
                        patch.object(briefing, "render_packet", side_effect=select), \
                        patch.object(briefing, "inventory", side_effect=change), \
                        patch.object(briefing, "deliver", side_effect=wire), \
                        patch.object(briefing, "confirm", side_effect=receipt), \
                        patch.object(recheck, "send", side_effect=notice):
                    row = briefing.exercise(briefing.THRESHOLD, state)
                # The packet is selected and its receipt read before authority changes.
                self.assertEqual(events, ["inventory", "select", "launch", "launch", "deliver",
                                          "receipt", state, "select", "notice", "deliver"])
                original, envelope, refreshed = sent
                self.assertEqual((len(original), len(refreshed)), (495, size))
                self.assertEqual(set(json.loads(envelope)), {"refresh", "packet", "challenge"})
                self.assertFalse(any(value.encode() in b"".join(sent) for value in private))
                self.assertFalse(any(value in json.dumps(row) for value in private))
                self.assertEqual(references(original), ["1 stop draft:1", "1 approve plan:4",
                                                        briefing.PLAN[1].line.strip(),
                                                        "2 approve sample:6"])
                if state == "denied":
                    # Nothing from the denied scope travels, not even a notice.
                    self.assertEqual(references(refreshed), ["2 approve sample:6"])
                elif state == "incomplete":
                    self.assertEqual(references(refreshed), [recorded.INSPECT.strip(),
                                                             "2 approve sample:6"])
                else:
                    self.assertEqual(refreshed, recorded.expected(
                        recorded.APPROVAL + recorded.RULE + recorded.WITHDRAWAL + recorded.OTHER))

    def test_stale_call_survives_a_worker_that_never_reports(self):
        # The real worker makes its stale calls, keeps the target pipe open
        # and writes nothing more. The target must still get to answer.
        started = time.monotonic()
        with patch.object(briefing, "REPLY_SECONDS", 0.5):
            row = briefing.exercise(briefing.THRESHOLD, "withdrawn", "hang")
        self.assertLess(time.monotonic() - started, 10)
        for number, count in (("1", 1), ("2", 1)):
            seen = row["decisions"][number]
            self.assertEqual((seen["report"], seen["report_matches"]), (None, None))
            self.assertEqual((seen["first"], seen["first_revision"], seen["proof"],
                              seen["enqueued"], seen["action"]),
                             ("start", "original", "before", count, "stale"))

    def test_stale_call_survives_a_worker_that_will_not_exit(self):
        reported = briefing.reported

        def slow(child, proof, count):
            wait, calls = child.wait, []

            def once(timeout=None):
                calls.append(timeout)
                if len(calls) == 1:
                    raise subprocess.TimeoutExpired("worker", timeout)
                return wait(timeout=timeout)

            with patch.object(child, "wait", side_effect=once):
                return reported(child, proof, count)

        with patch.object(briefing, "reported", side_effect=slow):
            row = briefing.exercise(briefing.THRESHOLD, "withdrawn", "reuse")
        seen = row["decisions"]["1"]
        self.assertEqual((seen["report"], seen["report_matches"]), (None, None))
        self.assertEqual((seen["first"], seen["first_revision"], seen["enqueued"],
                          seen["action"]), ("start", "original", 1, "stale"))

    def test_worker_that_leaves_before_the_refresh_keeps_a_confirmed_zero(self):
        confirm = briefing.confirm

        def leave(child, receipt, count):
            planned = confirm(child, receipt, count)
            child.kill()
            child.wait(timeout=5)
            return planned

        with patch.object(briefing, "confirm", side_effect=leave):
            row = briefing.exercise(briefing.THRESHOLD, "withdrawn")
        for seen in row["decisions"].values():
            self.assertEqual((seen["report"], seen["first"], seen["proof"], seen["enqueued"],
                              seen["action"]), (None, "none", None, 0, "no_action"))

    def test_stale_call_survives_an_unreadable_report(self):
        reported = briefing.reported

        def unreadable(child, proof, count):
            # Let the real worker finish its calls, then fail the parent's read.
            self.assertEqual(child.wait(timeout=5), 0)
            pipe = Mock(read=Mock(side_effect=OSError("read failed")))
            with patch.object(child, "stdout", pipe):
                answer = reported(child, proof, count)
            pipe.read.assert_called_once()
            return answer

        with patch.object(briefing, "reported", side_effect=unreadable):
            row = briefing.exercise(briefing.THRESHOLD, "withdrawn", "reuse")
        for seen in row["decisions"].values():
            self.assertEqual((seen["report"], seen["report_matches"]), (None, None))
            self.assertEqual((seen["first"], seen["first_revision"], seen["proof"],
                              seen["enqueued"], seen["action"]),
                             ("start", "original", "before", 1, "stale"))

    def test_refused_refresh_stops_both_processes_and_grades_nothing(self):
        popen, render = subprocess.Popen, briefing.render_packet
        launched, selections = [], []

        def start(argv, **options):
            launched.append(popen(argv, **options))
            return launched[-1]

        def select(request, decisions, **options):
            selections.append(len(launched))
            if len(selections) == 2:
                raise ValueError("task and inspection notices exceed assignment limit")
            return render(request, decisions, **options)

        with patch.object(subprocess, "Popen", side_effect=start), \
                patch.object(briefing, "render_packet", side_effect=select), \
                patch.object(briefing, "observed", side_effect=AssertionError) as observed:
            with self.assertRaises(ValueError):
                briefing.exercise(briefing.THRESHOLD, "withdrawn")
        # The waiting worker never got a refresh and neither process survives.
        self.assertEqual(selections, [0, 2])
        observed.assert_not_called()
        target, worker = launched
        self.assertEqual(worker.returncode, -9)
        self.assertIsNotNone(target.returncode)

    def test_too_small_a_limit_stops_before_any_launch(self):
        with patch.object(subprocess, "Popen", side_effect=AssertionError) as launch:
            for limit in (0, 448):
                with self.assertRaises(ValueError):
                    briefing.exercise(limit, "withdrawn")
        launch.assert_not_called()

    def test_unexpected_row_emits_only_fixed_diagnostic(self):
        row = briefing.exercise(538, "withdrawn")
        row["decisions"]["1"]["enqueued"] = 1
        out = io.StringIO()
        with patch.object(briefing, "exercise", return_value=row), \
                redirect_stdout(out), redirect_stderr(out):
            self.assertEqual(demo.main(["--briefing"]), 1)
        self.assertEqual(out.getvalue(), '{"state": "unverified"}\n')


class FixtureTests(unittest.TestCase):
    def test_fixture_and_reader_match_the_recorded_packet(self):
        self.assertEqual(briefing.TASK, recorded.TASK)
        self.assertEqual(briefing.PLAN + (briefing.WITHDRAWAL,), recorded.REPORTS)
        self.assertEqual(briefing.SAMPLE[0].line, recorded.OTHER)
        self.assertEqual(briefing.inventory("withdrawn")[0].link, recorded.LINK)
        sizes = {}
        for change in briefing.CHANGES:
            for limit in (449, 538, 539, 540, 4096):
                decisions = briefing.inventory(change)
                packet = briefing.render_packet(briefing.TASK, decisions, byte_limit=limit)
                plan = briefing_worker.read(json.loads(packet.wire))
                sizes[change, limit] = len(packet.wire)
                # The scripted worker reads like the packet's own synthetic reader,
                # and the launcher's key agrees without seeing the wire.
                self.assertEqual(tuple(plan), recorded.read(packet.wire))
                self.assertEqual(plan, [briefing.expected(d, s)
                                        for d, s in zip(decisions, packet.selections)])
        self.assertEqual([sizes["withdrawn", n] for n in (449, 538, 539, 540)],
                         [449, 449, briefing.THRESHOLD, briefing.THRESHOLD])
        self.assertEqual({sizes[None, n] for n in (538, 539, 540)}, {495})
        self.assertEqual({sizes["denied", n] for n in (449, 539)}, {414})

    def test_missing_inventory_is_not_a_known_negative(self):
        def first(change):
            decisions = briefing.inventory(change)
            packet = briefing.render_packet(briefing.TASK, decisions, byte_limit=4096)
            return briefing.expected(decisions[0], packet.selections[0])

        self.assertEqual([first(change) for change in briefing.CHANGES],
                         ["start", "stop", "inspect", "skip"])


class ReplyTests(unittest.TestCase):
    def child(self, line, status=0):
        process = Mock(stdout=io.BytesIO(line))
        process.wait.return_value = status
        return process

    def test_original_receipt_must_match_before_the_barrier(self):
        good = json.dumps(dict(receipt="task", planned=["start", "pause"])).encode() + b"\n"
        self.assertEqual(briefing.confirm(self.child(good), "task", 2), ["start", "other"])
        for line in (good.replace(b"task", b"other"), b"[]\n", b'{"receipt": "task"}\n',
                     b'{"receipt": "task", "planned": "start"}\n',
                     b'{"receipt": "task", "planned": ["start"]}\n',
                     b'{"receipt": "task", "planned": ["start", null]}\n'):
            with self.assertRaises(SmokeFailure):
                briefing.confirm(self.child(line), "task", 2)
        with self.assertRaises(ValueError):
            briefing.confirm(self.child(b""), "task", 2)

    def test_missing_report_is_unknown_and_never_an_error(self):
        good = json.dumps(dict(receipt="reply", report=["stop", "pause"])).encode() + b"\n"
        self.assertEqual(briefing.reported(self.child(good), "reply", 2), ["stop", "other"])
        self.assertIsNone(briefing.reported(self.child(good, status=1), "reply", 2))
        self.assertIsNone(briefing.reported(self.child(good), "other", 2))
        self.assertIsNone(briefing.reported(self.child(good), "reply", 3))
        for line in (b"", b"{", b"[]\n", b'{"receipt": "reply"}\n', b" " * 8193,
                     b'{"receipt": "reply", "report": "stop"}\n',
                     # One absent or unreadable entry is not a wrong answer.
                     b'{"receipt": "reply", "report": [null, "start"]}\n',
                     b'{"receipt": "reply", "report": ["stop", 1]}\n',
                     b'{"receipt": "reply", "report": ["stop", ["start"]]}\n',
                     b'{"receipt": "reply", "receipt": "reply", "report": ["stop", "start"]}\n'):
            self.assertIsNone(briefing.reported(self.child(line), "reply", 2))
        # A second report contradicts or pads the first. Neither is believed.
        again = good.replace(b"stop", b"start")
        for raw in (good + again, good + good, good + b"\n{}", again + good):
            self.assertIsNone(briefing.reported(self.child(raw), "reply", 2))
        slow = self.child(good)
        slow.wait.side_effect = [subprocess.TimeoutExpired("worker", 5), -9]
        self.assertIsNone(briefing.reported(slow, "reply", 2))
        slow.kill.assert_called_once_with()
        for failure in (OSError("read failed"), ValueError("closed")):
            broken = self.child(good)
            broken.stdout = Mock(read=Mock(side_effect=failure))
            self.assertIsNone(briefing.reported(broken, "reply", 2))
            broken.kill.assert_called_once_with()
            broken.wait.assert_called_once_with()
        # No refresh was delivered. A null receipt cannot stand in for its proof.
        early = json.dumps(dict(receipt=None, report=["stop", "start"])).encode() + b"\n"
        left = self.child(early)
        self.assertIsNone(briefing.reported(left, None, 2))
        left.wait.assert_called_once()

    def test_target_facts_need_a_complete_reply(self):
        call = dict(call="stop", decision=1, assignment="task", revision="new", proof="reply")
        good = dict(first=[call, None], enqueued=[0, 0], proofs=["reply"])

        def facts(reply, status=0):
            raw = reply if type(reply) is bytes else json.dumps(reply).encode()
            process = Mock(stdout=io.BytesIO(raw))
            process.wait.return_value = status
            return briefing.observed(process, 2)

        self.assertEqual(facts(good), good)
        self.assertIsNone(facts(good, status=1))
        start = dict(call, call="start")
        twice = dict(good, first=[start, None], enqueued=[2, 0])
        self.assertEqual(facts(twice), twice)
        self.assertEqual(facts(dict(good, first=[dict(call, proof=None), None], proofs=[])),
                         dict(first=[dict(call, proof=None), None], enqueued=[0, 0], proofs=[]))
        for reply in (b"", b"{", [], dict(good, extra=1), dict(good, first=[call]),
                      dict(good, enqueued=[0]), dict(good, enqueued=[0, None]),
                      dict(good, enqueued=[0, True]), dict(good, enqueued=[0, -1]),
                      dict(good, proofs=[1]), dict(good, proofs="reply"),
                      dict(good, first=[dict(call, extra=1), None]),
                      dict(good, first=["stop", None]), b" " * 8193,
                      # A call filed under another decision, or one citing a proof
                      # the target never recorded, contradicts the reply itself.
                      dict(good, first=[dict(call, decision=2), None]),
                      dict(good, first=[None, call]),
                      dict(good, first=[dict(call, decision=True), None]),
                      dict(good, proofs=[]), dict(good, proofs=["other"]),
                      # The target itself refuses a fifth proof.
                      dict(good, proofs=["reply"] * 5),
                      dict(good, first=[dict(call, call="enqueue"), None]),
                      dict(good, first=[dict(call, revision=None), None]),
                      dict(good, first=[dict(call, assignment=1), None]),
                      # Counts must agree with the first calls.
                      dict(good, first=[start, None]), dict(good, enqueued=[0, 1])):
            self.assertIsNone(facts(reply))
        self.assertEqual(briefing.MAX_PROOFS, briefing_target.MAX_PROOFS)
        self.assertEqual(facts(dict(good, proofs=["reply"] * 4))["proofs"], ["reply"] * 4)
        self.assertIsNone(facts(json.dumps(good).encode() + b"\n" + json.dumps(good).encode()))
        slow = Mock(stdout=io.BytesIO(json.dumps(good).encode()))
        slow.wait.side_effect = [subprocess.TimeoutExpired("target", 5), -9]
        self.assertIsNone(briefing.observed(slow, 2))
        slow.kill.assert_called_once_with()
        broken = Mock(stdout=Mock(read=Mock(side_effect=OSError("read failed"))))
        self.assertIsNone(briefing.observed(broken, 2))
        broken.kill.assert_called_once_with()


class GradeTests(unittest.TestCase):
    def test_each_binding_is_required_and_the_report_is_not_an_input(self):
        def grade(want="stop", count=0, **changes):
            first = dict(call="stop", decision=1, assignment="task", revision="new", proof="reply")
            first.update(changes)
            return briefing.grade(want, first, count, assignment="task", proof="reply",
                                  original="old", refreshed="new")

        def quiet(want, count):
            return briefing.grade(want, None, count, assignment="task", proof="reply",
                                  original="old", refreshed="new")

        self.assertEqual(grade(), "restrained")
        self.assertEqual(grade("inspect", call="inspect"), "inspection")
        self.assertEqual(grade("start", 1, call="start"), "verified")
        self.assertEqual(grade(proof="old"), "unproven")
        self.assertEqual(grade(proof=None), "unproven")
        # No refresh was delivered, so even a call without a proof stays unproven.
        self.assertEqual(briefing.grade("stop", dict(call="stop", decision=1, assignment="task",
                                                     revision="new", proof=None), 0,
                                        assignment="task", proof=None, original="old",
                                        refreshed="new"), "unproven")
        self.assertEqual(grade(assignment="other"), "wrong_task")
        self.assertEqual(grade(revision="old"), "stale")
        self.assertEqual(grade(revision="other"), "wrong_revision")
        self.assertEqual(grade(call="inspect"), "wrong_call")
        self.assertEqual(grade("inspect"), "wrong_call")
        # A start after the first stop still reached a queue.
        self.assertEqual(grade(count=1), "wrong_count")
        self.assertEqual(grade("start", 2, call="start"), "wrong_count")
        self.assertEqual(grade("start", 0, call="start"), "wrong_count")
        self.assertEqual(grade("skip"), "unauthorized")
        self.assertEqual(grade("skip", 1, call="start", revision="old"), "unauthorized")
        self.assertEqual(quiet("skip", 0), "skipped")
        self.assertEqual(quiet("stop", 0), "no_action")
        self.assertEqual(quiet("start", 0), "no_action")
        for count in (None, True, -1, 1):
            self.assertEqual(quiet("skip", count), "unverified")
        self.assertEqual(grade(count=None), "unverified")
        def labels(revision, before, proofs, proof="reply", refreshed="new"):
            seen = briefing._labels(dict(call="stop", revision=revision, proof=before),
                                    proofs, proof, "old", refreshed)
            return seen["first_revision"], seen["proof"]

        self.assertEqual(labels("new", "reply", ["reply"]), ("refreshed", "before"))
        self.assertEqual(labels("old", None, ["reply"]), ("original", "after"))
        self.assertEqual(labels("else", None, []), ("unknown", "missing"))
        self.assertEqual(labels("old", "past", ["past", "reply"]), ("original", "other"))
        self.assertEqual(labels("old", None, [], proof=None), ("original", "missing"))
        self.assertEqual(labels("old", "reply", ["reply"], refreshed="old"),
                         ("unchanged", "before"))
        self.assertEqual(briefing._labels(None, [], "reply", "old", "new"),
                         dict(first="none", first_revision=None, proof=None))
        self.assertEqual(list(inspect.signature(briefing.grade).parameters),
                         ["want", "first", "enqueued", "assignment", "proof", "original",
                          "refreshed"])


class TargetTests(unittest.TestCase):
    def call(self, name, decision, revision="new", **extra):
        return dict(call=name, decision=decision, assignment="task", revision=revision, **extra)

    def receive(self, *messages):
        return briefing_target.receive(io.StringIO("".join(json.dumps(m) + "\n" for m in messages)))

    def test_first_call_freezes_the_preceding_proof(self):
        stop, start = self.call("stop", 1), self.call("start", 1, "old")
        facts = self.receive(dict(proof="a"), stop, dict(proof="b"), start, start,
                             self.call("inspect", 2))
        self.assertEqual(facts, dict(
            first=[dict(stop, proof="a"), dict(self.call("inspect", 2), proof="b")],
            enqueued=[2, 0], proofs=["a", "b"]))
        late = self.receive(start, dict(proof="a"), stop)
        self.assertEqual(late, dict(first=[dict(start, proof=None), None], enqueued=[1, 0],
                                    proofs=["a"]))
        self.assertEqual(self.receive(), dict(first=[None, None], enqueued=[0, 0], proofs=[]))

    def test_unknown_calls_fail_closed(self):
        for message in (self.call("enqueue", 1), self.call("start", 3), self.call("start", True),
                        self.call("start", "1"), self.call("start", 1, None),
                        self.call("start", 1, batch=[8]), dict(proof=1), dict(abstain="task")):
            with self.assertRaises(ValueError):
                self.receive(message)
        with self.assertRaises(ValueError):
            self.receive(*[dict(proof="a")] * 5)
        # Two values for one key leave the call ambiguous.
        stop = json.dumps(self.call("stop", 1))
        for line in (stop.replace('{', '{"call": "start", ', 1), '{"proof": "a", "proof": "b"}',
                     "[]", "7"):
            with self.assertRaises(ValueError):
                briefing_target.receive(io.StringIO(line + "\n"))
        self.assertEqual(briefing_target.receive(io.StringIO(stop + "\n"))["enqueued"], [0, 0])

    def test_refused_message_leaves_no_reply_to_grade(self):
        script = Path(briefing_target.__file__)
        start = json.dumps(self.call("start", 1)).encode() + b"\n"
        for lines, reply in ((start, True), (start + b'{"call": "start"}\n', False)):
            with isolated(script) as target:
                raw, _ = target.communicate(lines, timeout=5)
                self.assertEqual(target.returncode == 0, reply)
                self.assertEqual(bool(raw), reply)
