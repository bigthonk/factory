"""Strictly read-only inspection of live process references to supplied worktrees."""

from __future__ import annotations

import errno
import os
from typing import Any, Dict, Optional, Sequence

from .path_safety import open_directory, open_path_nofollow, read_file_nofollow

MAX_MATCHED_PATHS_PER_WORKTREE = 20
MAX_PID = 2_147_483_647


def _strip_deleted_suffix(target: str) -> str:
    if target.endswith(" (deleted)"):
        return target[: -len(" (deleted)")]
    return target


def _path_inside_root(target: str, root: str) -> Optional[str]:
    """Return relative path if normalized target is equal to or inside root, else None."""
    if target == root:
        return "."
    norm = os.path.normpath(_strip_deleted_suffix(target))
    if norm == root:
        return "."
    prefix = root if root.endswith(os.sep) else root + os.sep
    if norm.startswith(prefix):
        return norm[len(prefix) :]
    return None


def _check_pid_liveness(pid: int) -> str:
    """Strictly read-only PID existence check ('alive', 'dead', 'uncertain')."""
    if type(pid) is not int or pid <= 0 or pid > MAX_PID:
        return "uncertain"
    try:
        os.kill(pid, 0)
        return "alive"
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        # EPERM means a process with that PID exists under another user.
        return "alive"
    except (OverflowError, ValueError, OSError):
        return "uncertain"


def _process_kind(proc_dir: str) -> str:
    """Only a positive Linux PF_KTHREAD flag identifies a kernel thread."""
    try:
        raw = read_file_nofollow(os.path.join(proc_dir, "stat"), 8192)
        # The parenthesized comm field can itself contain spaces and parentheses.
        fields = raw.rsplit(b") ", 1)[1].split()
        flags = int(fields[6])  # stat field 9
        if flags & 0x00200000:
            return "kernel"
        if fields[0] == b"Z" and int(fields[17]) == 1:
            return "zombie"
    except (OSError, ValueError, IndexError):
        pass
    return "userspace"


def _process_ids(proc_root: str):
    with open_directory(proc_root) as fd:
        return [name for name in os.listdir(fd) if name.isdigit()]


def inspect_process_references(
    worktree_roots: Sequence[str],
    *,
    lease_pids_by_worktree: Optional[Dict[str, Sequence[int]]] = None,
    proc_root: str = "/proc",
    enabled: bool = True,
) -> Dict[str, Any]:
    """Inspect /proc read-only for processes referencing any explicitly supplied worktree.

    Inspects all processes including the calling process, streams memory maps without
    truncation and never reads environments or command lines. Explicit lease PIDs
    are probed with os.kill(pid, 0), which checks existence without delivering a
    signal. Unreadable userspace processes and file descriptors fail closed.
    Observable kernel-thread matches are also retained as positive evidence.
    """
    per_wt: Dict[str, Dict[str, Any]] = {
        wt: {
            "referenced": False,
            "reference_kinds": set(),
            "matched_relpaths": set(),
            "matched_process_count": 0,
            "alive_lease_pids": [],
            "uncertain_lease_pids": [],
        }
        for wt in worktree_roots
    }

    # Check explicitly recorded lease PIDs (read-only liveness) even if /proc scan is skipped.
    if lease_pids_by_worktree:
        for wt, pids in lease_pids_by_worktree.items():
            if wt not in per_wt:
                continue
            for pid in pids:
                state = _check_pid_liveness(pid)
                if state == "alive":
                    per_wt[wt]["referenced"] = True
                    per_wt[wt]["reference_kinds"].add("lease_pid_alive")
                    per_wt[wt]["alive_lease_pids"].append(pid)
                elif state == "uncertain":
                    per_wt[wt]["uncertain_lease_pids"].append(pid)

    if not enabled:
        return {
            "scan": {
                "status": "skipped",
                "scope": "disabled",
                "inspected_process_count": 0,
                "same_uid_unreadable_count": 0,
                "other_uid_uninspected_count": 0,
                "fd_unreadable_count": 0,
                "kernel_thread_count": 0,
                "kernel_thread_partial_count": 0,
            },
            "by_worktree": _finalize_per_wt(per_wt, scan_complete=False),
        }

    my_uid = os.getuid()
    inspected = same_uid_unreadable = other_uid_uninspected = fd_unreadable = 0
    kernel_threads = kernel_partial = 0
    try:
        entries = _process_ids(proc_root)
    except (OSError, ValueError):
        entries = []

    for name in entries:
        proc_dir = os.path.join(proc_root, name)
        matched = set()

        def record(kind: str, target: str) -> None:
            if not target.startswith("/"):
                return
            for wt, info in per_wt.items():
                rel = _path_inside_root(target, wt)
                if rel is None:
                    continue
                matched.add(wt)
                info["referenced"] = True
                info["reference_kinds"].add(kind)
                if len(info["matched_relpaths"]) < MAX_MATCHED_PATHS_PER_WORKTREE:
                    info["matched_relpaths"].add(rel)

        unreadable = False
        same_uid = False
        process_kind = "userspace"
        unreadable_fds = 0
        try:
            with open_directory(proc_dir) as pid_fd:
                same_uid = os.fstat(pid_fd).st_uid == my_uid
                process_kind = _process_kind(proc_dir)
                missing_link = False
                for kind in ("cwd", "exe"):
                    try:
                        record(kind, os.readlink(kind, dir_fd=pid_fd))
                    except FileNotFoundError:
                        missing_link = True
                    except OSError:
                        unreadable = True
                if missing_link and process_kind == "userspace":
                    unreadable = True
                try:
                    with open_directory(os.path.join(proc_dir, "fd")) as fd_dir:
                        for number in os.listdir(fd_dir):
                            try:
                                record("open_fd", os.readlink(number, dir_fd=fd_dir))
                            except OSError as exc:
                                # A descriptor can close between listdir and readlink.
                                if exc.errno not in (errno.ENOENT, errno.ESRCH):
                                    unreadable = True
                                    unreadable_fds += 1
                except OSError:
                    unreadable = True

                try:
                    fd = open_path_nofollow(os.path.join(proc_dir, "maps"), expect_dir=False)
                    with os.fdopen(fd, "rb") as maps:
                        for line in maps:
                            parts = line.rstrip(b"\n").split(None, 5)
                            if len(parts) == 6:
                                path = os.fsdecode(parts[5])
                                record("mapped_file", path)
                                if "\\012" in path:
                                    record("mapped_file", path.replace("\\012", "\n"))
                except OSError:
                    unreadable = True
        except FileNotFoundError:
            continue
        except OSError:
            unreadable = True

        for wt in matched:
            per_wt[wt]["matched_process_count"] += 1
        # Kernel threads have no userspace process to audit. Record the
        # visibility boundary separately, without suppressing positive matches.
        if process_kind == "kernel":
            kernel_threads += 1
            kernel_partial += int(unreadable)
            continue
        fd_unreadable += unreadable_fds
        if unreadable:
            if same_uid:
                same_uid_unreadable += 1
            else:
                other_uid_uninspected += 1
        else:
            inspected += 1

    if inspected == 0:
        status = "unavailable"
        scope = "none"
        scan_ok = False
    elif same_uid_unreadable > 0 or other_uid_uninspected > 0 or fd_unreadable > 0:
        # Fail closed: any uninspectable process or FD could hold an active reference.
        status = "partial_visibility"
        scope = "partial"
        scan_ok = False
    else:
        status = "observed_all"
        scope = "visible_userspace_processes"
        scan_ok = True

    return {
        "scan": {
            "status": status,
            "scope": scope,
            "inspected_process_count": inspected,
            "same_uid_unreadable_count": same_uid_unreadable,
            "other_uid_uninspected_count": other_uid_uninspected,
            "fd_unreadable_count": fd_unreadable,
            "kernel_thread_count": kernel_threads,
            "kernel_thread_partial_count": kernel_partial,
        },
        "by_worktree": _finalize_per_wt(per_wt, scan_complete=scan_ok),
    }


def _finalize_per_wt(
    per_wt: Dict[str, Dict[str, Any]], *, scan_complete: bool
) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for wt, info in per_wt.items():
        has_uncertain_pid = len(info["uncertain_lease_pids"]) > 0
        referenced = info["referenced"]
        if referenced:
            status = "actively_referenced"
        elif not scan_complete or has_uncertain_pid:
            status = "uncertain"
        else:
            status = "none_observed"
        out[wt] = {
            "status": status,
            "referenced": None if status == "uncertain" else referenced,
            "reference_kinds": sorted(info["reference_kinds"]),
            "matched_relpaths": sorted(info["matched_relpaths"]),
            "matched_process_count": info["matched_process_count"],
            "alive_lease_pids": sorted(info["alive_lease_pids"]),
            "uncertain_lease_pids": sorted(info["uncertain_lease_pids"]),
        }
    return out
