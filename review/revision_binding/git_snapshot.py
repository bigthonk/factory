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
SHORT_REF_PREFIXES = ("refs/heads/", "refs/tags/", "refs/remotes/", "refs/")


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


def _run_git(cwd, env, *args, check=True, git_dir=None):
    command = ["git"]
    if git_dir is not None:
        command.append("--git-dir=" + str(git_dir))
    command.extend([
        "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.fsmonitor=false",
        "-c", "maintenance.auto=false",
        *args,
    ])
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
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
        self._scratch_root = None
        self._git_dir = None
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
            self._scratch_root = root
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

            # Reject custom merge drivers so git merge-tree cannot invoke external repo commands.
            drivers = _run_git(
                self.repo,
                base_env,
                "config",
                "--get-regexp",
                r"^merge\..*\.driver$",
                check=False,
            )
            if drivers.returncode == 0 and drivers.stdout.strip():
                raise GitUnavailable(
                    "unsupported_merge_driver",
                    "repositories with custom merge drivers are unsupported",
                )

            fmt = _run_git(self.repo, base_env, "rev-parse", "--show-object-format").stdout.decode("ascii").strip()
            if fmt not in OID_LENGTHS:
                raise GitUnavailable("unsupported_object_format", f"unsupported object format: {fmt}")
            self.object_format = fmt

            git_dir_out = _run_git(
                self.repo, base_env, "rev-parse", "--path-format=absolute", "--git-dir"
            ).stdout.decode("utf-8", errors="surrogateescape").strip()
            self._git_dir = Path(git_dir_out)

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

    def _git(self, *args, check=True):
        # Execute object/ref commands from scratch_root using explicit --git-dir so
        # no command ever runs with cwd inside the source working tree.
        return _run_git(self._scratch_root, self.env, *args, check=check, git_dir=self._git_dir)

    def _exact_ref_oid(self, full_ref):
        res = self._git("show-ref", "--verify", "--hash", "--", full_ref, check=False)
        if res.returncode != 0:
            return None
        oid = res.stdout.decode("ascii", errors="replace").strip()
        return oid if valid_oid(oid, self.object_format) else None

    def _peel_commit(self, oid, label):
        res = self._git("rev-parse", "--verify", "--end-of-options", oid + "^{commit}", check=False)
        if res.returncode != 0:
            raise GitUnavailable("missing_revision", f"revision does not resolve to a commit: {label}")
        peeled = res.stdout.decode("ascii", errors="replace").strip()
        if not valid_oid(peeled, self.object_format):
            raise GitUnavailable("invalid_oid", "resolved commit OID has unexpected format")
        return peeled

    def _matching_short_refs(self, short_name):
        candidates = [
            f"refs/heads/{short_name}",
            f"refs/tags/{short_name}",
            f"refs/remotes/{short_name}",
            f"refs/remotes/{short_name}/HEAD",
            f"refs/{short_name}",
        ]
        found = []
        seen = set()
        for ref in candidates:
            if ref in seen:
                continue
            seen.add(ref)
            oid = self._exact_ref_oid(ref)
            if oid is not None:
                found.append((ref, oid))
        return found

    def resolve_commit(self, rev):
        """Resolve an unambiguous commit OID, HEAD, full ref (refs/...), or unique short ref."""
        if (
            not isinstance(rev, str)
            or not rev
            or rev != rev.strip()
            or rev.startswith("-")
            or any(ch in rev for ch in ("\x00", " ", "\t", "\n", "\r", "~", "^", ":", "@{", ".."))
        ):
            raise GitUnavailable("invalid_revision", f"invalid revision reference: {rev!r}")

        # 1. Exact full commit OID (reject if a ref also shares the exact hex name).
        if valid_oid(rev, self.object_format):
            if self._matching_short_refs(rev):
                raise GitUnavailable(
                    "ambiguous_revision",
                    f"revision {rev} collides with a Git ref name",
                )
            if not self.commit_exists(rev):
                raise GitUnavailable("missing_revision", f"commit object not found: {rev}")
            return rev

        # 2. Exact HEAD (reject if a branch/tag named HEAD also exists).
        if rev == "HEAD":
            if self._matching_short_refs("HEAD"):
                raise GitUnavailable(
                    "ambiguous_revision",
                    "HEAD is ambiguous with an existing ref named HEAD",
                )
            res = self._git("rev-parse", "--verify", "--end-of-options", "HEAD^{commit}", check=False)
            if res.returncode != 0:
                raise GitUnavailable("missing_revision", "HEAD does not resolve to a commit")
            if b"ambiguous" in res.stderr.lower():
                raise GitUnavailable("ambiguous_revision", "HEAD resolution was ambiguous")
            oid = res.stdout.decode("ascii", errors="replace").strip()
            if not valid_oid(oid, self.object_format):
                raise GitUnavailable("invalid_oid", "resolved HEAD OID has unexpected format")
            return oid

        # 3. Explicit full ref namespace (e.g. refs/heads/feature, refs/tags/v1).
        if rev.startswith("refs/"):
            fmt_ok = self._git("check-ref-format", rev, check=False)
            if fmt_ok.returncode != 0:
                raise GitUnavailable("invalid_revision", f"invalid full ref name: {rev}")
            oid = self._exact_ref_oid(rev)
            if oid is None:
                raise GitUnavailable("missing_revision", f"ref not found: {rev}")
            return self._peel_commit(oid, rev)

        # 4. Short ref name: require valid ref syntax and exactly one matching namespace.
        fmt_ok = self._git("check-ref-format", "refs/heads/" + rev, check=False)
        if fmt_ok.returncode != 0:
            raise GitUnavailable("invalid_revision", f"invalid short revision reference: {rev}")
        matches = self._matching_short_refs(rev)
        if len(matches) > 1:
            names = ", ".join(ref for ref, _ in matches)
            raise GitUnavailable(
                "ambiguous_revision",
                f"ambiguous revision {rev!r} matches {names}; pass a full ref or full commit OID",
            )
        if not matches:
            raise GitUnavailable(
                "missing_revision",
                f"revision could not be resolved to an unambiguous ref or full commit OID: {rev}",
            )
        _, oid = matches[0]
        return self._peel_commit(oid, rev)

    def resolve_local_branch(self, branch_name):
        """Resolve an exact local non-symbolic branch under refs/heads/ (matches compose.py)."""
        if (
            not isinstance(branch_name, str)
            or not branch_name
            or branch_name != branch_name.strip()
            or branch_name.startswith("-")
            or branch_name.startswith("refs/")
            or any(ch in branch_name for ch in ("\x00", " ", "\t", "\n", "\r", "~", "^", ":", "@{", ".."))
        ):
            raise GitUnavailable("invalid_branch", f"invalid local branch name: {branch_name!r}")
        ref = "refs/heads/" + branch_name
        fmt_ok = self._git("check-ref-format", ref, check=False)
        if fmt_ok.returncode != 0:
            raise GitUnavailable("invalid_branch", f"invalid local branch name: {branch_name!r}")
        sym = self._git("symbolic-ref", "-q", ref, check=False)
        if sym.returncode == 0:
            raise GitUnavailable("symbolic_branch", f"symbolic branch is unsupported: {branch_name}")
        oid = self._exact_ref_oid(ref)
        if oid is None or not self.commit_exists(oid):
            raise GitUnavailable("missing_local_branch", f"local branch unavailable: {branch_name}")
        return oid

    def commit_exists(self, oid):
        if not valid_oid(oid, self.object_format):
            return False
        res = self._git("cat-file", "-t", "--end-of-options", oid, check=False)
        return res.returncode == 0 and res.stdout.strip() == b"commit"

    def tree_exists(self, oid):
        if not valid_oid(oid, self.object_format):
            return False
        res = self._git("cat-file", "-t", "--end-of-options", oid, check=False)
        return res.returncode == 0 and res.stdout.strip() == b"tree"

    def tree_of(self, commit_oid):
        res = self._git("rev-parse", "--verify", commit_oid + "^{tree}")
        oid = res.stdout.decode("ascii").strip()
        if not valid_oid(oid, self.object_format):
            raise GitUnavailable("invalid_tree_oid", "resolved tree OID has unexpected format")
        return oid

    def is_ancestor(self, ancestor_oid, descendant_oid):
        res = self._git("merge-base", "--is-ancestor", ancestor_oid, descendant_oid, check=False)
        if res.returncode == 0:
            return True
        if res.returncode == 1:
            return False
        raise GitUnavailable("ancestry_unavailable", "could not determine commit ancestry")

    def merge_bases(self, base_oid, head_oid):
        res = self._git("merge-base", "--all", base_oid, head_oid, check=False)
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
        res = self._git(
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
        res = self._git(
            "diff-tree",
            "--no-ext-diff",
            "--no-textconv",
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
        # Revalidate base and head refs after computation so concurrent ref updates cannot
        # synthesize a (base, head) pair that was never simultaneously current.
        if self.resolve_commit(base_ref) != base_oid or self.resolve_commit(head_ref) != head_oid:
            raise GitUnavailable(
                "moving_refs",
                "base or head ref moved during inspection; retry once refs are stable",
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
