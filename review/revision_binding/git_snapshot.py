"""Read-only Git revision and candidate-tree inspection without mutating the source repo."""

import os
from pathlib import Path
import re
import subprocess
import tempfile

from .inputs import normalize_generated_inputs

OID_LENGTHS = {"sha1": 40, "sha256": 64}
MAX_CHANGED_PATHS = 2048
GIT_TIMEOUT_SECONDS = 30


class GitUnavailable(Exception):
    """Raised when required Git data is unavailable or unusable (missing_data)."""

    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def valid_oid(value, object_format="sha1"):
    length = OID_LENGTHS.get(object_format, 40)
    return isinstance(value, str) and bool(re.fullmatch(rf"[0-9a-f]{{{length}}}", value))


def _sanitized_env(home, scratch_objects=None):
    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "TMPDIR": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    if scratch_objects is not None:
        env["GIT_OBJECT_DIRECTORY"] = str(scratch_objects)
    return env


def _run_git(repo, env, *args, check=True):
    command = [
        "git",
        "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.fsmonitor=false",
        "-c", "maintenance.auto=false",
        *args,
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitUnavailable("git_timeout", "git command timed out") from exc
    except OSError as exc:
        raise GitUnavailable("git_unavailable", "git executable or repository unavailable") from exc
    if check and completed.returncode != 0:
        raise GitUnavailable("git_command_failed", f"git {args[0]} failed")
    return completed


def _parse_z_paths(data):
    if not data:
        return []
    if not data.endswith(b"\x00"):
        raise GitUnavailable("unexpected_git_output", "expected NUL-terminated path output")
    paths = []
    for raw in data[:-1].split(b"\x00"):
        if not raw:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GitUnavailable("non_utf8_path", "repository contains non-UTF-8 path") from exc
        paths.append(text)
    if len(paths) > MAX_CHANGED_PATHS:
        raise GitUnavailable("diff_too_large", "changed path count exceeds observation cap")
    return sorted(set(paths))


class ReadOnlyGitContext:
    """Isolated read-only Git context using a scratch object dir with alternates."""

    def __init__(self, repo):
        self.repo = Path(repo)
        self._tmpdir = None
        self.env = None
        self.object_format = "sha1"

    def __enter__(self):
        if not self.repo.exists() or not self.repo.is_dir():
            raise GitUnavailable("repository_unavailable", "repository directory does not exist")
        if self.repo.is_symlink():
            raise GitUnavailable("repository_symlink", "repository path must not be a symlink")
        if (self.repo / ".git").is_symlink():
            raise GitUnavailable("gitdir_symlink", "repository .git entry must not be a symlink")
        self._tmpdir = tempfile.TemporaryDirectory()
        try:
            root = Path(self._tmpdir.name)
            base_env = _sanitized_env(root)

            inside = _run_git(self.repo, base_env, "rev-parse", "--is-inside-work-tree", check=False)
            bare = _run_git(self.repo, base_env, "rev-parse", "--is-bare-repository", check=False)
            if inside.returncode != 0 and bare.returncode != 0:
                raise GitUnavailable("not_a_git_repository", "target path is not a Git repository")
            if inside.stdout.strip() != b"true" and bare.stdout.strip() != b"true":
                raise GitUnavailable("not_a_git_repository", "target path is not a Git repository")

            shallow = _run_git(self.repo, base_env, "rev-parse", "--is-shallow-repository")
            if shallow.stdout.strip() != b"false":
                raise GitUnavailable("shallow_repository", "shallow repositories cannot establish full history")

            partial = _run_git(
                self.repo,
                base_env,
                "config",
                "--get-regexp",
                r"^(extensions\.partialclone|remote\..*\.promisor)$",
                check=False,
            )
            if partial.returncode == 0 and partial.stdout.strip():
                raise GitUnavailable("partial_repository", "partial or promisor repositories are unsupported")

            fmt = _run_git(self.repo, base_env, "rev-parse", "--show-object-format").stdout.decode("ascii").strip()
            if fmt not in OID_LENGTHS:
                raise GitUnavailable("unsupported_object_format", f"unsupported object format: {fmt}")
            self.object_format = fmt

            obj_path_out = _run_git(
                self.repo, base_env, "rev-parse", "--path-format=absolute", "--git-path", "objects"
            ).stdout.decode("utf-8", errors="surrogateescape").strip()
            source_objects = Path(obj_path_out)
            if not source_objects.is_dir():
                raise GitUnavailable("objects_unavailable", "source Git object directory not found")

            scratch_objects = root / "scratch_objects"
            (scratch_objects / "info").mkdir(parents=True)
            # Alternates let merge-tree write synthetic merge trees only into scratch_objects.
            (scratch_objects / "info" / "alternates").write_text(
                str(source_objects) + "\n", encoding="utf-8"
            )
            self.env = _sanitized_env(root, scratch_objects=scratch_objects)
            return self
        except Exception:
            self._tmpdir.cleanup()
            self._tmpdir = None
            raise

    def __exit__(self, exc_type, exc, tb):
        if self._tmpdir is not None:
            self._tmpdir.cleanup()
            self._tmpdir = None

    def resolve_commit(self, rev):
        if not isinstance(rev, str) or not rev.strip() or rev.startswith("-"):
            raise GitUnavailable("invalid_revision", f"invalid revision reference: {rev!r}")
        res = _run_git(
            self.repo,
            self.env,
            "rev-parse",
            "--verify",
            "--end-of-options",
            rev + "^{commit}",
            check=False,
        )
        if res.returncode != 0:
            raise GitUnavailable("missing_revision", f"revision could not be resolved to a commit: {rev}")
        oid = res.stdout.decode("ascii", errors="replace").strip()
        if not valid_oid(oid, self.object_format):
            raise GitUnavailable("invalid_oid", "resolved commit OID has unexpected format")
        return oid

    def commit_exists(self, oid):
        if not valid_oid(oid, self.object_format):
            return False
        res = _run_git(self.repo, self.env, "cat-file", "-t", "--end-of-options", oid, check=False)
        return res.returncode == 0 and res.stdout.strip() == b"commit"

    def tree_exists(self, oid):
        if not valid_oid(oid, self.object_format):
            return False
        res = _run_git(self.repo, self.env, "cat-file", "-t", "--end-of-options", oid, check=False)
        return res.returncode == 0 and res.stdout.strip() == b"tree"

    def tree_of(self, commit_oid):
        res = _run_git(self.repo, self.env, "rev-parse", "--verify", commit_oid + "^{tree}")
        oid = res.stdout.decode("ascii").strip()
        if not valid_oid(oid, self.object_format):
            raise GitUnavailable("invalid_tree_oid", "resolved tree OID has unexpected format")
        return oid

    def is_ancestor(self, ancestor_oid, descendant_oid):
        res = _run_git(
            self.repo, self.env, "merge-base", "--is-ancestor", ancestor_oid, descendant_oid, check=False
        )
        if res.returncode == 0:
            return True
        if res.returncode == 1:
            return False
        raise GitUnavailable("ancestry_unavailable", "could not determine commit ancestry")

    def merge_bases(self, base_oid, head_oid):
        res = _run_git(self.repo, self.env, "merge-base", "--all", base_oid, head_oid, check=False)
        if res.returncode == 1:
            return []
        if res.returncode != 0:
            raise GitUnavailable("merge_base_unavailable", "could not compute merge base")
        bases = [line.strip() for line in res.stdout.decode("ascii").splitlines() if line.strip()]
        return sorted(bases)

    def merge_tree(self, base_oid, head_oid):
        """Compute clean merge candidate tree without touching the source repo.

        Returns (status, tree_oid_or_None, conflicted_paths).
        Status is 'ok', 'conflict', or raises GitUnavailable (e.g. unrelated histories).
        """
        res = _run_git(
            self.repo,
            self.env,
            "merge-tree",
            "--write-tree",
            "--no-messages",
            "--name-only",
            "-z",
            base_oid,
            head_oid,
            check=False,
        )
        if res.returncode == 0:
            parts = res.stdout.split(b"\x00")
            tree_oid = parts[0].decode("ascii", errors="replace").strip()
            if not valid_oid(tree_oid, self.object_format):
                raise GitUnavailable("unexpected_merge_tree", "merge-tree did not return a valid tree OID")
            return "ok", tree_oid, []
        if res.returncode == 1:
            # Output format with -z --name-only --no-messages:
            # <tree_oid>\0<path1>\0<path2>\0\0
            parts = res.stdout.split(b"\x00")
            conflicted = []
            for raw in parts[1:]:
                if not raw:
                    break
                try:
                    conflicted.append(raw.decode("utf-8"))
                except UnicodeDecodeError:
                    conflicted.append("<non-utf8-path>")
            return "conflict", None, sorted(set(conflicted))
        stderr_lower = res.stderr.decode("utf-8", errors="replace").lower()
        if "unrelated histories" in stderr_lower:
            raise GitUnavailable("unrelated_histories", "base and head do not share a common history")
        raise GitUnavailable("merge_tree_failed", "git merge-tree could not compute candidate tree")

    def diff_tree_paths(self, tree_a, tree_b):
        if tree_a == tree_b:
            return []
        res = _run_git(
            self.repo,
            self.env,
            "diff-tree",
            "-r",
            "--no-renames",
            "--name-only",
            "-z",
            tree_a,
            tree_b,
        )
        return _parse_z_paths(res.stdout)

    def classify_commit_change(self, old_oid, current_oid):
        if old_oid == current_oid:
            return "unchanged", True
        if not self.commit_exists(old_oid):
            return "reviewed_commit_unavailable", False
        if self.is_ancestor(old_oid, current_oid):
            return "fast_forward", True
        if self.is_ancestor(current_oid, old_oid):
            return "rewound", True
        return "rewritten_or_diverged", True

    def inspect_target(self, base_ref, head_ref, *, access_boundary=None, generated_inputs=None):
        norm_inputs = normalize_generated_inputs(generated_inputs, allow_scope=True)
        base_oid = self.resolve_commit(base_ref)
        head_oid = self.resolve_commit(head_ref)
        base_tree = self.tree_of(base_oid)
        head_tree = self.tree_of(head_oid)
        bases = self.merge_bases(base_oid, head_oid)
        if not bases:
            raise GitUnavailable("unrelated_histories", "base and head do not share a common history")
        merge_status, candidate_tree, conflicted_paths = self.merge_tree(base_oid, head_oid)
        changed_paths = (
            self.diff_tree_paths(base_tree, candidate_tree)
            if merge_status == "ok" and candidate_tree is not None
            else None
        )
        return {
            "git_status": merge_status,
            "object_format": self.object_format,
            "access_boundary": access_boundary,
            "base": base_oid,
            "head": head_oid,
            "base_tree": base_tree,
            "head_tree": head_tree,
            "merge_bases": bases,
            "candidate_tree": candidate_tree,
            "conflicted_paths": conflicted_paths,
            "changed_paths": changed_paths,
            "generated_inputs": norm_inputs,
        }


def capture_target(repo, base_ref, head_ref, *, access_boundary=None, generated_inputs=None):
    """Inspect a local Git repo read-only and return the exact current target binding."""
    try:
        with ReadOnlyGitContext(repo) as ctx:
            return ctx.inspect_target(
                base_ref,
                head_ref,
                access_boundary=access_boundary,
                generated_inputs=generated_inputs,
            )
    except GitUnavailable as exc:
        return {
            "git_status": "missing_data",
            "reason": exc.code,
            "detail": exc.detail,
            "object_format": None,
            "access_boundary": access_boundary,
            "base": None,
            "head": None,
            "base_tree": None,
            "head_tree": None,
            "merge_bases": [],
            "candidate_tree": None,
            "conflicted_paths": [],
            "changed_paths": None,
            "generated_inputs": normalize_generated_inputs(generated_inputs, allow_scope=True),
        }
