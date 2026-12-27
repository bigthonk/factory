"""Opt-in local checks against a single verified executable on Linux."""

from contextlib import suppress
from dataclasses import dataclass
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from typing import Optional, Sequence


MAX_BYTES = 128 * 1024 * 1024
TIMEOUT = 30
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class Artifact:
    sha256: str
    target: str
    revision: str


@dataclass(frozen=True)
class Evidence:
    artifact: Optional[Artifact]
    outcome: str
    reason: str
    refused_for: Optional[Artifact] = None


def _hex(value, lengths):
    return (isinstance(value, str) and len(value) in lengths
            and re.fullmatch("[0-9a-f]+", value) is not None and int(value, 16) != 0)


def _known(artifact):
    return (isinstance(artifact, Artifact)
            and _hex(artifact.sha256, (64,))
            and _hex(artifact.revision, (40, 64))
            and isinstance(artifact.target, str)
            and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.+-]{0,127}", artifact.target) is not None
            and artifact.target.lower() not in {"unknown", "none", "null", "missing"})


def result_for(expected: Artifact, evidence: Optional[Evidence]) -> str:
    """Decide whether an authorized observation applies to this build."""
    if not (_known(expected) and isinstance(evidence, Evidence)):
        return "unknown"
    if (evidence.reason == "incompatible" and evidence.refused_for == expected
            and evidence.artifact is None):
        return "incompatible"
    if not _known(evidence.artifact):
        return "unknown"
    if evidence.artifact != expected:
        return "incompatible"
    if evidence.reason == "exit" and evidence.outcome in ("passed", "failed"):
        return evidence.outcome
    return "unknown"


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mode,
            info.st_mtime_ns, info.st_ctime_ns)


def _capture(source, private, expected):
    before = source.lstat()
    if not stat.S_ISREG(before.st_mode) or not os.access(source, os.X_OK, effective_ids=True):
        return "not_executable"
    if not 0 < before.st_size <= MAX_BYTES:
        return "size"

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    with os.fdopen(os.open(source, flags), "rb") as shared:
        if _stamp(os.fstat(shared.fileno())) != _stamp(before):
            return "changed"
        remaining = before.st_size
        while remaining:
            chunk = shared.read(min(remaining, _CHUNK))
            if not chunk:
                return "changed"
            private.write(chunk)
            remaining -= len(chunk)
        if shared.read(1):
            return "changed"

        private.flush()
        os.fchmod(private.fileno(), 0o500)
        seals = (fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SHRINK
                 | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SEAL)
        fcntl.fcntl(private, fcntl.F_ADD_SEALS, seals)
        private.seek(0)
        digest = hashlib.sha256()
        for chunk in iter(lambda: private.read(_CHUNK), b""):
            digest.update(chunk)

        # Check both the descriptor (in-place edits) and the name (replacement).
        if (_stamp(os.fstat(shared.fileno())) != _stamp(before)
                or _stamp(source.lstat()) != _stamp(before)):
            return "changed"
        if digest.hexdigest() != expected.sha256:
            return "incompatible"
    return None


def _remove_empty(home, owned):
    if not os.path.samestat(owned, home.lstat()):
        raise OSError("workspace replaced")
    home.rmdir()


def _execute(fd, args):
    home = Path(tempfile.mkdtemp(prefix="build-check-")).absolute()
    owned = home.lstat()
    try:
        process = subprocess.run(
            [f"/proc/self/fd/{fd}", *args], pass_fds=(fd,), cwd=home,
            env={"HOME": str(home), "TMPDIR": str(home)},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=TIMEOUT, check=False,
        )
    except BaseException:
        # Preserve the original error, including timeout, if cleanup also fails.
        with suppress(OSError):
            _remove_empty(home, owned)
        raise
    _remove_empty(home, owned)
    return process.returncode


def _private_file():
    fd = os.memfd_create("build-check", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    if fd < 3:
        # Standard stream redirection would overwrite this descriptor in the child.
        try:
            copy = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
        finally:
            os.close(fd)
        fd = copy
    return os.fdopen(fd, "w+b")


def run(source: Path, expected: Artifact, args: Sequence[str] = (), *, access: str) -> Evidence:
    """Run a trusted, self-testing executable against independent build metadata."""
    if access != "public-synthetic":
        return Evidence(None, "unknown", "access")
    if not _known(expected):
        return Evidence(None, "unknown", "provenance")
    if not isinstance(args, Sequence) or isinstance(args, (str, bytes)):
        return Evidence(None, "unknown", "arguments")
    args = tuple(args)
    if not all(isinstance(a, str) and "\0" not in a for a in args):
        return Evidence(None, "unknown", "arguments")

    verified = None
    try:
        with _private_file() as private:
            refusal = _capture(source, private, expected)
            if refusal:
                rejected = expected if refusal == "incompatible" else None
                return Evidence(None, "unknown", refusal, refused_for=rejected)
            verified = expected
            code = _execute(private.fileno(), args)
    except subprocess.TimeoutExpired:
        return Evidence(verified, "unknown", "timeout")
    except (OSError, ValueError):
        return Evidence(verified, "unknown", "unavailable")
    if code not in (0, 1):
        return Evidence(verified, "unknown", "unexpected_exit")
    return Evidence(verified, "passed" if code == 0 else "failed", "exit")
