"""Strictly read-only Git inspection for standalone and linked worktrees."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

MAX_GIT_OUTPUT_BYTES = 16 * 1024 * 1024  # 16 MiB bounded output
GIT_TIMEOUT_SECONDS = 15
MAX_UNPUSHED_COMMITS_REPORTED = 20
MAX_GIT_FILE_BYTES = 4096

_SAFE_REF_RE = re.compile(r"^(?!-)[A-Za-z0-9._/@{}-]{1,200}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


@dataclass(frozen=True)
class GitObservation:
    status: str  # "ok", "not_git", "symlink_refused", "uncertain"
    worktree_kind: str  # "standalone", "linked", "not_git", "symlink_refused", "uncertain"
    head_commit: Optional[str]
    branch: Optional[str]
    detached_head: Optional[bool]
    dirty: Optional[bool]
    dirty_paths: Tuple[str, ...]
    has_stash: Optional[bool]
    has_git_lock: Optional[bool]
    worktree_locked: Optional[bool]
    linked_worktrees_present: Optional[bool]
    linked_worktree_count: Optional[int]
    unpushed: Dict[str, Any]
    landed_in_base: Dict[str, Any]
    other_local_branches_unpushed: Tuple[str, ...]
    tracked_files: FrozenSet[str]
    ignored_files: FrozenSet[str]
    git_dir_resolved: Optional[str]
    error: Optional[str] = None

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "worktree_kind": self.worktree_kind,
            "head_commit": self.head_commit,
            "branch": self.branch,
            "detached_head": self.detached_head,
            "dirty": self.dirty,
            "dirty_path_count": len(self.dirty_paths),
            "dirty_paths_sample": list(self.dirty_paths[:20]),
            "has_stash": self.has_stash,
            "has_git_lock": self.has_git_lock,
            "worktree_locked": self.worktree_locked,
            "linked_worktrees_present": self.linked_worktrees_present,
            "linked_worktree_count": self.linked_worktree_count,
            "unpushed": self.unpushed,
            "landed_in_base": self.landed_in_base,
            "other_local_branches_unpushed": list(self.other_local_branches_unpushed),
            "tracked_file_count": len(self.tracked_files),
            "ignored_file_count": len(self.ignored_files),
            "error": self.error,
        }


def _git_env() -> Dict[str, str]:
    return {
        "PATH": os.defpath,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }


def _run_git(
    worktree: str,
    git_dir: str,
    *args: str,
    stdin_bytes: Optional[bytes] = None,
    allow_nonzero: bool = False,
) -> Tuple[int, bytes]:
    cmd = [
        "git",
        f"--git-dir={git_dir}",
        f"--work-tree={worktree}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.pager=cat",
        *args,
    ]
    proc = subprocess.Popen(
        cmd,
        env=_git_env(),
        cwd=worktree,
        stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        out, _err = proc.communicate(input=stdin_bytes, timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise ValueError("git command timed out")

    if len(out) > MAX_GIT_OUTPUT_BYTES:
        raise ValueError("git output exceeded safety bound")

    if proc.returncode != 0 and not allow_nonzero:
        raise ValueError(f"git command failed with code {proc.returncode}")
    return proc.returncode, out


def _uncertain_observation(
    *,
    status: str = "uncertain",
    worktree_kind: str = "uncertain",
    error: str,
) -> GitObservation:
    return GitObservation(
        status=status,
        worktree_kind=worktree_kind,
        head_commit=None,
        branch=None,
        detached_head=None,
        dirty=None,
        dirty_paths=(),
        has_stash=None,
        has_git_lock=None,
        worktree_locked=None,
        linked_worktrees_present=None,
        linked_worktree_count=None,
        unpushed={
            "status": "uncertain",
            "count": None,
            "reference": None,
            "commits": [],
            "truncated": False,
        },
        landed_in_base={
            "status": "uncertain",
            "base_ref": None,
            "commits_ahead_of_base": None,
        },
        other_local_branches_unpushed=(),
        tracked_files=frozenset(),
        ignored_files=frozenset(),
        git_dir_resolved=None,
        error=error,
    )


def _resolve_git_metadata(worktree: str) -> Tuple[str, str, Optional[str], Optional[str]]:
    """Inspect <worktree>/.git without following symlinks.

    Returns (worktree_kind, git_dir, common_dir, error).
    """
    dot_git = os.path.join(worktree, ".git")
    try:
        st = os.lstat(dot_git)
    except FileNotFoundError:
        return ("not_git", "", None, "no .git entry in worktree")
    except OSError as exc:
        return ("uncertain", "", None, f"cannot stat .git: {type(exc).__name__}")

    if stat.S_ISLNK(st.st_mode):
        return ("symlink_refused", "", None, "refused to follow symlinked .git")

    if stat.S_ISDIR(st.st_mode):
        return ("standalone", dot_git, dot_git, None)

    if not stat.S_ISREG(st.st_mode):
        return ("uncertain", "", None, "unsupported .git entry type")

    if st.st_size > MAX_GIT_FILE_BYTES:
        return ("uncertain", "", None, ".git pointer file too large")

    try:
        raw = Path(dot_git).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return ("uncertain", "", None, f"cannot read .git pointer: {type(exc).__name__}")

    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) != 1 or not lines[0].startswith("gitdir:"):
        return ("uncertain", "", None, "malformed .git pointer file")

    raw_target = lines[0][len("gitdir:") :].strip()
    if not raw_target:
        return ("uncertain", "", None, "empty gitdir target")

    if os.path.isabs(raw_target):
        git_dir = os.path.normpath(raw_target)
    else:
        git_dir = os.path.normpath(os.path.join(worktree, raw_target))

    try:
        gd_st = os.lstat(git_dir)
    except OSError as exc:
        return ("uncertain", "", None, f"linked gitdir inaccessible: {type(exc).__name__}")

    if stat.S_ISLNK(gd_st.st_mode) or not stat.S_ISDIR(gd_st.st_mode):
        return ("uncertain", "", None, "linked gitdir is not a real directory")

    # Linked worktrees have commondir, HEAD, and a gitdir back-pointer in their admin directory.
    commondir_file = os.path.join(git_dir, "commondir")
    head_file = os.path.join(git_dir, "HEAD")
    back_gitdir_file = os.path.join(git_dir, "gitdir")
    try:
        cd_st = os.lstat(commondir_file)
        hd_st = os.lstat(head_file)
        bg_st = os.lstat(back_gitdir_file)
    except OSError:
        return ("uncertain", "", None, "linked gitdir missing commondir, HEAD, or gitdir back-pointer")

    if (
        stat.S_ISLNK(cd_st.st_mode)
        or not stat.S_ISREG(cd_st.st_mode)
        or cd_st.st_size > MAX_GIT_FILE_BYTES
        or stat.S_ISLNK(hd_st.st_mode)
        or not stat.S_ISREG(hd_st.st_mode)
        or stat.S_ISLNK(bg_st.st_mode)
        or not stat.S_ISREG(bg_st.st_mode)
        or bg_st.st_size > MAX_GIT_FILE_BYTES
    ):
        return ("uncertain", "", None, "invalid linked gitdir metadata files")

    try:
        back_raw = Path(back_gitdir_file).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ("uncertain", "", None, "cannot read linked gitdir back-pointer")

    if not back_raw:
        return ("uncertain", "", None, "empty linked gitdir back-pointer")
    back_path = (
        os.path.normpath(back_raw)
        if os.path.isabs(back_raw)
        else os.path.normpath(os.path.join(git_dir, back_raw))
    )
    try:
        back_st = os.lstat(back_path)
    except OSError:
        return ("uncertain", "", None, "linked gitdir back-pointer target inaccessible")
    if (back_st.st_dev, back_st.st_ino) != (st.st_dev, st.st_ino):
        return ("uncertain", "", None, "linked gitdir back-pointer does not match worktree .git")

    try:
        cd_raw = Path(commondir_file).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ("uncertain", "", None, "cannot read linked commondir")

    if not cd_raw:
        return ("uncertain", "", None, "empty commondir")

    common_dir = (
        os.path.normpath(cd_raw)
        if os.path.isabs(cd_raw)
        else os.path.normpath(os.path.join(git_dir, cd_raw))
    )
    try:
        common_st = os.lstat(common_dir)
    except OSError:
        return ("uncertain", "", None, "linked common gitdir inaccessible")
    if stat.S_ISLNK(common_st.st_mode) or not stat.S_ISDIR(common_st.st_mode):
        return ("uncertain", "", None, "linked common gitdir is not a real directory")

    return ("linked", git_dir, common_dir, None)


def _check_git_locks_and_linked(
    worktree_kind: str, git_dir: str
) -> Tuple[bool, bool, bool, int]:
    """Check for git lockfiles, worktree lock, and registered linked worktrees."""
    has_git_lock = False
    for lock_name in ("index.lock", "HEAD.lock", "shallow.lock", "packed-refs.lock"):
        lock_path = os.path.join(git_dir, lock_name)
        try:
            os.lstat(lock_path)
            has_git_lock = True
            break
        except FileNotFoundError:
            pass
        except OSError:
            has_git_lock = True
            break

    worktree_locked = False
    if worktree_kind == "linked":
        locked_marker = os.path.join(git_dir, "locked")
        try:
            os.lstat(locked_marker)
            worktree_locked = True
        except FileNotFoundError:
            worktree_locked = False
        except OSError:
            worktree_locked = True

    linked_present = False
    linked_count = 0
    if worktree_kind == "standalone":
        wt_admin_dir = os.path.join(git_dir, "worktrees")
        try:
            st = os.lstat(wt_admin_dir)
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                with os.scandir(wt_admin_dir) as it:
                    for entry in it:
                        linked_count += 1
                linked_present = linked_count > 0
        except FileNotFoundError:
            linked_present = False
            linked_count = 0
        except OSError:
            # Conservative: unreadable worktrees admin dir treated as potentially referenced.
            linked_present = True
            linked_count = -1

    return has_git_lock, worktree_locked, linked_present, linked_count


def _resolve_commit_ref(worktree: str, git_dir: str, ref: str) -> Optional[str]:
    if not _SAFE_REF_RE.fullmatch(ref):
        return None
    rc, out = _run_git(
        worktree, git_dir, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", allow_nonzero=True
    )
    if rc != 0:
        return None
    sha = out.decode("ascii", errors="replace").strip()
    return sha if _SHA_RE.fullmatch(sha) else None


def _resolve_named_ref(worktree: str, git_dir: str, ref: str) -> Optional[str]:
    """Return canonical full ref name if ref resolves to a commit."""
    if not _SAFE_REF_RE.fullmatch(ref):
        return None
    candidates = [ref]
    if not ref.startswith("refs/"):
        candidates.extend([f"refs/heads/{ref}", f"refs/remotes/{ref}"])
    for cand in candidates:
        rc, out = _run_git(
            worktree,
            git_dir,
            "rev-parse",
            "--symbolic-full-name",
            "--verify",
            "--quiet",
            cand,
            allow_nonzero=True,
        )
        if rc == 0:
            full = out.decode("utf-8", errors="replace").strip()
            if full and _resolve_commit_ref(worktree, git_dir, full) is not None:
                return full
    # Fallback: raw commit hash or symbolic ref like @{upstream}
    if _resolve_commit_ref(worktree, git_dir, ref) is not None:
        return ref
    return None


def _rev_list_commits(
    worktree: str, git_dir: str, rev_range: str
) -> Tuple[int, List[str], bool]:
    _, count_out = _run_git(worktree, git_dir, "rev-list", "--count", rev_range)
    count = int(count_out.decode("ascii").strip())
    if count == 0:
        return 0, [], False
    _, list_out = _run_git(
        worktree,
        git_dir,
        "rev-list",
        f"--max-count={MAX_UNPUSHED_COMMITS_REPORTED}",
        rev_range,
    )
    commits = [
        line.strip()
        for line in list_out.decode("ascii").splitlines()
        if _SHA_RE.fullmatch(line.strip())
    ]
    return count, commits, count > len(commits)


def _detect_default_remote_base(worktree: str, git_dir: str) -> Optional[str]:
    # Prefer refs/remotes/origin/HEAD if present, then origin/main, origin/master.
    rc, out = _run_git(
        worktree,
        git_dir,
        "symbolic-ref",
        "--quiet",
        "refs/remotes/origin/HEAD",
        allow_nonzero=True,
    )
    if rc == 0:
        ref = out.decode("utf-8", errors="replace").strip()
        if ref and _resolve_commit_ref(worktree, git_dir, ref) is not None:
            return ref

    for cand in ("refs/remotes/origin/main", "refs/remotes/origin/master"):
        if _resolve_commit_ref(worktree, git_dir, cand) is not None:
            return cand
    return None


def check_paths_ignored(worktree: str, git_dir: str, relpaths: Sequence[str]) -> FrozenSet[str]:
    """Strictly read-only check of which relative paths match Git ignore rules."""
    if not relpaths:
        return frozenset()
    payload = ("\0".join(relpaths) + "\0").encode("utf-8")
    rc, out = _run_git(
        worktree,
        git_dir,
        "check-ignore",
        "--stdin",
        "-z",
        stdin_bytes=payload,
        allow_nonzero=True,
    )
    # git check-ignore exits 0 when any path is ignored, 1 when none are ignored, 128 on error.
    if rc not in (0, 1):
        raise ValueError(f"git check-ignore failed with code {rc}")
    if not out:
        return frozenset()
    return frozenset(p for p in out.decode("utf-8", errors="surrogateescape").split("\0") if p)


def inspect_git_worktree(worktree: str, *, base_ref: Optional[str] = None) -> GitObservation:
    """Observe Git state of one worktree read-only without mutating metadata."""
    worktree_kind, git_dir, _common_dir, err = _resolve_git_metadata(worktree)
    if err is not None:
        status = "not_git" if worktree_kind == "not_git" else (
            "symlink_refused" if worktree_kind == "symlink_refused" else "uncertain"
        )
        return _uncertain_observation(status=status, worktree_kind=worktree_kind, error=err)

    has_git_lock, worktree_locked, linked_present, linked_count = _check_git_locks_and_linked(
        worktree_kind, git_dir
    )

    try:
        head_commit = _resolve_commit_ref(worktree, git_dir, "HEAD")
        if head_commit is None:
            return _uncertain_observation(
                worktree_kind=worktree_kind, error="HEAD does not resolve to a commit"
            )

        rc_sym, sym_out = _run_git(
            worktree, git_dir, "symbolic-ref", "--quiet", "--short", "HEAD", allow_nonzero=True
        )
        if rc_sym == 0:
            branch: Optional[str] = sym_out.decode("utf-8", errors="replace").strip() or None
            detached_head = False
        else:
            branch = None
            detached_head = True

        # Working tree / index cleanliness
        _, status_out = _run_git(
            worktree,
            git_dir,
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--ignore-submodules=none",
            "--untracked-files=all",
        )
        if status_out and not status_out.endswith(b"\0"):
            return _uncertain_observation(
                worktree_kind=worktree_kind, error="malformed git status output"
            )
        dirty_paths: List[str] = []
        for entry in status_out.decode("utf-8", errors="surrogateescape").split("\0"):
            if not entry:
                continue
            if len(entry) < 4 or entry[2] != " ":
                return _uncertain_observation(
                    worktree_kind=worktree_kind, error="unexpected git status entry"
                )
            dirty_paths.append(entry[3:])
        dirty = len(dirty_paths) > 0

        # Tracked files in index
        _, ls_tracked = _run_git(worktree, git_dir, "ls-files", "-z")
        tracked_files = frozenset(
            p for p in ls_tracked.decode("utf-8", errors="surrogateescape").split("\0") if p
        )

        # Ignored untracked files
        _, ls_ignored = _run_git(
            worktree, git_dir, "ls-files", "--others", "--ignored", "--exclude-standard", "-z"
        )
        ignored_files = frozenset(
            p for p in ls_ignored.decode("utf-8", errors="surrogateescape").split("\0") if p
        )

        # Stash check
        rc_stash, _ = _run_git(
            worktree, git_dir, "rev-parse", "--verify", "--quiet", "refs/stash", allow_nonzero=True
        )
        has_stash = rc_stash == 0

        # Upstream & base reference checks
        upstream_ref: Optional[str] = None
        if not detached_head:
            rc_up, up_out = _run_git(
                worktree,
                git_dir,
                "rev-parse",
                "--symbolic-full-name",
                "--quiet",
                "@{upstream}",
                allow_nonzero=True,
            )
            if rc_up == 0:
                cand = up_out.decode("utf-8", errors="replace").strip()
                if cand and _resolve_commit_ref(worktree, git_dir, cand) is not None:
                    upstream_ref = cand

        resolved_base: Optional[str] = None
        if base_ref is not None:
            resolved_base = _resolve_named_ref(worktree, git_dir, base_ref)
        else:
            resolved_base = _detect_default_remote_base(worktree, git_dir)

        # Evaluate landed_in_base
        if resolved_base is not None:
            ahead_count, ahead_commits, ahead_trunc = _rev_list_commits(
                worktree, git_dir, f"{resolved_base}..HEAD"
            )
            landed_in_base: Dict[str, Any] = {
                "status": "landed" if ahead_count == 0 else "not_landed",
                "base_ref": resolved_base,
                "commits_ahead_of_base": ahead_count,
            }
        else:
            ahead_count, ahead_commits, ahead_trunc = None, [], False
            landed_in_base = {
                "status": "missing_reference",
                "base_ref": base_ref,
                "commits_ahead_of_base": None,
            }

        # Evaluate unpushed commits
        if upstream_ref is not None:
            up_count, up_commits, up_trunc = _rev_list_commits(
                worktree, git_dir, f"{upstream_ref}..HEAD"
            )
            if up_count == 0:
                unpushed: Dict[str, Any] = {
                    "status": "verified_none",
                    "count": 0,
                    "reference": upstream_ref,
                    "commits": [],
                    "truncated": False,
                }
            elif resolved_base is not None and ahead_count == 0:
                # HEAD is already landed in resolved_base even if tracking branch is stale.
                unpushed = {
                    "status": "verified_none",
                    "count": 0,
                    "reference": resolved_base,
                    "commits": [],
                    "truncated": False,
                }
            else:
                unpushed = {
                    "status": "verified_present",
                    "count": up_count,
                    "reference": upstream_ref,
                    "commits": up_commits,
                    "truncated": up_trunc,
                }
        elif resolved_base is not None and ahead_count is not None:
            unpushed = {
                "status": "verified_none" if ahead_count == 0 else "verified_present",
                "count": ahead_count,
                "reference": resolved_base,
                "commits": ahead_commits,
                "truncated": ahead_trunc,
            }
        else:
            # Check if any remote-tracking ref exists at all
            _, rem_out = _run_git(
                worktree, git_dir, "for-each-ref", "--format=%(refname)", "refs/remotes/"
            )
            remote_refs = [
                r.strip() for r in rem_out.decode("utf-8", errors="replace").splitlines() if r.strip()
            ]
            if remote_refs:
                # Check if HEAD is reachable from any remote ref.
                _, unpushed_out = _run_git(
                    worktree,
                    git_dir,
                    "rev-list",
                    "--count",
                    "HEAD",
                    "--not",
                    "--remotes",
                )
                rem_count = int(unpushed_out.decode("ascii").strip())
                rem_commits: List[str] = []
                if rem_count > 0:
                    _, rc_list = _run_git(
                        worktree,
                        git_dir,
                        "rev-list",
                        f"--max-count={MAX_UNPUSHED_COMMITS_REPORTED}",
                        "HEAD",
                        "--not",
                        "--remotes",
                    )
                    rem_commits = [
                        line.strip()
                        for line in rc_list.decode("ascii").splitlines()
                        if _SHA_RE.fullmatch(line.strip())
                    ]
                unpushed = {
                    "status": "verified_none" if rem_count == 0 else "verified_present",
                    "count": rem_count,
                    "reference": "refs/remotes/*",
                    "commits": rem_commits,
                    "truncated": rem_count > len(rem_commits),
                }
            else:
                unpushed = {
                    "status": "missing_reference",
                    "count": None,
                    "reference": None,
                    "commits": [],
                    "truncated": False,
                }

        # For standalone worktrees, check if any other local branch has unpushed commits.
        other_unpushed: List[str] = []
        if worktree_kind == "standalone":
            _, branches_out = _run_git(
                worktree, git_dir, "for-each-ref", "--format=%(refname:short)", "refs/heads/"
            )
            local_branches = [
                b.strip()
                for b in branches_out.decode("utf-8", errors="replace").splitlines()
                if b.strip()
            ]
            for local_b in local_branches:
                if local_b == branch:
                    continue
                if resolved_base is not None:
                    c, _, _ = _rev_list_commits(
                        worktree, git_dir, f"{resolved_base}..refs/heads/{local_b}"
                    )
                    if c > 0:
                        # Also check if pushed to a remote ref
                        _, r_cnt = _run_git(
                            worktree,
                            git_dir,
                            "rev-list",
                            "--count",
                            f"refs/heads/{local_b}",
                            "--not",
                            "--remotes",
                        )
                        if int(r_cnt.decode("ascii").strip()) > 0:
                            other_unpushed.append(local_b)
                else:
                    _, r_cnt = _run_git(
                        worktree,
                        git_dir,
                        "rev-list",
                        "--count",
                        f"refs/heads/{local_b}",
                        "--not",
                        "--remotes",
                    )
                    if int(r_cnt.decode("ascii").strip()) > 0:
                        other_unpushed.append(local_b)

        return GitObservation(
            status="ok",
            worktree_kind=worktree_kind,
            head_commit=head_commit,
            branch=branch,
            detached_head=detached_head,
            dirty=dirty,
            dirty_paths=tuple(sorted(dirty_paths)),
            has_stash=has_stash,
            has_git_lock=has_git_lock,
            worktree_locked=worktree_locked,
            linked_worktrees_present=linked_present,
            linked_worktree_count=linked_count,
            unpushed=unpushed,
            landed_in_base=landed_in_base,
            other_local_branches_unpushed=tuple(sorted(other_unpushed)),
            tracked_files=tracked_files,
            ignored_files=ignored_files,
            git_dir_resolved=git_dir,
        )
    except (ValueError, OSError) as exc:
        return _uncertain_observation(
            worktree_kind=worktree_kind, error=f"git inspection error: {exc}"
        )
