"""Synthetic rosters of disposable Git worktrees under an isolated home."""
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic
import unittest
from unittest.mock import patch

from operations.worker_progress import batch, observe, test_observe


class BatchTests(test_observe.Worktree, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.roster = self.home / "roster"
        self.roster.touch(mode=0o600)
        self.number = 0

    def add(self, minute=1, check=False, **changes):
        self.number += 1
        attempt = f"attempt-{self.number}"
        workspace = self.home / attempt
        self.git("worktree", "add", "-q", "--detach", str(workspace))
        test_observe.stamp(workspace / "src/output", minute)
        info = workspace.stat()
        owner = self.home / f"export-{self.number}"
        export = dict(self.export, attempt_id=attempt,
                      workspace=dict(device=info.st_dev, inode=info.st_ino))
        if check:
            ci = dict(attempt_id=attempt, generation=2, head=self.oid, run_id="build-run",
                      observed=20, running=True, completed=None,
                      job=dict(repository="project-one", run_attempt=1, job_id=123456))
            export.update(stage="check", run_id=ci["run_id"], ci=ci)
        export.update(changes)
        owner.touch(mode=0o600)
        owner.write_text(json.dumps(export))
        return dict(workspace=str(workspace), common=str(self.root / ".git"),
                    owner=str(owner), attempt=attempt, generation=2)

    def write(self, *entries):
        self.roster.write_bytes(b"".join(
            (entry if isinstance(entry, bytes) else json.dumps(entry).encode()) + b"\n"
            for entry in entries))

    def cli(self, *args, invalid=False):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "operations.worker_progress.batch",
             "--roster", str(self.roster), "--minute", "20", *args],
            env=self.env, capture_output=True, text=True, timeout=10)
        for value in (str(self.home), self.oid, "src/output", "attempt-", "build-run",
                      "project-one", "123456", "hidden-text", "run-1", '"_job"', '"_workspace"'):
            self.assertNotIn(value, proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, 2 if invalid else 0, proc.stderr)
        if invalid:
            self.assertEqual(proc.stdout, "")
            return
        self.assertEqual(proc.stderr, "")
        result = json.loads(proc.stdout)
        self.assertTrue(result["keep_all_holds"])
        return result

    def test_mixed_pool(self):
        gone = self.add(10)
        Path(gone["workspace"]).rename(self.home / "unavailable")
        build = self.add(18, check=True)
        changed = self.add(4, generation=3)
        quiet = self.add(3, ownership_replies=[12, 16, 20])
        self.write(gone, build, changed, quiet, self.add(5, check=True), self.add(),
                   self.add(18), self.add(artifacts=None))
        before = [p.read_bytes() for p in sorted(self.home.glob("export-*"))]
        result = self.cli()
        self.assertEqual(before, [p.read_bytes() for p in sorted(self.home.glob("export-*"))])
        self.assertEqual([(r["line"], r["status"], r["quiet_minutes"]) for r in result["ranked"]],
                         [(4, "repeated_ownership", 17), (5, "active_check", 15),
                          (2, "active_check", 2), (7, "recent_progress", 2)])
        self.assertEqual(result["shared_ci"], [[2, 5]])
        empty, = result["empty"]
        self.assertEqual((empty["line"], empty["last_progress"], empty["quiet_minutes"]),
                         (6, None, 18))
        self.assertEqual([(r["line"], r["missing"]) for r in result["missing"]],
                         [(1, "current_owner"), (3, "current_owner"), (8, "stage_evidence")])

    def test_exact_fresh_job_only(self):
        entries = [self.add(check=True) for _ in range(10)]
        for entry, change in zip(entries[2:], [
                dict(job_id=123457), dict(repository="other"), dict(run_attempt=2),
                dict(run_id="other"), dict(observed=12), dict(running=False, completed=19),
                dict(head="b" * 40), dict(job=None)]):
            owner = Path(entry["owner"])
            export = json.loads(owner.read_text())
            ci = export["ci"]
            if "job" in change:
                del ci["job"]
            elif change.keys() <= ci["job"].keys():
                ci["job"].update(change)
            else:
                ci.update(change)
                export["run_id"] = ci["run_id"]
            owner.write_text(json.dumps(export))
        self.git("commit", "--allow-empty", "-qm", "next")
        self.oid = self.git("rev-parse", "HEAD")
        self.write(*entries, self.add(check=True, base_head=self.oid))
        result = self.cli()
        self.assertEqual(result["shared_ci"], [[1, 2]])
        self.assertEqual(result["unidentified_ci"], [10])
        completed, = result["ranked"]
        self.assertEqual((completed["line"], completed["last_progress"]), (8, 19))
        self.assertEqual([r["line"] for r in result["missing"]], [9])
        self.assertEqual(result["empty"][-1]["line"], 11)
        self.assertNotIn("_job", observe.observe(now=20, **entries[0]))

    def test_job_metadata_must_be_exact(self):
        bad = self.add(check=True)
        owner = Path(bad["owner"])
        export = json.loads(owner.read_text())
        self.write(bad, self.add(13))
        for change in (dict(job_id=True), dict(run_attempt=0), dict(repository=""),
                       dict(label="hidden-text")):
            with self.subTest(change=change), patch.dict(export["ci"]["job"], change):
                owner.write_text(json.dumps(export))
                result = batch.batch(self.roster, 20)
                self.assertEqual(result["missing"], [dict(line=1, status="invalid_input")])
                self.assertEqual(result["ranked"][0]["line"], 2)

    def test_owner_transfer_drops_job_and_progress(self):
        first, second = self.add(19, True), self.add(4, True)
        self.write(first, second)
        collect = observe.collect

        def transfer(root, workspace, *args):
            collect(root, workspace, *args)
            if workspace == first["workspace"]:
                os.replace(self.owner, first["owner"])

        with patch.object(observe, "collect", transfer):
            result = batch.batch(self.roster, 20)
        self.assertEqual(result["shared_ci"], [])
        self.assertEqual(result["missing"][0]["missing"], "current_owner")
        self.assertEqual([r["line"] for r in result["ranked"]], [2])

    def test_repeated_workspace_is_not_a_shared_job(self):
        entry = self.add(11, True)
        self.write(dict(entry, generation=1), entry, entry)
        result = self.cli()
        self.assertEqual(result["shared_ci"], [])
        self.assertEqual([r["line"] for r in result["ranked"]], [2])
        self.assertEqual([r["status"] for r in result["missing"]],
                         ["unknown_snapshot", "duplicate_workspace"])

    def test_duplicate_missing_coverage_does_not_hide_better_read(self):
        incomplete = self.add(11, artifacts=None)
        complete = self.add(15)
        unauthorized = dict(complete)
        del unauthorized["common"]
        self.write(incomplete, incomplete, unauthorized, complete)
        result = self.cli()
        self.assertEqual([r["line"] for r in result["ranked"]], [4])
        self.assertEqual([r["status"] for r in result["missing"]],
                         ["unknown_progress", "duplicate_workspace", "duplicate_workspace"])

    def test_bad_records_do_not_hide_neighbors(self):
        good = self.add(19)
        bad = self.add(4, task="hidden-text")
        public = self.add(8)
        Path(public["owner"]).chmod(0o644)
        unauthorized = self.add(11)
        del unauthorized["common"]
        self.write(b"\xff", b"{", b'{"owner":1,"owner":2}', bad, public,
                   dict(good, workspace="relative"), dict(good, extra="hidden-text"),
                   unauthorized, good)
        result = self.cli()
        self.assertEqual([r["status"] for r in result["missing"]],
                         ["invalid_input"] * 7 + ["unknown_progress"])
        self.assertEqual([r["line"] for r in result["ranked"]], [9])

    def test_limits_and_privacy(self):
        self.write(self.add(7))
        for option, value in (("--entry-ms", "0"), ("--total-ms", "5001")):
            self.cli(option, value, invalid=True)
        self.roster.chmod(0o644)
        self.cli(invalid=True)
        self.roster.chmod(0o600)
        for data in (b"", b"\n", b"{}" * 33000, b"{}\n" * 33):
            self.roster.write_bytes(data)
            self.cli(invalid=True)

    def test_read_limit_is_local_and_discards_partial_results(self):
        self.write(self.add(18, True, artifacts=["src/output"] * 256), self.add(4))
        with patch.object(observe, "artifact_time", wraps=observe.artifact_time) as stat:
            result = batch.batch(self.roster, 20)
        self.assertLess(stat.call_count, 256)
        self.assertEqual(result["missing"], [dict(line=1, status="read_limit")])
        self.assertEqual(result["ranked"][0]["last_progress"], 4)

    def test_deadline_between_accesses_is_not_a_read_limit(self):
        def cross_deadline():
            observe.before_access.get()()
            clock.return_value = 10
            observe.before_access.get()()

        with patch.object(batch, "monotonic", return_value=0) as clock:
            read = batch.Read(10, cross_deadline)
            read.join(2)
            self.assertFalse(read.is_alive())
            self.assertEqual(read.remaining, batch.MAX_ACCESSES - 1)
            self.assertEqual(read.finish(), dict(status="timeout"))

    def test_entry_and_total_deadlines_preserve_healthy_peer(self):
        slow, good = self.add(12), self.add(17)
        self.write(slow, good)
        original = observe.read

        def block(path, *args, **kwargs):
            if path == slow["owner"]:
                entered.set()
                release.wait(5)
                returned.set()
            return original(path, *args, **kwargs)

        for entry, total in ((150, 5000), (1000, 150)):
            entered, release, returned = Event(), Event(), Event()
            with self.subTest(entry=entry, total=total), patch.object(observe, "read", block):
                try:
                    start = monotonic()
                    result = batch.batch(self.roster, 20, entry, total)
                    self.assertLess(monotonic() - start, 0.9)
                    self.assertTrue(entered.is_set())
                    self.assertEqual(result["missing"], [dict(line=1, status="timeout")])
                    self.assertEqual(result["ranked"][0]["line"], 2)
                finally:
                    release.set()
                    self.assertTrue(returned.wait(2))
