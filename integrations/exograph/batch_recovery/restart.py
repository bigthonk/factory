"""Private, single-delivery checkpoint for the local batch checker."""
from asyncio import CancelledError
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from examples.exograph_retry_executor.reader import require
from integrations.exograph.preflight.capabilities import Build

from . import _Attempt, _scope, _stamp, bind, check


_HEADER = sha256().digest_size
_MAX_CAPTURE = 150  # Same limit as bind, even if the capture grows after validation.


@dataclass(frozen=True, repr=False)
class Checkpoint:
    """Supply the same trusted assignment independently in both launchers."""

    path: Path
    delivery: str
    binary: Path
    build: Build
    root: Path
    actor: str
    baseline: Path

    def _private(self):
        require(self.path.is_absolute() and self.path.parent.resolve(strict=True) == self.path.parent
                and self.root not in self.path.parents)
        parent = self.path.parent.stat()
        require(parent.st_uid == os.geteuid() and stat.S_IMODE(parent.st_mode) == 0o700)

    def _bind(self, request):
        attempt = bind(self.binary, self.build, self.root, self.actor, self.baseline, request)
        require(attempt is not None)
        return attempt

    def _record(self, attempt):
        # No paths or permissions are taken from disk. Recompute this header
        # from the launcher's selection and the original capture on each open.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(self.baseline, flags), "rb") as stream:
            require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode))
            capture = stream.read(_MAX_CAPTURE + 1)
            require(0 < len(capture) <= _MAX_CAPTURE)
        binding = ["batch-v1", self.delivery, str(self.path), str(self.binary),
                   self.build.sha256, self.build.system, self.build.machine,
                   str(self.root), self.actor, str(self.baseline), attempt.stamps,
                   sha256(capture).hexdigest()]
        header = json.dumps(binding, separators=(",", ":")).encode()
        return sha256(header + b"\n" + attempt.request).digest() + attempt.request

    def _lease(self, owns):
        require(type(self.delivery) is str and self.delivery.strip()
                and owns(self.delivery) is True)

    def _authorize(self, owns, authorized, attempt):
        self._lease(owns)
        require(authorized(self.delivery, attempt) is True)
        self._lease(owns)

    def _open(self):
        self._private()
        stamp = _stamp(self.path)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(self.path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600
                    and _HEADER < info.st_size <= _HEADER + 256 * 1024)
            data = stream.read(info.st_size + 1)
            require(len(data) == info.st_size and _stamp(self.path) == stamp)
        return data, stamp

    def save(self, attempt, *, owns, authorized):
        """After successful capture, before sending. Stop on False."""
        try:
            require(type(attempt) is _Attempt)
            self._authorize(owns, authorized, attempt)
            require(self._bind(attempt.request) == attempt)
            self._private()
            record = self._record(attempt)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(self.path, flags, 0o600), "wb") as stream:
                stream.write(record)
                stream.flush()
                os.fsync(stream.fileno())
            self._authorize(owns, authorized, attempt)
            return (self._open()[0] == record
                    and _scope(self.binary, self.root, self.baseline) == attempt.stamps)
        except (Exception, CancelledError):
            return False

    def restore(self, *, owns, authorized):
        """Reopen for one read-only check. No authority survives restart."""
        try:
            self._lease(owns)
            data, stamp = self._open()
            attempt = self._bind(data[_HEADER:])
            require(self._record(attempt) == data)

            def current(candidate):
                self._authorize(owns, authorized, candidate)
                self._private()
                return _stamp(self.path) == stamp

            require(current(attempt))
            return check(attempt, authorized=current)
        except (Exception, CancelledError):
            return "hold"
