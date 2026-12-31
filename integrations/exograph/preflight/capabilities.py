"""Optional command evidence for a single disposable local handoff."""
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Optional


# Only the launcher selects requirements. Never turn task text into argv.
_PROBES = {
    "call": (("call", "--help"), b"exograph call TOOL [JSON]"),
    "reconcile-append": (("reconcile-append", "--help"),
                         b"exograph reconcile-append capture|check FILE"),
}
_MAX_BINARY = 128 * 1024 * 1024
_MAX_HELP = 64 * 1024


@dataclass(frozen=True)
class Build:
    sha256: str
    system: str
    machine: str


@dataclass(frozen=True)
class Report:
    status: str
    build: Optional[Build] = None
    supported: tuple[str, ...] = ()
    unsupported: tuple[str, ...] = ()
    incomplete: tuple[str, ...] = ()


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size, info.st_mode)


def _snapshot(source, binary):
    # Resolve an assigned symlink once. Never execute through a mutable name.
    target = source.resolve(strict=True)
    before = target.stat()
    if (not stat.S_ISREG(before.st_mode) or not os.access(target, os.X_OK)
            or not 0 < before.st_size <= _MAX_BINARY):
        raise ValueError
    digest = sha256()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(target, flags), "rb") as stream, binary.open("xb") as copy:
        if _stamp(os.fstat(stream.fileno())) != _stamp(before):
            raise ValueError
        remaining = before.st_size
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError
            digest.update(chunk)
            copy.write(chunk)
            remaining -= len(chunk)
        if stream.read(1) or _stamp(os.fstat(stream.fileno())) != _stamp(before):
            raise ValueError
    host = os.uname()
    if not host.sysname or not host.machine:
        raise ValueError
    return Build(digest.hexdigest(), host.sysname, host.machine), _stamp(before)


def _probe(binary, name):
    argv, synopsis = _PROBES[name]
    try:
        with TemporaryDirectory(dir=binary.parent) as home, TemporaryFile(dir=home) as output:
            result = subprocess.run(
                [binary, *argv], cwd=home, env={"HOME": home, "TMPDIR": home},
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                timeout=2, check=False)
            output.seek(0)
            data = output.read(_MAX_HELP + 1)
    except (OSError, subprocess.SubprocessError):
        return "incomplete"
    if len(data) <= _MAX_HELP:
        if result.returncode == 0 and data.strip() in (synopsis, b"Usage: " + synopsis):
            return "supported"
        negative = b"exograph: " + name.encode() + b" is unsupported in this build"
        if result.returncode == 1 and data.strip() == negative:
            return "unsupported"
    return "incomplete"


def _check(source, required, approved, stack):
    if (type(required) is not tuple or not required or len(required) > len(_PROBES)
            or any(type(name) is not str or name not in _PROBES for name in required)
            or len(set(required)) != len(required)):
        return Report("incomplete"), None
    if type(approved) is not frozenset or not approved:
        return Report("unapproved"), None
    if os.name != "posix" or not isinstance(source, Path) or not source.is_absolute():
        return Report("incomplete", incomplete=required), None

    root = stack.enter_context(TemporaryDirectory())
    binary = Path(root).absolute() / "exograph"
    build, stamp = _snapshot(source, binary)
    if build not in approved:
        return Report("unapproved"), None
    if _stamp(source.stat()) != stamp:
        return Report("incomplete", incomplete=required), None
    binary.chmod(0o500)
    groups = {"supported": [], "unsupported": [], "incomplete": []}
    for name in required:
        groups[_probe(binary, name)].append(name)
    if _stamp(source.stat()) != stamp:
        return Report("incomplete", incomplete=required), None
    status = "supported"
    if groups["incomplete"]:
        status = "incomplete"
    elif groups["unsupported"]:
        status = "unsupported"
    report = Report(status, build, **{key: tuple(names) for key, names in groups.items()})
    return report, binary if status == "supported" else None


@contextmanager
def checked_client(source: Path, required: tuple[str, ...], *, approved: frozenset[Build]):
    """Yield (report, disposable executable or None) for this assignment only."""
    with ExitStack() as stack:
        try:
            report, binary = _check(source, required, approved, stack)
        except (OSError, RuntimeError, ValueError):
            report, binary = Report("incomplete"), None
        yield report, binary
