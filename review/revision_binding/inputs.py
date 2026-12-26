"""Deterministic hashing and validation for generated inputs with path containment."""

from hashlib import sha256
import os
from pathlib import Path
import re
import stat

INPUT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
APPLIES_TO_VALUES = ("all", "review", "checks")
MAX_INPUT_BYTES = 16 * 1024 * 1024  # 16 MiB cap per generated input file.


def valid_input_name(name):
    return isinstance(name, str) and bool(INPUT_NAME_RE.fullmatch(name))


def valid_sha256(digest):
    return isinstance(digest, str) and bool(SHA256_RE.fullmatch(digest))


def normalize_generated_inputs(raw, *, allow_scope=True):
    """Normalize a mapping of generated input names to digests (and optional scope).

    Returns a dict of ``name -> {"sha256": <hex>, "applies_to": <scope>}`` when
    ``allow_scope`` is True, or ``name -> <hex>`` when ``allow_scope`` is False.
    Raises ValueError on malformed entries.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("generated_inputs must be a JSON object")
    normalized = {}
    for name, spec in sorted(raw.items()):
        if not valid_input_name(name):
            raise ValueError(f"invalid generated input name: {name!r}")
        if allow_scope:
            if isinstance(spec, str):
                digest, scope = spec, "all"
            elif isinstance(spec, dict):
                extra = set(spec) - {"sha256", "applies_to"}
                if extra:
                    raise ValueError(f"unexpected fields for generated input {name!r}")
                digest = spec.get("sha256")
                scope = spec.get("applies_to", "all")
            else:
                raise ValueError(f"invalid generated input specification for {name!r}")
            if not valid_sha256(digest):
                raise ValueError(f"generated input {name!r} must have a 64-char lowercase sha256")
            if scope not in APPLIES_TO_VALUES:
                raise ValueError(
                    f"generated input {name!r} applies_to must be one of {', '.join(APPLIES_TO_VALUES)}"
                )
            normalized[name] = {"sha256": digest, "applies_to": scope}
        else:
            if isinstance(spec, dict):
                if set(spec) != {"sha256"}:
                    raise ValueError(f"artifact generated input {name!r} must contain only sha256")
                digest = spec.get("sha256")
            else:
                digest = spec
            if not valid_sha256(digest):
                raise ValueError(f"generated input {name!r} must have a 64-char lowercase sha256")
            normalized[name] = digest
    return normalized


def _open_root_dir_fd(inputs_root):
    """Open inputs_root by traversing every path component with dir_fd and O_NOFOLLOW."""
    if not isinstance(inputs_root, (str, Path)) or not str(inputs_root):
        raise ValueError("inputs_root must be an existing directory")
    raw_str = str(inputs_root)
    if "\x00" in raw_str:
        raise ValueError("inputs_root contains NUL byte")
    root_path = Path(raw_str)
    if any(part == ".." for part in root_path.parts):
        raise ValueError("inputs_root must not contain '..'")

    check_path = root_path if root_path.is_absolute() else Path.cwd() / root_path
    parts = check_path.parts
    if not parts or parts[0] != os.sep:
        raise ValueError("inputs_root must resolve to a POSIX directory path")
    if any(part.lower() == ".git" for part in parts):
        raise ValueError("inputs_root must not include .git")

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        cur_fd = os.open(os.sep, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as exc:
        raise ValueError("could not open root filesystem directory") from exc

    try:
        for part in parts[1:]:
            if part in ("", "."):
                continue
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise ValueError(
                    "inputs_root must be an existing directory with no symlinks in its path"
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd
        st = os.fstat(cur_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError("inputs_root must be an existing directory")
    except Exception:
        os.close(cur_fd)
        raise
    return cur_fd


def _open_contained_regular_fd(root_fd, relpath):
    """Open a regular file relative to root_fd using O_NOFOLLOW and O_NONBLOCK."""
    if not isinstance(relpath, str) or not relpath or "\x00" in relpath or relpath.endswith("/"):
        raise ValueError("generated input path must be a non-empty relative file path")
    candidate_rel = Path(relpath)
    if candidate_rel.is_absolute():
        raise ValueError("generated input path must be relative to inputs_root")
    parts = candidate_rel.parts
    if not parts or any(part in ("", ".", "..") or part.lower() == ".git" for part in parts):
        raise ValueError("generated input path escapes root or touches .git")

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    # O_NONBLOCK prevents opening a FIFO/named pipe from hanging indefinitely before fstat.
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

    cur_fd = root_fd
    opened_intermediate = []
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                raise ValueError("generated input path must not traverse symlinks or missing dirs") from exc
            opened_intermediate.append(next_fd)
            cur_fd = next_fd
        try:
            file_fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        except OSError as exc:
            raise ValueError("generated input file unavailable or is a symlink") from exc
    finally:
        for fd in reversed(opened_intermediate):
            os.close(fd)

    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("generated input path must be a regular file")
    except Exception:
        os.close(file_fd)
        raise
    return file_fd


def hash_generated_inputs(inputs_root, paths_by_name, *, applies_to=None):
    """Hash regular files strictly inside inputs_root into a normalized generated_inputs map."""
    if not isinstance(paths_by_name, dict):
        raise ValueError("paths_by_name must be a mapping")
    scopes = applies_to or {}
    if not isinstance(scopes, dict):
        raise ValueError("applies_to must be a mapping")
    result = {}
    root_fd = _open_root_dir_fd(inputs_root)
    try:
        for name, relpath in sorted(paths_by_name.items()):
            if not valid_input_name(name):
                raise ValueError(f"invalid generated input name: {name!r}")
            scope = scopes.get(name, "all")
            if scope not in APPLIES_TO_VALUES:
                raise ValueError(f"invalid applies_to for {name!r}")
            file_fd = _open_contained_regular_fd(root_fd, relpath)
            hasher = sha256()
            total = 0
            with os.fdopen(file_fd, "rb") as stream:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_INPUT_BYTES:
                        raise ValueError(f"generated input {name!r} exceeds size limit")
                    hasher.update(chunk)
            result[name] = {"sha256": hasher.hexdigest(), "applies_to": scope}
    finally:
        os.close(root_fd)
    return result
