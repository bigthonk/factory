"""Share one running check between local callers whose declared inputs are identical."""

import argparse
import base64
import errno
import fcntl
import hashlib
import json
import math
import os
import platform
import re
import shlex
import signal
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from subprocess import DEVNULL, Popen, TimeoutExpired
from threading import Event
from typing import Callable, Mapping, Optional, Sequence, Tuple

FORMAT = 2  # Earlier records may describe a different tree or executable.
POLL_SECONDS = 0.1
STOP_SECONDS = 5
TOOL_SECONDS = 60
WAIT_SECONDS = 1800
NO_VERDICT = 125
MAX_LINKS = 40


class Cancelled(Exception):
    """The caller stopped waiting or stopped its own check. There is no verdict."""


class Unknown(Exception):
    """An input that cannot be established, so the check must not be shared."""


@dataclass(frozen=True)
class Check:
    """An explicitly supplied check and everything its result is declared to depend on."""

    root: Path
    command: Sequence[str]
    scope: str
    tools: Sequence[Sequence[str]] = ()  # Commands whose output identifies the toolchain.
    exclude: Sequence[str] = ()  # Declared not to influence the result.
    env: Mapping[str, Optional[str]] = None  # The whole environment. None records "not set".


@dataclass(frozen=True)
class Report:
    verdict: str  # passed, failed or none
    exit_code: Optional[int]
    source: str  # ran, joined or reused
    reason: Optional[str]  # Why this result was not offered to others, or why there is none.
    waited_seconds: float
    check_seconds: float
    stdout: bytes = b""
    stderr: bytes = b""

    def summary(self) -> dict:
        """What happened, without the output. A local result satisfies no remote check."""
        return {
            "evidence": "local", "verdict": self.verdict, "exit_code": self.exit_code,
            "source": self.source, "reason": self.reason,
            "checkpoint_eligible": self.verdict != "none" and self.reason is None,
            "waited_seconds": round(self.waited_seconds, 2),
            "check_seconds": round(self.check_seconds, 2),
        }


@dataclass(frozen=True)
class _Bound(Check):
    """A valid check and an open handle to its root, which stays the same if it is moved."""

    handle: int = -1


@dataclass(frozen=True)
class _Finished:
    code: int
    stdout: bytes
    stderr: bytes
    seconds: float


def run(check: Check, state: Path, *, reuse_seconds: float = 0,
        wait_seconds: float = WAIT_SECONDS, cancel: Optional[Event] = None,
        on_wait: Callable[[], None] = lambda: None) -> Report:
    """Run the check, or return the result of an identical one that is running.

    A finished pass is reused only within `reuse_seconds`. A finished failure never is.
    Raises Cancelled if `cancel` is set before the result is final, after stopping a check
    started here.
    """
    check = _validated(check, Path(state), reuse_seconds, wait_seconds)
    try:
        return _request(check, state, reuse_seconds, wait_seconds, cancel or Event(), on_wait)
    finally:
        os.close(check.handle)


def _request(check, state, reuse_seconds, wait_seconds, cancel, on_wait) -> Report:
    asked = None
    _heed(cancel)
    try:
        key, stamps = _snapshot(check, cancel)
        asked = time.monotonic()
        with _private(Path(state)) as folder:
            source, found = _join_or_begin(folder, key, reuse_seconds, asked + wait_seconds,
                                           cancel, on_wait)
            waited = time.monotonic() - asked
            if source == "ran":
                with found:
                    return _run_and_publish(check, key, stamps, found, waited, cancel)
    except Unknown as exc:
        waited = 0.0 if asked is None else time.monotonic() - asked
        return _run(check, cancel, str(exc), waited)[0]
    # No lock is held here, so whatever happens below delays nobody else.
    change = _change(check, key, stamps, cancel)
    _heed(cancel)
    if change:
        return _run(check, cancel, f"inputs changed while waiting: {change}", waited)[0]
    return Report("failed" if found["exit_code"] else "passed", found["exit_code"], source,
                  None, waited, found["seconds"], found["stdout"], found["stderr"])


def _heed(cancel):
    if cancel.is_set():
        raise Cancelled()


def _validated(check, state, *seconds):
    if not check.command or not all(check.tools):
        raise ValueError("expected a nonempty command")
    if not check.scope.strip():
        raise ValueError("expected a nonempty trust scope")
    if not all(math.isfinite(value) and value >= 0 for value in seconds):
        raise ValueError("expected nonnegative seconds")
    for item in check.exclude:
        path = os.path.normpath(item)
        if os.path.isabs(path) or path.split("/")[0] in (".", ".."):
            raise ValueError(f"expected an exclusion inside the root: {item!r}")
    root = Path(check.root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("expected a directory as the root")
    if root in (state.resolve(), *state.resolve().parents):
        raise ValueError("keep the state directory outside the checked root")
    # Entering a directory need not require permission to list it. Try listing at snapshot time.
    handle = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    return _Bound(root, tuple(check.command), check.scope, tuple(map(tuple, check.tools)),
                  tuple(check.exclude), dict(check.env or {}), handle)


# Running a check


def _run(check, cancel, reason=None, waited=0.0, lock=None) -> Tuple[Report, bool]:
    """Run here. Also say whether the check ended by itself, which a verdict requires."""
    _heed(cancel)
    program = _find(check.command[0], check)
    try:
        if program is None:
            raise FileNotFoundError(2, "command not found")
        done = _execute(check.command, program, check, cancel, lock=lock)
    except OSError as exc:
        why = f"could not run the check: {exc.strerror}"
        return Report("none", None, "ran", why, waited, 0.0), False
    if done.code < 0:
        why = f"the check was killed by signal {-done.code}"
        return Report("none", None, "ran", why, waited, done.seconds,
                      done.stdout, done.stderr), False
    return Report("failed" if done.code else "passed", done.code, "ran", reason, waited,
                  done.seconds, done.stdout, done.stderr), True


def _run_and_publish(check, key, stamps, started, waited, cancel) -> Report:
    report, ended = _run(check, cancel, None, waited, started.lock)
    if not ended:
        return report
    change = _change(check, key, stamps, cancel)
    _heed(cancel)
    reason = change and f"inputs changed before the check ended: {change}"
    if not change:
        try:
            _publish(started, key, report)
        except OSError as exc:
            reason = f"could not store the result: {exc.strerror}"
    return Report(report.verdict, report.exit_code, "ran", reason, waited,
                  report.check_seconds, report.stdout, report.stderr)


def _find(name, check) -> Optional[str]:
    """Resolve a command as the check itself will, from the root and with its PATH."""
    search = "" if "/" in name else check.env.get("PATH")
    for folder in [] if search is None else search.split(":"):
        # Keep a slash even for an empty PATH entry so Popen won't search PATH again.
        path = os.path.join(".", folder, name)
        if path.startswith(str(check.root) + "/"):
            path = "." + path[len(str(check.root)):]
        try:
            info = os.stat(path, dir_fd=check.handle)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and os.access(path, os.X_OK, dir_fd=check.handle):
            return path
    return None


def _execute(command, program, check, cancel, seconds=None, lock=None) -> _Finished:
    _heed(cancel)
    env = {name: value for name, value in check.env.items() if value is not None}
    began = time.monotonic()
    # Files instead of pipes, so a background process that outlives the check cannot block us.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        # The check also holds the lock. If this process is killed, nobody starts a second
        # run while the first is still working.
        process = Popen(command, executable=program, cwd=f"/proc/self/fd/{check.handle}",
                        env=env, stdin=DEVNULL, stdout=out, stderr=err, start_new_session=True,
                        pass_fds=() if lock is None else (lock,))
        try:
            pause = 0.001
            while (code := _exit_code(process.pid)) is None:
                if seconds is not None and time.monotonic() - began > seconds:
                    raise TimeoutError(0, "timed out")
                # Not cancel.wait(), which could deadlock with a signal handler that sets it.
                time.sleep(pause)
                _heed(cancel)
                pause = min(2 * pause, POLL_SECONDS)
            _heed(cancel)
            process.wait()
        except BaseException:
            _stop(process)
            raise
        out.seek(0)
        err.seek(0)
        return _Finished(code, out.read(), err.read(), time.monotonic() - began)


def _exit_code(pid) -> Optional[int]:
    """Return a negative number for a signal, or None while the process runs.

    Popen reports 0 when something else collected the status, as the kernel does while
    SIGCHLD is ignored. That would turn a failure into a success.
    """
    try:
        status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        raise ChildProcessError(errno.ECHILD, "its exit status was lost")
    if status is None:
        return None
    return status.si_status if status.si_code == os.CLD_EXITED else -status.si_status


def _stop(process):
    """End the check and everything it started in its process group."""
    for number in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, number)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(STOP_SECONDS)
        except TimeoutExpired:
            pass


# Establishing what a check depends on


def _snapshot(check, cancel) -> Tuple[str, dict]:
    """Return the content key and the file stamps that reveal an edit and its undo."""
    if not check.tools:
        raise Unknown("no toolchain declared")
    _require_known_paths(check)
    stamps = {}
    programs = [_program(check.command[0], check, stamps)]
    for tool in check.tools:
        program = _program(tool[0], check, stamps)
        try:
            done = _execute(tool, _find(tool[0], check), check, cancel, TOOL_SECONDS)
        except OSError as exc:
            raise Unknown(f"toolchain command {tool[0]!r} did not run: {exc.strerror}")
        if done.code or not (done.stdout + done.stderr).strip():
            raise Unknown(f"toolchain command {tool[0]!r} gave no answer")
        programs.append([program, _sha(done.stdout), _sha(done.stderr)])
    try:
        tree = _tree(check, stamps, cancel)
    except OSError as exc:
        raise Unknown(f"could not list a directory: {exc.strerror}")
    facts = {
        "format": FORMAT,
        "scope": check.scope,
        "user": [os.geteuid(), os.getegid(), sorted(os.getgroups())],
        "platform": [sys.platform, platform.machine(), platform.release(), platform.version(),
                     platform.node()],
        "command": check.command,
        "tools": check.tools,
        "programs": programs,
        "env": check.env,
        "exclude": sorted(set(check.exclude)),
        "tree": tree,
    }
    return _sha(json.dumps(facts, sort_keys=True).encode()), stamps


def _require_known_paths(check):
    """Refuse absolute paths and paths that visibly leave the root.

    PATH is exempt. The programs we resolve with it are read, and the caller names others.
    """
    named = [(f"argument {text!r}", text) for text in check.command[1:]]
    named += [(f"variable {name!r}", text) for name, text in check.env.items()
              if text and name != "PATH"]
    for label, text in named:
        # Keep URL separators and discarded shell output out of the input tokens.
        split = re.sub(r"\bhttps?://(?=[^/])", "url/", text)
        split = re.sub(r">/dev/null(?=$|[\s;|&])", ">", split)
        words = {text, *re.split(r"""[\s=:,;|&<>(){}'"`]""", split)}
        for word in list(words):
            if word[:1] in ("-", "@"):  # Such as -I../folder. The path may start anywhere.
                words.update(word[start:] for start in range(1, word.find("/") + 1))
        for word in words - {""}:
            # Even a path naming this root can be redirected by moving its parent.
            if word[0] in "/~" or not _stays_inside(word, check):
                raise Unknown(f"{label} names a path outside the root or an absolute path")


def _stays_inside(path, check, content_only=False) -> bool:
    """Follow a path from the root as the kernel does. Say whether no step leaves the root.

    A detour through the outside counts even if it returns, because what it passes through
    is not part of the key. Missing entries are fine, because the key shows they are missing.
    """
    here, rest, links = [], path.split("/")[::-1], 0
    while rest:
        part = rest.pop()
        if part == "..":
            if not here:
                return False
            here.pop()
        elif part not in ("", "."):
            here.append(part)
            if content_only and _excluded("/".join(here), check):
                return False
            try:
                target = os.readlink("/".join(here), dir_fd=check.handle)
            except OSError:
                continue  # Not a link.
            links += 1
            if target.startswith("/") or links > MAX_LINKS:
                return False
            here.pop()
            rest += target.split("/")[::-1]
    return True


def _change(check, key, stamps, cancel) -> Optional[str]:
    """Name something that is not as it was, even if only its stamp shows that."""
    try:
        again, later = _snapshot(check, cancel)
    except Unknown as exc:
        return str(exc)
    for path in sorted({*stamps, *later}):
        if stamps.get(path) != later.get(path):
            return repr(os.path.relpath(path, check.root) if os.path.isabs(path)
                        else os.path.normpath(path))
    return None if again == key else "the answer of a tool"


def _program(name, check, stamps):
    try:
        path = _find(name, check)
        if path is None:
            raise Unknown(f"command {name!r} not found")
        real = _resolve(path, stamps, check.handle)
    except OSError as exc:
        raise Unknown(f"could not resolve command {name!r}: {exc.strerror}")
    # Relative paths let worktrees share a script that is part of the checked content.
    return [path, real, _file(real, name, stamps, check.handle)]


def _resolve(path, stamps, handle) -> str:
    """Follow links as the kernel does and stamp each, so that a redirect shows."""
    absolute = os.path.isabs(path)
    done, rest, links = "/" if absolute else ".", path.split("/")[::-1], 0
    while rest:
        part = rest.pop()
        if part == "..":
            if done == ".":
                raise Unknown("program path leaves the root")
            done = os.path.dirname(done)
        elif part not in ("", "."):
            step = os.path.join(done, part)
            info = os.lstat(step, dir_fd=handle)
            if not stat.S_ISLNK(info.st_mode):
                done = step
                continue
            links += 1
            if links > MAX_LINKS:
                raise OSError(errno.ELOOP, "too many links")
            stamps[step] = _stamp(info)
            target = os.readlink(step, dir_fd=handle)
            rest += target.split("/")[::-1]
            if target.startswith("/"):
                if not absolute:
                    raise Unknown("program path uses an absolute link")
                done = "/"
    return done


def _tree(check, stamps, cancel) -> list:
    def fail(exc):
        raise Unknown(f"could not list a directory: {exc.strerror}")

    if not os.path.samestat(os.lstat(check.root), os.fstat(check.handle)):
        raise Unknown("the root was replaced")
    entries, names_of = [], {}
    for folder, folders, files, handle in os.fwalk(dir_fd=check.handle, onerror=fail):
        names = sorted(folders + files)
        info = os.fstat(handle)
        relative = os.path.normpath(folder)
        entries.append(["folder", relative, *_access(info)])
        stamps[folder] = _stamp(info)
        folders[:] = [name for name in folders
                      if not _excluded(os.path.normpath(os.path.join(folder, name)), check)]
        for name in names:
            _heed(cancel)
            path = os.path.join(folder, name)
            relative = os.path.normpath(path)
            if _excluded(relative, check):
                continue
            if name == ".git":
                raise Unknown(f"undeclared Git metadata at {relative!r}")
            try:
                info = os.lstat(name, dir_fd=handle)
                if stat.S_ISLNK(info.st_mode):
                    entries.append(["link", relative, *_access(info),
                                    _link(relative, check)])
                    stamps[path] = _stamp(info)
                elif stat.S_ISREG(info.st_mode):
                    entries.append(["file", relative, *_file(path, relative, stamps, check.handle)])
                elif stat.S_ISDIR(info.st_mode):  # The walk visits folders itself.
                    continue
                else:
                    raise Unknown(f"{relative!r} is not a regular file")
                names_of.setdefault(stamps[path][:2], []).append(relative)
            except OSError as exc:
                raise Unknown(f"could not read {relative!r}: {exc.strerror}")
    entries += [["same file", *sorted(names)] for names in names_of.values() if len(names) > 1]
    return sorted(entries)


def _excluded(relative, check) -> bool:
    """A bare name matches at any depth. A path with a slash matches from the root."""
    parts = relative.split("/")
    for item in check.exclude:
        wanted = os.path.normpath(item)
        if "/" in item.rstrip("/"):
            if relative == wanted or relative.startswith(wanted + "/"):
                return True
        elif wanted in parts:
            return True
    return False


def _link(relative, check) -> str:
    """Return a link's text if following it never leaves the checked content."""
    if not _stays_inside(relative, check, content_only=True):
        raise Unknown(f"{relative!r} links outside the checked content")
    return os.readlink(relative, dir_fd=check.handle)


def _file(path, label, stamps, root_fd) -> list:
    try:
        # Do not follow a link or block on a pipe that replaced the file just now.
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         dir_fd=root_fd)
        with open(handle, "rb") as file:
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode):
                raise Unknown(f"{label!r} is not a regular file")
            digest = hashlib.sha256()
            for block in iter(lambda: file.read(1 << 20), b""):
                digest.update(block)
    except OSError as exc:
        raise Unknown(f"could not read {label!r}: {exc.strerror}")
    stamps[path] = _stamp(info)
    return [*_access(info), digest.hexdigest()]


def _access(info) -> list:
    return [stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid]


def _stamp(info) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Local state


@contextmanager
def _private(state):
    """Yield an open handle, so that replacing the directory later cannot redirect us."""
    try:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise Unknown(f"no usable state directory: {exc.strerror}")
    try:
        info = os.fstat(folder)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise Unknown("the state directory is not private to this user")
        yield folder
    finally:
        os.close(folder)


class _Started:
    """A run whose file is both its lock and, once complete, its result.

    Waiters open the file of the run they join, so a later run cannot take its place. The
    kernel drops the lock when its last holder exits, so a crash leaves nothing stale.
    """

    def __init__(self, folder, name):
        self.writer = _open(folder, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            # The check inherits this handle, which cannot write to the result.
            self.lock = _open(folder, name, os.O_RDONLY)
        except BaseException:
            os.close(self.writer)
            raise
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(self.lock)
            os.close(self.writer)
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        os.close(self.writer)
        # Closing is not enough if the check left a background process with a copy.
        fcntl.flock(self.lock, fcntl.LOCK_UN)
        os.close(self.lock)


def _open(folder, name, flags) -> int:
    # Do not block on a pipe that somehow got here.
    handle = os.open(name, flags | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
                     dir_fd=folder)
    info = os.fstat(handle)
    if not stat.S_ISREG(info.st_mode):
        os.close(handle)
        raise OSError(errno.EINVAL, "an entry is not a regular file")
    if info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        os.close(handle)
        raise OSError(errno.EACCES, "a state entry is not private to this user")
    return handle


def _join_or_begin(folder, key, reuse_seconds, deadline, cancel, on_wait):
    """Return how we get a result, with either its record or the run we must now perform."""
    name = f"{key}.run"
    while True:
        try:
            # Held only while deciding. Never removed, because others may have it open.
            gate = _open(folder, f"{key}.lock", os.O_RDWR | os.O_CREAT)
            try:
                _lock(gate, fcntl.LOCK_EX, deadline, cancel)
                running, record = _current(folder, name, key)
                if running is None:
                    if _reusable(record, reuse_seconds):
                        return "reused", record
                    return "ran", _begin(folder, name)
            finally:
                os.close(gate)
            try:
                on_wait()
                _lock(running, fcntl.LOCK_SH, deadline, cancel)
                record = _read(running, key)
            finally:
                os.close(running)
        except OSError as exc:
            raise Unknown(f"could not use the state directory: {exc.strerror}")
        if record is not None:
            return "joined", record


def _current(folder, name, key) -> Tuple[Optional[int], Optional[dict]]:
    """Return the open run if somebody still holds its lock, or else its result if any."""
    try:
        handle = _open(folder, name, os.O_RDONLY)
    except FileNotFoundError:
        return None, None
    try:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        record = _read(handle, key)
    except BlockingIOError:
        return handle, None
    except BaseException:
        os.close(handle)
        raise
    os.close(handle)
    return None, record


def _begin(folder, name) -> _Started:
    """Discard the finished run first, so its pass cannot outlive a newer failure."""
    try:
        os.unlink(name, dir_fd=folder)
    except FileNotFoundError:
        pass
    return _Started(folder, name)


def _lock(handle, kind, deadline, cancel):
    while True:
        try:
            return fcntl.flock(handle, kind | fcntl.LOCK_NB)
        except BlockingIOError:
            left = deadline - time.monotonic()
        if left <= 0:
            raise Unknown("gave up waiting for an identical request")
        time.sleep(min(POLL_SECONDS, left))
        _heed(cancel)


def _reusable(record, reuse_seconds) -> bool:
    return (record is not None and record["exit_code"] == 0
            and 0 <= time.time() - record["finished"] < reuse_seconds)


def _publish(started, key, report):
    record = {
        "key": key, "finished": time.time(), "exit_code": report.exit_code,
        "seconds": report.check_seconds,
        "stdout": base64.b64encode(report.stdout).decode(),
        "stderr": base64.b64encode(report.stderr).decode(),
    }
    # An interrupted write leaves text that does not parse, which is no result.
    with open(started.writer, "w", closefd=False) as file:
        json.dump(record, file)


def _read(handle, key) -> Optional[dict]:
    """Return a complete result. A missing or damaged one is no result, never a verdict."""
    try:
        with open(handle, "rb", closefd=False) as file:
            record = json.loads(file.read())
        for name, kind in (("key", str), ("finished", float), ("exit_code", int),
                           ("seconds", float)):
            if type(record[name]) is not kind:
                return None
        for name in ("stdout", "stderr"):
            record[name] = base64.b64decode(record[name], validate=True)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    sound = (record["key"] == key and 0 <= record["exit_code"] <= 255
             and math.isfinite(record["seconds"]) and record["seconds"] >= 0)
    return record if sound else None


# Command line


def main(arguments=None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, usage="%(prog)s --state DIR --scope NAME [options] -- COMMAND ...")
    parser.add_argument("--state", type=Path, required=True,
                        help="private directory shared by the callers, outside the root")
    parser.add_argument("--scope", required=True,
                        help="project and trust boundary. Only equal scopes share")
    parser.add_argument("--root", type=Path, default=Path("."),
                        help="checked content and working directory (default: .)")
    parser.add_argument("--tool", action="append", default=[], metavar="'COMMAND ...'",
                        help="prints what identifies the toolchain. Repeat for each")
    parser.add_argument("--exclude", action="append", default=[], metavar="NAME|PATH",
                        help="content you declare cannot affect the result")
    parser.add_argument("--env", action="append", default=[], metavar="NAME",
                        help="variable the check needs. PATH is included, all others are removed")
    parser.add_argument("--reuse-seconds", type=float, default=0,
                        help="also accept a finished pass this recent (default: 0)")
    parser.add_argument("--wait-seconds", type=float, default=WAIT_SECONDS,
                        help="longest wait before running separately (default: %(default)s)")
    # Split here because argparse could drop a later "--" that belongs to the command.
    arguments = list(sys.argv[1:] if arguments is None else arguments)
    split = arguments.index("--") if "--" in arguments else len(arguments)
    options, command = parser.parse_args(arguments[:split]), arguments[split + 1:]

    cancel, received = Event(), []
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)  # A parent may have left it ignored.

    def stop(number, _):
        received.append(number)
        cancel.set()

    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, stop)

    def say(facts):
        print("coalesce:", json.dumps(facts), file=sys.stderr, flush=True)

    try:
        report = run(
            Check(options.root, command, options.scope,
                  [shlex.split(tool) for tool in options.tool], options.exclude,
                  {name: os.environ.get(name) for name in ("PATH", *options.env)}),
            options.state, reuse_seconds=options.reuse_seconds,
            wait_seconds=options.wait_seconds, cancel=cancel,
            on_wait=lambda: say({"waiting": "an identical check is running"}))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    except Cancelled:
        say({"evidence": "local", "verdict": "none", "exit_code": None, "reason": "cancelled",
             "checkpoint_eligible": False})
        return 128 + received[0]
    sys.stdout.buffer.write(report.stdout)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(report.stderr)
    if report.stderr and not report.stderr.endswith(b"\n"):
        sys.stderr.buffer.write(b"\n")
    say(report.summary())
    return NO_VERDICT if report.exit_code is None else report.exit_code


if __name__ == "__main__":
    sys.exit(main())
