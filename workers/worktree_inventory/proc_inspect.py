"""Strictly read-only inspection of live process references to supplied worktrees."""

from __future__ import annotations

import errno
import os
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

MAX_MATCHED_PATHS_PER_WORKTREE = 20


def _strip_deleted_suffix(target: str) -> str:
    if target.endswith(" (deleted)"):
        return target[: -len(" (deleted)")]
    return target


def _path_inside_root(target: str, root: str) -> Optional[str]:
    """Return relative path if normalized target is equal to or inside root, else None."""
    norm = os.path.normpath(_strip_deleted_suffix(target))
    if norm == root:
        return "."
    prefix = root if root.endswith(os.sep) else root + os.sep
    if norm.startswith(prefix):
        return norm[len(prefix) :]
    return None


def _check_pid_liveness(pid: int) -> str:
    """Strictly read-only PID existence check ('alive', 'dead', 'uncertain')."""
    try:
        os.kill(pid, 0)
        return "alive"
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        # EPERM means a process with that PID exists under another user.
        return "alive"
    except OSError:
        return "uncertain"


def inspect_process_references(
    worktree_roots: Sequence[str],
    *,
    lease_pids_by_worktree: Optional[Dict[str, Sequence[int]]] = None,
    proc_root: str = "/proc",
    enabled: bool = True,
) -> Dict[str, Any]:
    """Inspect /proc read-only for processes referencing any explicitly supplied worktree.

    Never reads process environment variables or command lines, never signals processes,
    and explicitly reports visibility boundaries (same-UID vs other-UID processes).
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
            },
            "by_worktree": _finalize_per_wt(per_wt, scan_complete=False),
        }

    try:
        entries = os.listdir(proc_root)
    except OSError:
        return {
            "scan": {
                "status": "unavailable",
                "scope": "none",
                "inspected_process_count": 0,
                "same_uid_unreadable_count": 0,
                "other_uid_uninspected_count": 0,
            },
            "by_worktree": _finalize_per_wt(per_wt, scan_complete=False),
        }

    my_pid = os.getpid()
    my_uid = os.getuid()
    inspected = 0
    same_uid_unreadable = 0
    other_uid_uninspected = 0

    # Prepare normalized roots (also include realpath variants ONLY if worktree itself is not symlink)
    root_variants: List[Tuple[str, str]] = []
    for wt in worktree_roots:
        norm = os.path.normpath(wt)
        root_variants.append((wt, norm))
        # Handle ancestor symlinks (e.g., if a temp root lives under a symlinked parent dir)
        real = os.path.realpath(wt)
        if real != norm and not os.path.islink(wt):
            root_variants.append((wt, real))

    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        proc_dir = os.path.join(proc_root, name)
        try:
            proc_st = os.stat(proc_dir)
        except OSError:
            continue

        is_same_uid = proc_st.st_uid == my_uid
        matched_wts_for_pid: Set[str] = set()
        pid_unreadable = False

        # Check cwd and exe
        link_checks = [("cwd", os.path.join(proc_dir, "cwd"))]
        if pid != my_pid:
            link_checks.append(("exe", os.path.join(proc_dir, "exe")))

        for kind, link_path in link_checks:
            try:
                target = os.readlink(link_path)
            except FileNotFoundError:
                continue
            except PermissionError:
                pid_unreadable = True
                continue
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ESRCH):
                    continue
                pid_unreadable = True
                continue

            for wt_key, root_prefix in root_variants:
                rel = _path_inside_root(target, root_prefix)
                if rel is not None:
                    matched_wts_for_pid.add(wt_key)
                    per_wt[wt_key]["referenced"] = True
                    per_wt[wt_key]["reference_kinds"].add(kind)
                    if len(per_wt[wt_key]["matched_relpaths"]) < MAX_MATCHED_PATHS_PER_WORKTREE:
                        per_wt[wt_key]["matched_relpaths"].add(rel)

        # Check open file descriptors (skip our own PID's FDs to avoid self-observation during scan)
        if pid != my_pid:
            fd_dir = os.path.join(proc_dir, "fd")
            try:
                fd_names = os.listdir(fd_dir)
            except FileNotFoundError:
                fd_names = []
            except PermissionError:
                pid_unreadable = True
                fd_names = []
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ESRCH):
                    pid_unreadable = True
                fd_names = []

            for fd_name in fd_names:
                fd_path = os.path.join(fd_dir, fd_name)
                try:
                    target = os.readlink(fd_path)
                except OSError:
                    continue
                if not target.startswith("/"):
                    continue
                for wt_key, root_prefix in root_variants:
                    rel = _path_inside_root(target, root_prefix)
                    if rel is not None:
                        matched_wts_for_pid.add(wt_key)
                        per_wt[wt_key]["referenced"] = True
                        per_wt[wt_key]["reference_kinds"].add("open_fd")
                        if len(per_wt[wt_key]["matched_relpaths"]) < MAX_MATCHED_PATHS_PER_WORKTREE:
                            per_wt[wt_key]["matched_relpaths"].add(rel)

            # Check memory-mapped files (read-only) for active shared libraries / mapped artifacts.
            maps_path = os.path.join(proc_dir, "maps")
            try:
                with open(maps_path, "r", encoding="utf-8", errors="replace") as maps_fh:
                    maps_data = maps_fh.read(2 * 1024 * 1024)
            except FileNotFoundError:
                maps_data = ""
            except PermissionError:
                pid_unreadable = True
                maps_data = ""
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ESRCH):
                    pid_unreadable = True
                maps_data = ""

            for line in maps_data.splitlines():
                parts = line.split(None, 5)
                if len(parts) < 6:
                    continue
                mapped_path = parts[5].strip()
                if not mapped_path.startswith("/"):
                    continue
                for wt_key, root_prefix in root_variants:
                    rel = _path_inside_root(mapped_path, root_prefix)
                    if rel is not None:
                        matched_wts_for_pid.add(wt_key)
                        per_wt[wt_key]["referenced"] = True
                        per_wt[wt_key]["reference_kinds"].add("mapped_file")
                        if len(per_wt[wt_key]["matched_relpaths"]) < MAX_MATCHED_PATHS_PER_WORKTREE:
                            per_wt[wt_key]["matched_relpaths"].add(rel)

        for wt_key in matched_wts_for_pid:
            per_wt[wt_key]["matched_process_count"] += 1

        if pid_unreadable:
            if is_same_uid:
                same_uid_unreadable += 1
            else:
                other_uid_uninspected += 1
        else:
            inspected += 1

    if inspected == 0:
        status = "unavailable"
        scope = "none"
        scan_ok = False
    elif same_uid_unreadable > 0 or other_uid_uninspected > 0:
        status = "observed_accessible_only"
        scope = "accessible_processes_only"
        scan_ok = True
    else:
        status = "observed_all"
        scope = "all_visible_processes"
        scan_ok = True

    return {
        "scan": {
            "status": status,
            "scope": scope,
            "inspected_process_count": inspected,
            "same_uid_unreadable_count": same_uid_unreadable,
            "other_uid_uninspected_count": other_uid_uninspected,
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
            "referenced": referenced,
            "reference_kinds": sorted(info["reference_kinds"]),
            "matched_relpaths": sorted(info["matched_relpaths"]),
            "matched_process_count": info["matched_process_count"],
            "alive_lease_pids": sorted(info["alive_lease_pids"]),
            "uncertain_lease_pids": sorted(info["uncertain_lease_pids"]),
        }
    return out
