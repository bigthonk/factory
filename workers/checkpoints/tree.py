"""Bounded observations of a dispatcher-provisioned local Git checkout."""

import os
import re
import subprocess


def _git(workspace, *args, allow_absent=False):
    # No inherited repository overrides, global configuration or raw diagnostics.
    env = {
        "PATH": os.defpath,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    command = [
        "git", "--git-dir=.git", "--work-tree=.", "-c", "core.fsmonitor=false",
        "-c", "core.hooksPath=" + os.devnull, *args,
    ]
    with subprocess.Popen(command, env=env, cwd=workspace, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
        data = child.stdout.read(32769)
        if len(data) > 32768:
            child.kill()
            raise ValueError("git output too large")
        code = child.wait()
        if code and not (allow_absent and code == 1 and not data):
            raise ValueError("git observation failed")
    return data.decode("ascii")


def _commit(workspace, ref):
    value = _git(workspace, "show-ref", "--head", "--verify", "--hash", ref)
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?\n", value):
        raise ValueError("missing revision")
    return value.strip()


def valid_paths(paths):
    if type(paths) is not list or len(paths) > 128:
        return False
    for path in paths:
        if (type(path) is not str or len(path) > 200
                or not re.fullmatch(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*", path)
                or any(part.lower() in (".", "..", ".git") for part in path.split("/"))):
            return False
    return paths == sorted(set(paths))


def valid_revision(value):
    return type(value) is str and bool(re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", value))


def valid_tree(tree):
    return (type(tree) is dict and set(tree) - {"repository"} ==
            {"revision", "base", "dirty", "changed_paths"}
            and ("repository" not in tree or
                 (type(tree["repository"]) is str and
                  re.fullmatch(r"[a-z][a-z0-9-]{0,39}", tree["repository"])))
            and all(map(valid_revision, (tree["revision"], tree["base"])))
            and type(tree["dirty"]) is bool and valid_paths(tree["changed_paths"]))


def changed_paths(workspace, base, revision):
    diff = _git(workspace, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                "--ignore-submodules=none", "--name-only", "-z", base, revision, "--")
    if diff and not diff.endswith("\0"):
        raise ValueError("incomplete diff")
    return set(filter(None, diff.split("\0")))


def observe(workspace, branch):
    """Return None instead of inferring a clean tree from incomplete observations."""
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._/-]{0,99}", branch):
        raise ValueError("invalid local base branch")
    metadata = workspace / ".git"
    if workspace.is_symlink() or metadata.is_symlink() or not metadata.is_dir():
        return None
    try:
        base = _commit(workspace, "refs/heads/" + branch)
        revision = _commit(workspace, "HEAD")
        paths = changed_paths(workspace, base, revision)
        status = _git(workspace, "status", "--porcelain=v1", "-z", "--no-renames",
                      "--ignore-submodules=none", "--untracked-files=all")
        if status and not status.endswith("\0"):
            return None
        for entry in filter(None, status.split("\0")):
            if not re.fullmatch(r"[ MADRCUT?!m]{2} .+", entry):
                return None
            paths.add(entry[3:])
        tree = dict(base=base, revision=revision, dirty=bool(status), changed_paths=sorted(paths))
        # A dispatcher-assigned namespace distinguishes forks with identical commits.
        config = _git(workspace, "config", "--local", "--get-all", "factory.repository",
                      allow_absent=True)
        if config:
            tree["repository"] = config.removesuffix("\n")
        return tree if valid_tree(tree) else None
    except (ValueError, OSError):
        return None
