"""Offline synthetic tests for read-only worktree disk inventory."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout
from pathlib import Path
from typing import Dict, Iterable, Set, Tuple

from workers.leases import LEASE_MINUTES, Leases
from workers.worktree_inventory import inventory_worktrees


def _clean_git_env(home: Path) -> Dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "LC_ALL": "C",
    }


def _git(cwd: Path, home: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_clean_git_env(home),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return res.stdout.strip()


def _write_bytes(path: Path, size: int, fill: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(fill * size)


def _ground_truth_unique_physical_bytes(roots: Iterable[Path]) -> int:
    """Compute exact deduplicated physical bytes (st_blocks * 512) without following symlinks."""
    seen: Set[Tuple[int, int]] = set()
    total = 0
    for root in roots:
        stack = [root]
        while stack:
            cur = stack.pop()
            st = os.lstat(cur)
            key = (st.st_dev, st.st_ino)
            if key not in seen:
                seen.add(key)
                total += st.st_blocks * 512
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                with os.scandir(cur) as it:
                    for child in it:
                        stack.append(Path(child.path))
    return total


def _snapshot_tree_metadata(root: Path) -> Dict[str, Tuple[int, int, int, int]]:
    """Capture (mode, size, mtime_ns, ino) for every entry under root without following symlinks."""
    snap: Dict[str, Tuple[int, int, int, int]] = {}
    stack = [(root, ".")]
    while stack:
        cur, rel = stack.pop()
        st = os.lstat(cur)
        snap[rel] = (st.st_mode, st.st_size, st.st_mtime_ns, st.st_ino)
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
            with os.scandir(cur) as it:
                for child in sorted(it, key=lambda e: e.name):
                    child_rel = f"{rel}/{child.name}" if rel != "." else child.name
                    stack.append((Path(child.path), child_rel))
    return snap


class WorktreeInventoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "isolated_home"
        self.home.mkdir()
        self._remote_seq = 0
        # A complete process view is deterministic even on a multi-user host.
        self.proc = self.root / "proc"
        pid = self.proc / "1"
        (pid / "fd").mkdir(parents=True)
        (pid / "cwd").symlink_to(self.home)
        (pid / "exe").symlink_to(self.home / "compiler")
        (pid / "maps").touch()

    def _inventory(self, *args, **kwargs):
        kwargs.setdefault("proc_root", str(self.proc))
        return inventory_worktrees(*args, **kwargs)

    def tearDown(self) -> None:
        # Restore permissions on any read-only test directories before cleanup.
        for dirpath, dirnames, filenames in os.walk(self.root):
            try:
                os.chmod(dirpath, 0o700)
            except OSError:
                pass
            for name in filenames:
                try:
                    if not os.path.islink(os.path.join(dirpath, name)):
                        os.chmod(os.path.join(dirpath, name), 0o600)
                except OSError:
                    pass
        self._tmp.cleanup()

    def _create_landed_repo(self, path: Path, branch: str = "topic") -> Path:
        self._remote_seq += 1
        remote = self.root / f"origin_{self._remote_seq}.git"
        _git(self.root, self.home, "init", "--bare", "-b", "main", str(remote))
        path.mkdir(parents=True, exist_ok=True)
        _git(path, self.home, "init", "-b", "main")
        _git(path, self.home, "remote", "add", "origin", str(remote))
        (path / ".gitignore").write_text("target/\nbuild/\ndrafts/\n*.draft.md\n", encoding="utf-8")
        _write_bytes(path / "src" / "app.py", 8192, b"a")
        _git(path, self.home, "add", ".gitignore", "src/app.py")
        _git(path, self.home, "commit", "-m", "initial commit")
        _git(path, self.home, "push", "-u", "origin", "main")

        if branch != "main":
            _git(path, self.home, "checkout", "-b", branch)
            _write_bytes(path / "src" / "feature.py", 8192, b"b")
            _git(path, self.home, "add", "src/feature.py")
            _git(path, self.home, "commit", "-m", "feature commit")
            # Simulate landing onto main and pushing origin/main.
            _git(path, self.home, "checkout", "main")
            _git(path, self.home, "merge", "--ff-only", branch)
            _git(path, self.home, "push", "origin", "main")
            _git(path, self.home, "checkout", branch)
        return remote

    def _assert_reconciliation_invariants(self, report: Dict, roots: Iterable[Path]) -> None:
        rec = report["reconciliation"]
        attr = rec["attribution"]
        self.assertEqual(
            attr["build_output_bytes"] + attr["tracked_work_bytes"] + attr["unknown_bytes"],
            rec["total_unique_physical_bytes"],
        )
        self.assertEqual(
            rec["exclusive_physical_bytes"] + rec["shared_unique_physical_bytes"],
            rec["total_unique_physical_bytes"],
        )
        self.assertEqual(
            rec["sum_worktree_referenced_physical_bytes"] - rec["cross_worktree_duplicate_bytes"],
            rec["total_unique_physical_bytes"],
        )
        self.assertLessEqual(rec["total_reclaim_estimate_bytes"], rec["exclusive_physical_bytes"])
        self.assertEqual(
            rec["total_reclaim_estimate_bytes"] + rec["total_excluded_physical_bytes"],
            rec["total_unique_physical_bytes"],
        )
        self.assertEqual(
            rec["total_unique_physical_bytes"],
            _ground_truth_unique_physical_bytes(roots),
        )
        for wt in report["worktrees"]:
            d = wt["disk"]
            wa = d["attribution"]
            self.assertEqual(
                wa["build_output_bytes"] + wa["tracked_work_bytes"] + wa["unknown_bytes"],
                d["physical_bytes_referenced"],
            )
            self.assertEqual(
                d["physical_bytes_exclusive"] + d["physical_bytes_shared"],
                d["physical_bytes_referenced"],
            )
            re = wt["reclaim_estimate"]
            self.assertEqual(
                re["reclaim_estimate_bytes"] + re["excluded_bytes"],
                d["physical_bytes_referenced"],
            )
            self.assertLessEqual(re["reclaim_estimate_bytes"], d["physical_bytes_exclusive"])

    def _write_json_leases(self, name: str, payload: Dict) -> Path:
        p = self.root / name
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return p

    @unittest.skipUnless(hasattr(sqlite3.Connection, "deserialize"), "requires SQLite deserialize")
    def test_clean_landed_branch_with_sqlite_leases_and_strict_read_only(self) -> None:
        lease_root = self.root / "leases"
        lease_root.mkdir()
        leases = Leases(lease_root)
        attempt = leases.claim("SYNTH-1")
        self.assertIsNotNone(attempt)
        wt = attempt.workspace

        self._create_landed_repo(wt, branch="landed-feature")
        _write_bytes(wt / "target" / "debug" / "artifact.o", 65536, b"o")
        self.assertTrue(leases.complete(attempt.attempt_id))
        leases.advance(LEASE_MINUTES)

        # Verify strict read-only behavior on both worktree and read-only lease DB/dir.
        before_wt = _snapshot_tree_metadata(wt)
        lease_db = lease_root / "leases.sqlite"
        os.chmod(lease_db, 0o444)
        os.chmod(lease_root, 0o555)

        report = self._inventory([wt], lease_exports=[lease_db])

        self.assertTrue(report["policy"]["read_only"])
        self.assertFalse(report["policy"]["follows_external_links"])
        self.assertFalse(report["policy"]["automatic_removal_suggested"])
        self._assert_reconciliation_invariants(report, [wt])

        entry = report["worktrees"][0]
        self.assertEqual(entry["leases"]["status"], "inactive")
        self.assertIs(entry["leases"]["has_active_owner"], False)
        self.assertIsNone(entry["leases"]["stale_heartbeat"])
        self.assertEqual(entry["active_owners"], [])
        self.assertEqual(entry["git"]["status"], "ok")
        self.assertEqual(entry["git"]["worktree_kind"], "standalone")
        self.assertFalse(entry["git"]["dirty"])
        self.assertEqual(entry["git"]["unpushed"]["status"], "verified_none")
        self.assertEqual(entry["git"]["unpushed"]["count"], 0)
        self.assertEqual(entry["git"]["landed_in_base"]["status"], "landed")

        attr = entry["disk"]["attribution"]
        self.assertGreaterEqual(attr["build_output_bytes"], 65536)
        self.assertGreater(attr["tracked_work_bytes"], 0)
        self.assertEqual(attr["unknown_bytes"], 0)

        re = entry["reclaim_estimate"]
        self.assertEqual(re["status"], "reclaim_estimate_eligible")
        self.assertEqual(re["exclusion_reasons"], [])
        self.assertEqual(re["reclaim_estimate_bytes"], (wt / "target/debug/artifact.o").stat().st_blocks * 512)

        # Run the documented CLI against the real process table as well.
        cli = subprocess.run(
            [sys.executable, "-B", "-m", "workers.worktree_inventory",
             "--worktree", str(wt), "--lease-export", str(lease_db),
             "--base-ref", "origin/main", "--json"],
            cwd=Path(__file__).resolve().parents[2], env=_clean_git_env(self.home),
            check=True, capture_output=True, text=True,
        )
        observed = json.loads(cli.stdout)
        actual = observed["worktrees"][0]
        self.assertEqual(actual["leases"]["status"], "inactive")
        self.assertEqual(actual["git"]["landed_in_base"]["status"], "landed")
        self.assertEqual(actual["disk"]["attribution"], attr)
        if observed["process_scan"]["status"] == "observed_all":
            self.assertEqual(actual["reclaim_estimate"], re)
        else:
            self.assertEqual(actual["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
            self.assertEqual(actual["reclaim_estimate"]["exclusion_reasons"],
                             ["uncertain_process_visibility"])

        # Confirm zero filesystem mutations occurred.
        self.assertEqual(before_wt, _snapshot_tree_metadata(wt))

    def test_live_compile_excludes_reclaim_even_when_issue_closed_and_lease_completed(self) -> None:
        wt = self.root / "wt_live"
        self._create_landed_repo(wt, branch="live-branch")
        build_file = wt / "build" / "compiling.o"
        _write_bytes(build_file, 32768, b"c")
        ready_file = self.root / "compiler_ready"

        lease_file = self._write_json_leases(
            "leases_live.json",
            {
                "clock_minute": 20,
                "leases": [
                    {
                        "worktree": str(wt),
                        "attempt_id": "att-live",
                        "issue": "SYNTH-2",
                        "issue_state": "closed",
                        "state": "completed",
                    }
                ],
            },
        )

        # Spawn a real offline subprocess simulating a live compiler holding an open FD and cwd.
        helper_code = (
            "import pathlib, time, sys\n"
            "out = pathlib.Path(sys.argv[1])\n"
            "ready = pathlib.Path(sys.argv[2])\n"
            "with open(out, 'ab') as fh:\n"
            "    fh.write(b'build-chunk')\n"
            "    fh.flush()\n"
            "    ready.write_text('ok')\n"
            "    time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", helper_code, str(build_file), str(ready_file)],
            cwd=str(wt),
            env=_clean_git_env(self.home),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not ready_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready_file.exists(), "simulated live compile did not start")

            report = inventory_worktrees([wt], lease_exports=[lease_file])
            entry = report["worktrees"][0]
            self.assertTrue(entry["process_references"]["referenced"])
            self.assertEqual(entry["process_references"]["status"], "actively_referenced")
            self.assertIn("open_fd", entry["process_references"]["reference_kinds"])
            self.assertIn("cwd", entry["process_references"]["reference_kinds"])
            self.assertIn("active_process_reference", entry["reclaim_estimate"]["exclusion_reasons"])
            self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
            self.assertEqual(report["reconciliation"]["total_reclaim_estimate_bytes"], 0)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

        # Also test a process with cwd OUTSIDE the worktree, holding ONLY an open FD inside build/.
        ready_file2 = self.root / "compiler_ready_fd_only"
        proc2 = subprocess.Popen(
            [sys.executable, "-c", helper_code, str(build_file), str(ready_file2)],
            cwd=str(self.root),
            env=_clean_git_env(self.home),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not ready_file2.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready_file2.exists())
            report2 = inventory_worktrees([wt], lease_exports=[lease_file])
            entry2 = report2["worktrees"][0]
            self.assertTrue(entry2["process_references"]["referenced"])
            self.assertIn("open_fd", entry2["process_references"]["reference_kinds"])
            self.assertNotIn("cwd", entry2["process_references"]["reference_kinds"])
            self.assertEqual(entry2["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
        finally:
            proc2.terminate()
            proc2.wait(timeout=5)

        # After compiler exits, the clean landed inactive worktree becomes eligible.
        report_after = self._inventory([wt], lease_exports=[lease_file])
        self.assertFalse(report_after["worktrees"][0]["process_references"]["referenced"])
        self.assertGreater(
            report_after["worktrees"][0]["reclaim_estimate"]["reclaim_estimate_bytes"], 0
        )

    def test_shared_hardlinks_deduplicated_and_excluded_from_reclaim(self) -> None:
        wt_a = self.root / "wt_shared_a"
        wt_b = self.root / "wt_shared_b"
        self._create_landed_repo(wt_a, branch="branch-a")
        self._create_landed_repo(wt_b, branch="branch-b")

        # Exclusive build outputs in each worktree.
        excl_a = wt_a / "target" / "only_a.o"
        excl_b = wt_b / "target" / "only_b.o"
        _write_bytes(excl_a, 32768, b"a")
        _write_bytes(excl_b, 32768, b"b")

        # Cross-worktree shared hardlink (64 KiB): must be counted ONCE and excluded from BOTH.
        shared_a = wt_a / "target" / "shared_cache.o"
        shared_b = wt_b / "target" / "shared_cache.o"
        _write_bytes(shared_a, 65536, b"s")
        os.link(shared_a, shared_b)
        shared_phys = os.lstat(shared_a).st_blocks * 512

        # Intra-worktree hardlink inside wt_a (16 KiB): counted ONCE, still exclusive to wt_a.
        intra_1 = wt_a / "target" / "intra_1.o"
        intra_2 = wt_a / "target" / "intra_2.o"
        _write_bytes(intra_1, 16384, b"i")
        os.link(intra_1, intra_2)

        # External hardlink to a file OUTSIDE the inventoried worktrees (32 KiB): excluded!
        ext_cache = self.root / "external_cache_blob.o"
        _write_bytes(ext_cache, 32768, b"e")
        ext_link_in_a = wt_a / "target" / "ext_shared.o"
        os.link(ext_cache, ext_link_in_a)
        ext_phys = os.lstat(ext_link_in_a).st_blocks * 512

        lease_file = self._write_json_leases(
            "leases_shared.json",
            {
                "clock_minute": 30,
                "leases": [
                    {"worktree": str(wt_a), "attempt_id": "a1", "state": "completed"},
                    {"worktree": str(wt_b), "attempt_id": "b1", "state": "completed"},
                ],
            },
        )

        report = self._inventory([wt_a, wt_b], lease_exports=[lease_file])
        self._assert_reconciliation_invariants(report, [wt_a, wt_b])

        rec = report["reconciliation"]
        self.assertEqual(rec["cross_worktree_duplicate_bytes"], shared_phys)
        self.assertEqual(rec["shared_unique_physical_bytes"], shared_phys + ext_phys)

        rep_a, rep_b = report["worktrees"]
        # Both worktrees have partial reclaim estimates excluding shared hardlinks.
        self.assertEqual(rep_a["disk"]["physical_bytes_shared"], shared_phys + ext_phys)
        self.assertEqual(rep_b["disk"]["physical_bytes_shared"], shared_phys)
        self.assertEqual(rep_a["reclaim_estimate"]["status"], "partial_reclaim_estimate")
        self.assertEqual(rep_b["reclaim_estimate"]["status"], "partial_reclaim_estimate")
        self.assertIn("shared_hardlinks_excluded", rep_a["reclaim_estimate"]["path_exclusion_reasons"])
        self.assertIn("shared_hardlinks_excluded", rep_b["reclaim_estimate"]["path_exclusion_reasons"])
        self.assertEqual(
            rep_a["reclaim_estimate"]["reclaim_estimate_bytes"],
            (excl_a.stat().st_blocks + intra_1.stat().st_blocks) * 512,
        )
        self.assertEqual(
            rep_b["reclaim_estimate"]["reclaim_estimate_bytes"],
            excl_b.stat().st_blocks * 512,
        )
        self.assertEqual(
            rec["total_reclaim_estimate_bytes"],
            sum(p.stat().st_blocks * 512 for p in (excl_a, excl_b, intra_1)),
        )

    def test_missing_lease_history_and_expired_lease_distinguished_from_inactive(self) -> None:
        wt = self.root / "wt_lease_states"
        self._create_landed_repo(wt, branch="lease-check")
        _write_bytes(wt / "target" / "out.o", 16384, b"t")

        # 1. Missing lease export entirely.
        rep_no_export = self._inventory([wt], lease_exports=None)
        e1 = rep_no_export["worktrees"][0]
        self.assertEqual(e1["leases"]["status"], "missing_export")
        self.assertIsNone(e1["leases"]["has_active_owner"])
        self.assertIn("missing_lease_export", e1["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(e1["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        # 2. Lease export supplied, but no record for this worktree.
        other_export = self._write_json_leases(
            "leases_other.json",
            {
                "clock_minute": 10,
                "leases": [
                    {"worktree": str(self.root / "unrelated_wt"), "state": "completed"}
                ],
            },
        )
        rep_no_rec = self._inventory([wt], lease_exports=[other_export])
        e2 = rep_no_rec["worktrees"][0]
        self.assertEqual(e2["leases"]["status"], "missing_record")
        self.assertIsNone(e2["leases"]["has_active_owner"])
        self.assertIn("missing_lease_record", e2["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(e2["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        # 3. Expired lease (stale heartbeat) from workers.leases.Leases SQLite.
        lease_root = self.root / "exp_leases"
        lease_root.mkdir()
        leases = Leases(lease_root)
        att = leases.claim("SYNTH-EXP")
        self.assertIsNotNone(att)
        self._create_landed_repo(att.workspace, branch="stale-hb")
        leases.advance(LEASE_MINUTES)  # Transitions attempt to 'expired'.
        expired_export = lease_root / "leases.sqlite"
        if not hasattr(sqlite3.Connection, "deserialize"):
            expired_export = self._write_json_leases("expired.json", {
                "leases": [{"worktree": str(att.workspace), "state": "expired"}]
            })
        rep_exp = self._inventory([att.workspace], lease_exports=[expired_export])
        e3 = rep_exp["worktrees"][0]
        self.assertEqual(e3["leases"]["status"], "expired")
        self.assertTrue(e3["leases"]["stale_heartbeat"])
        self.assertIsNone(e3["leases"]["has_active_owner"])
        self.assertIn("expired_lease_uncertain", e3["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(e3["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        # 4. Active owner (even with stale heartbeat).
        active_export = self._write_json_leases(
            "leases_active.json",
            {
                "clock_minute": 50,
                "leases": [
                    {
                        "worktree": str(wt),
                        "owner": "worker-alpha",
                        "state": "active",
                        "expires": 40,
                    }
                ],
            },
        )
        rep_act = self._inventory([wt], lease_exports=[active_export])
        e4 = rep_act["worktrees"][0]
        self.assertEqual(e4["leases"]["status"], "active")
        self.assertIs(e4["leases"]["has_active_owner"], True)
        self.assertTrue(e4["leases"]["stale_heartbeat"])
        self.assertEqual(e4["active_owners"], ["worker-alpha"])
        self.assertIn("active_lease_owner", e4["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(e4["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        # 5. Corrupt lease export fails closed.
        corrupt = self.root / "corrupt_leases.json"
        corrupt.write_text("{not valid json", encoding="utf-8")
        rep_bad = self._inventory([wt], lease_exports=[corrupt])
        self.assertTrue(rep_bad["lease_exports"]["has_errors"])
        self.assertEqual(rep_bad["worktrees"][0]["leases"]["status"], "unreadable_export")
        self.assertEqual(rep_bad["worktrees"][0]["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

    def test_ignored_untracked_drafts_attributed_as_unknown_and_excluded(self) -> None:
        wt = self.root / "wt_drafts"
        self._create_landed_repo(wt, branch="with-drafts")
        # Both target/ and drafts/ + *.draft.md are gitignored.
        build_obj = wt / "target" / "debug" / "lib.o"
        draft_1 = wt / "drafts" / "architecture_notes.md"
        draft_2 = wt / "scratch.draft.md"
        _write_bytes(build_obj, 32768, b"b")
        _write_bytes(draft_1, 16384, b"d")
        _write_bytes(draft_2, 8192, b"n")

        lease_file = self._write_json_leases(
            "leases_drafts.json",
            {
                "clock_minute": 15,
                "leases": [
                    {
                        "worktree": str(wt),
                        "issue": "SYNTH-4",
                        "issue_state": "closed",
                        "state": "completed",
                    }
                ],
            },
        )

        report = self._inventory([wt], lease_exports=[lease_file])
        self._assert_reconciliation_invariants(report, [wt])

        entry = report["worktrees"][0]
        # Git status is clean because drafts are gitignored, yet drafts must NOT be build output.
        self.assertFalse(entry["git"]["dirty"])
        attr = entry["disk"]["attribution"]
        draft_min_bytes = (
            os.lstat(draft_1).st_blocks * 512 + os.lstat(draft_2).st_blocks * 512
        )
        self.assertGreaterEqual(attr["unknown_bytes"], draft_min_bytes)
        self.assertGreaterEqual(attr["build_output_bytes"], os.lstat(build_obj).st_blocks * 512)
        self.assertIn("drafts/architecture_notes.md", entry["disk"]["unknown_paths_sample"])
        self.assertIn("scratch.draft.md", entry["disk"]["unknown_paths_sample"])
        self.assertIn("unknown_files_present", entry["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

    def test_linked_worktree_reconciliation_locking_and_main_protection(self) -> None:
        main_wt = self.root / "main_repo"
        self._create_landed_repo(main_wt, branch="main")
        linked_wt = self.root / "linked_wt"
        _git(main_wt, self.home, "worktree", "add", "-b", "linked-topic", str(linked_wt), "main")
        _write_bytes(linked_wt / "target" / "linked_out.o", 32768, b"l")

        lease_file = self._write_json_leases(
            "leases_linked.json",
            {
                "clock_minute": 25,
                "leases": [
                    {"worktree": str(main_wt), "state": "completed"},
                    {"worktree": str(linked_wt), "state": "completed"},
                ],
            },
        )

        report = self._inventory([main_wt, linked_wt], lease_exports=[lease_file])
        self._assert_reconciliation_invariants(report, [main_wt, linked_wt])

        rep_main, rep_linked = report["worktrees"]
        # Main repo hosts the shared .git/worktrees metadata and MUST be excluded.
        self.assertEqual(rep_main["git"]["worktree_kind"], "standalone")
        self.assertTrue(rep_main["git"]["linked_worktrees_present"])
        self.assertEqual(rep_main["git"]["linked_worktree_count"], 1)
        self.assertIn("linked_worktrees_present", rep_main["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(rep_main["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        # Linked worktree is clean, landed, inactive, unlocked, and does NOT double-count main/.git.
        self.assertEqual(rep_linked["git"]["worktree_kind"], "linked")
        self.assertFalse(rep_linked["git"]["dirty"])
        self.assertEqual(rep_linked["git"]["unpushed"]["status"], "verified_none")
        self.assertEqual(rep_linked["git"]["landed_in_base"]["status"], "landed")
        self.assertEqual(rep_linked["reclaim_estimate"]["status"], "reclaim_estimate_eligible")
        self.assertEqual(
            rep_linked["reclaim_estimate"]["reclaim_estimate_bytes"],
            (linked_wt / "target/linked_out.o").stat().st_blocks * 512,
        )
        # Linked .git pointer file is small; common git dir bytes stay in main_wt only.
        self.assertLess(
            rep_linked["disk"]["git_metadata_bytes"],
            rep_main["disk"]["git_metadata_bytes"],
        )

        # Locking the linked worktree protects it from reclaim estimation.
        _git(main_wt, self.home, "worktree", "lock", str(linked_wt))
        rep_locked = self._inventory([linked_wt], lease_exports=[lease_file])
        e_locked = rep_locked["worktrees"][0]
        self.assertTrue(e_locked["git"]["worktree_locked"])
        self.assertIn("git_worktree_locked", e_locked["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(e_locked["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

    def test_unpushed_dirty_stash_unlanded_and_missing_git_ref(self) -> None:
        # 1. Unpushed commit on branch.
        wt_unpushed = self.root / "wt_unpushed"
        self._create_landed_repo(wt_unpushed, branch="unpushed-topic")
        _write_bytes(wt_unpushed / "src" / "new.py", 4096, b"u")
        _git(wt_unpushed, self.home, "add", "src/new.py")
        _git(wt_unpushed, self.home, "commit", "-m", "local unpushed commit")

        # 2. Pushed to origin/pushed-only, but NOT landed in origin/main.
        wt_unlanded = self.root / "wt_unlanded"
        self._create_landed_repo(wt_unlanded, branch="pushed-only")
        _write_bytes(wt_unlanded / "src" / "pr.py", 4096, b"p")
        _git(wt_unlanded, self.home, "add", "src/pr.py")
        _git(wt_unlanded, self.home, "commit", "-m", "pushed PR commit")
        _git(wt_unlanded, self.home, "push", "-u", "origin", "pushed-only")

        # 3. Dirty working tree.
        wt_dirty = self.root / "wt_dirty"
        self._create_landed_repo(wt_dirty, branch="dirty-topic")
        (wt_dirty / "src" / "app.py").write_text("modified\n", encoding="utf-8")

        # 4. Local-only repo with no remote and no base_ref -> missing_reference (NOT 0!).
        wt_noref = self.root / "wt_noref"
        wt_noref.mkdir()
        _git(wt_noref, self.home, "init", "-b", "local-only")
        _write_bytes(wt_noref / "src" / "x.py", 4096, b"x")
        _git(wt_noref, self.home, "add", "src/x.py")
        _git(wt_noref, self.home, "commit", "-m", "local commit")

        lease_file = self._write_json_leases(
            "leases_git_cases.json",
            {
                "clock_minute": 40,
                "leases": [
                    {"worktree": str(wt_unpushed), "state": "completed"},
                    {"worktree": str(wt_unlanded), "state": "completed"},
                    {"worktree": str(wt_dirty), "state": "completed"},
                    {"worktree": str(wt_noref), "state": "completed"},
                ],
            },
        )

        report = self._inventory(
            [wt_unpushed, wt_unlanded, wt_dirty, wt_noref],
            lease_exports=[lease_file],
        )
        self._assert_reconciliation_invariants(
            report, [wt_unpushed, wt_unlanded, wt_dirty, wt_noref]
        )

        r_unpushed, r_unlanded, r_dirty, r_noref = report["worktrees"]

        self.assertEqual(r_unpushed["git"]["unpushed"]["status"], "verified_present")
        self.assertEqual(r_unpushed["git"]["unpushed"]["count"], 1)
        self.assertEqual(len(r_unpushed["git"]["unpushed"]["commits"]), 1)
        self.assertIn("unpushed_commits", r_unpushed["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(r_unpushed["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        self.assertEqual(r_unlanded["git"]["unpushed"]["status"], "verified_none")
        self.assertEqual(r_unlanded["git"]["unpushed"]["count"], 0)
        self.assertEqual(r_unlanded["git"]["landed_in_base"]["status"], "not_landed")
        self.assertIn("branch_not_landed", r_unlanded["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(r_unlanded["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        self.assertTrue(r_dirty["git"]["dirty"])
        self.assertIn("dirty_worktree", r_dirty["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(r_dirty["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        self.assertEqual(r_noref["git"]["unpushed"]["status"], "missing_reference")
        self.assertIsNone(r_noref["git"]["unpushed"]["count"])
        self.assertEqual(r_noref["git"]["landed_in_base"]["status"], "missing_reference")
        self.assertIn("missing_git_reference", r_noref["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(r_noref["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

    def test_external_links_never_followed_and_boundary_guards(self) -> None:
        outside_dir = self.root / "outside_secret_data"
        outside_dir.mkdir()
        _write_bytes(outside_dir / "huge.bin", 2 * 1024 * 1024, b"z")

        wt = self.root / "wt_ext_link"
        self._create_landed_repo(wt, branch="ext-link")
        (wt / "target").mkdir()
        os.symlink(str(outside_dir), str(wt / "target" / "escape_link"))

        symlink_root = self.root / "wt_symlink_root"
        os.symlink(str(wt), str(symlink_root))

        lease_file = self._write_json_leases(
            "leases_ext.json",
            {
                "clock_minute": 5,
                "leases": [
                    {"worktree": str(wt), "state": "completed"},
                    {"worktree": str(symlink_root), "state": "completed"},
                ],
            },
        )

        report = self._inventory([wt, symlink_root], lease_exports=[lease_file])
        rep_wt, rep_sym = report["worktrees"]

        # External symlink target (2 MiB) was NEVER followed or counted.
        self.assertLess(rep_wt["disk"]["physical_bytes_referenced"], 2 * 1024 * 1024)
        self.assertEqual(
            rep_wt["disk"]["physical_bytes_referenced"],
            _ground_truth_unique_physical_bytes([wt]),
        )
        self.assertEqual(rep_wt["disk"]["external_symlink_count"], 1)
        self.assertIn("target/escape_link", rep_wt["disk"]["external_symlinks"])
        self.assertIn("external_symlinks_present", rep_wt["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(rep_wt["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        # Symlinked worktree root refused without traversal.
        self.assertEqual(rep_sym["root_status"], "symlink_refused")
        self.assertEqual(rep_sym["disk"]["physical_bytes_referenced"], 0)
        self.assertEqual(rep_sym["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        # Unreadable /proc fails closed as uncertain.
        wt_clean = self.root / "wt_proc_unavail"
        self._create_landed_repo(wt_clean, branch="proc-check")
        lease_clean = self._write_json_leases(
            "leases_proc.json",
            {"leases": [{"worktree": str(wt_clean), "state": "completed"}]},
        )
        rep_proc = self._inventory(
            [wt_clean],
            lease_exports=[lease_clean],
            proc_root=str(self.root / "no_such_proc"),
        )
        self.assertEqual(rep_proc["process_scan"]["status"], "unavailable")
        self.assertEqual(rep_proc["worktrees"][0]["process_references"]["status"], "uncertain")
        self.assertIn(
            "uncertain_process_visibility",
            rep_proc["worktrees"][0]["reclaim_estimate"]["exclusion_reasons"],
        )
        self.assertEqual(
            rep_proc["worktrees"][0]["reclaim_estimate"]["reclaim_estimate_bytes"], 0
        )

    def test_cli_json_and_text_output_without_auto_removal_suggestions(self) -> None:
        wt = self.root / "wt_cli"
        self._create_landed_repo(wt, branch="cli-topic")
        _write_bytes(wt / "target" / "cli.o", 16384, b"c")

        lease_jsonl = self.root / "leases_cli.jsonl"
        lease_jsonl.write_text(
            json.dumps({"worktree": str(wt), "state": "completed", "issue": "SYNTH-CLI"}) + "\n",
            encoding="utf-8",
        )

        repo_root = Path(__file__).resolve().parents[2]
        env = _clean_git_env(self.home)

        res_json = subprocess.run(
            [
                sys.executable,
                "-m",
                "workers.worktree_inventory",
                "--worktree",
                str(wt),
                "--lease-export",
                str(lease_jsonl),
                "--json",
            ],
            cwd=str(repo_root),
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        parsed = json.loads(res_json.stdout)
        self.assertEqual(parsed["reconciliation"]["worktree_count"], 1)
        if parsed["process_scan"]["status"] == "observed_all":
            self.assertGreater(parsed["reconciliation"]["total_reclaim_estimate_bytes"], 0)
        else:
            self.assertEqual(parsed["reconciliation"]["total_reclaim_estimate_bytes"], 0)
            self.assertIn("uncertain_process_visibility",
                          parsed["worktrees"][0]["reclaim_estimate"]["exclusion_reasons"])
        self.assertFalse(parsed["policy"]["automatic_removal_suggested"])

        res_text = subprocess.run(
            [
                sys.executable,
                "-m",
                "workers.worktree_inventory",
                "--worktree",
                str(wt),
                "--lease-export",
                str(lease_jsonl),
            ],
            cwd=str(repo_root),
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        lower_text = res_text.stdout.lower()
        self.assertIn("strictly read-only", lower_text)
        self.assertNotIn("rm -rf", lower_text)
        self.assertNotIn("git worktree remove", lower_text)
        self.assertNotIn("git worktree prune", lower_text)

    def test_stash_other_branches_conflicts_symlinks_and_overlapping_inputs(self) -> None:
        # 1. Stash on an otherwise clean landed branch.
        wt_stash = self.root / "wt_stash"
        self._create_landed_repo(wt_stash, branch="stash-topic")
        (wt_stash / "src" / "app.py").write_text("stashed edit\n", encoding="utf-8")
        _git(wt_stash, self.home, "stash", "push", "-m", "wip")

        # 2. Other unpushed local branch in standalone repo while HEAD is on landed main.
        wt_other_br = self.root / "wt_other_branch"
        self._create_landed_repo(wt_other_br, branch="main")
        _git(wt_other_br, self.home, "checkout", "-b", "unpushed-side")
        _write_bytes(wt_other_br / "src" / "side.py", 4096, b"s")
        _git(wt_other_br, self.home, "add", "src/side.py")
        _git(wt_other_br, self.home, "commit", "-m", "side commit")
        _git(wt_other_br, self.home, "checkout", "main")

        # 3. Symlinked .git entry refused without following.
        wt_sym_git = self.root / "wt_sym_git"
        wt_sym_git.mkdir()
        os.symlink(str(wt_stash / ".git"), str(wt_sym_git / ".git"))

        # 4. Mixed-category hardlink (unknown draft + build output) -> conservatively unknown.
        wt_mixed = self.root / "wt_mixed_hl"
        self._create_landed_repo(wt_mixed, branch="mixed-hl")
        draft_file = wt_mixed / "drafts" / "important.md"
        _write_bytes(draft_file, 16384, b"m")
        (wt_mixed / "target").mkdir()
        os.link(draft_file, wt_mixed / "target" / "hardlinked_copy.o")

        # 5. Alive lease PID (current process PID) excludes even without cwd/fd inside worktree.
        wt_pid = self.root / "wt_alive_pid"
        self._create_landed_repo(wt_pid, branch="alive-pid")

        lease_file = self._write_json_leases(
            "leases_extra.json",
            {
                "clock_minute": 60,
                "leases": [
                    {"worktree": str(wt_stash), "state": "completed"},
                    {"worktree": str(wt_other_br), "state": "completed"},
                    {"worktree": str(wt_sym_git), "state": "completed"},
                    {"worktree": str(wt_mixed), "state": "completed"},
                    {"worktree": str(wt_pid), "state": "completed", "pid": os.getpid()},
                ],
            },
        )

        report = self._inventory(
            [wt_stash, wt_other_br, wt_sym_git, wt_mixed, wt_pid],
            lease_exports=[lease_file],
        )
        self._assert_reconciliation_invariants(
            report, [wt_stash, wt_other_br, wt_sym_git, wt_mixed, wt_pid]
        )

        r_stash, r_other, r_sym, r_mixed, r_pid = report["worktrees"]
        self.assertTrue(r_stash["git"]["has_stash"])
        self.assertIn("git_stash_present", r_stash["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(r_stash["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        self.assertEqual(r_other["git"]["other_local_branches_unpushed"], ["unpushed-side"])
        self.assertIn(
            "other_local_branches_unpushed", r_other["reclaim_estimate"]["exclusion_reasons"]
        )
        self.assertEqual(r_other["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        self.assertEqual(r_sym["git"]["status"], "symlink_refused")
        self.assertIn("symlink_git_metadata", r_sym["reclaim_estimate"]["exclusion_reasons"])
        self.assertEqual(r_sym["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        self.assertEqual(r_mixed["disk"]["attribution"]["build_output_bytes"], 0)
        self.assertGreaterEqual(
            r_mixed["disk"]["attribution"]["unknown_bytes"],
            os.lstat(draft_file).st_blocks * 512,
        )
        self.assertEqual(r_mixed["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        self.assertTrue(r_pid["process_references"]["referenced"])
        self.assertIn("lease_pid_alive", r_pid["process_references"]["reference_kinds"])
        self.assertEqual(r_pid["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        # 6. Duplicate and overlapping worktree inputs are excluded and reconciled without duplication.
        wt_dup = self.root / "wt_dup_base"
        self._create_landed_repo(wt_dup, branch="dup-topic")
        lease_dup = self._write_json_leases(
            "leases_dup.json",
            {"leases": [{"worktree": str(wt_dup), "state": "completed"}]},
        )
        rep_dup = self._inventory([wt_dup, wt_dup], lease_exports=[lease_dup])
        self._assert_reconciliation_invariants(rep_dup, [wt_dup])
        for entry in rep_dup["worktrees"]:
            self.assertIn("duplicate_worktree_input", entry["reclaim_estimate"]["exclusion_reasons"])
            self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

        # 7. Conflicting lease exports for the same attempt_id fail closed.
        exp_a = self._write_json_leases(
            "conflict_a.json",
            {"leases": [{"worktree": str(wt_dup), "attempt_id": "att-1", "state": "completed"}]},
        )
        exp_b = self._write_json_leases(
            "conflict_b.json",
            {"leases": [{"worktree": str(wt_dup), "attempt_id": "att-1", "state": "active"}]},
        )
        rep_conflict = self._inventory([wt_dup], lease_exports=[exp_a, exp_b])
        self.assertEqual(rep_conflict["worktrees"][0]["leases"]["status"], "conflicting_records")
        self.assertEqual(
            rep_conflict["worktrees"][0]["reclaim_estimate"]["reclaim_estimate_bytes"], 0
        )

        # 8. Symlinked lease export refused without following.
        sym_exp = self.root / "symlink_lease.json"
        os.symlink(str(exp_a), str(sym_exp))
        rep_sym_exp = self._inventory([wt_dup], lease_exports=[sym_exp])
        self.assertTrue(rep_sym_exp["lease_exports"]["has_errors"])
        self.assertEqual(rep_sym_exp["lease_exports"]["exports"][0]["status"], "symlink_refused")
        self.assertEqual(
            rep_sym_exp["worktrees"][0]["reclaim_estimate"]["reclaim_estimate_bytes"], 0
        )


    def _clean_fixture(self):
        wt = self.root / "checkout"
        self._create_landed_repo(wt, branch="main")
        _write_bytes(wt / "build" / "app.o", 16384)
        leases = self._write_json_leases("leases.json", {
            "leases": [{"worktree": str(wt), "state": "completed"}]
        })
        return wt, leases

    @unittest.skipUnless(shutil.which("cc"), "requires a local C compiler")
    def test_live_c_compiler(self):
        wt, leases = self._clean_fixture()
        # Leave stdin open until the observation finishes. No network or includes.
        with subprocess.Popen(
            ["cc", "-x", "c", "-c", "-", "-o", "build/live.o"],
            cwd=wt, env=_clean_git_env(self.home), stdin=subprocess.PIPE,
        ) as compiler:
            try:
                compiler.stdin.write(b"int answer(void) { return 42; }\n")
                compiler.stdin.flush()
                report = inventory_worktrees([wt], lease_exports=[leases])
                self.assertIsNone(compiler.poll())
                entry = report["worktrees"][0]
                self.assertIn("cwd", entry["process_references"]["reference_kinds"])
                self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
            finally:
                compiler.stdin.close()
                compiler.wait(timeout=10)
            self.assertEqual(compiler.returncode, 0)
            self.assertGreater((wt / "build/live.o").stat().st_size, 0)

    def test_cli_uses_real_process_files_with_controlled_pid_list(self):
        """Use actual Linux descriptors/maps for both the positive and negative CLI case."""
        from workers.worktree_inventory.__main__ import main
        wt, leases = self._clean_fixture()
        artifact = wt / "build/app.o"

        def run_cli():
            output = io.StringIO()
            # Only PID enumeration is controlled. A restricted system may also
            # list unrelated users whose descriptors are inaccessible.
            with patch("workers.worktree_inventory.proc_inspect._process_ids",
                       return_value=[str(os.getpid())]), redirect_stdout(output):
                rc = main(["--worktree", str(wt), "--lease-export", str(leases),
                           "--base-ref", "origin/main", "--json"])
            self.assertEqual(rc, 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["process_scan"]["status"], "observed_all")
            self.assertEqual(report["process_scan"]["inspected_process_count"], 1)
            return report["worktrees"][0]

        clean = run_cli()
        self.assertEqual(clean["reclaim_estimate"]["status"], "reclaim_estimate_eligible")
        self.assertEqual(clean["reclaim_estimate"]["reclaim_estimate_bytes"],
                         artifact.stat().st_blocks * 512)
        with artifact.open("rb"):
            live = run_cli()
        self.assertIn("open_fd", live["process_references"]["reference_kinds"])
        self.assertEqual(live["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

    def test_git_lookup_ignores_executable_in_checkout(self):
        wt, leases = self._clean_fixture()
        fake_git = wt / "git"
        fake_git.write_text("#!/bin/sh\ntouch unexpected-execution\nexit 1\n")
        fake_git.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(wt)}), patch.object(os, "defpath", ":/bin"):
            entry = self._inventory([wt], lease_exports=[leases])["worktrees"][0]
        self.assertFalse((wt / "unexpected-execution").exists())
        self.assertEqual(entry["git"]["status"], "ok")
        self.assertIn("git", entry["git"]["dirty_paths_sample"])

    def test_linked_branch_history_and_case_insensitive_artifact_suffix(self):
        wt, leases = self._clean_fixture()
        artifact = wt / "build/app.o"
        artifact.rename(wt / "build/app.O")
        entry = self._inventory([wt], lease_exports=[leases], build_suffixes=[".O"])["worktrees"][0]
        self.assertGreater(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
        linked = self.root / "linked"
        _git(wt, self.home, "worktree", "add", "-b", "linked", str(linked), "main")
        _git(wt, self.home, "commit", "--allow-empty", "-m", "local work")
        _write_bytes(linked / "build/app.o", 4096)
        leases = self._write_json_leases("linked.json", {
            "leases": [{"worktree": str(linked), "state": "completed"}]
        })
        entry = self._inventory([linked], lease_exports=[leases])["worktrees"][0]
        self.assertEqual(entry["git"]["other_local_branches_unpushed"], ["main"])
        self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

    def test_absent_kernel_thread_links_are_distinct_from_denied_access(self):
        wt, leases = self._clean_fixture()
        pid = self.proc / "2"
        (pid / "fd").mkdir(parents=True)
        (pid / "maps").touch()
        (pid / "stat").write_text("2 (kernel task) S 0 0 0 0 0 2097152\n")
        report = self._inventory([wt], lease_exports=[leases])
        self.assertEqual(report["process_scan"]["status"], "observed_all")
        self.assertGreater(report["reconciliation"]["total_reclaim_estimate_bytes"], 0)
        (pid / "fd/4").symlink_to(wt / "build/app.o")
        entry = self._inventory([wt], lease_exports=[leases])["worktrees"][0]
        self.assertIn("open_fd", entry["process_references"]["reference_kinds"])
        self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
        (pid / "fd/4").unlink()
        # Simulate kernel-only inaccessible descriptor and maps paths.
        from workers.worktree_inventory import proc_inspect
        original_open = proc_inspect.open_directory
        original_file = proc_inspect.open_path_nofollow

        def denied_dir(path):
            if path == str(pid / "fd"):
                raise PermissionError()
            return original_open(path)

        def denied_maps(path, **kwargs):
            if path == str(pid / "maps"):
                raise PermissionError()
            return original_file(path, **kwargs)

        with patch.object(proc_inspect, "open_directory", side_effect=denied_dir), \
                patch.object(proc_inspect, "open_path_nofollow", side_effect=denied_maps):
            result = self._inventory([wt], lease_exports=[leases])
            self.assertEqual(result["process_scan"]["kernel_thread_partial_count"], 1)
            self.assertGreater(result["reconciliation"]["total_reclaim_estimate_bytes"], 0)
            (pid / "stat").write_text("2 (ordinary) S 0 0 0 0 0 0")
            (pid / "cwd").symlink_to(self.home)
            (pid / "exe").symlink_to(self.home / "compiler")
            result = self._inventory([wt], lease_exports=[leases])
            self.assertEqual(result["process_scan"]["status"], "partial_visibility")
            self.assertEqual(result["reconciliation"]["total_reclaim_estimate_bytes"], 0)
        (pid / "cwd").unlink()
        (pid / "exe").unlink()
        with patch("workers.worktree_inventory.proc_inspect.os.readlink", side_effect=PermissionError):
            denied = self._inventory([wt], lease_exports=[leases])
        self.assertEqual(denied["reconciliation"]["total_reclaim_estimate_bytes"], 0)
        (pid / "stat").write_text("2 (ordinary) S 0 0 0 0 0 0\n")
        unknown = self._inventory([wt], lease_exports=[leases])
        self.assertEqual(unknown["process_scan"]["status"], "partial_visibility")

    def test_cli_reports_missing_root_and_returns_failure(self):
        cli = subprocess.run(
            [sys.executable, "-B", "-m", "workers.worktree_inventory",
             "--worktree", str(self.root / "missing"), "--json"],
            cwd=Path(__file__).resolve().parents[2], env=_clean_git_env(self.home),
            capture_output=True, text=True,
        )
        self.assertEqual(cli.returncode, 1)
        self.assertEqual(json.loads(cli.stdout)["worktrees"][0]["root_status"], "missing")

    def test_partial_process_visibility_self_fd_and_long_maps(self):
        wt, leases = self._clean_fixture()
        with (wt / "build/app.o").open("rb"):
            report = inventory_worktrees([wt], lease_exports=[leases])
        self.assertIn("open_fd", report["worktrees"][0]["process_references"]["reference_kinds"])

        pid = self.proc / "2"
        pid.mkdir()
        report = self._inventory([wt], lease_exports=[leases])
        self.assertEqual(report["process_scan"]["status"], "partial_visibility")
        entry = report["worktrees"][0]
        self.assertIsNone(entry["process_references"]["referenced"])
        self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
        (self.proc / "1/maps").write_bytes(
            b"0-1 r--p 0 00:00 0\n" * 130000 +
            b"1-2 r--p 0 00:00 1 " + os.fsencode(wt / "build/app.o") + b"\n"
        )
        entry = self._inventory([wt], lease_exports=[leases])["worktrees"][0]
        self.assertIn("mapped_file", entry["process_references"]["reference_kinds"])
        self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

    def test_ignored_draft_under_build_and_hidden_tracked_edits(self):
        wt, leases = self._clean_fixture()
        (wt / "build/notes.md").touch()
        entry = self._inventory([wt], lease_exports=[leases])["worktrees"][0]
        self.assertIn("build/notes.md", entry["disk"]["unknown_paths_sample"])
        self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag):
                _git(wt, self.home, "update-index", flag, "src/app.py")
                _write_bytes(wt / "src/app.py", 8192, b"z")
                entry = self._inventory([wt], lease_exports=[leases])["worktrees"][0]
                self.assertTrue(entry["git"]["dirty"])
                self.assertIn("dirty_worktree", entry["reclaim_estimate"]["exclusion_reasons"])
                _git(wt, self.home, "update-index", "--no-" + flag[2:], "src/app.py")

    def test_local_base_does_not_prove_push_and_no_upstream_needed(self):
        wt, leases = self._clean_fixture()
        _git(wt, self.home, "checkout", "-b", "feature")
        _git(wt, self.home, "commit", "--allow-empty", "-m", "local")
        entry = self._inventory([wt], lease_exports=[leases], base_ref="HEAD")["worktrees"][0]
        self.assertEqual(entry["git"]["landed_in_base"]["status"], "missing_reference")
        self.assertEqual(entry["git"]["unpushed"]["count"], 1)
        _git(wt, self.home, "push", "origin", "feature")
        entry = self._inventory([wt], lease_exports=[leases])["worktrees"][0]
        self.assertEqual(entry["git"]["unpushed"]["count"], 0)
        self.assertEqual(entry["git"]["landed_in_base"]["status"], "not_landed")
        self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)

    def test_ancestor_aliases_fifo_and_bad_exports(self):
        wt, leases = self._clean_fixture()
        alias = self.root / "alias"
        alias.symlink_to(self.root)
        report = self._inventory([alias / wt.name], lease_exports=[alias / leases.name])
        self.assertEqual(report["worktrees"][0]["root_status"], "symlink_refused")
        self.assertEqual(report["lease_exports"]["exports"][0]["status"], "symlink_refused")
        active = self._write_json_leases("other.json", {
            "leases": [{"worktree": str(alias / wt.name), "state": "active"}]
        })
        entry = self._inventory([wt], lease_exports=[leases, active])["worktrees"][0]
        self.assertEqual(entry["leases"]["status"], "ambiguous_symlink_alias")
        self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        self.assertTrue(self._inventory([wt], lease_exports=[fifo])["lease_exports"]["has_errors"])
        for bad in (
            '{"leases": [], "leases": []}',
            '{"leases": [], "attempts": []}',
            json.dumps([{"workspace": str(wt), "state": "completed", "pid": 2**40}]),
            json.dumps([{"workspace": str(wt), "worktree": "other", "state": "active"}]),
        ):
            active.write_text(bad)
            report = self._inventory([wt], lease_exports=[leases, active])
            self.assertTrue(report["lease_exports"]["has_errors"])
            self.assertEqual(report["reconciliation"]["total_reclaim_estimate_bytes"], 0)

    def test_sqlite_sidecars_and_wal_never_write_source(self):
        root = self.root / "leases"
        root.mkdir()
        store = Leases(root)
        attempt = store.claim("SYNTH-17")
        store.complete(attempt.attempt_id)
        db = root / "leases.sqlite"
        (root / "leases.sqlite-journal").write_bytes(b"pending")
        before = _snapshot_tree_metadata(root)
        report = self._inventory([attempt.workspace], lease_exports=[db])
        self.assertTrue(report["lease_exports"]["has_errors"])
        self.assertEqual(before, _snapshot_tree_metadata(root))
        (root / "leases.sqlite-journal").unlink()
        connection = sqlite3.connect(db)
        try:
            self.assertEqual(connection.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            connection.execute("UPDATE attempts SET state='active'")
            connection.commit()
            before = _snapshot_tree_metadata(root)
            report = self._inventory([attempt.workspace], lease_exports=[db])
            self.assertTrue(report["lease_exports"]["has_errors"])
            self.assertEqual(before, _snapshot_tree_metadata(root))
        finally:
            connection.close()

    def test_git_redirections_and_external_filter_are_refused(self):
        wt, leases = self._clean_fixture()
        marker = self.root / "unexpected"
        _git(wt, self.home, "config", "filter.probe.clean", f"touch {marker}")
        (wt / ".gitattributes").write_text("*.py filter=probe\n")
        _write_bytes(wt / "src/app.py", 8192, b"x")
        entry = self._inventory([wt], lease_exports=[leases])["worktrees"][0]
        self.assertEqual(entry["git"]["status"], "uncertain")
        self.assertFalse(marker.exists())
        _git(wt, self.home, "config", "--unset", "filter.probe.clean")
        for rel in (".git/info/attributes", ".git/objects/info/alternates"):
            link = wt / rel
            link.symlink_to(leases)
            with patch("workers.worktree_inventory.git_inspect._run_git") as command:
                entry = self._inventory([wt], lease_exports=[leases])["worktrees"][0]
                command.assert_not_called()
            self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
            link.unlink()

    def test_directory_with_only_shared_build_output_contributes_zero(self):
        wt, leases = self._clean_fixture()
        os.link(wt / "build/app.o", self.root / "outside.o")
        report = self._inventory([wt], lease_exports=[leases])
        self._assert_reconciliation_invariants(report, [wt])
        self.assertGreater(report["reconciliation"]["shared_unique_physical_bytes"], 0)
        self.assertEqual(report["reconciliation"]["total_reclaim_estimate_bytes"], 0)

    def test_late_hardlink_mutation_and_overlapping_roots(self):
        wt, leases = self._clean_fixture()
        for i in range(205):
            (wt / "build" / f"{i}.o").touch()
        from workers.worktree_inventory import scanner
        original = scanner._classify_entries

        def add_link(*args):
            original(*args)
            os.link(wt / "build/app.o", self.root / "shared.o")

        with patch.object(scanner, "_classify_entries", side_effect=add_link):
            entry = self._inventory([wt], lease_exports=[leases])["worktrees"][0]
        self.assertTrue(entry["disk"]["actively_mutating"])
        self.assertEqual(entry["reclaim_estimate"]["reclaim_estimate_bytes"], 0)
        report = self._inventory([wt, wt / "build"], lease_exports=[leases])
        self._assert_reconciliation_invariants(report, [wt])
        for entry in report["worktrees"]:
            self.assertIn("overlapping_worktree_paths", entry["reclaim_estimate"]["exclusion_reasons"])


if __name__ == "__main__":
    unittest.main()
