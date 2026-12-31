"""Strictly read-only Git inspection for standalone and linked worktrees."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from .path_safety import open_directory, open_path_nofollow, read_file_nofollow

SYSTEM_PATH = "/usr/bin:/bin:/usr/local/bin"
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


def _git_binary() -> str:
    # Resolve before setting cwd and never search the checkout or inherited PATH.
    binary = shutil.which("git", path=SYSTEM_PATH)
    if not binary or not os.path.isabs(binary):
        raise ValueError("system Git is unavailable")
    return binary


def _git_env() -> Dict[str, str]:
    return {
        "PATH": SYSTEM_PATH,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ATTR_NOSYSTEM": "1",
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
        _git_binary(),
        f"--git-dir={git_dir}",
        f"--work-tree={worktree}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.pager=cat",
        "-c",
        "core.untrackedCache=false",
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

    if _err and proc.returncode == 0:
        raise ValueError("Git reported an incomplete or ambiguous result")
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
        with open_directory(worktree) as fd:
            st = os.stat(".git", dir_fd=fd, follow_symlinks=False)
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

    raw = read_file_nofollow(dot_git, MAX_GIT_FILE_BYTES).decode("utf-8").rstrip("\n")
    if not raw.startswith("gitdir: ") or "\n" in raw:
        raise ValueError("invalid worktree pointer")
    git_dir = raw[len("gitdir: "):]
    if not os.path.isabs(git_dir) or git_dir != os.path.normpath(git_dir):
        raise ValueError("expected a canonical absolute linked admin path")
    admin = os.path.dirname(git_dir)
    common = os.path.dirname(admin)
    if os.path.basename(admin) != "worktrees" or os.path.basename(common) != ".git":
        raise ValueError("unsupported linked worktree layout")
    back = read_file_nofollow(os.path.join(git_dir, "gitdir"), MAX_GIT_FILE_BYTES)
    relative = read_file_nofollow(os.path.join(git_dir, "commondir"), MAX_GIT_FILE_BYTES)
    if back.rstrip(b"\n") != os.fsencode(dot_git) or relative.rstrip(b"\n") != b"../..":
        raise ValueError("mismatched linked worktree metadata")
    return ("linked", git_dir, common, None)


def _validate_config(path: str) -> None:
    # Parse config outside the repository with includes disabled, before starting
    # any Git operation that would trust includes, filters or external paths.
    content = read_file_nofollow(path, 1024 * 1024)
    result = subprocess.run(
        [_git_binary(), "config", "--no-includes", "--file", "-", "--name-only", "-z", "--list"],
        cwd="/", env=_git_env(), input=content, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=GIT_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise ValueError("unreadable Git configuration")
    allowed = {
        b"core.repositoryformatversion", b"core.filemode", b"core.bare",
        b"core.logallrefupdates", b"core.ignorecase", b"core.autocrlf",
        b"core.symlinks", b"core.precomposeunicode", b"extensions.objectformat",
        b"user.name", b"user.email",
    }
    for key in result.stdout.lower().split(b"\0"):
        if not key or key in allowed:
            continue
        if key.startswith(b"remote.") and key.endswith((b".url", b".fetch", b".pushurl")):
            continue
        if key.startswith(b"branch.") and key.endswith((b".remote", b".merge", b".rebase")):
            continue
        raise ValueError("unsupported Git configuration")


def _validate_metadata(common: str, mounts: Set[str]) -> bool:
    """Refuse redirection via Git admin paths. Return whether any lock is present."""
    locked = False
    stack = [common]
    while stack:
        current = stack.pop()
        if current in mounts:
            raise ValueError("mounted Git metadata")
        with open_directory(current) as fd:
            for name in os.listdir(fd):
                path = os.path.join(current, name)
                rel = os.path.relpath(path, common)
                if path in mounts or rel in {
                    "commondir", "objects/info/alternates", "objects/info/http-alternates",
                    "info/grafts", "shallow", "config.worktree",
                } or name.endswith(".promisor") or name.startswith("sharedindex."):
                    raise ValueError("unsupported Git metadata")
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    stack.append(path)
                elif not stat.S_ISREG(mode):
                    raise ValueError("unsafe Git metadata entry")
                if name.endswith(".lock") or name in {
                    "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START",
                    "rebase-merge", "rebase-apply", "sequencer",
                }:
                    locked = True
    _validate_config(os.path.join(common, "config"))
    return locked


def _matches_blob(path: str, mode: bytes, oid: bytes) -> bool:
    """Compare regular tracked bytes directly, independent of Git stat caches and filters."""
    try:
        fd = open_path_nofollow(path, expect_dir=False)
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or bool(st.st_mode & 0o100) != (mode == b"100755"):
            return False
        digest = hashlib.new("sha1" if len(oid) == 40 else "sha256", usedforsecurity=False)
        digest.update(b"blob %d\0" % st.st_size)
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest().encode() == oid
    finally:
        os.close(fd)


def _check_git_locks_and_linked(
    worktree_kind: str, git_dir: str
) -> Tuple[bool, bool, int]:
    """Check for git lockfiles, worktree lock, and registered linked worktrees."""
    with open_directory(git_dir) as fd:
        names = os.listdir(fd)
    worktree_locked = worktree_kind == "linked" and "locked" in names
    linked_count = 0
    if worktree_kind == "standalone" and "worktrees" in names:
        with open_directory(os.path.join(git_dir, "worktrees")) as fd:
            linked_count = len(os.listdir(fd))
    linked_present = linked_count > 0
    return worktree_locked, linked_present, linked_count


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
    """Use remote-tracking refs only. A local HEAD cannot establish publication."""
    full = ref if ref.startswith("refs/") else f"refs/remotes/{ref}"
    if not full.startswith("refs/remotes/") or not _SAFE_REF_RE.fullmatch(full):
        return None
    if ".." in full or "@{" in full or _resolve_commit_ref(worktree, git_dir, full) is None:
        return None
    return full


def _rev_list_commits(
    worktree: str, git_dir: str, *rev_range: str
) -> Tuple[int, List[str], bool]:
    _, count_out = _run_git(worktree, git_dir, "rev-list", "--count", *rev_range)
    count = int(count_out.decode("ascii").strip())
    if count == 0:
        return 0, [], False
    _, list_out = _run_git(
        worktree,
        git_dir,
        "rev-list",
        f"--max-count={MAX_UNPUSHED_COMMITS_REPORTED}",
        *rev_range,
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
        if ref.startswith("refs/remotes/") and _resolve_commit_ref(worktree, git_dir, ref) is not None:
            return ref

    for cand in ("refs/remotes/origin/main", "refs/remotes/origin/master"):
        if _resolve_commit_ref(worktree, git_dir, cand) is not None:
            return cand
    return None


def check_paths_ignored(worktree: str, git_dir: str, relpaths: Sequence[str]) -> FrozenSet[str]:
    """Strictly read-only check of which relative paths match Git ignore rules."""
    if not relpaths:
        return frozenset()
    payload = ("\0".join(relpaths) + "\0").encode("utf-8", errors="surrogateescape")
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


def inspect_git_worktree(
    worktree: str, *, base_ref: Optional[str], unsafe: bool, mounts: Optional[Set[str]]
) -> GitObservation:
    """Observe Git state of one pre-scanned worktree without mutating metadata."""
    worktree_kind = "uncertain"
    try:
        if unsafe or mounts is None:
            if mounts is not None and os.path.join(worktree, ".git") not in mounts:
                with open_directory(worktree) as fd:
                    mode = os.stat(".git", dir_fd=fd, follow_symlinks=False).st_mode
                    if stat.S_ISLNK(mode):
                        return _uncertain_observation(status="symlink_refused",
                            worktree_kind="symlink_refused", error="symlinked .git")
            raise ValueError("unsafe or incomplete worktree traversal")
        worktree_kind, git_dir, common, err = _resolve_git_metadata(worktree)
        if err or not common:
            return _uncertain_observation(status=worktree_kind, worktree_kind=worktree_kind,
                                          error=err or "missing common directory")
        has_git_lock = _validate_metadata(common, mounts)
        worktree_locked, linked_present, linked_count = _check_git_locks_and_linked(
            worktree_kind, git_dir
        )
        head_commit = _resolve_commit_ref(worktree, git_dir, "HEAD")
        if head_commit is None:
            return _uncertain_observation(
                worktree_kind=worktree_kind, error="HEAD does not resolve to a commit"
            )

        rc_sym, sym_out = _run_git(
            worktree, git_dir, "symbolic-ref", "--quiet", "--short", "HEAD", allow_nonzero=True
        )
        if rc_sym not in (0, 1):
            raise ValueError("cannot verify HEAD")
        if rc_sym == 0:
            branch: Optional[str] = sym_out.decode("utf-8", errors="replace").strip() or None
            detached_head = False
        else:
            branch = None
            detached_head = True

        # Compare the index to HEAD, then read each tracked file without following
        # links. This also catches edits hidden by skip-worktree or assume-unchanged.
        _, staged = _run_git(worktree, git_dir, "diff-index", "--cached", "--name-only",
                             "--no-ext-diff", "--no-renames", "-z", "HEAD", "--")
        _, untracked = _run_git(worktree, git_dir, "ls-files", "--others",
                                "--exclude-standard", "-z")
        dirty_paths = {os.fsdecode(p) for p in (staged + untracked).split(b"\0") if p}
        _, index = _run_git(worktree, git_dir, "ls-files", "--stage", "-z")
        tracked = set()
        for entry in index.split(b"\0"):
            if not entry:
                continue
            info, raw_path = entry.split(b"\t", 1)
            mode, oid, stage = info.split()
            rel = os.fsdecode(raw_path)
            if os.path.isabs(rel) or ".." in rel.split("/"):
                raise ValueError("invalid tracked path")
            tracked.add(rel)
            if stage != b"0" or mode not in (b"100644", b"100755") or not _matches_blob(
                os.path.join(worktree, rel), mode, oid
            ):
                dirty_paths.add(rel)
        tracked_files = frozenset(tracked)
        dirty = bool(dirty_paths)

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

        if rc_stash not in (0, 1):
            raise ValueError("cannot verify stash")
        resolved_base: Optional[str] = None
        if base_ref is not None:
            resolved_base = _resolve_named_ref(worktree, git_dir, base_ref)
        else:
            resolved_base = _detect_default_remote_base(worktree, git_dir)

        # Evaluate landed_in_base
        if resolved_base is not None:
            ahead_count, _, _ = _rev_list_commits(
                worktree, git_dir, f"{resolved_base}..HEAD"
            )
            landed_in_base: Dict[str, Any] = {
                "status": "landed" if ahead_count == 0 else "not_landed",
                "base_ref": resolved_base,
                "commits_ahead_of_base": ahead_count,
            }
        else:
            landed_in_base = {
                "status": "missing_reference",
                "base_ref": base_ref,
                "commits_ahead_of_base": None,
            }

        # Remote-tracking history is the only offline evidence of a push.
        _, refs = _run_git(worktree, git_dir, "for-each-ref", "--format=%(refname) %(symref)",
                           "refs/remotes/")
        for line in refs.splitlines():
            _, _, target = line.partition(b" ")
            if target and not target.startswith(b"refs/remotes/"):
                raise ValueError("remote-tracking reference redirects outside refs/remotes")
        unpushed = {"status": "missing_reference", "count": None, "reference": None,
                    "commits": [], "truncated": False}
        other_unpushed: List[str] = []
        if refs:
            count, commits, truncated = _rev_list_commits(worktree, git_dir, "HEAD",
                                                           "--not", "--remotes")
            unpushed = {
                "status": "verified_present" if count else "verified_none",
                "count": count, "reference": "refs/remotes/*", "commits": commits,
                "truncated": truncated,
            }
            _, branches = _run_git(worktree, git_dir, "for-each-ref",
                                   "--format=%(refname)", "refs/heads/")
            for local in os.fsdecode(branches).splitlines():
                name = local[len("refs/heads/"):]
                if name == branch:
                    continue
                _, out = _run_git(worktree, git_dir, "rev-list", "--max-count=1",
                                  local, "--not", "--remotes")
                if out:
                    other_unpushed.append(name)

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
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        return _uncertain_observation(
            worktree_kind=worktree_kind, error=f"git inspection error: {exc}"
        )
