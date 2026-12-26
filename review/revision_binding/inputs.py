"""Deterministic hashing and validation for generated inputs with path containment."""

from hashlib import sha256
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


def _contained_regular_file(root, relpath):
    """Resolve a relative path strictly inside root without escaping via symlinks or .git."""
    if not isinstance(relpath, str) or not relpath or "\x00" in relpath:
        raise ValueError("generated input path must be a non-empty relative path")
    candidate_rel = Path(relpath)
    if candidate_rel.is_absolute():
        raise ValueError("generated input path must be relative to inputs_root")
    parts = candidate_rel.parts
    if any(part in ("", ".", "..") or part.lower() == ".git" for part in parts):
        raise ValueError("generated input path escapes root or touches .git")

    root_real = Path(root).resolve(strict=True)
    if not root_real.is_dir():
        raise ValueError("inputs_root must be an existing directory")

    current = root_real
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("generated input path must not traverse symlinks")
    resolved = current.resolve(strict=True)
    try:
        resolved.relative_to(root_real)
    except ValueError:
        raise ValueError("generated input path escapes inputs_root") from None
    if not stat.S_ISREG(resolved.lstat().st_mode):
        raise ValueError("generated input path must be a regular file")
    return resolved


def hash_generated_inputs(inputs_root, paths_by_name, *, applies_to=None):
    """Hash regular files strictly inside inputs_root into a normalized generated_inputs map."""
    if not isinstance(paths_by_name, dict):
        raise ValueError("paths_by_name must be a mapping")
    scopes = applies_to or {}
    if not isinstance(scopes, dict):
        raise ValueError("applies_to must be a mapping")
    result = {}
    for name, relpath in sorted(paths_by_name.items()):
        if not valid_input_name(name):
            raise ValueError(f"invalid generated input name: {name!r}")
        scope = scopes.get(name, "all")
        if scope not in APPLIES_TO_VALUES:
            raise ValueError(f"invalid applies_to for {name!r}")
        file_path = _contained_regular_file(inputs_root, relpath)
        hasher = sha256()
        total = 0
        with file_path.open("rb") as stream:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_INPUT_BYTES:
                    raise ValueError(f"generated input {name!r} exceeds size limit")
                hasher.update(chunk)
        result[name] = {"sha256": hasher.hexdigest(), "applies_to": scope}
    return result
