"""Check a bounded, inclusive first-parent inventory without consulting refs."""
import hashlib
import os
import re
import subprocess
import tempfile

from integrations.exograph.artifact_observer.objects import BLOB_LIMIT, store
from metrics.handoff_audit.inputs import require


MAX_COMMITS = 32


def validate(revisions):
    require(isinstance(revisions, list) and 1 <= len(revisions) <= MAX_COMMITS)
    require(all(isinstance(r, str) and re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", r)
                and len(r) == len(revisions[0]) for r in revisions))
    require(len(set(revisions)) == len(revisions))


def verified_prefix(root, revisions):
    """A missing child breaks the proof for the entire remaining suffix."""
    validate(revisions)
    objects = store(root)
    algorithm = "sha1" if len(revisions[0]) == 40 else "sha256"
    with tempfile.TemporaryDirectory() as home:
        env = dict(HOME=home, PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1",
                   GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=home, env=env, timeout=5,
                                           stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # The observer checks the first commit. For each next one verify the
        # object itself, including its first parent, even without a trial.
        count = 1
        try:
            git("init", "--bare", "--template=", "--object-format=" + algorithm)
            env["GIT_OBJECT_DIRECTORY"] = str(objects)
            for parent, child in zip(revisions, revisions[1:]):
                loose = objects / child[:2] / child[2:]
                if loose.parent.is_symlink() or loose.is_symlink():
                    break
                if git("cat-file", "-t", child) != b"commit\n":
                    break
                size = int(git("cat-file", "-s", child))
                if not 0 <= size <= BLOB_LIMIT:
                    break
                raw = git("cat-file", "commit", child)
                digest = hashlib.new(algorithm, b"commit %d\0" % size + raw)
                if len(raw) != size or digest.hexdigest() != child:
                    break
                headers = raw.split(b"\n", 2)
                if len(headers) < 2 or not headers[0].startswith(b"tree "):
                    break
                if headers[1] != b"parent " + parent.encode("ascii"):
                    raise ValueError("unexpected first parent")
                count += 1
        except (OSError, subprocess.SubprocessError):
            pass
        return count
