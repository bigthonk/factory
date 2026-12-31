"""Real concurrent processes and a disposable counter. Nothing leaves a temporary directory."""

import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

from workers.validation import coalesce, demo
from workers.validation.coalesce import Cancelled, Check, run
from workers.validation.demo import Lab


class ProcessTests(unittest.TestCase):
    """Callers are separate processes, as separate workers would be."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.lab = Lab(Path(folder.name).resolve())
        self.addCleanup(self.lab.close)

    def executed(self):
        return len(self.lab.lines("start"))

    def pair(self, **changes):
        """Start one caller, then a second from another worktree while the first runs."""
        first = self.lab.ask(self.lab.worktree("one", **changes))
        self.lab.until_started(1)
        second = self.lab.ask(self.lab.worktree("two", **changes))
        self.lab.until_waiting()
        return first, second

    def test_two_worktrees_share_one_run_and_its_output(self):
        first, second = self.pair()
        self.lab.open_gate()
        ran, joined = self.lab.finish(first), self.lab.finish(second)
        self.assertEqual(self.executed(), 1)
        self.assertEqual((ran["source"], joined["source"]), ("ran", "joined"))
        self.assertEqual((ran["code"], joined["code"]), (0, 0))
        self.assertIn("value 1", ran["output"])
        self.assertEqual(ran["output"], joined["output"])
        self.assertIn("a diagnostic", joined["errors"])
        self.assertGreater(joined["waited_seconds"], 0)
        self.assertEqual(ran["check_seconds"], joined["check_seconds"])
        self.assertEqual({ran["evidence"], joined["evidence"]}, {"local"})
        self.assertTrue(ran["checkpoint_eligible"] and joined["checkpoint_eligible"])

    def test_a_waiter_keeps_the_run_it_joined_when_a_later_one_ends_first(self):
        # A flaky check. Its outcome depends on something no caller declared.
        flaky = ("echo start $$ >> ../log; until [ -e ../gate ]; do sleep 0.02; done\n"
                 "exit $(cat ../verdict)\n")

        def ask(name):
            root = self.lab.worktree(name)
            (root / "flaky.sh").write_text(flaky)
            return self.lab.ask(root, command=["/bin/sh", "flaky.sh"])

        verdict = self.lab.base / "verdict"
        verdict.write_text("3")
        first = ask("one")
        self.lab.until_started(1)
        second = ask("two")
        self.lab.until_waiting()
        second.send_signal(signal.SIGSTOP)
        try:
            self.lab.open_gate()
            self.assertEqual(self.lab.finish(first)["code"], 3)
            verdict.write_text("0")
            third = self.lab.finish(ask("three"))
            self.assertEqual((third["source"], third["code"]), ("ran", 0))
        finally:
            second.send_signal(signal.SIGCONT)
        result = self.lab.finish(second)
        self.assertEqual((result["source"], result["verdict"], result["code"]),
                         ("joined", "failed", 3))

    def test_fixtures_never_reach_a_real_home(self):
        self.lab.open_gate()
        result = self.lab.finish(self.lab.ask(self.lab.worktree("one")))
        self.assertIn("home home False", result["output"])
        self.assertFalse(self.lab.home.exists())
        self.assertFalse((self.lab.base / "one" / "home").exists())

    def test_a_failure_reaches_a_waiter_as_the_same_failure_and_is_never_reused(self):
        first, second = self.pair(exit_code=3)
        self.lab.open_gate()
        for process in (first, second):
            result = self.lab.finish(process)
            self.assertEqual((result["verdict"], result["code"]), ("failed", 3))
            self.assertTrue(result["checkpoint_eligible"])
        self.assertEqual(self.executed(), 1)
        later = self.lab.finish(self.lab.ask(
            self.lab.base / "two", options=["--reuse-seconds", "600"]))
        self.assertEqual((later["source"], later["code"]), ("ran", 3))
        self.assertEqual(self.executed(), 2)

    def test_a_waiter_joins_the_running_check_and_not_an_earlier_result(self):
        self.lab.open_gate()
        self.lab.finish(self.lab.ask(self.lab.worktree("earlier")))
        self.lab.gate.unlink()
        first = self.lab.ask(self.lab.worktree("one"))
        self.lab.until_started(2)
        second = self.lab.ask(self.lab.worktree("two"))
        self.lab.until_waiting()
        self.lab.open_gate()
        ran, joined = self.lab.finish(first), self.lab.finish(second)
        self.assertEqual((ran["source"], joined["source"]), ("ran", "joined"))
        self.assertEqual(ran["check_seconds"], joined["check_seconds"])
        self.assertEqual(self.executed(), 2)

    def test_different_flags_features_edits_modes_and_scopes_run_separately(self):
        base = self.lab.worktree("base")
        dirty = self.lab.worktree("dirty", value="uncommitted")
        untracked = self.lab.worktree("untracked")
        (untracked / "new.txt").write_text("")
        mode = self.lab.worktree("mode")
        (mode / "value.txt").chmod(0o755)
        asked = [
            self.lab.ask(base),
            self.lab.ask(base, "--feature=a"),
            self.lab.ask(base, "--feature=b"),
            self.lab.ask(base, feature="a"),
            self.lab.ask(base, feature=""),
            self.lab.ask(dirty),
            self.lab.ask(untracked),
            self.lab.ask(mode),
            self.lab.ask(base, scope="another project"),
        ]
        self.lab.until_started(len(asked))
        self.lab.open_gate()
        results = [self.lab.finish(process) for process in asked]
        self.assertEqual(self.executed(), len(asked))
        self.assertEqual({result["source"] for result in results}, {"ran"})
        self.assertIn("feature None", results[0]["output"])
        self.assertIn("feature a", results[3]["output"])
        self.assertIn("value uncommitted", results[5]["output"])

    def test_identical_uncommitted_edits_share(self):
        first, second = self.pair(value="the same uncommitted edit")
        self.lab.open_gate()
        self.assertIn("the same uncommitted edit", self.lab.finish(first)["output"])
        self.assertEqual(self.lab.finish(second)["source"], "joined")
        self.assertEqual(self.executed(), 1)

    def test_a_toolchain_change_separates_callers_and_withholds_the_older_result(self):
        # The tool is a stable launcher that reads its version elsewhere, as many do.
        version = self.lab.base / "version"
        version.write_text("1")
        self.lab.toolchain.write_text(f"#!/bin/sh\ncat {version}\n")
        first = self.lab.ask(self.lab.worktree("one"))
        self.lab.until_started(1)
        version.write_text("2")
        second = self.lab.ask(self.lab.worktree("two"))
        self.lab.until_started(2)
        self.lab.open_gate()
        self.assertIn("inputs changed", self.lab.finish(first)["reason"])
        self.assertIsNone(self.lab.finish(second)["reason"])

    def test_a_dead_owner_leaves_no_lock_and_no_result(self):
        first, second = self.pair()
        first.kill()
        first.wait()
        os.kill(int(self.lab.lines("start")[0]), signal.SIGKILL)
        self.lab.until_started(2)
        self.lab.open_gate()
        result = self.lab.finish(second)
        self.assertEqual((result["source"], result["verdict"]), ("ran", "passed"))
        self.assertEqual(self.executed(), 2)

    def test_a_check_that_outlives_its_owner_is_not_overlapped(self):
        first, second = self.pair()
        first.kill()
        first.wait()
        time.sleep(4 * coalesce.POLL_SECONDS)
        self.assertEqual(self.executed(), 1)
        self.lab.open_gate()
        self.assertEqual(self.lab.finish(second)["source"], "ran")
        words = [line.split()[0] for line in self.lab.log.read_text().splitlines()]
        self.assertEqual(words, ["start", "end", "start", "end"])

    def test_cancelling_the_owner_stops_its_check_and_a_waiter_takes_over(self):
        first, second = self.pair()
        first.terminate()
        result = self.lab.finish(first)
        self.assertEqual((result["verdict"], result["code"]), ("none", 128 + signal.SIGTERM))
        self.assertFalse(result["checkpoint_eligible"])
        self.lab.until_started(2)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(self.lab.lines("start")[0]), 0)
        self.lab.open_gate()
        self.assertEqual(self.lab.finish(second)["source"], "ran")
        self.assertEqual(len(self.lab.lines("end")), 1)

    def test_cancelling_a_waiter_leaves_the_owner_alone(self):
        # Scripts start background jobs with SIGINT ignored, and callers respect that.
        before = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, before)
        first, second = self.pair()
        second.send_signal(signal.SIGINT)
        self.assertEqual(self.lab.finish(second)["code"], 128 + signal.SIGINT)
        self.lab.open_gate()
        self.assertEqual(self.lab.finish(first)["verdict"], "passed")
        self.assertEqual(self.executed(), 1)

    def test_a_stopped_owner_delays_others_only_up_to_their_limit(self):
        first = self.lab.ask(self.lab.worktree("one"))
        self.lab.until_started(1)
        first.send_signal(signal.SIGSTOP)
        try:
            second = self.lab.ask(self.lab.worktree("two"), options=["--wait-seconds", "0.3"])
            self.lab.until_started(2)
            self.lab.open_gate()
            result = self.lab.finish(second)
        finally:
            first.send_signal(signal.SIGCONT)
        self.assertEqual((result["source"], result["verdict"]), ("ran", "passed"))
        self.assertIn("gave up waiting", result["reason"])
        self.assertGreaterEqual(result["waited_seconds"], 0.3)

    def test_an_edit_during_the_run_withholds_the_result_even_when_undone(self):
        for undo in (False, True):
            with self.subTest(undo=undo):
                name = f"undo-{undo}"
                self.lab.gate = self.lab.base / f"gate-{name}"
                before = self.executed()
                root = self.lab.worktree(name)
                first = self.lab.ask(root)
                self.lab.until_started(before + 1)
                second = self.lab.ask(self.lab.worktree(f"{name}-second"))
                self.lab.until(lambda: '"waiting"' in second.errors.read_text())
                time.sleep(0.05)  # Longer than one tick of the file system clock.
                (root / "value.txt").write_text("2")
                if undo:
                    (root / "value.txt").write_text("1")
                self.lab.open_gate()
                owner = self.lab.finish(first)
                self.assertIn("inputs changed", owner["reason"])
                self.assertEqual((owner["verdict"], owner["exit_code"]), ("passed", 0))
                self.assertFalse(owner["checkpoint_eligible"])
                result = self.lab.finish(second)
                self.assertEqual(result["source"], "ran")
                self.assertIn("value 1", result["output"])

    def test_a_waiter_whose_own_inputs_changed_does_not_take_the_result(self):
        first, second = self.pair()
        (self.lab.base / "two" / "value.txt").write_text("2")
        self.lab.open_gate()
        self.assertIn("value 1", self.lab.finish(first)["output"])
        result = self.lab.finish(second)
        self.assertEqual(result["source"], "ran")
        self.assertIn("value 2", result["output"])
        self.assertIn("inputs changed while waiting", result["reason"])

    def test_a_check_killed_by_a_signal_has_no_verdict_for_anyone_else(self):
        first, second = self.pair()
        os.kill(int(self.lab.lines("start")[0]), signal.SIGKILL)
        result = self.lab.finish(first)
        self.assertEqual((result["verdict"], result["code"]), ("none", coalesce.NO_VERDICT))
        self.assertIn("signal 9", result["reason"])
        self.lab.open_gate()
        self.assertEqual(self.lab.finish(second)["verdict"], "passed")

    def test_a_failure_stays_a_failure_when_the_caller_ignores_child_exits(self):
        # Then the kernel discards exit codes and Popen reports 0 for every child.
        self.lab.open_gate()
        ignore = "import os, signal, sys; signal.signal(signal.SIGCHLD, signal.SIG_IGN); "
        with patch.object(demo, "LAUNCH", ["-c", ignore + "os.execv(sys.argv[1], sys.argv[1:])",
                                           sys.executable]):
            result = self.lab.finish(self.lab.ask(self.lab.worktree("one", exit_code=3)))
        self.assertEqual((result["verdict"], result["code"]), ("failed", 3))

        library = ignore + """
from pathlib import Path
from workers.validation.coalesce import Check, run
root, state = map(Path, sys.argv[1:])
for tools in ([], [["/bin/echo", "1"]]):
    report = run(Check(root, ["/bin/sh", "-c", "exit 3"], "demo", tools), state)
    print(report.verdict, report.exit_code, report.reason)
"""
        output = subprocess.run(
            [sys.executable, "-c", library, str(self.lab.base / "one"), str(self.lab.state)],
            cwd=Path(__file__).parents[2], env={"HOME": str(self.lab.home)},
            stdout=subprocess.PIPE, timeout=60, check=True).stdout
        self.assertEqual(output.decode().splitlines(), [
            "none None could not run the check: its exit status was lost"] * 2)

    def test_the_command_keeps_its_own_separator(self):
        root = self.lab.worktree("one")
        result = self.lab.finish(self.lab.ask(root, command=["/bin/echo", "a", "--", "b"]))
        self.assertEqual(result["output"], "a -- b\n")


class LocalTests(unittest.TestCase):
    """Edge cases that need no second process."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.state = self.base / "state"
        self.root = self.base / "root"
        self.root.mkdir()
        (self.root / "input").write_text("content")
        self.counter = self.base / "counter"

    def check(self, script="", **changes):
        # A script, because its text may name outside paths that an argument may not.
        text = f"echo run >> {self.counter}\n{script}"
        path = self.root / "check.sh"
        if not path.exists() or path.read_text() != text:
            path.write_text(text)
        values = dict(
            root=self.root, scope="demo", tools=[["/bin/echo", "compiler 1"]],
            command=["/bin/sh", "check.sh"],
            env={"PATH": os.defpath, "HOME": "home"})
        return Check(**{**values, **changes})

    def count(self):
        return self.counter.read_text().count("run") if self.counter.exists() else 0

    def assert_unshared(self, check, reason, state=None):
        """Even a caller willing to reuse gets its own run and is told why."""
        before = self.count()
        for _ in range(2):
            report = run(check, state or self.state, reuse_seconds=600)
            self.assertEqual(report.source, "ran")
            self.assertIn(reason, report.reason)
        self.assertEqual(self.count(), before + 2)
        return report

    def test_finished_results_are_reused_only_on_request_and_while_recent(self):
        check = self.check("echo out; echo err >&2")
        run(check, self.state)
        self.assertEqual(run(check, self.state).source, "ran")
        report = run(check, self.state, reuse_seconds=600)
        self.assertEqual((report.source, report.verdict), ("reused", "passed"))
        self.assertEqual((report.stdout, report.stderr), (b"out\n", b"err\n"))
        self.assertEqual(self.count(), 2)
        for moved, source in ((599, "reused"), (601, "ran"), (-60, "ran")):
            with patch.object(coalesce.time, "time", return_value=time.time() + moved):
                self.assertEqual(run(check, self.state, reuse_seconds=600).source, source)

    def test_a_damaged_or_foreign_record_is_no_result(self):
        check = self.check()
        run(check, self.state)
        path = next(self.state.glob("*.run"))
        good = json.loads(path.read_text())
        damaged = [path.read_text()[:-9], "", "[]", "{}", "[" * 100000 + "]" * 100000] + [
            json.dumps({**good, **change}) for change in (
                {"key": "0" * 64}, {"exit_code": None}, {"exit_code": False},
                {"exit_code": -9}, {"exit_code": 256}, {"exit_code": "0"},
                {"seconds": -1.0}, {"seconds": float("inf")}, {"stdout": "%"}, {"finished": None})]
        for text in damaged:
            with self.subTest(text=text[:40]):
                path.write_text(text)
                self.assertEqual(run(check, self.state, reuse_seconds=600).source, "ran")

    def test_unknown_inputs_run_uncached(self):
        self.assert_unshared(self.check(tools=[]), "no toolchain declared")
        for tool, reason in ((["missing-tool"], "not found"), (["/bin/false"], "no answer"),
                             (["/bin/true"], "no answer")):
            self.assert_unshared(self.check(tools=[tool]), reason)
        with patch.object(coalesce, "TOOL_SECONDS", 0):
            self.assert_unshared(self.check(tools=[["/bin/sleep", "9"]]), "timed out")

        odd = self.root / "odd"
        os.mkfifo(odd)
        self.assert_unshared(self.check(), "not a regular file")
        odd.unlink()
        for target in (self.base, "/nowhere", "../outside", "skipped/file"):
            odd.symlink_to(target)
            self.assert_unshared(self.check(exclude=["skipped"]), "links outside")
            odd.unlink()
        if os.geteuid():
            odd.write_text("private")
            odd.chmod(0)
            self.assert_unshared(self.check(), "could not read 'odd'")
            odd.unlink()
            odd.mkdir(mode=0)
            self.assert_unshared(self.check(), "could not list")
            odd.rmdir()

    def test_a_named_path_outside_the_root_is_unknown(self):
        outside, inside = self.base / "outside", self.root / "input"
        outside.write_text("1")
        command = self.check().command
        for text in (str(outside), str(inside), "/nowhere", os.devnull, "../outside",
                     f"--config={outside}", f"-I{outside}",
                     "-I../outside", "-isystem../outside", "-O2 -I../outside", "@../outside",
                     "cat <../outside 2>/dev/null", "x=$(cat '../outside')", "~/settings",
                     "../outside::case", "../missing", str(self.base), f"{self.root}/../outside",
                     # These lead back, but only while something outside allows it.
                     "../root/input", "../missing/../root/input", f"{self.root}/../root/input"):
            with self.subTest(text=text):
                self.assert_unshared(self.check(command=[*command, text]), "names a path outside")
        for text in (str(outside), str(inside), str(self.base / "missing"),
                     f"{inside}:{outside}", "-O2 -I../outside"):
            report = self.assert_unshared(
                self.check(env={"PATH": os.defpath, "SETTINGS": text}), "variable 'SETTINGS'")
            self.assertNotIn(str(outside), report.reason)
        (self.root / "folder").mkdir()
        for text in ("input", ".", "--config=input", "-Iinput", "folder/../input",
                     "missing", "https://a.example", "cat <input 2>/dev/null"):
            with self.subTest(text=text):
                check = self.check(command=[*command, text])
                self.assertIsNone(run(check, self.state).reason)

    def test_a_missing_absolute_path_cannot_reuse_a_pass_from_its_former_root(self):
        command = ["/bin/cat", str(self.root / "input")]
        one = self.check(command=command)
        self.assertEqual(run(one, self.state, reuse_seconds=600).verdict, "passed")
        self.root.rename(self.base / "two")
        two = Check(self.base / "two", command, one.scope, one.tools, env=one.env)
        result = run(two, self.state, reuse_seconds=600)
        self.assertEqual((result.source, result.verdict), ("ran", "failed"))
        self.assertIn("names a path outside", result.reason)

    def test_a_link_may_not_leave_the_content_even_to_return(self):
        (self.base / "aside").symlink_to(self.base)
        (self.root / "skipped").mkdir()
        (self.root / "loop").symlink_to("loop")
        self.assert_unshared(self.check(), "links outside")
        (self.root / "loop").unlink()
        link = self.root / "link"
        for target in ("../root/input", "../aside/root/input", self.base / "aside/root/input",
                       self.root / "input", "skipped/../input", "skipped"):
            link.symlink_to(target)
            with self.subTest(target=target):
                self.assert_unshared(self.check(exclude=["skipped"]), "links outside")
            link.unlink()
        for target in ("input", ".", "missing", "skipped/../input"):
            link.symlink_to(target)
            with self.subTest(target=target):
                self.assertIsNone(run(self.check(), self.state).reason)
            link.unlink()

    def test_an_absolute_link_cannot_publish_a_pass_from_a_swapped_parent(self):
        current, away = self.base / "current", self.base / "away"
        root = current / "tree"
        root.mkdir(parents=True)
        (root / "input").write_text("original")
        (root / "alias").symlink_to(root / "input")
        check = self.check(root=root, command=["/bin/cat", "alias"])
        execute = coalesce._run

        def swapped(*arguments):
            current.rename(away)
            root.mkdir(parents=True)
            (root / "input").write_text("replacement")
            try:
                return execute(*arguments)
            finally:
                current.rename(self.base / "other")
                away.rename(current)

        with patch.object(coalesce, "_run", swapped):
            self.assertEqual(run(check, self.state).stdout, b"replacement")
        self.assert_nothing_stored()
        self.assertEqual(run(check, self.state, reuse_seconds=600).stdout, b"original")

    def test_relative_path_lookup_uses_the_opened_root_during_a_parent_swap(self):
        current, away = self.base / "current", self.base / "away"
        root = current / "tree"
        (root / "bin").mkdir(parents=True)
        local = root / "bin" / "true"
        local.write_text("#!/bin/sh\nexit 3\n")
        local.chmod(0o755)
        check = self.check(root=root, command=["true"], env={"PATH": f"bin:{os.defpath}"})
        execute = coalesce._run

        def swapped(*arguments):
            current.rename(away)
            try:
                return execute(*arguments)
            finally:
                away.rename(current)

        with patch.object(coalesce, "_run", swapped):
            report = run(check, self.state)
        self.assertEqual((report.exit_code, report.reason), (3, None))
        self.assertEqual(run(check, self.state, reuse_seconds=600).exit_code, 3)

    def test_the_check_runs_in_the_root_that_was_read(self):
        # Swap the folder above the root while the check starts, then put it back.
        for name in ("current", "other"):
            (self.base / name / "tree").mkdir(parents=True)
            (self.base / name / "tree/script").write_text(f"#!/bin/sh\nls\necho {name}\n")
            (self.base / name / "tree/script").chmod(0o755)
        (self.base / "other/tree/feature").touch()
        execute = coalesce._run

        def swapped(*arguments):
            current, other, away = (self.base / name for name in ("current", "other", "away"))
            current.rename(away)
            other.rename(current)
            try:
                return execute(*arguments)
            finally:
                current.rename(other)
                away.rename(current)

        check = self.check(root=self.base / "current/tree", command=["./script"])
        with patch.object(coalesce, "_run", swapped):
            report = run(check, self.state)
        self.assertEqual((report.stdout, report.reason), (b"script\ncurrent\n", None))

        snapshot = coalesce._snapshot

        def replaced(*arguments):
            (self.base / "current").rename(self.base / "away")
            (self.base / "other").rename(self.base / "current")
            return snapshot(*arguments)

        with patch.object(coalesce, "_snapshot", replaced):
            report = run(check, self.state)
        self.assertIn("the root was replaced", report.reason)
        self.assertIn(b"current", report.stdout)

    def test_an_undone_change_to_a_folder_shows(self):
        (self.root / "build").mkdir(mode=0o555)
        time.sleep(0.05)  # Longer than one tick of the file system clock.
        for script in ("chmod 755 build; chmod 555 build", "touch new; rm new"):
            self.assert_unshared(self.check(script), "inputs changed")
        # Excluding something in a folder does not weaken this.
        (self.root / ".git").write_text("gitdir: elsewhere")
        check = self.check("touch feature; rm feature", exclude=[".git"])
        self.assert_unshared(check, "inputs changed before the check ended: '.'")

    def test_output_in_an_existing_excluded_folder_does_not_count_as_a_change(self):
        check = self.check("mkdir -p out; date > out/log", exclude=["out"])
        report = run(check, self.state)
        self.assertIn("inputs changed", report.reason)  # The folder itself is new.
        self.assertIsNone(run(check, self.state).reason)
        self.assertEqual(run(check, self.state, reuse_seconds=600).source, "reused")

    def test_hard_links_and_owners_are_inputs(self):
        for name in ("a", "b"):
            (self.root / name).write_text("same")
        run(self.check(), self.state)
        (self.root / "b").unlink()
        os.link(self.root / "a", self.root / "b")
        self.assertEqual(run(self.check(), self.state, reuse_seconds=600).source, "ran")
        self.assertEqual(run(self.check(), self.state, reuse_seconds=600).source, "reused")
        # Files of another owner need privileges to create, so change what is seen.
        access = coalesce._access
        for position in (1, 2):
            def other(info):
                seen = access(info)
                seen[position] += 1
                return seen
            with patch.object(coalesce, "_access", other):
                self.assertEqual(run(self.check(), self.state, reuse_seconds=600).source, "ran")

    def test_the_mode_of_the_root_is_an_input(self):
        run(self.check(), self.state)
        self.root.chmod(0o555)
        self.addCleanup(self.root.chmod, 0o755)
        self.assertEqual(run(self.check(), self.state, reuse_seconds=600).source, "ran")

    def test_hard_linked_symlinks_are_distinct_from_independent_symlinks(self):
        a, b = self.root / "a", self.root / "b"
        a.symlink_to("input")
        os.link(a, b, follow_symlinks=False)
        check = self.check('test "$(stat -c %i a)" = "$(stat -c %i b)"')
        self.assertEqual(run(check, self.state).verdict, "passed")
        self.assertEqual(run(check, self.state, reuse_seconds=600).source, "reused")
        b.unlink()
        b.symlink_to("input")
        result = run(check, self.state, reuse_seconds=600)
        self.assertEqual((result.source, result.verdict), ("ran", "failed"))

    @unittest.skipUnless(os.geteuid(), "root can list an execute-only directory")
    def test_an_execute_only_root_runs_uncached(self):
        check = self.check("cat input")
        self.root.chmod(0o111)
        self.addCleanup(self.root.chmod, 0o755)
        result = self.assert_unshared(check, "could not list")
        self.assertEqual((result.verdict, result.stdout), ("passed", b"content"))
        self.assert_nothing_stored()

    def test_a_cancelled_request_runs_nothing_and_takes_no_result(self):
        run(self.check(), self.state)
        cancel = Event()
        cancel.set()
        for check in (self.check(), self.check(tools=[]),
                      self.check(tools=[], command=["missing-command"])):
            with self.assertRaises(Cancelled):
                run(check, self.state, reuse_seconds=600, cancel=cancel)
        self.assertEqual(self.count(), 1)

    def test_a_late_cancellation_still_counts(self):
        def cancel_after(name, call):
            """Cancel as soon as the given call of a function returned something."""
            function, returned = getattr(coalesce, name), []

            def wrapper(*arguments, **options):
                value = function(*arguments, **options)
                if value is not None:
                    returned.append(value)
                    if len(returned) == call:
                        cancel.set()
                return value
            return patch.object(coalesce, name, wrapper)

        cases = (("_exit_code", 1, dict(tools=[])),  # The check itself.
                 ("_exit_code", 2, {}),  # The check, after a tool.
                 ("_tree", 2, {}),  # The snapshot that follows the check.
                 ("_snapshot", 2, {}))
        for name, call, changes in cases:
            with self.subTest(name=name, call=call):
                cancel = Event()
                with cancel_after(name, call), self.assertRaises(Cancelled):
                    run(self.check(**changes), self.state, cancel=cancel)
                self.assert_nothing_stored()
        self.assertEqual(self.count(), 4)

        cancel = Event()
        with cancel_after("_snapshot", 2), self.assertRaises(Cancelled):
            run(self.check("echo changed > input"), self.state, cancel=cancel)

        run(self.check(), self.state)
        cancel = Event()
        with cancel_after("_snapshot", 2), self.assertRaises(Cancelled):
            run(self.check(), self.state, reuse_seconds=600, cancel=cancel)

    def test_git_metadata_must_be_declared_irrelevant(self):
        (self.root / "module").mkdir()
        (self.root / "module" / ".git").write_text("gitdir: elsewhere")
        self.assert_unshared(self.check(), "undeclared Git metadata at 'module/.git'")
        check = self.check(exclude=[".git"])
        run(check, self.state)
        self.assertEqual(run(check, self.state, reuse_seconds=600).source, "reused")

    def test_links_folders_and_ignored_files_are_content(self):
        (self.root / ".gitignore").write_text("local\n")
        options = dict(reuse_seconds=600)
        steps = (
            lambda: (self.root / "local").write_text("ignored by Git"),
            lambda: (self.root / "link").symlink_to("input"),
            lambda: ((self.root / "link").unlink(), (self.root / "link").symlink_to("local")),
            lambda: (self.root / "empty").mkdir(),
        )
        self.assertEqual(run(self.check(), self.state, **options).source, "ran")
        for step in steps:
            step()
            self.assertEqual(run(self.check(), self.state, **options).source, "ran")
            self.assertEqual(run(self.check(), self.state, **options).source, "reused")

    def test_exclusions_match_a_name_anywhere_or_one_path(self):
        for path in ("cache/a", "deep/cache/a"):
            (self.root / path).parent.mkdir(parents=True)
            (self.root / path).write_text("1")
        for exclude, source in ((["cache"], "reused"), (["./cache"], "ran"),
                                (["deep/cache/"], "reused")):
            with self.subTest(exclude=exclude):
                check = self.check(exclude=exclude)
                run(check, self.state)
                (self.root / "deep/cache/a").write_text(str(time.time()))
                self.assertEqual(run(check, self.state, reuse_seconds=600).source, source)
        # Callers who declare different things do not share, even if nothing more is hidden.
        run(self.check(exclude=["deep/cache"]), self.state)
        self.assertEqual(run(self.check(exclude=["deep/cache", "other"]), self.state,
                             reuse_seconds=600).source, "ran")

    def tool(self):
        folder = self.base / "bin"
        folder.mkdir()
        return folder / "tool"

    def test_an_undone_change_of_the_program_that_is_found_shows(self):
        tool = self.tool()
        (self.base / "empty").mkdir()
        for name, target in (("a", "compiler A"), ("b", "compiler B")):
            (tool.parent / name).write_text(f"#!/bin/sh\necho {target}\n")
            (tool.parent / name).chmod(0o755)
        tool.symlink_to("a")
        folder = self.base / "folder"
        folder.symlink_to(tool.parent)
        time.sleep(0.05)  # Longer than one tick of the file system clock.
        redirect = f"ln -sfn b {tool}; ln -sfn a {tool}"
        parent = f"ln -sfn empty {folder}; ln -sfn {tool.parent} {folder}"
        for script, name in ((redirect, "tool"), (redirect, str(tool)),
                             (parent, str(folder / "tool"))):
            check = self.check(script, tools=[[name]],
                               env={"PATH": f"{tool.parent}:{os.defpath}"})
            self.assert_unshared(check, "inputs changed")

    def test_a_changed_program_is_a_changed_input(self):
        tool = self.tool()
        for text in ("#!/bin/sh\necho same # 1\n", "#!/bin/sh\necho same # 2\n"):
            tool.write_text(text)
            tool.chmod(0o755)
            check = self.check(tools=[[str(tool)]])
            self.assertEqual(run(check, self.state, reuse_seconds=600).source, "ran")
            self.assertEqual(run(check, self.state, reuse_seconds=600).source, "reused")

    def test_the_check_sees_only_the_declared_environment_and_no_input(self):
        with patch.dict(os.environ, {"UNDECLARED": "secret"}):
            report = run(self.check("env; cat", env={"PATH": os.defpath, "UNSET": None,
                                                     "GIVEN": "yes"}), self.state)
        self.assertIn(b"GIVEN=yes", report.stdout)
        self.assertNotIn(b"UNDECLARED", report.stdout)
        self.assertNotIn(b"UNSET", report.stdout)

    def test_a_check_that_cannot_start_has_no_verdict(self):
        report = self.assert_no_verdict(self.check(command=["missing-command"]))
        self.assertIn("command not found", report.reason)
        script = self.root / "script"
        script.write_text("#!/missing/interpreter\n")
        script.chmod(0o755)
        self.assert_no_verdict(self.check(command=["./script"]))

    def assert_no_verdict(self, check):
        report = run(check, self.state)
        self.assertEqual((report.verdict, report.exit_code), ("none", None))
        self.assertIn("could not run", report.reason)
        self.assert_nothing_stored()
        return report

    def assert_nothing_stored(self):
        self.assertEqual([path.read_text() for path in self.state.glob("*.run")
                          if path.stat().st_size], [])

    def test_state_that_others_can_open_or_that_cannot_be_used_is_not_used(self):
        shared = self.base / "shared"
        shared.mkdir()
        shared.chmod(0o750)
        self.assert_unshared(self.check(), "not private", state=shared)
        self.assertEqual(list(shared.iterdir()), [])
        link = self.base / "link"
        link.symlink_to(self.state)
        self.state.mkdir(mode=0o700)
        self.assert_unshared(self.check(), "no usable state", state=link)
        self.assert_unshared(self.check(), "no usable state", state=self.counter)

    def test_a_storage_failure_keeps_the_actual_result(self):
        # The outcome depends on an undeclared file, so the same request can pass and then fail.
        code = self.base / "code"
        code.write_text("0")
        check = self.check(f"exit $(cat {code})")
        self.assertEqual(run(check, self.state).verdict, "passed")
        code.write_text("4")

        def full(started, key, report):
            os.write(started.writer, b'{"key": "')
            raise OSError(28, "disk full")

        with patch.object(coalesce, "_publish", full):
            report = run(check, self.state)
        self.assertEqual((report.verdict, report.exit_code), ("failed", 4))
        self.assertIn("could not store the result: disk full", report.reason)
        # The earlier pass is gone, so the newer failure cannot be followed by its reuse.
        self.assertEqual(run(check, self.state, reuse_seconds=600).verdict, "failed")

    def test_a_pipe_in_the_state_directory_blocks_nobody(self):
        run(self.check(), self.state)
        path = next(self.state.glob("*.run"))
        path.unlink()
        os.mkfifo(path)
        self.assert_unshared(self.check(), "not a regular file")

    def test_each_state_entry_must_be_private_owned_and_singly_linked(self):
        check = self.check()
        run(check, self.state)
        fstat = os.fstat
        for entry in self.state.iterdir():
            with self.subTest(entry=entry.suffix, problem="mode"):
                entry.chmod(0o660)
                try:
                    self.assert_unshared(check, "not private")
                finally:
                    entry.chmod(0o600)
            with self.subTest(entry=entry.suffix, problem="link"):
                outside = self.base / "outside"
                os.link(entry, outside)
                try:
                    self.assert_unshared(check, "not private")
                finally:
                    outside.unlink()
            with self.subTest(entry=entry.suffix, problem="owner"):
                # Simulate another owner without requiring privileges.
                def foreign(handle):
                    info = fstat(handle)
                    if os.path.samestat(info, entry.stat()):
                        return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))
                    return info

                with patch.object(os, "fstat", foreign):
                    self.assert_unshared(check, "not private")

    @unittest.skipUnless(os.geteuid(), "root can write to a read-only folder")
    def test_a_state_directory_that_became_read_only_is_not_used(self):
        run(self.check(), self.state)
        self.state.chmod(0o500)
        self.addCleanup(self.state.chmod, 0o700)
        report = run(self.check(), self.state)
        self.assertEqual((report.source, report.verdict), ("ran", "passed"))
        self.assertIn("could not use the state directory", report.reason)

    def test_a_replaced_state_directory_cannot_supply_a_result(self):
        check, moved = self.check(), self.base / "moved"
        run(check, self.state)
        forged = {path.name: path.read_bytes() for path in self.state.iterdir()}
        begin = coalesce._join_or_begin

        def replace_first(*arguments):
            self.state.rename(moved)
            self.state.mkdir(mode=0o700)
            for name, content in forged.items():
                (self.state / name).write_bytes(content)
            next(moved.glob("*.run")).unlink()
            return begin(*arguments)

        with patch.object(coalesce, "_join_or_begin", replace_first):
            self.assertEqual(run(check, self.state, reuse_seconds=600).source, "ran")
        self.assertEqual({path.name: path.read_bytes() for path in self.state.iterdir()}, forged)
        self.assertTrue(next(moved.glob("*.run")).stat().st_size)

    def test_a_background_process_does_not_keep_the_lock(self):
        check = self.check("sleep 30 & echo $!")
        report = run(check, self.state)
        self.addCleanup(os.kill, int(report.stdout), signal.SIGKILL)
        self.assertEqual(run(check, self.state, wait_seconds=0, reuse_seconds=600).source,
                         "reused")

    def test_a_check_cannot_write_to_its_own_record(self):
        scribble = ("import os\nfor handle in range(3, 256):\n"
                    "    try: os.write(handle, b'junk')\n    except OSError: pass\n")
        check = self.check(command=[sys.executable, "-c", scribble])
        self.assertEqual([run(check, self.state, reuse_seconds=600).source for _ in range(2)],
                         ["ran", "reused"])

    def test_cancelling_stops_a_check_that_ignores_a_polite_request(self):
        cancel, raised, pid = Event(), [], self.base / "pid"

        def call():
            try:
                run(self.check(f"echo $$ > {pid}; trap '' TERM; while :; do sleep 0.05; done"),
                    self.state, cancel=cancel)
            except Cancelled:
                raised.append(True)

        with patch.object(coalesce, "STOP_SECONDS", 0.2):
            thread = Thread(target=call)
            thread.start()
            while not (pid.exists() and pid.read_text().endswith("\n")):
                time.sleep(0.01)
            time.sleep(0.1)  # Let the shell install its trap.
            cancel.set()
            thread.join(30)
        self.assertEqual(raised, [True])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)
        self.assert_nothing_stored()

    def test_records_are_private_and_hold_no_declared_values(self):
        run(self.check(env={"PATH": os.defpath, "TOKEN": "synthetic-secret"}), self.state)
        for path in self.state.iterdir():
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            self.assertNotIn("synthetic-secret", path.read_text())

    def test_reject_unusable_requests(self):
        for changes in (dict(command=[]), dict(scope=" "), dict(tools=[[]]),
                        dict(exclude=["/tmp"]), dict(exclude=["../x"]), dict(exclude=["."]),
                        dict(root=self.root / "input")):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                run(self.check(**changes), self.state)
        for state in (self.root, self.root / "state"):
            with self.assertRaises(ValueError):
                run(self.check(), state)
        for options in (dict(wait_seconds=-1), dict(reuse_seconds=float("nan"))):
            with self.assertRaises(ValueError):
                run(self.check(), self.state, **options)
        self.assertEqual(self.count(), 0)


if __name__ == "__main__":
    unittest.main()
