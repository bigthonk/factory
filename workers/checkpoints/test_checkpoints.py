"""Synthetic, offline interruption and lease recovery exercises."""

from copy import deepcopy
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from workers.checkpoints import LIMIT, handoff, save
from workers.checkpoints.tree import _git, observe
from workers.leases import LEASE_MINUTES, Leases


PROGRESS = {
    "completed": ["trace-input", "isolate-case"],
    "checks": {
        "parser": {"result": "pass", "evidence": "evidence-7"},
        "replay": {"result": "fail", "evidence": None},
    },
    "next": "inspect-replay",
}


def interrupted_save(root, attempt, request, ready):
    def pause(stage, destination):
        ready.set()
        signal.pause()

    with patch("workers.checkpoints.os.replace", pause):
        save(Leases(root), attempt, **request)


class CheckpointFixture(unittest.TestCase):
    def setUp(self):
        home = TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {
            "HOME": home.name, "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": "2001-01-01T00:00:00Z",
            "GIT_COMMITTER_DATE": "2001-01-01T00:00:00Z",
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.root = Path(home.name) / "leases"
        self.root.mkdir(mode=0o700)
        self.leases = Leases(self.root)
        self.claim("A")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
             *args], cwd=self.workspace, capture_output=True, check=True, text=True,
        ).stdout.strip()

    def claim(self, issue):
        attempt = self.leases.claim(issue)
        self.workspace = attempt.workspace
        self.attempt = attempt.attempt_id
        self.git("init", "-b", "main")
        self.git("commit", "--allow-empty", "-m", "base")
        self.git("checkout", "-b", "topic")
        (self.workspace / "case.py").write_text("example = 1\n")
        self.git("add", "case.py")
        self.git("commit", "-m", "example")

    def read(self):
        return handoff(Leases(self.root), self.attempt)

    def request(self):
        report = self.read()
        return dict(version=report["version"], tree=report["tree"], progress=deepcopy(PROGRESS))

    def cli(self, action, data=b"", *, options=()):
        return subprocess.run(
            [sys.executable, "-m", "workers.checkpoints", action, str(self.root),
             self.attempt, *options],
            input=data, capture_output=True,
        )

    def interrupt(self, request):
        ctx = multiprocessing.get_context("spawn")
        ready = ctx.Event()
        worker = ctx.Process(target=interrupted_save, args=(self.root, self.attempt, request, ready))
        worker.start()
        try:
            self.assertTrue(ready.wait(timeout=10))
            self.assertTrue((self.root / (self.attempt + ".pending")).stat().st_size)
        finally:
            if worker.is_alive():
                worker.kill()
            worker.join(timeout=10)
        self.assertEqual(worker.exitcode, -signal.SIGKILL)


class Checkpoints(CheckpointFixture):
    def test_command_distinguishes_missing_from_failed_and_preserves_evidence(self):
        initial = json.loads(self.cli("handoff").stdout)
        self.assertEqual(initial["status"], "missing")
        self.assertIsNone(initial["checkpoint"])
        self.assertEqual(initial["tree"], dict(base=self.git("rev-parse", "main"),
                                              revision=self.git("rev-parse", "HEAD"),
                                              dirty=False, changed_paths=["case.py"]))
        request = dict(version=initial["version"], tree=initial["tree"], progress=PROGRESS)
        result = self.cli("save", json.dumps(request).encode())
        self.assertEqual(json.loads(result.stdout), {"version": 1})
        report = json.loads(self.cli("handoff").stdout)
        self.assertEqual(report["status"], "reusable")
        self.assertEqual(report["checkpoint"]["progress"], PROGRESS)
        self.assertEqual(report["reasons"], [])
        self.assertEqual((self.root / (self.attempt + ".json")).stat().st_mode & 0o777, 0o600)

    def test_cli_uses_selected_local_base_for_save_and_handoff(self):
        self.git("branch", "release", "HEAD")
        options = ("--base", "release")
        before = json.loads(self.cli("handoff", options=options).stdout)
        self.assertEqual(before["tree"]["base"], self.git("rev-parse", "release"))
        data = json.dumps(dict(version=0, tree=before["tree"], progress=PROGRESS)).encode()
        self.assertEqual(self.cli("save", data, options=options).returncode, 0)
        self.assertEqual(json.loads(self.cli("handoff", options=options).stdout)["status"],
                         "reusable")
        self.git("branch", "-f", "release", "main")
        after = json.loads(self.cli("handoff", options=options).stdout)
        self.assertEqual(after["reasons"], ["changed_base"])

    def test_inconsistent_saved_paths_cannot_be_reused(self):
        save(self.leases, self.attempt, **self.request())
        path = self.root / (self.attempt + ".json")
        record = json.loads(path.read_text())
        record["tree"]["changed_paths"] = []
        path.write_text(json.dumps(record))
        report = self.read()
        self.assertEqual(report["status"], "invalidated")
        self.assertEqual(report["reasons"], ["changed_paths"])

    def test_kill_before_replace_resume_then_move_base_and_replay(self):
        save(self.leases, self.attempt, **self.request())
        original = self.read()
        request = self.request()
        request["progress"]["next"] = "later"
        self.interrupt(request)
        self.assertEqual(self.read(), original)
        self.assertEqual(original["status"], "reusable")
        self.git("branch", "-f", "main", "HEAD")
        report = self.read()
        self.assertEqual(report["status"], "invalidated")
        self.assertEqual(report["reasons"], ["changed_base"])
        self.assertEqual(report["checkpoint"], original["checkpoint"])
        with self.assertRaises(ValueError):
            save(self.leases, self.attempt, **request)
        self.assertEqual(save(self.leases, self.attempt, **self.request()), 2)
        self.assertFalse((self.root / (self.attempt + ".pending")).exists())
        self.assertEqual(self.read()["status"], "reusable")

    def test_expiry_and_replacement_fence_stale_reader_and_writer(self):
        save(self.leases, self.attempt, **self.request())
        old, request = self.attempt, self.request()
        self.leases.advance(LEASE_MINUTES)
        with self.assertRaises(PermissionError):
            save(self.leases, old, **request)
        self.claim("A")
        report = self.read()
        self.assertEqual(report["tree"], request["tree"])
        self.assertEqual(report["reasons"], ["expired_lease"])
        self.assertEqual(report["status"], "invalidated")
        self.assertEqual(report["version"], 0)
        self.assertEqual(report["checkpoint"]["progress"], PROGRESS)
        save(self.leases, self.attempt, **self.request())
        with self.assertRaises(PermissionError):
            save(self.leases, old, **request)
        with self.assertRaises(PermissionError):
            handoff(self.leases, old)
        self.assertEqual(self.read()["checkpoint"]["attempt"], self.attempt)
        self.assertEqual(self.read()["status"], "reusable")

    def test_expiry_during_observation_fences_publication(self):
        request = self.request()

        def expire(workspace, branch):
            self.leases.advance(LEASE_MINUTES)
            return observe(workspace, branch)

        with patch("workers.checkpoints.observe", expire):
            with self.assertRaises(PermissionError):
                save(self.leases, self.attempt, **request)
        self.assertEqual(list(self.root.glob("*.json")), [])

    def test_same_attempt_replay_is_fenced_without_renewing(self):
        request = self.request()
        self.leases.advance(LEASE_MINUTES - 1)
        save(self.leases, self.attempt, **request)
        with self.assertRaisesRegex(ValueError, "stale"):
            save(self.leases, self.attempt, **request)
        self.read()
        self.leases.advance(1)
        with self.assertRaises(PermissionError):
            self.read()

    def test_ownership_and_issue_isolation(self):
        save(self.leases, self.attempt, **self.request())
        old = self.attempt
        self.leases.advance(LEASE_MINUTES)
        self.claim("B")
        self.assertEqual(self.read()["status"], "missing")
        shutil.copy(self.root / (old + ".json"), self.root / (self.attempt + ".json"))
        with self.assertRaises(ValueError):
            self.read()
        self.leases.cancel(self.attempt)
        with self.assertRaises(PermissionError):
            self.read()
        self.claim("C")
        request = self.request()
        self.leases.complete(self.attempt)
        for stale in (self.attempt, "../unknown"):
            with self.assertRaises(PermissionError):
                save(self.leases, stale, **request)

    def test_dirty_index_worktree_and_untracked_paths(self):
        save(self.leases, self.attempt, **self.request())
        draft = self.workspace / "draft"
        draft.write_text("first")
        self.assertEqual(self.read()["reasons"], ["dirty_tree"])
        self.assertEqual(self.read()["tree"]["changed_paths"], ["case.py", "draft"])
        self.git("add", "draft")
        self.assertEqual(self.read()["reasons"], ["dirty_tree"])
        self.git("reset", "--", "draft")
        draft.unlink()
        (self.workspace / "case.py").write_text("example = 2\n")
        self.assertEqual(self.read()["reasons"], ["dirty_tree"])
        save(self.leases, self.attempt, **self.request())
        self.git("restore", "case.py")
        self.assertEqual(self.read()["reasons"], ["dirty_at_save"])
        self.git("commit", "--allow-empty", "-m", "changed")
        self.assertEqual(self.read()["reasons"], ["dirty_at_save", "changed_revision"])

    def test_unknown_tree_never_means_clean(self):
        save(self.leases, self.attempt, **self.request())
        (self.workspace / "unsupported name").touch()
        self.assertEqual(self.read()["reasons"], ["tree_unavailable"])
        (self.workspace / "unsupported name").unlink()
        self.git("branch", "-D", "main")
        self.assertIsNone(self.read()["tree"])
        self.assertEqual(self.read()["status"], "invalidated")
        self.workspace.rename(self.root / "moved")
        self.workspace.symlink_to(self.root / "moved")
        self.assertIsNone(handoff(self.leases, self.attempt, base="topic")["tree"])

    def test_changed_path_count_is_bounded(self):
        for number in range(129):
            (self.workspace / str(number)).touch()
        self.assertIsNone(self.read()["tree"])

    def test_git_output_cap_independent_of_path_count(self):
        (self.workspace / "large").write_bytes(b"x" * 32769)
        self.git("add", "large")
        with self.assertRaisesRegex(ValueError, "git output too large"):
            _git(self.workspace, "show", ":large")

    def test_private_root_required(self):
        self.root.chmod(0o755)
        with self.assertRaises(PermissionError):
            self.read()

    def test_no_arbitrary_payload_or_raw_diagnostics(self):
        request = self.request()
        for bad in (dict(transcript="discard this"), dict(command="discard this"),
                    dict(next="discard this"), dict(completed=["x"] * 65),
                    dict(checks={"x": dict(result="pass", evidence="../discard")}),
                    dict(checks={"x": dict(result="pass", output="discard this")}),
                    dict(checks={"x": dict(result="unknown", evidence=None)})):
            with self.subTest(bad=bad):
                request["progress"] = dict(PROGRESS, **bad)
                result = self.cli("save", json.dumps(request).encode())
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(b"discard", result.stdout + result.stderr)
        for data in (b" " * (LIMIT + 1), b'{"version":0,"version":1}', b"[" * 2000):
            self.assertNotEqual(self.cli("save", data).returncode, 0)
        self.assertEqual(self.read()["status"], "missing")

    def test_corruption_and_unsafe_files_fail_closed(self):
        path = self.root / (self.attempt + ".json")
        path.symlink_to(self.workspace / "case.py")
        with self.assertRaises(OSError):
            self.read()
        path.unlink()
        path.touch(mode=0o600)
        for contents in (b"{}", b"{", b"x" * (LIMIT + 1)):
            path.write_bytes(contents)
            with self.assertRaises(ValueError):
                self.read()
        path.chmod(0o644)
        with self.assertRaises(PermissionError):
            self.read()
