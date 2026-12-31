"""Read one regular blob from a private, stable local Git object store."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile

from metrics.handoff_audit.inputs import require


BLOB_LIMIT = 64 * 1024
TREE_LIMIT = 1024 * 1024


def local(path):
    """Reject symlinks and parent traversal, including in intermediate components."""
    path = Path(path).absolute()
    require(".." not in path.parts and path.resolve(strict=True) == path)
    return path


def store(root):
    require(root)
    objects = local(Path(root) / ".git" / "objects")
    require(objects.is_dir())
    for directory in (objects / "info", objects / "pack"):
        require(not directory.is_symlink())
        if directory.exists():
            require(all(not child.is_symlink() for child in directory.iterdir()))
    require(not os.path.lexists(objects / "info" / "alternates"))
    return objects


def _git(directory, env, *args, request=None):
    return subprocess.run(
        ["git", *args], cwd=directory, env=env, input=request,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=5,
    ).stdout


def _entry(tree, width, name):
    """Git encodes each tree entry as mode SP name NUL raw-object-id."""
    found = None
    pos = 0
    while pos < len(tree):
        end = tree.index(b"\0", pos)
        mode, filename = tree[pos:end].split(b" ", 1)
        pos = end + 1 + width
        require(pos <= len(tree))
        if filename == name:
            require(found is None)
            found = mode, tree[end + 1:pos].hex()
    require(found is not None)
    return found


def read_blob(objects, revision, parts):
    # Use only the approved objects. No repository config, refs (including replace),
    # remotes, inherited Git overrides, filters, index or worktree participate.
    algorithm = "sha1" if len(revision) == 40 else "sha256"
    env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "",
           "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}
    with tempfile.TemporaryDirectory() as directory:
        env["HOME"] = directory
        _git(directory, env, "init", "--bare", "--template=", "--object-format=" + algorithm)
        env["GIT_OBJECT_DIRECTORY"] = str(objects)

        def read(oid, kind, limit):
            require(re.fullmatch("[0-9a-f]+", oid) and len(oid) == len(revision))
            loose = objects / oid[:2] / oid[2:]
            require(not loose.parent.is_symlink() and not loose.is_symlink())
            request = oid.encode("ascii") + b"\n"
            header = _git(directory, env, "cat-file", "--batch-check", request=request)
            key, actual, size = header.split()
            require(key == request[:-1] and actual == kind and 0 <= int(size) <= limit)
            raw = _git(directory, env, "cat-file", "--batch", request=request)
            require(raw.startswith(header) and raw.endswith(b"\n"))
            body = raw[len(header):-1]
            require(len(body) == int(size))
            digest = hashlib.new(algorithm, kind + b" " + size + b"\0" + body)
            require(digest.hexdigest() == oid)
            return body

        commit = read(revision, b"commit", BLOB_LIMIT)
        first = commit.partition(b"\n")[0]
        require(first.startswith(b"tree "))
        oid = first[5:].decode("ascii")
        for index, part in enumerate(parts):
            tree = read(oid, b"tree", TREE_LIMIT)
            mode, oid = _entry(tree, len(revision) // 2, part.encode("ascii"))
            if index < len(parts) - 1:
                require(mode == b"40000")
            else:
                require(mode in (b"100644", b"100755"))
        return read(oid, b"blob", BLOB_LIMIT)
