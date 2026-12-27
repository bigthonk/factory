"""Real local Git worktrees, synthetic clocks and private exports."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from operations.worker_progress import observe


def stamp(path, minute):
    ns = minute * observe.MINUTE
    os.utime(path, ns=(ns, ns))


class Worktree:
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.env = dict(HOME=str(self.home), PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1")
        self.root = self.home / "work"
        self.root.mkdir()
        self.git("init", "-q", "--template=", "-b", "work")
        (self.root / "src").mkdir()
        self.artifact = self.root / "src" / "output"
        self.artifact.write_text("initial")
        self.git("add", ".")
        self.git("commit", "-qm", "baseline")
        stamp(self.artifact, 1)
        self.oid = self.git("rev-parse", "HEAD")
        self.owner = self.home / "owner.json"
        self.export = dict(
            workspace=self.binding(), attempt_id="a", generation=2, observed=20,
            lease=dict(state="active", expires=25), launch=dict(pid=42, instance="run-1"),
            heartbeat=dict(pid=42, instance="run-1", observed=20), ownership_replies=[12, 16],
            stage="implement", started_ns=2 * observe.MINUTE, base_head=self.oid,
            artifacts=["src/output"], run_id=None, ci=None,
        )
        self.publish()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
            cwd=self.root, env=self.env, text=True, stderr=subprocess.PIPE,
        ).strip()

    def binding(self):
        info = self.root.stat()
        return dict(device=info.st_dev, inode=info.st_ino)

    def publish(self, **changes):
        self.export.update(changes)
        temp = self.owner.with_suffix(".new")
        temp.touch(mode=0o600)
        temp.write_text(json.dumps(self.export))
        temp.replace(self.owner)


class ObserveTests(Worktree, unittest.TestCase):
    def cli(self, minute=20, extra=(), invalid=False):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "operations.worker_progress.observe",
             "--workspace", str(self.root), "--owner", str(self.owner),
             "--attempt", "a", "--generation", "2", "--minute", str(minute), *extra],
            capture_output=True, text=True, env=self.env, timeout=10,
        )
        self.assertEqual(result.returncode, 2 if invalid else 0, result.stderr)
        for private in (str(self.home), self.oid, "src/output", "run-1", "hidden-text"):
            self.assertNotIn(private, result.stdout + result.stderr)
        if invalid:
            self.assertEqual(result.stdout, "")
            return
        return json.loads(result.stdout)

    def test_unchanged_lease_and_new_commit(self):
        (self.root / "unrelated").write_text("hidden-text")
        result = self.cli()
        self.assertEqual(result["status"], "repeated_ownership")
        self.assertEqual(result["evidence"], "empty")
        self.assertEqual(result["quiet_minutes"], 18)
        self.git("commit", "--allow-empty", "-qm", "hidden-text")
        stamp(self.root / ".git/refs/heads/work", 17)
        self.assertNotEqual(self.oid, self.git("rev-parse", "HEAD"))
        result = self.cli()
        self.assertEqual(result["status"], "recent_progress")
        self.assertEqual(result["last_progress"], 17)
        self.assertEqual(self.cli(22)["quiet_minutes"], 5)
        self.assertEqual(self.cli(24)["status"], "unknown_snapshot")

    def test_uncommitted_and_untracked_progress_keeps_source_time(self):
        self.artifact.write_text("hidden-text")
        stamp(self.artifact, 14)
        self.assertEqual(self.cli()["last_progress"], 14)
        another = self.root / "new"
        another.write_text("hidden-text")
        stamp(another, 18)
        self.publish(artifacts=["new", "src/output"])
        self.assertEqual(self.cli()["last_progress"], 18)
        self.publish(observed=22, heartbeat=dict(self.export["launch"], observed=22))
        self.assertEqual(self.cli(22)["quiet_minutes"], 4)
        stamp(another, 23)
        self.assertEqual(self.cli(22)["status"], "unknown_progress")

    def test_linked_worktree_requires_explicit_git_authority(self):
        shared = self.root / ".git"
        linked = self.home / "linked"
        self.git("worktree", "add", "-qb", "feature/one", str(linked))
        self.root = linked
        self.publish(workspace=self.binding(), artifacts=[])
        self.git("commit", "--allow-empty", "-qm", "new")
        stamp(shared / "refs/heads/feature/one", 19)
        self.assertEqual(self.cli()["status"], "unknown_progress")
        options = ["--common-dir", str(shared)]
        self.assertEqual(self.cli(extra=options)["last_progress"], 19)
        (shared / "worktrees/linked/gitdir").write_text("elsewhere")
        self.assertEqual(self.cli(extra=options)["status"], "unknown_progress")

    def test_detached_and_moving_head(self):
        self.git("checkout", "-q", "--detach")
        self.git("commit", "--allow-empty", "-qm", "new")
        stamp(self.root / ".git/HEAD", 17)
        self.assertEqual(self.cli()["last_progress"], 17)
        original = observe.artifact_time

        def move(*args):
            self.git("checkout", "-q", "work")
            return original(*args)

        with patch.object(observe, "artifact_time", move):
            result = observe.observe(self.root, self.owner, "a", 2, 20)
        self.assertEqual(result["status"], "unknown_progress")

    def test_worker_identity_and_missing_signal(self):
        self.publish(heartbeat=dict(pid=42, instance="run-2", observed=20))
        self.assertEqual(self.cli()["status"], "unverified_worker")
        self.publish(heartbeat=None)
        self.assertEqual(self.cli()["status"], "lost_telemetry")

    def test_ci_status_completion_and_poll_are_distinct(self):
        ci = dict(attempt_id="a", generation=2, head=self.oid, run_id="check-1",
                  observed=20, running=True, completed=None)
        self.publish(stage="check", run_id="check-1", ci=ci)
        result = self.cli()
        self.assertEqual(result["status"], "active_check")
        self.assertIsNone(result["last_progress"])
        self.publish(artifacts=None)
        self.assertEqual(self.cli()["status"], "active_check")
        self.publish(artifacts=[], ci=dict(ci, running=False))
        self.assertEqual(self.cli()["status"], "repeated_ownership")
        self.publish(ci=dict(ci, running=False, completed=18))
        self.assertEqual(self.cli()["last_progress"], 18)
        self.publish(observed=22, ci=dict(self.export["ci"], observed=22))
        self.assertEqual(self.cli(22)["quiet_minutes"], 4)
        for change in (dict(head="b" * 40), dict(generation=1), dict(run_id="check-2"),
                       dict(attempt_id="b"), dict(observed=1)):
            with self.subTest(change=change):
                self.publish(observed=20, ci=dict(ci, **change))
                result = self.cli()
                self.assertEqual(result["ci"], "missing")
                self.assertEqual(result["status"], "unknown_progress")
        self.publish(ci=None)
        self.assertEqual(self.cli()["ci"], "missing")

    def test_before_fence_skips_collection(self):
        with patch.object(observe, "collect") as collect:
            for change, status in ((dict(generation=3), "unknown_snapshot"),
                                   (dict(attempt_id="b"), "unknown_snapshot"),
                                   (dict(workspace=dict(device=0, inode=0)), "unknown_snapshot"),
                                   (dict(lease=None), "unknown_lease"),
                                   (dict(lease=dict(state="active", expires=20)), "inactive_lease")):
                with self.subTest(change=change), patch.dict(self.export, change):
                    self.publish()
                    result = observe.observe(self.root, self.owner, "a", 2, 20)
                    self.assertEqual(result["status"], status)
            collect.assert_not_called()

    def test_replacement_during_collection_discards_observations(self):
        stamp(self.artifact, 19)
        collect = observe.collect
        for change in (dict(attempt_id="b"), dict(generation=3), dict(lease=None), {}):
            def replace(*args):
                collect(*args)
                self.assertEqual(args[-1]["evidence"], {"artifact": 19})
                self.publish(**change)

            with self.subTest(change=change), patch.dict(self.export), \
                    patch.object(observe, "collect", replace):
                self.publish()
                result = observe.observe(self.root, self.owner, "a", 2, 20)
                self.assertEqual(result["status"], "unknown_snapshot")
                self.assertNotIn("last_progress", result)

    def test_directory_replacement_even_with_unchanged_export(self):
        def move(*args):
            self.root.rename(self.home / "previous")
            self.root.mkdir()

        with patch.object(observe, "collect", move):
            result = observe.observe(self.root, self.owner, "a", 2, 20)
        self.assertEqual(result["status"], "unknown_snapshot")

    def test_missing_coverage_and_symlinks_do_not_prove_quiet(self):
        (self.root / "alias").symlink_to(self.home)
        (self.root / "link").symlink_to(self.artifact)
        os.mkfifo(self.root / "pipe")
        for paths in (None, ["missing"], ["link"], ["alias/owner.json"], ["pipe"]):
            self.publish(artifacts=paths)
            result = self.cli()
            self.assertEqual(result["status"], "unknown_progress")
            self.assertIsNone(result["quiet_minutes"])
        self.publish(artifacts=[])
        head = self.root / ".git/HEAD"
        head.unlink()
        head.symlink_to(self.owner)
        self.assertEqual(self.cli()["status"], "unknown_progress")

    def test_git_configuration_and_hooks_are_inert(self):
        hook = self.root / "marker-hook"
        hook.write_text("#!/bin/sh\ntouch invoked\n")
        hook.chmod(0o700)
        self.git("config", "core.fsmonitor", "./marker-hook")
        self.git("config", "core.hooksPath", ".")
        (self.root / "post-index-change").symlink_to(hook)
        index = self.root / ".git/index"
        before = index.stat().st_mtime_ns
        self.assertEqual(self.cli()["status"], "repeated_ownership")
        self.assertEqual(index.stat().st_mtime_ns, before)
        self.assertFalse((self.root / "invoked").exists())

    def test_private_strict_inputs(self):
        for path in ("../other", "/outside", "src/../output", ".git/HEAD", "a//b"):
            self.publish(artifacts=[path])
            self.cli(invalid=True)
        self.publish(artifacts=[], task="hidden-text")
        self.cli(invalid=True)
        del self.export["task"]
        self.publish()
        self.owner.chmod(0o644)
        self.cli(invalid=True)
        self.owner.chmod(0o600)
        self.owner.write_text('{"generation":2,' + self.owner.read_text()[1:])
        self.cli(invalid=True)
        self.owner.unlink()
        self.assertEqual(self.cli()["status"], "unknown_snapshot")
