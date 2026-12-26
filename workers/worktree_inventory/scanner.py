"""Strictly read-only worktree disk inventory and physical byte reconciliation."""

from __future__ import annotations

import errno
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from .git_inspect import GitObservation, check_paths_ignored, inspect_git_worktree
from .leases_reader import LoadedLeases, load_lease_exports, match_worktree_leases
from .proc_inspect import inspect_process_references

DEFAULT_BUILD_DIR_NAMES: FrozenSet[str] = frozenset(
    {
        "target",
        "build",
        "dist",
        "out",
        "obj",
        "_build",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        ".venv",
        "venv",
        "node_modules",
        ".next",
        ".nuxt",
        ".turbo",
        ".parcel-cache",
        ".gradle",
        ".cache",
        "cmake-build-debug",
        "cmake-build-release",
        "bazel-bin",
        "bazel-out",
        "bazel-testlogs",
        ".zig-cache",
        "zig-out",
    }
)

DEFAULT_BUILD_SUFFIXES: FrozenSet[str] = frozenset(
    {
        ".o",
        ".obj",
        ".a",
        ".so",
        ".dylib",
        ".dll",
        ".pyc",
        ".pyo",
        ".class",
        ".rlib",
        ".rmeta",
        ".wasm",
        ".whl",
    }
)

MAX_MUTATION_RECHECK_FILES = 200
MAX_SAMPLE_PATHS = 20

_CATEGORY_PRIORITY = {
    "unknown": 3,
    "tracked_work": 2,
    "build_output": 1,
}


@dataclass
class _EntryRecord:
    relpath: str
    fullpath: str
    dev_ino: Tuple[int, int]
    physical_bytes: int
    logical_bytes: int
    st_nlink: int
    st_size: int
    st_mtime_ns: int
    is_dir: bool
    is_symlink: bool
    is_external_link: bool
    is_special: bool
    is_git_metadata: bool
    category: str = "unknown"


@dataclass
class _WorktreeInode:
    dev_ino: Tuple[int, int]
    physical_bytes: int
    logical_bytes: int
    st_nlink: int
    is_dir: bool
    observed_links: int = 0
    categories: Set[str] = field(default_factory=set)
    is_git_metadata: bool = False
    is_external_link: bool = False
    relpaths: List[str] = field(default_factory=list)

    @property
    def canonical_category(self) -> str:
        if "unknown" in self.categories:
            return "unknown"
        if "tracked_work" in self.categories:
            return "tracked_work"
        return "build_output"


@dataclass
class _FleetInode:
    dev_ino: Tuple[int, int]
    physical_bytes: int
    logical_bytes: int
    st_nlink: int
    is_dir: bool
    worktree_indices: Set[int] = field(default_factory=set)
    total_observed_links: int = 0
    categories: Set[str] = field(default_factory=set)

    @property
    def canonical_category(self) -> str:
        if "unknown" in self.categories:
            return "unknown"
        if "tracked_work" in self.categories:
            return "tracked_work"
        return "build_output"


def _is_external_symlink_target(
    target: str, rel_dir: str, root_norm: str, root_real: str
) -> bool:
    """Lexically determine if a symlink target points outside the worktree root."""
    if os.path.isabs(target):
        norm_t = os.path.normpath(target)
        for root in (root_norm, root_real):
            prefix = root if root.endswith(os.sep) else root + os.sep
            if norm_t == root or norm_t.startswith(prefix):
                return False
        return True

    joined = os.path.normpath(os.path.join(rel_dir, target)) if rel_dir else os.path.normpath(target)
    return joined == ".." or joined.startswith("../")


def _is_recognized_build_dir_name(
    name: str, build_dir_names: FrozenSet[str]
) -> bool:
    return name in build_dir_names or name.endswith(".egg-info")


def _is_recognized_build_output(
    relpath: str,
    build_dir_names: FrozenSet[str],
    build_suffixes: FrozenSet[str],
) -> bool:
    parts = relpath.split("/")
    for dir_part in parts[:-1]:
        if _is_recognized_build_dir_name(dir_part, build_dir_names):
            return True
    filename = parts[-1]
    lower_name = filename.lower()
    return any(lower_name.endswith(sfx) for sfx in build_suffixes)


def _is_recognized_build_dir_path(
    relpath: str, build_dir_names: FrozenSet[str]
) -> bool:
    parts = relpath.split("/")
    return any(_is_recognized_build_dir_name(part, build_dir_names) for part in parts)


def _scan_worktree_entries(
    root_norm: str,
    root_real: str,
    root_st: os.stat_result,
) -> Tuple[List[_EntryRecord], int, bool, List[str], int, int]:
    """Walk one worktree read-only without following symlinks.

    Returns (entries, unreadable_count, actively_mutating, external_links, external_link_count, special_count).
    """
    entries: List[_EntryRecord] = []
    unreadable_count = 0
    actively_mutating = False
    external_links: List[str] = []
    external_link_count = 0
    special_count = 0

    root_entry = _EntryRecord(
        relpath=".",
        fullpath=root_norm,
        dev_ino=(root_st.st_dev, root_st.st_ino),
        physical_bytes=root_st.st_blocks * 512,
        logical_bytes=0,
        st_nlink=root_st.st_nlink,
        st_size=root_st.st_size,
        st_mtime_ns=root_st.st_mtime_ns,
        is_dir=True,
        is_symlink=False,
        is_external_link=False,
        is_special=False,
        is_git_metadata=False,
    )
    entries.append(root_entry)

    # Iterative DFS over directories using os.scandir(follow_symlinks=False semantics).
    stack: List[Tuple[str, str]] = [(root_norm, "")]
    while stack:
        cur_full, cur_rel = stack.pop()
        try:
            with os.scandir(cur_full) as it:
                children = sorted(it, key=lambda e: e.name)
        except FileNotFoundError:
            actively_mutating = True
            continue
        except OSError:
            unreadable_count += 1
            continue

        for child in children:
            child_full = child.path
            child_rel = f"{cur_rel}/{child.name}" if cur_rel else child.name
            try:
                st = os.lstat(child_full)
            except FileNotFoundError:
                actively_mutating = True
                continue
            except OSError:
                unreadable_count += 1
                continue

            mode = st.st_mode
            is_git_meta = child_rel == ".git" or child_rel.startswith(".git/")
            if stat.S_ISLNK(mode):
                is_ext = True
                try:
                    target = os.readlink(child_full)
                    is_ext = _is_external_symlink_target(target, cur_rel, root_norm, root_real)
                except FileNotFoundError:
                    actively_mutating = True
                    continue
                except OSError:
                    unreadable_count += 1
                    is_ext = True
                if is_ext:
                    external_link_count += 1
                    if len(external_links) < MAX_SAMPLE_PATHS:
                        external_links.append(child_rel)
                entries.append(
                    _EntryRecord(
                        relpath=child_rel,
                        fullpath=child_full,
                        dev_ino=(st.st_dev, st.st_ino),
                        physical_bytes=st.st_blocks * 512,
                        logical_bytes=st.st_size,
                        st_nlink=st.st_nlink,
                        st_size=st.st_size,
                        st_mtime_ns=st.st_mtime_ns,
                        is_dir=False,
                        is_symlink=True,
                        is_external_link=is_ext,
                        is_special=False,
                        is_git_metadata=is_git_meta,
                    )
                )
            elif stat.S_ISDIR(mode):
                entries.append(
                    _EntryRecord(
                        relpath=child_rel,
                        fullpath=child_full,
                        dev_ino=(st.st_dev, st.st_ino),
                        physical_bytes=st.st_blocks * 512,
                        logical_bytes=0,
                        st_nlink=st.st_nlink,
                        st_size=st.st_size,
                        st_mtime_ns=st.st_mtime_ns,
                        is_dir=True,
                        is_symlink=False,
                        is_external_link=False,
                        is_special=False,
                        is_git_metadata=is_git_meta,
                    )
                )
                stack.append((child_full, child_rel))
            elif stat.S_ISREG(mode):
                entries.append(
                    _EntryRecord(
                        relpath=child_rel,
                        fullpath=child_full,
                        dev_ino=(st.st_dev, st.st_ino),
                        physical_bytes=st.st_blocks * 512,
                        logical_bytes=st.st_size,
                        st_nlink=st.st_nlink,
                        st_size=st.st_size,
                        st_mtime_ns=st.st_mtime_ns,
                        is_dir=False,
                        is_symlink=False,
                        is_external_link=False,
                        is_special=False,
                        is_git_metadata=is_git_meta,
                    )
                )
            else:
                special_count += 1
                entries.append(
                    _EntryRecord(
                        relpath=child_rel,
                        fullpath=child_full,
                        dev_ino=(st.st_dev, st.st_ino),
                        physical_bytes=st.st_blocks * 512,
                        logical_bytes=st.st_size,
                        st_nlink=st.st_nlink,
                        st_size=st.st_size,
                        st_mtime_ns=st.st_mtime_ns,
                        is_dir=False,
                        is_symlink=False,
                        is_external_link=False,
                        is_special=True,
                        is_git_metadata=is_git_meta,
                    )
                )

    return entries, unreadable_count, actively_mutating, external_links, external_link_count, special_count


def _classify_entries(
    worktree_norm: str,
    entries: List[_EntryRecord],
    git_obs: GitObservation,
    build_dir_names: FrozenSet[str],
    build_suffixes: FrozenSet[str],
) -> None:
    """Assign each entry to 'build_output', 'tracked_work', or 'unknown' in place."""
    if git_obs.status != "ok":
        for e in entries:
            e.category = "unknown"
        return

    dir_children_cats: Dict[str, Set[str]] = {}
    dir_entries: List[_EntryRecord] = []
    file_entries: List[_EntryRecord] = []
    inode_cats: Dict[Tuple[int, int], Set[str]] = {}

    for e in entries:
        if e.is_dir:
            dir_entries.append(e)
            dir_children_cats.setdefault(e.relpath, set())
            continue

        if e.is_git_metadata:
            e.category = "unknown" if (e.is_symlink or e.is_special) else "tracked_work"
        elif e.relpath in git_obs.tracked_files:
            e.category = "tracked_work"
        elif e.relpath in git_obs.ignored_files:
            if e.is_symlink or e.is_special:
                e.category = "unknown"
            elif _is_recognized_build_output(e.relpath, build_dir_names, build_suffixes):
                e.category = "build_output"
            else:
                # Gitignored untracked files that are not recognized build output (e.g., drafts).
                e.category = "unknown"
        else:
            e.category = "unknown"

        file_entries.append(e)
        inode_cats.setdefault(e.dev_ino, set()).add(e.category)

    # Resolve canonical category per non-directory inode before propagating to parent directories
    # so a directory containing a hardlink to an unknown/tracked inode is not misclassified as build_output.
    for e in file_entries:
        cats = inode_cats[e.dev_ino]
        if "unknown" in cats:
            e.category = "unknown"
        elif "tracked_work" in cats:
            e.category = "tracked_work"
        else:
            e.category = "build_output"

        parent = os.path.dirname(e.relpath)
        while parent:
            dir_children_cats.setdefault(parent, set()).add(e.category)
            parent = os.path.dirname(parent)
        dir_children_cats.setdefault(".", set()).add(e.category)

    # Identify empty non-git directories so we can check if they are ignored build directories.
    empty_dirs: List[_EntryRecord] = []
    for d in dir_entries:
        if d.relpath == "." or d.is_git_metadata:
            d.category = "tracked_work"
            continue
        child_cats = dir_children_cats.get(d.relpath, set())
        if not child_cats:
            empty_dirs.append(d)
        elif "unknown" in child_cats:
            d.category = "unknown"
        elif "tracked_work" in child_cats:
            d.category = "tracked_work"
        else:
            d.category = "build_output"

    if empty_dirs and git_obs.git_dir_resolved is not None:
        # Check empty directories via git check-ignore with trailing slash.
        query_map = {f"{d.relpath}/": d for d in empty_dirs}
        try:
            ignored_dirs = check_paths_ignored(
                worktree_norm, git_obs.git_dir_resolved, sorted(query_map.keys())
            )
        except ValueError:
            ignored_dirs = frozenset()
        for qpath, d in query_map.items():
            if (qpath in ignored_dirs or d.relpath in ignored_dirs) and _is_recognized_build_dir_path(
                d.relpath, build_dir_names
            ):
                d.category = "build_output"
            else:
                d.category = "unknown"
    else:
        for d in empty_dirs:
            d.category = "unknown"


def _detect_post_scan_mutation(entries: List[_EntryRecord]) -> bool:
    """Re-stat a bounded sample of regular files to detect concurrent writes during scan."""
    checked = 0
    for e in entries:
        if e.is_dir or e.is_symlink:
            continue
        checked += 1
        if checked > MAX_MUTATION_RECHECK_FILES:
            break
        try:
            st = os.lstat(e.fullpath)
        except FileNotFoundError:
            return True
        except OSError:
            return True
        if (
            (st.st_dev, st.st_ino) != e.dev_ino
            or st.st_size != e.st_size
            or st.st_mtime_ns != e.st_mtime_ns
        ):
            return True
    return False


def _paths_overlap(real_a: str, real_b: str) -> bool:
    if real_a == real_b:
        return False
    pa = real_a if real_a.endswith(os.sep) else real_a + os.sep
    pb = real_b if real_b.endswith(os.sep) else real_b + os.sep
    return real_b.startswith(pa) or real_a.startswith(pb)


def inventory_worktrees(
    worktrees: Sequence[Path | str],
    *,
    lease_exports: Optional[Sequence[Path | str]] = None,
    base_ref: Optional[str] = None,
    build_dir_names: Optional[Sequence[str]] = None,
    build_suffixes: Optional[Sequence[str]] = None,
    inspect_processes: bool = True,
    proc_root: str = "/proc",
) -> Dict[str, Any]:
    """Build a strictly read-only disk, ownership, and Git inventory over explicit worktrees."""
    eff_build_dirs = (
        frozenset(build_dir_names) if build_dir_names is not None else DEFAULT_BUILD_DIR_NAMES
    )
    eff_build_suffixes = (
        frozenset(s.lower() for s in build_suffixes)
        if build_suffixes is not None
        else DEFAULT_BUILD_SUFFIXES
    )

    loaded_leases: LoadedLeases = load_lease_exports(lease_exports)

    # Step 1: Stat each explicitly supplied worktree root without following symlinks.
    wt_states: List[Dict[str, Any]] = []
    dev_ino_counts: Dict[Tuple[int, int], int] = {}

    for idx, raw_wt in enumerate(worktrees):
        norm_path = os.path.normpath(os.path.abspath(str(raw_wt)))
        state: Dict[str, Any] = {
            "index": idx,
            "input_path": str(raw_wt),
            "norm_path": norm_path,
            "real_path": None,
            "root_status": "ok",
            "root_error": None,
            "dev_ino": None,
            "root_st": None,
            "duplicate_input": False,
            "overlapping_worktree": False,
        }
        try:
            st = os.lstat(norm_path)
        except FileNotFoundError:
            state["root_status"] = "missing"
            state["root_error"] = "worktree path does not exist"
        except OSError as exc:
            state["root_status"] = "unreadable"
            state["root_error"] = f"cannot stat worktree: {type(exc).__name__}"
        else:
            if stat.S_ISLNK(st.st_mode):
                state["root_status"] = "symlink_refused"
                state["root_error"] = "refused to follow symlinked worktree root"
            elif not stat.S_ISDIR(st.st_mode):
                state["root_status"] = "not_a_directory"
                state["root_error"] = "worktree path is not a directory"
            else:
                dev_ino = (st.st_dev, st.st_ino)
                state["dev_ino"] = dev_ino
                state["root_st"] = st
                state["real_path"] = os.path.realpath(norm_path)
                dev_ino_counts[dev_ino] = dev_ino_counts.get(dev_ino, 0) + 1

        wt_states.append(state)

    # Detect duplicate and overlapping supplied worktree paths.
    valid_states = [s for s in wt_states if s["root_status"] == "ok"]
    for s in valid_states:
        if dev_ino_counts.get(s["dev_ino"], 0) > 1:
            s["duplicate_input"] = True
    for i, sa in enumerate(valid_states):
        for sb in valid_states[i + 1 :]:
            if _paths_overlap(sa["real_path"], sb["real_path"]):
                sa["overlapping_worktree"] = True
                sb["overlapping_worktree"] = True

    # Step 2: Match leases for each worktree.
    lease_pids_by_wt: Dict[str, Sequence[int]] = {}
    for s in wt_states:
        lease_info = match_worktree_leases(loaded_leases, s["norm_path"], s["dev_ino"])
        s["lease_info"] = lease_info
        if s["root_status"] == "ok":
            lease_pids_by_wt[s["norm_path"]] = lease_info["pids"]

    # Step 3: Inspect active process references read-only.
    proc_report = inspect_process_references(
        [s["norm_path"] for s in valid_states],
        lease_pids_by_worktree=lease_pids_by_wt,
        proc_root=proc_root,
        enabled=inspect_processes,
    )

    # Step 4: Inspect Git state and scan filesystem for each valid worktree.
    fleet_inodes: Dict[Tuple[int, int], _FleetInode] = {}

    for s in wt_states:
        if s["root_status"] != "ok":
            s["git_obs"] = None
            s["wt_inodes"] = {}
            s["unreadable_entries"] = 0
            s["actively_mutating"] = False
            s["external_links"] = []
            s["external_link_count"] = 0
            s["special_count"] = 0
            s["unknown_samples"] = []
            continue

        git_obs = inspect_git_worktree(s["norm_path"], base_ref=base_ref)
        (
            entries,
            unreadable_count,
            mutating,
            ext_links,
            ext_link_count,
            special_count,
        ) = _scan_worktree_entries(s["norm_path"], s["real_path"], s["root_st"])
        _classify_entries(
            s["norm_path"], entries, git_obs, eff_build_dirs, eff_build_suffixes
        )
        if not mutating and _detect_post_scan_mutation(entries):
            mutating = True

        wt_inodes: Dict[Tuple[int, int], _WorktreeInode] = {}
        unknown_samples: List[str] = []

        for e in entries:
            if e.category == "unknown" and not e.is_dir and len(unknown_samples) < MAX_SAMPLE_PATHS:
                unknown_samples.append(e.relpath)

            wi = wt_inodes.get(e.dev_ino)
            if wi is None:
                wi = _WorktreeInode(
                    dev_ino=e.dev_ino,
                    physical_bytes=e.physical_bytes,
                    logical_bytes=e.logical_bytes,
                    st_nlink=e.st_nlink,
                    is_dir=e.is_dir,
                )
                wt_inodes[e.dev_ino] = wi
            wi.observed_links += 1
            wi.categories.add(e.category)
            if e.is_git_metadata:
                wi.is_git_metadata = True
            if e.is_external_link:
                wi.is_external_link = True
            if len(wi.relpaths) < 5:
                wi.relpaths.append(e.relpath)

        # Register into fleet-wide inode table for deduplicated reconciliation.
        for dev_ino, wi in wt_inodes.items():
            fi = fleet_inodes.get(dev_ino)
            if fi is None:
                fi = _FleetInode(
                    dev_ino=dev_ino,
                    physical_bytes=wi.physical_bytes,
                    logical_bytes=wi.logical_bytes,
                    st_nlink=wi.st_nlink,
                    is_dir=wi.is_dir,
                )
                fleet_inodes[dev_ino] = fi
            fi.worktree_indices.add(s["index"])
            fi.total_observed_links += wi.observed_links
            fi.categories.add(wi.canonical_category)

        s["git_obs"] = git_obs
        s["wt_inodes"] = wt_inodes
        s["unreadable_entries"] = unreadable_count
        s["actively_mutating"] = mutating
        s["external_links"] = ext_links
        s["external_link_count"] = ext_link_count
        s["special_count"] = special_count
        s["unknown_samples"] = unknown_samples

    # Step 5: Compute per-worktree attribution, sharing, exclusions, and reclaim estimates.
    worktree_reports: List[Dict[str, Any]] = []
    sum_wt_referenced_physical = 0
    total_reclaim_estimate = 0
    total_reclaim_by_category = {
        "build_output_bytes": 0,
        "tracked_work_bytes": 0,
        "unknown_bytes": 0,
    }

    for s in wt_states:
        norm_path = s["norm_path"]
        lease_info = s["lease_info"]
        proc_info = proc_report["by_worktree"].get(
            norm_path,
            {
                "status": "not_scanned",
                "referenced": False,
                "reference_kinds": [],
                "matched_relpaths": [],
                "matched_process_count": 0,
                "alive_lease_pids": [],
                "uncertain_lease_pids": [],
            },
        )
        wt_inodes: Dict[Tuple[int, int], _WorktreeInode] = s["wt_inodes"]

        attr_bytes = {"build_output_bytes": 0, "tracked_work_bytes": 0, "unknown_bytes": 0}
        git_metadata_bytes = 0
        physical_referenced = 0
        physical_exclusive = 0
        physical_shared = 0
        logical_referenced = 0
        shared_inode_count = 0
        external_hardlink_inode_count = 0
        cross_worktree_hardlink_inode_count = 0
        unknown_inode_count = 0
        shared_samples: List[str] = []

        exclusive_inodes: List[_WorktreeInode] = []

        for dev_ino, wi in wt_inodes.items():
            fi = fleet_inodes[dev_ino]
            cat = wi.canonical_category
            attr_bytes[f"{cat}_bytes"] += wi.physical_bytes
            if cat == "unknown":
                unknown_inode_count += 1
            if wi.is_git_metadata:
                git_metadata_bytes += wi.physical_bytes

            physical_referenced += wi.physical_bytes
            logical_referenced += wi.logical_bytes

            cross_wt = len(fi.worktree_indices) > 1
            ext_hardlink = (not wi.is_dir) and (wi.observed_links < wi.st_nlink)
            if cross_wt or ext_hardlink:
                physical_shared += wi.physical_bytes
                shared_inode_count += 1
                if cross_wt:
                    cross_worktree_hardlink_inode_count += 1
                if ext_hardlink and not cross_wt:
                    external_hardlink_inode_count += 1
                elif ext_hardlink and fi.total_observed_links < fi.st_nlink:
                    external_hardlink_inode_count += 1
                if wi.relpaths and len(shared_samples) < MAX_SAMPLE_PATHS:
                    shared_samples.append(wi.relpaths[0])
            else:
                physical_exclusive += wi.physical_bytes
                exclusive_inodes.append(wi)

        sum_wt_referenced_physical += physical_referenced

        # Collect worktree-level exclusion reasons.
        exclusion_reasons: List[str] = []
        if s["root_status"] != "ok":
            exclusion_reasons.append(f"worktree_{s['root_status']}")
        if s["duplicate_input"]:
            exclusion_reasons.append("duplicate_worktree_input")
        if s["overlapping_worktree"]:
            exclusion_reasons.append("overlapping_worktree_paths")
        if s["unreadable_entries"] > 0:
            exclusion_reasons.append("traversal_unreadable_entries")
        if s["actively_mutating"]:
            exclusion_reasons.append("actively_mutating_files")
        if s["external_link_count"] > 0:
            exclusion_reasons.append("external_symlinks_present")
        if s["special_count"] > 0:
            exclusion_reasons.append("special_files_present")

        # Lease gate
        lstatus = lease_info["status"]
        if lstatus == "missing_export":
            exclusion_reasons.append("missing_lease_export")
        elif lstatus == "unreadable_export":
            exclusion_reasons.append("unreadable_lease_export")
        elif lstatus == "missing_record":
            exclusion_reasons.append("missing_lease_record")
        elif lstatus == "conflicting_records":
            exclusion_reasons.append("conflicting_lease_records")
        elif lstatus == "active":
            exclusion_reasons.append("active_lease_owner")
        elif lstatus == "expired":
            exclusion_reasons.append("expired_lease_uncertain")
        elif not lease_info["confirmed_inactive"]:
            exclusion_reasons.append("uncertain_lease_state")

        # Process reference gate
        if proc_info["referenced"]:
            exclusion_reasons.append("active_process_reference")
        elif proc_info["status"] == "uncertain":
            exclusion_reasons.append("uncertain_process_visibility")

        # Git gate
        git_obs: Optional[GitObservation] = s["git_obs"]
        if git_obs is not None:
            if git_obs.status == "not_git":
                exclusion_reasons.append("not_a_git_worktree")
            elif git_obs.status == "symlink_refused":
                exclusion_reasons.append("symlink_git_metadata")
            elif git_obs.status != "ok":
                exclusion_reasons.append("uncertain_git_state")
            else:
                if git_obs.dirty is not False:
                    exclusion_reasons.append("dirty_worktree")
                if git_obs.has_stash is not False:
                    exclusion_reasons.append("git_stash_present")
                if git_obs.has_git_lock is not False:
                    exclusion_reasons.append("git_lock_present")
                if git_obs.worktree_locked is True:
                    exclusion_reasons.append("git_worktree_locked")
                if git_obs.linked_worktrees_present is True:
                    exclusion_reasons.append("linked_worktrees_present")

                up_status = git_obs.unpushed["status"]
                if up_status == "verified_present":
                    exclusion_reasons.append("unpushed_commits")
                elif up_status == "missing_reference":
                    exclusion_reasons.append("missing_git_reference")
                elif up_status != "verified_none":
                    exclusion_reasons.append("uncertain_unpushed_status")

                landed_status = git_obs.landed_in_base["status"]
                if landed_status == "not_landed":
                    exclusion_reasons.append("branch_not_landed")
                elif landed_status == "missing_reference":
                    if "missing_git_reference" not in exclusion_reasons:
                        exclusion_reasons.append("missing_git_reference")
                elif landed_status != "landed":
                    exclusion_reasons.append("uncertain_landed_status")

                if git_obs.other_local_branches_unpushed:
                    exclusion_reasons.append("other_local_branches_unpushed")

        # Unknown files gate (e.g. ignored untracked drafts)
        if unknown_inode_count > 0 or attr_bytes["unknown_bytes"] > 0:
            exclusion_reasons.append("unknown_files_present")

        # Path-level reclaim calculation: exclude all shared paths even when worktree is clean.
        path_exclusion_reasons: List[str] = []
        reclaim_by_cat = {
            "build_output_bytes": 0,
            "tracked_work_bytes": 0,
            "unknown_bytes": 0,
        }
        if not exclusion_reasons:
            if shared_inode_count > 0:
                path_exclusion_reasons.append("shared_hardlinks_excluded")
            for wi in exclusive_inodes:
                cat = wi.canonical_category
                if cat == "unknown" or wi.is_external_link:
                    continue
                reclaim_by_cat[f"{cat}_bytes"] += wi.physical_bytes

        reclaim_bytes = (
            reclaim_by_cat["build_output_bytes"]
            + reclaim_by_cat["tracked_work_bytes"]
            + reclaim_by_cat["unknown_bytes"]
        )
        excluded_bytes = physical_referenced - reclaim_bytes
        total_reclaim_estimate += reclaim_bytes
        for k in total_reclaim_by_category:
            total_reclaim_by_category[k] += reclaim_by_cat[k]

        if exclusion_reasons or reclaim_bytes == 0:
            reclaim_status = "excluded"
        elif path_exclusion_reasons:
            reclaim_status = "partial_reclaim_estimate"
        else:
            reclaim_status = "reclaim_estimate_eligible"

        worktree_reports.append(
            {
                "input_path": s["input_path"],
                "path": norm_path,
                "root_status": s["root_status"],
                "root_error": s["root_error"],
                "leases": lease_info,
                "active_owners": lease_info["active_owners"],
                "process_references": proc_info,
                "git": git_obs.to_summary_dict() if git_obs is not None else None,
                "disk": {
                    "physical_bytes_referenced": physical_referenced,
                    "physical_bytes_exclusive": physical_exclusive,
                    "physical_bytes_shared": physical_shared,
                    "logical_bytes_referenced": logical_referenced,
                    "git_metadata_bytes": git_metadata_bytes,
                    "attribution": attr_bytes,
                    "inode_count": len(wt_inodes),
                    "shared_inode_count": shared_inode_count,
                    "cross_worktree_hardlink_inode_count": cross_worktree_hardlink_inode_count,
                    "external_hardlink_inode_count": external_hardlink_inode_count,
                    "shared_paths_sample": shared_samples,
                    "unknown_inode_count": unknown_inode_count,
                    "unknown_paths_sample": s["unknown_samples"],
                    "external_symlinks": s["external_links"],
                    "external_symlink_count": s["external_link_count"],
                    "unreadable_entries": s["unreadable_entries"],
                    "actively_mutating": s["actively_mutating"],
                },
                "reclaim_estimate": {
                    "status": reclaim_status,
                    "reclaim_estimate_bytes": reclaim_bytes,
                    "excluded_bytes": excluded_bytes,
                    "by_category": reclaim_by_cat,
                    "exclusion_reasons": sorted(set(exclusion_reasons)),
                    "path_exclusion_reasons": sorted(set(path_exclusion_reasons)),
                },
            }
        )

    # Step 6: Fleet-wide physical byte reconciliation with zero duplication.
    total_unique_physical = 0
    total_unique_logical = 0
    fleet_exclusive_physical = 0
    fleet_shared_physical = 0
    fleet_attr = {"build_output_bytes": 0, "tracked_work_bytes": 0, "unknown_bytes": 0}

    for fi in fleet_inodes.values():
        total_unique_physical += fi.physical_bytes
        total_unique_logical += fi.logical_bytes
        fleet_attr[f"{fi.canonical_category}_bytes"] += fi.physical_bytes

        is_exclusive = len(fi.worktree_indices) == 1 and (
            fi.is_dir or fi.total_observed_links >= fi.st_nlink
        )
        if is_exclusive:
            fleet_exclusive_physical += fi.physical_bytes
        else:
            fleet_shared_physical += fi.physical_bytes

    cross_wt_duplicate_bytes = sum_wt_referenced_physical - total_unique_physical

    return {
        "schema_version": 1,
        "policy": {
            "read_only": True,
            "follows_external_links": False,
            "automatic_removal_suggested": False,
            "note": (
                "Read-only inventory and conservative reclaim estimate only. "
                "No files or worktrees were modified, deleted, pruned, or moved. "
                "Reclaim estimates do not authorize automatic removal."
            ),
        },
        "lease_exports": {
            "supplied": loaded_leases.exports_supplied,
            "has_errors": loaded_leases.has_export_errors,
            "exports": [r.to_dict() for r in loaded_leases.reports],
        },
        "process_scan": proc_report["scan"],
        "worktrees": worktree_reports,
        "reconciliation": {
            "worktree_count": len(worktree_reports),
            "unique_inode_count": len(fleet_inodes),
            "total_unique_physical_bytes": total_unique_physical,
            "total_unique_logical_bytes": total_unique_logical,
            "sum_worktree_referenced_physical_bytes": sum_wt_referenced_physical,
            "cross_worktree_duplicate_bytes": cross_wt_duplicate_bytes,
            "exclusive_physical_bytes": fleet_exclusive_physical,
            "shared_unique_physical_bytes": fleet_shared_physical,
            "attribution": fleet_attr,
            "total_reclaim_estimate_bytes": total_reclaim_estimate,
            "total_excluded_physical_bytes": total_unique_physical - total_reclaim_estimate,
            "total_reclaim_by_category": total_reclaim_by_category,
        },
    }
