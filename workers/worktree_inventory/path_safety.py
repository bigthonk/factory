"""Component-safe, symlink-refusing POSIX path helpers."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import contextmanager


class SymlinkRefusedError(OSError):
    """Raised when a path or any of its ancestor components is a symbolic link."""


def open_path_nofollow(abs_path: str, *, expect_dir: bool) -> int:
    """Open an absolute path component-by-component with O_NOFOLLOW at every segment."""
    if '..' in abs_path.split(os.sep):
        raise ValueError('parent traversal is unsupported')
    norm = os.path.normpath(abs_path)
    if not os.path.isabs(norm):
        raise ValueError(f"expected absolute path, got {abs_path!r}")
    parts = [p for p in norm.split(os.sep) if p]
    cur_fd = os.open(os.sep, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for idx, part in enumerate(parts):
            is_last = idx == len(parts) - 1
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
            if not is_last or expect_dir:
                flags |= os.O_DIRECTORY
            else:
                flags |= os.O_NONBLOCK | os.O_NOCTTY
                st = os.stat(part, dir_fd=cur_fd, follow_symlinks=False)
                if stat.S_ISLNK(st.st_mode):
                    raise SymlinkRefusedError(errno.ELOOP, "symlink refused")
                if not stat.S_ISREG(st.st_mode):
                    raise IsADirectoryError(errno.EISDIR, "expected regular file")
            try:
                nxt_fd = os.open(part, flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise SymlinkRefusedError(errno.ELOOP, f"symlink component: {part}") from exc
                if exc.errno == errno.ENOTDIR:
                    st = os.stat(part, dir_fd=cur_fd, follow_symlinks=False)
                    if stat.S_ISLNK(st.st_mode):
                        raise SymlinkRefusedError(errno.ELOOP, "symlink refused") from exc
                raise
            os.close(cur_fd)
            cur_fd = nxt_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


@contextmanager
def open_directory(path: str):
    fd = open_path_nofollow(path, expect_dir=True)
    try:
        yield fd
    finally:
        os.close(fd)


def file_identity(st: os.stat_result):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns,
            st.st_nlink, st.st_blocks, st.st_mode)


def read_file_nofollow(abs_path: str, max_bytes: int) -> bytes:
    """Read a regular file strictly without following symlinks in any path component."""
    fd = open_path_nofollow(abs_path, expect_dir=False)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise IsADirectoryError(errno.EISDIR, f"not a regular file: {abs_path}")
        if st.st_size > max_bytes:
            raise ValueError("file exceeds maximum allowed size")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError("file exceeds maximum allowed size")
            chunks.append(chunk)
        if file_identity(os.fstat(fd)) != file_identity(st):
            raise ValueError("file changed during read")
        return b"".join(chunks)
    finally:
        os.close(fd)
