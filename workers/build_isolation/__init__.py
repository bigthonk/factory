"""Opt-in local checks against a single verified executable on Linux."""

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
    if not (_known(expected) and isinstance(evidence, Evidence)
            and _known(evidence.artifact)):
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

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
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
        return process.returncode
    finally:
        # Never walk the directory or remove files left by the program.
        if not os.path.samestat(owned, home.lstat()):
            raise OSError("workspace replaced")
        home.rmdir()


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
        fd = os.memfd_create("build-check", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        with os.fdopen(fd, "w+b") as private:
            refusal = _capture(source, private, expected)
            if refusal:
                return Evidence(None, "unknown", refusal)
            verified = expected
            code = _execute(fd, args)
    except subprocess.TimeoutExpired:
        return Evidence(verified, "unknown", "timeout")
    except (OSError, ValueError):
        return Evidence(verified, "unknown", "unavailable")
    if code not in (0, 1):
        return Evidence(verified, "unknown", "unexpected_exit")
    return Evidence(verified, "passed" if code == 0 else "failed", "exit")
