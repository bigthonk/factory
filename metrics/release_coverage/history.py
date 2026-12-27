"""Read only approved tag refs and local objects, without the checkout's Git config."""
import os
import subprocess
import tempfile

from integrations.exograph.artifact_observer.objects import local, store
from metrics.handoff_audit.inputs import require


def _tag_oid(git_dir, tag, width):
    # A loose ref overrides a packed one. Never follow symbolic refs.
    name = "refs/tags/" + tag
    path = git_dir / name
    if os.path.lexists(path):
        require(local(path).is_file())
        with path.open("rb") as stream:
            value = stream.read(width + 2).removesuffix(b"\n")
    else:
        packed = local(git_dir / "packed-refs")
        require(packed.is_file())
        with packed.open("rb") as stream:
            value, = [line[:width] for line in stream
                      if line[width:].removesuffix(b"\n") == b" " + name.encode("ascii")]
    require(len(value) == width and all(c in b"0123456789abcdef" for c in value))
    return value.decode("ascii")


def inclusion(root, revision, tag, release):
    """Return tri-state inclusion and the reason for this specific tag."""
    try:
        objects = store(root)
        require(not os.path.lexists(objects.parent / "shallow"))
        ref = _tag_oid(objects.parent, tag, len(revision))
        algorithm = "sha1" if len(revision) == 40 else "sha256"
        with tempfile.TemporaryDirectory() as home:
            env = dict(HOME=home, PATH=os.defpath, GIT_CONFIG_NOSYSTEM="1",
                       GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1",
                       GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")

            def git(*args):
                return subprocess.check_output(
                    ["git", *args], cwd=home, env=env, timeout=5,
                    stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)

            def contains(commit):
                require(git("cat-file", "-t", commit) == b"commit\n")
                try:
                    git("merge-base", "--is-ancestor", commit, tip)
                except subprocess.CalledProcessError as error:
                    # Git can also exit 1 after failing to read a parent.
                    if error.returncode == 1 and not error.stderr:
                        return False
                    raise
                return True

            git("init", "--bare", "--template=", "--object-format=" + algorithm)
            env["GIT_OBJECT_DIRECTORY"] = str(objects)
            tip = git("rev-parse", "--verify", ref + "^{commit}").decode("ascii").strip()
            if release and release["revision"] != tip:
                return None, "tag_revision_mismatch"
            if contains(revision):
                return True, "ancestor"
            port = release and release.get("backport")
            if not port:
                return False, "not_ancestor_no_backport_claim"
            if not contains(port["target"]):
                return False, "backport_not_in_tag"
            if not port.get("evidence"):
                return None, "backport_missing_equivalence"
            return True, "attested_backport"
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        return None, "history_unavailable"
